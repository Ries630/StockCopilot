# /// script
# requires-python = ">=3.10"
# dependencies = ["yfinance>=0.2.40", "pandas", "numpy", "ta"]
# ///
"""analyze.py の指標の読み方に予測力があるかを検証する。

仮説・指標・合格基準・期間は docs/backtest/indicators-preregistration.md に固定し、
このスクリプトはその基準どおりに数値を出すだけで、基準を持たない。
取得 (fetch) だけがネットワークを使い、残りはキャッシュ (data/backtest-long/、追跡対象外)
だけで動く。

使い方:
    uv run backtest_indicators.py fetch --repo ~/Repositories/StockCopilot  # 長い履歴の日足と週足
    uv run backtest_indicators.py parity --repo …      # 本番の compute() との一致
    uv run backtest_indicators.py calibrate --repo …   # 偽の読みでの偽陽性率と効果の回復
    uv run backtest_indicators.py candidates --repo …  # κ と検出できる最小の効果量
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path

import numpy as np
import pandas as pd
import ta

import backtest as bt
from lib.datasource import normalize_ticker

ROOT = Path(__file__).resolve().parent

LONG_START = "2000-01-01"
"""長い履歴の取得開始日。analyze.py は日足・週足とも 600 本で指標を計算するので、開発期間の
最初の起点日で本番と同じ窓を作るには、週足で約 11 年半前からの履歴が要る。"""

LONG_CACHE = "backtest-long"
"""長い履歴のキャッシュ名。PR #115 の検証が使う ``data/backtest/`` とは分けて持つ。"""


HISTORY_BARS = 600
"""analyze.py の HISTORY_BARS と同じ。本番は日足・週足ともこの本数で compute() にかける。"""

INDICATORS = (
    "rsi",
    "macd_hist",
    "macd_hist_prev",
    "ema20",
    "ema50",
    "ema200",
    "bb_pctb",
    "atr",
    "stochrsi_k",
    "obv",
    "obv_prev10",
    "adx",
    "dip",
    "dim",
    "high20",
    "low20",
    "high60",
    "low60",
)
"""``lib.indicators.compute()`` が返す指標のうち、検証で使うもの (close と bars を除く)。"""

EMA200_MIN_BARS = {"d": 400, "w": 350}
"""EMA200 を使う読みを検証に使う最小の本数 (時間足ごと)。

上場が新しく履歴の短い銘柄では、本番も短い履歴で EMA200 を計算する。600 本の窓との
終値の上下の食い違いは、日足 400 本・週足 350 本で 0.5% を切った (2026-12-12 の測定)。
それより短い行は EMA200 の読みを欠けにする。"""


# --- 指標パネル -------------------------------------------------------------------


def windowed_ema(close: pd.Series, span: int, window: int) -> pd.Series:
    """各日について、その日までの末尾 ``window`` 本だけから再帰計算した EMA を返す。

    ta の EMA は ``ewm(span, adjust=False)`` で、窓の先頭の終値から再帰を始める。n 本の窓の
    末尾の値は、先頭の終値に (1-α)^(n-1)、k 本前の終値に α(1-α)^k を掛けた和に等しいので、
    窓が埋まった日はこの重みの畳み込みで、埋まる前の日は系列全体の再帰で、本番の値を再現する。
    EMA200 は先頭の影響が 600 本でも 0.25% 残り、全期間で計算した値と本番の値が終値の 1% 近く
    ずれることがあるため、この窓を再現する。
    """
    alpha = 2 / (span + 1)
    x = close.to_numpy(float)
    out = close.ewm(span=span, adjust=False).mean().to_numpy().copy()
    if len(x) > window:
        w = alpha * (1 - alpha) ** np.arange(window)
        w[-1] = (1 - alpha) ** (window - 1)
        out[window - 1 :] = np.convolve(x, w, mode="valid")
    return pd.Series(out, index=close.index)


