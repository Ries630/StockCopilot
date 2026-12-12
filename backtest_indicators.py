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
    uv run backtest_indicators.py parity --repo …  # 本番の compute() との一致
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


def readings(ind: pd.DataFrame, volume: pd.Series) -> pd.DataFrame:
    """指標を、価格の水準によらない読み (比・位置・0〜100 の値) に直す。

    価格の水準は調整の基準日や単位の飛びの直し方で変わるので、検証には比だけを使う。
    列の意味はスキルの読み方 (週足 = EMA の並び・ADX±DI・MACD ヒストグラム、
    日足 = RSI・StochRSI・BB %B・20/60 本高安との距離・OBV の増減) に対応させる。

    Args:
        ind: ``indicator_frame()`` の戻り値。
        volume: 同じ時間足の出来高。OBV の増減を 20 本平均の出来高で割るのに使う。
    """
    c = ind["close"]
    span60 = (ind["high60"] - ind["low60"]).where(lambda x: x > 0)
    return pd.DataFrame(
        {
            "close_ema20": c / ind["ema20"] - 1,
            "close_ema50": c / ind["ema50"] - 1,
            "close_ema200": c / ind["ema200"] - 1,
            "ema20_ema50": ind["ema20"] / ind["ema50"] - 1,
            "ema50_ema200": ind["ema50"] / ind["ema200"] - 1,
            "bull_stack": (c > ind["ema20"])
            & (ind["ema20"] > ind["ema50"])
            & (ind["ema50"] > ind["ema200"]),
            "bear_stack": (c < ind["ema20"])
            & (ind["ema20"] < ind["ema50"])
            & (ind["ema50"] < ind["ema200"]),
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
    d = readings(indicator_frame(daily), daily["volume"]).add_prefix("d_")
    w = readings(indicator_frame(weekly), weekly["volume"])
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
    p.add_argument("command", choices=["fetch", "parity"])
    p.add_argument(
        "--repo", type=Path, default=ROOT, help="reports/ と data/ を持つ運用中のリポジトリ"
    )
    args = p.parse_args(argv)
    repo = args.repo.expanduser()
    if args.command == "fetch":
        bt.fetch(repo, start=LONG_START, name=LONG_CACHE, weekly=True)
        return
    result = parity(repo)
    write_out(repo, "parity.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