def indicator_frame(df: pd.DataFrame) -> pd.DataFrame:
    """``indicators.compute()`` が末尾の足について返す値を、全日について一度に計算する。

    同じ ta の指標を同じ引数で系列全体にかける。窓の先頭に依存しない指標 (BB・高安・StochRSI の
    窓の部分) は、窓が足りていれば compute() に末尾までの足を渡した値と一致する。EMA・RSI・ADX・
    ATR・MACD のような再帰の指標は、系列の先頭の影響が残るぶんだけ 600 本の窓の値とずれる。
    そのずれの大きさは ``parity()`` で測る。

    Args:
        df: 確定足の OHLCV (古い順)。

    Returns:
        日付 index の DataFrame。列は ``INDICATORS`` と ``close``・``bars`` (その日までの本数)。
        compute() がデータ不足 (30 本未満) とする日と、EMA200 を出さない 200 本未満の日の
        ema200 は NaN。
    """
    if len(df) < 30:
        # compute() と同じくデータ不足。ta の ADX は 15 本未満の系列で例外を出すので呼ばない
        return pd.DataFrame(np.nan, index=df.index, columns=["close", *INDICATORS, "bars"])
    c, h, lo, v = df["close"], df["high"], df["low"], df["volume"]
    macd = ta.trend.MACD(c, 26, 12, 9).macd_diff()
    bb = ta.volatility.BollingerBands(c, 20, 2)
    adx = ta.trend.ADXIndicator(h, lo, c, 14)
    obv = ta.volume.OnBalanceVolumeIndicator(c, v).on_balance_volume()
    bars = pd.Series(np.arange(1, len(df) + 1), index=df.index)
    out = pd.DataFrame(
        {
            "close": c,
            "rsi": ta.momentum.RSIIndicator(c, 14).rsi(),
            "macd_hist": macd,
            "macd_hist_prev": macd.shift(1),
            "ema20": ta.trend.EMAIndicator(c, 20).ema_indicator(),
            "ema50": ta.trend.EMAIndicator(c, 50).ema_indicator(),
            "ema200": windowed_ema(c, 200, HISTORY_BARS).where(bars >= 200),
            "bb_pctb": bb.bollinger_pband(),
            "atr": ta.volatility.AverageTrueRange(h, lo, c, 14).average_true_range(),
            "stochrsi_k": ta.momentum.StochRSIIndicator(c, 14, 3, 3).stochrsi_k() * 100,
            "obv": obv,
            "obv_prev10": obv.shift(10),
            "adx": adx.adx(),
            "dip": adx.adx_pos(),
            "dim": adx.adx_neg(),
            "high20": h.rolling(20, min_periods=1).max(),
            "low20": lo.rolling(20, min_periods=1).min(),
            "high60": h.rolling(60, min_periods=1).max(),
            "low60": lo.rolling(60, min_periods=1).min(),
            "bars": bars,
        },
        index=df.index,
    )
    return out.where(bars >= 30)


def weekly_from_daily(df: pd.DataFrame) -> pd.DataFrame:
    """日足を月曜始まりの週足にまとめる (yfinance の週足と同じ区切り)。

    Returns:
        index は週の月曜日。始値は週の最初の足、終値は最後の足、高安は週の最大・最小、出来高は和。
        ``last_day`` に週の最後の営業日を持つ。
    """
    week = df.index - pd.to_timedelta(df.index.day_of_week, unit="D")
    g = df.groupby(week)
    out = pd.DataFrame(
        {
            "open": g["open"].first(),
            "high": g["high"].max(),
            "low": g["low"].min(),
            "close": g["close"].last(),
            "volume": g["volume"].sum(),
        }
    )
    out["last_day"] = pd.Series(df.index, index=df.index).groupby(week).max()
    out.index.name = "date"
    return out


def confirmed_week(dates: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """起点日 t の夕方に確定している最後の週 (の月曜日) を返す。

    ``drop_forming_bar`` は週足を、その週の金曜の引け+バッファを過ぎるまで形成中とみなす。
    夕方ブリーフは引けのあとに動くので、t が金曜ならその週が確定、それ以外は前の週までが確定。
    金曜が休場の週は、その週の最後の営業日でも前の週までになる (本番と同じく安全側)。
    """
    monday = dates - pd.to_timedelta(dates.day_of_week, unit="D")
    return monday.where(dates.day_of_week == 4, monday - pd.Timedelta(days=7))


def weekly_asof(weekly_ind: pd.DataFrame, dates: pd.DatetimeIndex) -> pd.DataFrame:
    """日足の各起点日に、その日に確定している最後の週足の指標を対応づける。"""
    weeks = confirmed_week(dates)
    return weekly_ind.reindex(weeks).set_index(dates)


def load_weekly(repo: Path, symbol: str) -> pd.DataFrame:
    """analyze.py と同じ取り方の yfinance 週足を読む。無ければ空。

    日足から作り直さないのは、配当落ちの週の調整が本番と違うため (yfinance は週全体を 1 つの
    係数で調整する)。米国の一部の銘柄は週の日付が前の土曜で付くので、月曜に寄せる。
    分割の調整漏れ (単位の飛び) は日足と同じ規則で直す。
    """
    path = bt.cache_dir(repo, LONG_CACHE) / "weekly" / f"{symbol}.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, index_col="date", parse_dates=["date"]).dropna(subset=["close"])
    df.index = df.index + pd.to_timedelta(np.where(df.index.day_of_week == 5, 2, 0), unit="D")
    df.index = df.index - pd.to_timedelta(df.index.day_of_week, unit="D")
    df["adj_close"] = df["close"]
    df = bt.repair_unit_jumps(df)[0]
    return df[["open", "high", "low", "close", "volume"]]


def readings(ind: pd.DataFrame, volume: pd.Series, ema200_min: int) -> pd.DataFrame:
    """指標を、価格の水準によらない読み (比・位置・0〜100 の値) に直す。

    価格の水準は調整の基準日や単位の飛びの直し方で変わるので、検証には比だけを使う。
    列の意味はスキルの読み方 (週足 = EMA の並び・ADX±DI・MACD ヒストグラム、
    日足 = RSI・StochRSI・BB %B・20/60 本高安との距離・OBV の増減) に対応させる。

    Args:
        ind: ``indicator_frame()`` の戻り値。
        volume: 同じ時間足の出来高。OBV の増減を 20 本平均の出来高で割るのに使う。
        ema200_min: EMA200 を使う読みを出す最小の本数 (``EMA200_MIN_BARS``)。
    """
    c = ind["close"]
    ema200 = ind["ema200"].where(ind["bars"] >= ema200_min)
    span60 = (ind["high60"] - ind["low60"]).where(lambda x: x > 0)
    return pd.DataFrame(
        {
            "close_ema20": c / ind["ema20"] - 1,
            "close_ema50": c / ind["ema50"] - 1,
            "close_ema200": c / ema200 - 1,
            "ema20_ema50": ind["ema20"] / ind["ema50"] - 1,
            "ema50_ema200": ind["ema50"] / ema200 - 1,
            "bull_stack": (c > ind["ema20"])
            & (ind["ema20"] > ind["ema50"])
            & (ind["ema50"] > ema200),
            "bear_stack": (c < ind["ema20"])
            & (ind["ema20"] < ind["ema50"])
            & (ind["ema50"] < ema200),
            "adx": ind["adx"],
            "di_diff": ind["dip"] - ind["dim"],
            "macd_atr": ind["macd_hist"] / ind["atr"],
            "macd_rising": ind["macd_hist"] > ind["macd_hist_prev"],
            "rsi": ind["rsi"],
            "stochrsi": ind["stochrsi_k"],
            "bb_pctb": ind["bb_pctb"],
            "atr_pct": ind["atr"] / c * 100,
            "from_high20": c / ind["high20"] - 1,
            "from_low20": c / ind["low20"] - 1,
            "pos60": (c - ind["low60"]) / span60,
            "obv_flow": (ind["obv"] - ind["obv_prev10"]) / (volume.rolling(20).mean() * 10),
            "bars": ind["bars"],
        },
        index=ind.index,
    ).where(ind["bars"].notna())


def factors(daily: pd.DataFrame) -> pd.DataFrame:
    """既知のファクター: 5 日リターン (短期リバーサル)、12-1 モメンタム、ATR% (ボラティリティ)。"""
    c = daily["close"]
    prev_c = c.shift(1)
    tr = pd.concat(
        [
            daily["high"] - daily["low"],
            (daily["high"] - prev_c).abs(),
            (daily["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return pd.DataFrame(
        {
            "f_ret5": c / c.shift(5) - 1,
            "f_mom12_1": c.shift(21) / c.shift(252) - 1,
            "f_atr_pct": tr.rolling(14).mean() / c * 100,
        },
        index=daily.index,
    )


def symbol_panel(repo: Path, symbol: str) -> pd.DataFrame:
    """1 銘柄の全営業日について、日足・週足の読みと先のリターンを 1 表にする。

    Returns:
        日付 index。日足の読みは ``d_``、その日に確定している週足の読みは ``w_`` を頭に付ける
        (``readings()``)。``f_`` は既知のファクター、``r{h}`` は t+1 の始値で買い t+h の終値で
        売ったリターン。スクリーナーの特徴量 (``move_atr`` ほか、backtest.features) も持つ。
    """
    raw = bt.load_bars(repo, symbol, LONG_CACHE)
    weekly = load_weekly(repo, symbol)
    if raw.empty or weekly.empty:
        return pd.DataFrame()
    daily = bt.adjusted(raw)
    d = readings(indicator_frame(daily), daily["volume"], EMA200_MIN_BARS["d"]).add_prefix("d_")
    w = readings(indicator_frame(weekly), weekly["volume"], EMA200_MIN_BARS["w"])
    w = weekly_asof(w, daily.index).add_prefix("w_")
    return pd.concat([d, w, factors(daily), bt.features(daily), bt.forward_returns(daily)], axis=1)


# --- 本番との一致 -------------------------------------------------------------------

SCALE_FREE = {
    "rsi": None,
    "macd_hist": "atr",
    "ema20": "close",
    "ema50": "close",
    "ema200": "close",
    "bb_pctb": None,
    "atr": "close",
    "stochrsi_k": None,
    "adx": None,
    "dip": None,
    "dim": None,
    "high20": "close",
    "low20": "close",
    "high60": "close",
    "low60": "close",
}
"""一致を比べる単位。None はそのまま (0〜100 などの無次元)、ほかはその列で割って比べる。

価格の水準は調整の基準日で変わるので、終値や ATR に対する比で比べる。OBV は累積の起点が
窓で変わるので、10 本の増減 (obv - obv_prev10) を出来高の 20 本平均で割って比べる。"""


def production_values(df: pd.DataFrame, t: pd.Timestamp) -> dict:
    """本番と同じく、t までの確定足の末尾 600 本を ``indicators.compute()`` にかける。"""
    from lib.indicators import compute

    return compute(df[df.index <= t].tail(HISTORY_BARS))


def parity_rows(df: pd.DataFrame, ind: pd.DataFrame, dates, frame: str) -> list[dict]:
    """起点日ごとに、全期間で計算した値と本番の窓の値の差を、``SCALE_FREE`` の単位で返す。"""
    vol20 = df["volume"].rolling(20).mean()
    rows = []
    for t in dates:
        prod = production_values(df, t)
        if "error" in prod:
            continue
        mine = ind.loc[t]
        row = {"frame": frame, "date": t, "bars": prod["bars"], "rounding_ok": True}
        for k, unit in SCALE_FREE.items():
            a, b = mine[k], prod[k]
            if b is None or pd.isna(a):
                row[k] = np.nan if (b is None) != pd.isna(a) else 0.0
                row["rounding_ok"] &= (b is None) == pd.isna(a)
                continue
            scale = 1.0 if unit is None else (prod[unit] or np.nan)
            row[k] = abs(a - b) / abs(scale)
            row["rounding_ok"] &= abs(a - b) <= ROUNDING + 1e-9 * abs(b)
        d_mine = (mine["obv"] - mine["obv_prev10"]) / vol20.loc[t]
        d_prod = (prod["obv"] - prod["obv_prev10"]) / vol20.loc[t]
        row["obv_change"] = abs(d_mine - d_prod)
        row["rounding_ok"] &= row["obv_change"] <= 1e-9
        # 判定に効く二値: 終値と EMA200 の上下、EMA の並び
        if prod["ema200"] is not None and not pd.isna(mine["ema200"]):
            row["flip_close_ema200"] = (mine["close"] > mine["ema200"]) != (
                prod["close"] > prod["ema200"]
            )
        rows.append(row)
    return rows


# --- パネル ------------------------------------------------------------------------


def panel_members(repo: Path) -> list[bt.Member]:
    """検証の母集団: キャッシュにある全銘柄 (探索・ウォッチリスト・保有・過去の候補)。

    analyze.py は通過候補と保有の両方に使われるので、保有も含める。層は screen.py と同じ
    ``universe_members()`` に載る銘柄だけ explore / watch とし、残りは other にする。指数の比較対象
    (1306.T・SPY) は母集団に載っていなければ除く。
    """
    known = {m.symbol: m for m in bt.universe_members(repo)}
    manifest = json.loads((bt.cache_dir(repo, LONG_CACHE) / "manifest.json").read_text())
    bench = set(bt.BENCHMARKS.values())
    out = []
    for sym, market in sorted(manifest["symbols"].items()):
        if sym in known:
            out.append(known[sym])
        elif sym not in bench:
            out.append(bt.Member(sym, sym.removesuffix(".T"), market, "other"))
    return out


def build_panel(repo: Path, members: list[bt.Member] | None = None) -> pd.DataFrame:
    """全銘柄・全営業日の読み・ファクター・先のリターン・無作為対照を 1 表にする。

    ``valid`` は日足と週足の指標がそろった行。無作為対照 (``c{h}``) は、同じ日・同じ市場の
    valid な他の銘柄から 20 銘柄を復元抽出した平均リターン (backtest.add_controls)。
    """
    frames = []
    for m in members or panel_members(repo):
        f = symbol_panel(repo, m.symbol)
        if f.empty:
            continue
        f["symbol"], f["ticker"], f["market"], f["layer"] = m.symbol, m.ticker, m.market, m.layer
        f["screen_valid"] = f["valid"]
        f["valid"] = f["d_bars"].notna() & f["w_bars"].notna()
        f["date"] = f.index
        frames.append(f.reset_index(drop=True))
    panel = pd.concat(frames, ignore_index=True)
    us = panel["market"] == "us"
    panel["run_date"] = panel["date"] + pd.to_timedelta(us.astype(int), unit="D")
    return bt.add_controls(panel)


# --- 統計 ------------------------------------------------------------------------

MIN_CROSS_SECTION = 5
"""日ごとの断面の統計を出す最小の銘柄数。これ未満の (日, 市場) は数えない。"""

BLOCK = 20
"""ブロックブートストラップのブロック長 (営業日)。t+20 までの先のリターンが重なる日をまとめる。"""


def cross_section(panel: pd.DataFrame, col: str, ret: str) -> pd.DataFrame:
    """(日, 市場) ごとの断面の統計: 順位相関 (ランク IC)、五分位の差、断面回帰の傾き。

    Args:
        panel: ``valid`` な行。``col`` (読み) と ``ret`` (先のリターン) を持つ。
        col: 読みの列。
        ret: 先のリターンの列 (``r10`` など)。

    Returns:
        index = (date, market)。列は ic / q_spread / slope / n。傾きは読みの順位を標準化した値
        1 単位あたりのリターンで、五分位の差は上位 1/5 と下位 1/5 の平均リターンの差。
    """
    df = panel[["date", "market", col, ret]].dropna()
    g = df.groupby(["date", "market"])
    n = g[col].transform("size")
    df = df[n >= MIN_CROSS_SECTION]
    g = df.groupby(["date", "market"])
    rs = g[col].rank(method="average")
    rr = g[ret].rank(method="average")
    pct = g[col].rank(method="average", pct=True)
    g_rs = rs.groupby([df["date"], df["market"]])
    zs = (rs - g_rs.transform("mean")) / g_rs.transform("std")
    tmp = pd.DataFrame(
        {
            "date": df["date"],
            "market": df["market"],
            "rs": rs,
            "rr": rr,
            "z": zs,
            "r": df[ret],
            "top": (pct > 0.8) * df[ret],
            "bot": (pct <= 0.2) * df[ret],
            "nt": (pct > 0.8).astype(float),
            "nb": (pct <= 0.2).astype(float),
        }
    )
    gg = tmp.groupby(["date", "market"])
    ic = gg[["rs", "rr"]].corr().unstack()["rs"]["rr"]
    zr = (tmp["z"] * tmp["r"]).groupby([tmp["date"], tmp["market"]]).sum()
    zz = (tmp["z"] ** 2).groupby([tmp["date"], tmp["market"]]).sum()
    sums = gg[["top", "bot", "nt", "nb"]].sum()
    spread = sums["top"] / sums["nt"] - sums["bot"] / sums["nb"]
    return pd.DataFrame({"ic": ic, "q_spread": spread, "slope": zr / zz, "n": gg.size()}).dropna()


def by_date(values: pd.Series, weights: pd.Series | None = None) -> pd.DataFrame:
    """(日, 市場) の値を日付ごとに集める (市場をまたいで和と件数を持つ)。"""
    w = pd.Series(1.0, index=values.index) if weights is None else weights
    df = pd.DataFrame({"s": values * w, "w": w}).dropna()
    return df.groupby(level="date")[["s", "w"]].sum().sort_index()


def block_bootstrap(
    daily: pd.DataFrame, block: int = BLOCK, n_boot: int = bt.N_BOOT, seed: int = bt.SEED
) -> tuple:
    """日付を ``block`` 日ずつの連続したブロックで復元抽出した、加重平均の 95% 信頼区間。

    先のリターンは t+h まで重なるので、隣り合う日の値は独立でない。日付を 1 日ずつ引くと
    区間が狭くなりすぎるため、連続したブロックで引く (moving block bootstrap)。

    Args:
        daily: ``by_date()`` の戻り値 (列 s = 値の和、w = 件数か重み)。
        block: ブロック長。1 なら日付を 1 日ずつ引く (backtest.bootstrap_ci と同じ)。

    Returns:
        (平均, 下限, 上限, 日数)。
    """
    if daily.empty:
        return (None, None, None, 0)
    s, w = daily["s"].to_numpy(), daily["w"].to_numpy()
    n = len(s)
    b = min(block, n)
    cs, cw = np.concatenate([[0], np.cumsum(s)]), np.concatenate([[0], np.cumsum(w)])
    starts_max = n - b + 1
    k = int(np.ceil(n / b))
    rng = np.random.default_rng(seed)
    means = np.empty(n_boot)
    for i in range(0, n_boot, 500):
        m = min(500, n_boot - i)
        st = rng.integers(0, starts_max, size=(m, k))
        means[i : i + m] = (cs[st + b] - cs[st]).sum(axis=1) / (cw[st + b] - cw[st]).sum(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return (float(s.sum() / w.sum()), float(lo), float(hi), n)


def event_excess(panel: pd.DataFrame, flag: pd.Series, h: int = bt.PRIMARY_H) -> pd.DataFrame:
    """条件が立った行の、無作為対照比の超過リターン (r - c) を日付ごとに集める。"""
    ev = panel[flag.fillna(False).astype(bool)]
    ex = (ev[f"r{h}"] - ev[f"c{h}"]).set_axis(pd.MultiIndex.from_frame(ev[["date", "market"]]))
    return by_date(ex)


def top_fifth(panel: pd.DataFrame, col: str) -> pd.Series:
    """(日, 市場) の断面で、読みが上位 1/5 に入る行 (cross_section の五分位と同じ切り方)。"""
    return panel.groupby(["date", "market"])[col].rank(pct=True) > 0.8


# --- 較正 ------------------------------------------------------------------------

CALIBRATION_BASES = ("d_rsi", "w_close_ema200")
"""偽の読みの元にする本物の読み。日をまたいでの続き方が短いもの (日足 RSI) と長いもの (週足の
EMA200 との乖離) を 1 つずつ選ぶ。"""

CALIBRATION_RUNS = 200


def shuffled(panel: pd.DataFrame, col: str, rng: np.random.Generator, persistent: bool):
    """読みを銘柄の間で入れ替えた偽の読み (予測力が無いことが分かっている信号) を返す。

    Args:
        persistent: False なら (日, 市場) ごとに入れ替える。True なら (年, 市場) ごとに
            銘柄の対応を 1 つ決めて 1 年間固定する。本物の読みは日をまたいで続くので、
            続き方を保ったまま予測力だけを消すには後者が要る。
    """
    if not persistent:
        # 同じ (日, 市場) の行を、元の並びと乱数の並びの 2 通りで並べ、値を付け替える
        group = panel.groupby(["date", "market"]).ngroup().to_numpy()
        order = np.lexsort((np.arange(len(panel)), group))
        mixed = np.lexsort((rng.random(len(panel)), group))
        values = panel[col].to_numpy(copy=True)
        out = np.empty_like(values)
        out[order] = values[mixed]
        return pd.Series(out, index=panel.index)
    year = panel["date"].dt.year
    src = panel.set_index(["symbol", "date"])[col]
    mapped = pd.Series(np.nan, index=panel.index)
    for (_, _), g in panel.groupby([year, panel["market"]]):
        syms = g["symbol"].unique()
        perm = dict(zip(syms, rng.permutation(syms), strict=True))
        keys = pd.MultiIndex.from_arrays([g["symbol"].map(perm), g["date"]])
        mapped.loc[g.index] = src.reindex(keys).to_numpy()
    return mapped


def calibrate(
    panel: pd.DataFrame,
    bases: tuple[str, ...],
    runs: int,
    blocks: tuple[int, ...] = (1, BLOCK),
    h: int = bt.PRIMARY_H,
    seed: int = bt.SEED,
) -> dict:
    """偽の読みで、95% 区間が 0 を外れる率 (偽陽性率) と、埋め込んだ効果の回復を測る。

    本物の読みのリターンは見ない。偽の読みは本物の読み (``bases``) を銘柄の間で入れ替えて作る。

    Returns:
        統計 (ic / q_spread / slope / 二値条件) × 区間の取り方 (ブロック長) × 入れ替え方ごとの
        偽陽性率と、埋め込んだ効果の推定値。
    """
    rng = np.random.default_rng(seed)
    ret = f"r{h}"
    out: dict = {"runs": runs, "fpr": {}, "recovery": {}}
    hits: dict = {}
    for base in bases:
        for persistent in (False, True):
            kind = f"{base}/{'persistent' if persistent else 'daily'}"
            for r in range(runs):
                fake = shuffled(panel, base, rng, persistent)
                df = panel.assign(fake=fake)
                cs = cross_section(df, "fake", ret)
                ev = event_excess(df, top_fifth(df, "fake"), h)
                for stat in ("ic", "q_spread", "slope", "event"):
                    daily = ev if stat == "event" else by_date(cs[stat])
                    for b in blocks:
                        _, lo, hi, _ = block_bootstrap(daily, b, n_boot=1000, seed=seed + r)
                        key = f"{stat}/block{b}/{kind}"
                        hits.setdefault(key, []).append(lo > 0 or hi < 0)
    out["fpr"] = {k: float(np.mean(v)) for k, v in hits.items()}
    # 効果の回復: 偽の読みの上位 1/5 に +delta を足し、事象の平均と区間で取り戻せるか
    delta = 0.005
    rec = []
    for r in range(min(runs, 20)):
        fake = shuffled(panel, bases[0], rng, True)
        df = panel.assign(fake=fake)
        top = top_fifth(df, "fake")
        df[ret] = df[ret] + delta * top
        df["top"] = top
        # 対照も効果を含んだリターンから引き直す (対照の約 2 割が上位 1/5 なので、期待値は
        # delta × 0.8 になる)。add_controls は行を並べ替えるので、条件は列で持ち運ぶ
        df = bt.add_controls(df.drop(columns=[f"c{x}" for x in bt.HORIZONS]), seed=seed + r)
        ev = event_excess(df, df["top"], h)
        mean, lo, hi, _ = block_bootstrap(ev, BLOCK, n_boot=1000, seed=r)
        rec.append({"mean": mean, "covered": lo <= delta * 0.8 <= hi, "detected": lo > 0})
    rec = pd.DataFrame(rec)
    out["recovery"] = {
        "embedded": delta,
        "expected_vs_control": delta * 0.8,
        "mean_estimate": float(rec["mean"].mean()),
        "coverage": float(rec["covered"].mean()),
        "power": float(rec["detected"].mean()),
    }
    return out


# --- LLM の読みの写し ------------------------------------------------------------------

AXES = ("weekly", "daily", "overheat", "volume")
"""中間表現の 4 軸シグナル (docs/report-contract.md の「4軸シグナル」)。"""


def llm_axes(panel: pd.DataFrame) -> pd.DataFrame:
    """LLM が付けた 4 軸の評価 (good / warn / bad) を、読みから規則で写す。

    規則は運用中のレポートの評価との一致度 (Cohen の κ) で選んだもの (``candidates()``)。
    週足の評価は ADX ではなく、EMA20/50 と MACD ヒストグラムの符号でほぼ決まっていた。
    過熱は good = 過熱していない、bad = 過熱。
    """

    def lab(good: pd.Series, bad: pd.Series, known: pd.Series) -> pd.Series:
        out = np.where(good, "good", np.where(bad, "bad", "warn"))
        return pd.Series(out, index=panel.index).where(known)

    p = panel
    rsi, pctb = p["d_rsi"], p["d_bb_pctb"]
    hot = (rsi > 70) | (pctb > 1.0)
    warm = (rsi > 60) | (p["d_stochrsi"] > 80) | (pctb > 0.85)
    return pd.DataFrame(
        {
            "weekly": lab(
                (p["w_close_ema20"] > 0) & (p["w_ema20_ema50"] > 0) & (p["w_macd_atr"] > 0),
                (p["w_close_ema50"] < 0) & (p["w_macd_atr"] < 0),
                p["w_macd_atr"].notna(),
            ),
            "daily": lab(
                (p["d_close_ema20"] > 0) & (p["d_macd_atr"] > 0),
                (p["d_close_ema20"] < 0) & (p["d_macd_atr"] < 0),
                p["d_macd_atr"].notna(),
            ),
            "overheat": lab(~warm & ~hot, hot, rsi.notna()),
            "volume": lab(p["d_obv_flow"] > 0, p["d_obv_flow"] < 0, p["d_obv_flow"].notna()),
        },
        index=panel.index,
    )


def kappa(a: pd.Series, b: pd.Series) -> tuple[float | None, int]:
    """good / warn / bad の 3 区分の Cohen の κ と件数 (どちらかが unknown や欠けの行は除く)。"""
    cats = ("good", "warn", "bad")
    ok = a.isin(cats) & b.isin(cats)
    a, b = a[ok], b[ok]
    if a.empty:
        return (None, 0)
    po = float((a == b).mean())
    pe = sum(float((a == c).mean()) * float((b == c).mean()) for c in cats)
    return ((po - pe) / (1 - pe) if pe < 1 else None, int(ok.sum()))


def report_labels(repo: Path) -> pd.DataFrame:
    """夕方ブリーフのレポートから、判断ラベルと 4 軸の評価を (足の日付, 銘柄) ごとに取り出す。

    前回の分析を引き継いだ保有 (``analysis_status: carried``) は、評価した足の日付が分からない
    ので除く。足の日付は市場ごとの ``bars`` を使う。
    """
    rows = []
    for path in bt.report_paths(repo):
        r = json.loads(path.read_text())
        bars = r.get("bars") or {}
        for kind, items in (("candidate", r.get("candidates", [])), ("holding", r["holdings"])):
            for it in items:
                sig = it.get("signals")
                if not sig or it.get("analysis_status") == "carried":
                    continue
                market = it.get("market") or bt.market_of_currency(it.get("currency"))
                if not bars.get(market):
                    continue
                rows.append(
                    {
                        "date": pd.Timestamp(bars[market]),
                        "symbol": normalize_ticker(it["ticker"], market),
                        "kind": kind,
                        "verdict": it.get("verdict"),
                        **{f"llm_{k}": sig.get(k) for k in AXES},
                    }
                )
    return pd.DataFrame(rows)


# --- 試す条件 -------------------------------------------------------------------------

CONTINUOUS = (
    "w_close_ema200",
    "w_ema20_ema50",
    "w_macd_atr",
    "w_adx",
    "d_close_ema20",
    "d_macd_atr",
    "d_rsi",
    "d_stochrsi",
    "d_bb_pctb",
    "d_pos60",
    "d_obv_flow",
)
"""連続値で順位相関を見る読みの候補。スキルの読み方 (週足 = EMA の並び・ADX・MACD、日足 =
RSI・StochRSI・%B・高安との距離・OBV) と、LLM の評価を決めていた量 (``llm_axes``) から取る。"""


def binary_conditions(panel: pd.DataFrame) -> dict[str, pd.Series]:
    """二値条件の候補。LLM の軸の評価を写したものと、スキルに書かれた閾値の組み合わせ。"""
    ax = llm_axes(panel)
    return {
        "weekly_good": ax["weekly"] == "good",
        "weekly_bad": ax["weekly"] == "bad",
        "daily_good": ax["daily"] == "good",
        "daily_bad": ax["daily"] == "bad",
        "overheat_bad": ax["overheat"] == "bad",
        "volume_good": ax["volume"] == "good",
        "all_good": (ax["weekly"] == "good")
        & (ax["daily"] == "good")
        & (ax["overheat"] != "bad")
        & (ax["volume"] == "good"),
        "trend_broken": (ax["weekly"] == "bad") & (ax["daily"] == "bad"),
        "above_ema200": panel["w_close_ema200"] > 0,
        "rsi_over70": panel["d_rsi"] > 70,
        "rsi_under30": panel["d_rsi"] < 30,
        "adx_trend": (panel["w_adx"] > 25) & (panel["w_di_diff"] > 0),
    }


def screened(panel: pd.DataFrame) -> pd.Series:
    """スクリーナーの現行の閾値で通過した行 (analyze が実際に使われる候補の母集団)。"""
    return panel["screen_valid"].fillna(False).astype(bool) & bt.passes(
        panel.assign(valid=panel["screen_valid"].fillna(False).astype(bool)), bt.CURRENT
    )


def detectable(
    panel: pd.DataFrame, flag: pd.Series, h: int = bt.PRIMARY_H, seed: int = bt.SEED
) -> dict:
    """条件が本物の効果を持たないときの区間の幅から、検出できる最小の効果量を出す。

    条件の値を (年, 市場) ごとに銘柄の間で入れ替え (``shuffled(persistent=True)``)、件数と
    続き方を保ったまま予測力を消してから、ブロックブートストラップの区間の半幅を測る。
    検出力 80%・両側 5% の最小の効果量は、標準誤差 (半幅 / 1.96) の 2.8 倍。
    本物の条件のリターンは見ない。
    """
    rng = np.random.default_rng(seed)
    df = panel.assign(_flag=flag.astype(float))
    fake = shuffled(df, "_flag", rng, persistent=True) > 0.5
    mean, lo, hi, days = block_bootstrap(event_excess(df, fake, h), BLOCK, n_boot=1000, seed=seed)
    ev = df[flag.fillna(False).astype(bool)]
    bd = {d: i for i, d in enumerate(np.sort(panel["date"].unique()))}
    n_ep = bt.episodes(ev["date"].map(bd), ev["symbol"]) if len(ev) else 0
    se = (hi - lo) / 2 / 1.96 if lo is not None else None
    return {
        "events": int(len(ev)),
        "episodes": int(n_ep),
        "share": float(flag.fillna(False).mean()),
        "se": se,
        "mde": 2.8 * se if se is not None else None,
    }


def detectable_ic(panel: pd.DataFrame, col: str, h: int = bt.PRIMARY_H, seed: int = bt.SEED):
    """読みを入れ替えて予測力を消したときの、ランク IC と五分位の差の検出できる最小の値。"""
    rng = np.random.default_rng(seed)
    fake = panel.assign(_x=shuffled(panel, col, rng, persistent=True))
    cs = cross_section(fake, "_x", f"r{h}")
    out = {"dates": int(cs.index.get_level_values("date").nunique())}
    for stat in ("ic", "q_spread"):
        _, lo, hi, _ = block_bootstrap(by_date(cs[stat]), BLOCK, n_boot=1000, seed=seed)
        out[f"mde_{stat}"] = 2.8 * (hi - lo) / 2 / 1.96
    return out


def dev_mask(panel: pd.DataFrame) -> pd.Series:
    """開発期間の valid な行。"""
    return panel["valid"] & bt.in_period(panel, bt.DEV_START, bt.DEV_END)


def candidates(repo: Path, panel: pd.DataFrame) -> dict:
    """試す条件の候補を、リターンを見ずに作る材料を出す。

    1. レポートの判断ラベルと 4 軸の評価の件数、規則で写した評価との κ。
    2. 開発期間の母集団 (全体 / スクリーナー通過) ごとの、条件の件数と検出できる最小の効果量。
    """
    labels = report_labels(repo)
    joined = labels.merge(panel, on=["date", "symbol"], how="inner")
    ax = llm_axes(joined)
    out: dict = {
        "reports": {
            "entries": len(labels),
            "matched": len(joined),
            "verdicts": labels.groupby(["kind", "verdict"]).size().unstack(0).fillna(0).to_dict(),
            "kappa": {k: kappa(joined[f"llm_{k}"], ax[k]) for k in AXES},
            "llm_axis_counts": {k: labels[f"llm_{k}"].value_counts().to_dict() for k in AXES},
        }
    }
    dev = panel[dev_mask(panel)]
    pops = {"all": dev, "screened": dev[screened(dev)]}
    out["power"] = {}
    for name, pop in pops.items():
        conds = binary_conditions(pop)
        out["power"][name] = {
            "rows": len(pop),
            "binary": {k: detectable(pop, v) for k, v in conds.items()},
            "continuous": {c: detectable_ic(pop, c) for c in CONTINUOUS} if name == "all" else {},
        }
    return out


# --- 実行 ------------------------------------------------------------------------


def parity(repo: Path, n_per_symbol: int = 12, seed: int = bt.SEED) -> dict:
    """検証側の指標と、本番の 600 本の窓の ``indicators.compute()`` の差を測る。

    銘柄ごとに無作為な起点日を選び、日足と週足 (その日に確定している週) の両方で比べる。
    合否は生の値の差が compute() の丸め (小数 5 桁、``ROUNDING``) 以内か。差の大きさは
    ``SCALE_FREE`` の単位 (0〜100 の指標はそのまま、価格の水準は終値に対する比) でも出す。
    """
    rng = np.random.default_rng(seed)
    rows = []
    for m in panel_members(repo):
        raw = bt.load_bars(repo, m.symbol, LONG_CACHE)
        weekly = load_weekly(repo, m.symbol)
        if len(raw) < 60 or len(weekly) < 60:
            continue
        daily = bt.adjusted(raw)
        days = daily.index[29:]
        pick = pd.DatetimeIndex(np.sort(rng.choice(days, min(n_per_symbol, len(days)), False)))
        rows += parity_rows(daily, indicator_frame(daily), pick, "1d")
        weeks = confirmed_week(pick)
        weeks = weeks[weeks.isin(weekly.index[29:])]
        rows += parity_rows(weekly, indicator_frame(weekly), weeks, "1wk")
    df = pd.DataFrame(rows)
    cols = [*SCALE_FREE, "obv_change"]
    out = {"tolerance": f"生の値の差 <= {ROUNDING} + 1e-9 × |本番の値|"}
    for frame, g in df.groupby("frame"):
        diffs = g[cols].astype(float)
        out[frame] = {
            "pairs": len(g),
            "within_rounding": int(g["rounding_ok"].sum()),
            "max_scaled_diff": {k: float(v) for k, v in diffs.max().items()},
            "close_ema200_flips": int(g["flip_close_ema200"].fillna(False).sum()),
        }
    return out


ROUNDING = 5e-6
"""compute() は小数 5 桁に丸めるので、生の値はこの幅までずれる。"""


def write_out(repo: Path, name: str, result: dict) -> None:
    """結果を ``data/backtest-long/out/`` に書く (追跡対象外)。"""
    out = bt.cache_dir(repo, LONG_CACHE) / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str))


def main(argv: Iterable[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["fetch", "parity", "calibrate", "candidates"])
    p.add_argument(
        "--repo", type=Path, default=ROOT, help="reports/ と data/ を持つ運用中のリポジトリ"
    )
    args = p.parse_args(argv)
    repo = args.repo.expanduser()
    if args.command == "fetch":
        bt.fetch(repo, start=LONG_START, name=LONG_CACHE, weekly=True)
        return
    if args.command == "parity":
        result = parity(repo)
    else:
        panel = build_panel(repo)
        if args.command == "calibrate":
            result = calibrate(panel[dev_mask(panel)], CALIBRATION_BASES, CALIBRATION_RUNS)
        else:
            result = candidates(repo, panel)
    write_out(repo, f"{args.command}.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str)[:6000])


if __name__ == "__main__":
    main()
