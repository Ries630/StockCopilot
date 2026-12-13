# /// script
# requires-python = ">=3.10"
# dependencies = ["yfinance>=0.2.40", "pandas", "numpy", "ta"]
# ///
"""スクリーナーの通過条件と判断ラベルの予測力を検証する。

仮説・指標・合格基準・期間は docs/backtest/preregistration.md に固定してあり、
このスクリプトはその基準どおりに数値を出すだけで、基準を持たない。

取得 (fetch) だけがネットワークを使い、残りはキャッシュ (data/backtest/、追跡対象外) だけで動く。
キャッシュには保有・ウォッチリストの銘柄が入るので、コミットしない (docs/adr/0008)。

使い方:
    uv run backtest.py fetch --repo ~/Repositories/StockCopilot   # 日足と決算日をキャッシュへ
    uv run backtest.py run --repo ~/Repositories/StockCopilot     # 検証一式 (ホールドアウトは除く)
    uv run backtest.py checks --repo ~/Repositories/StockCopilot  # 区間の較正と分解 (開発期間だけ)
    uv run backtest.py holdout --repo ~/Repositories/StockCopilot # ホールドアウトを1回だけ評価
    uv run backtest.py forward --repo ~/Repositories/StockCopilot # 2026-12-14 以降の答え合わせ
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import re
import runpy
import warnings
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd

from config.universe import (
    MAX_CANDIDATES,
    MIN_BREAK_IN_ATR,
    MIN_MOVE_IN_ATR,
    MIN_TURNOVER_JPY,
    MIN_TURNOVER_USD,
    UNIVERSE_JP,
    UNIVERSE_US,
)
from lib.datasource import MARKET_CONFIG, detect_market, drop_forming_bar, normalize_ticker
from lib.journal import parse_executions
from lib.market_observation import MARKETS, active_markets
from screen import BARS_FOR_JUDGE, judge

ROOT = Path(__file__).resolve().parent

HISTORY_START = "2014-01-01"
"""取得する日足の開始日。開発期間 (2015-01-01〜) の判定に要る 60 本の助走を含む。"""

BENCHMARKS = {"jp": "1306.T", "us": "SPY"}
"""市場ごとの持ち続けの比較対象。TOPIX 連動 ETF と S&P500 連動 ETF (配当込みで比べるため ETF)。"""


# --- 取得 -------------------------------------------------------------------


CACHE_NAME = "backtest"
"""既定のキャッシュ名。指標の検証 (backtest_indicators.py) は長い履歴を別の名前で持つ。"""


def cache_dir(repo: Path, name: str = CACHE_NAME) -> Path:
    """キャッシュの置き場。``data/`` は追跡対象外なのでここに置く。"""
    return repo / "data" / name


def report_paths(repo: Path) -> list[Path]:
    """夕方ブリーフの確定版 JSON を日付順に返す (draft と中間ファイルは除く)。"""
    return sorted((repo / "reports").glob("????-??-??_evening.json"))


def market_of_currency(currency: str | None) -> str:
    """保有の通貨から市場を決める。円建てなら jp、それ以外は us。"""
    return "jp" if currency == "JPY" else "us"


def symbols_to_fetch(repo: Path) -> dict[str, str]:
    """取得する yfinance シンボル → 市場の対応を返す。

    探索ユニバース・ウォッチリスト・レポートに出た候補と保有・比較対象の和集合。
    ウォッチリストはリポジトリの外の値なので ``config/watchlist.py`` を直接読む。

    Args:
        repo: 運用中のリポジトリ (reports/ と config/watchlist.py を持つ)。

    Returns:
        シンボル → ``jp`` / ``us``。
    """
    pairs: set[tuple[str, str]] = {(t, "jp") for t in UNIVERSE_JP}
    pairs |= {(t, "us") for t in UNIVERSE_US}
    watch = repo / "config" / "watchlist.py"
    if watch.exists():
        ns = runpy.run_path(str(watch))
        pairs |= {(t, "jp") for t in ns.get("WATCHLIST_JP", [])}
        pairs |= {(t, "us") for t in ns.get("WATCHLIST_US", [])}
    for path in report_paths(repo):
        report = json.loads(path.read_text())
        for c in report.get("candidates", []):
            pairs.add((c["ticker"], c["market"]))
        for h in report.get("holdings", []):
            pairs.add((h["ticker"], market_of_currency(h.get("currency"))))
    symbols = {normalize_ticker(t, m): m for t, m in pairs}
    symbols.update({sym: m for m, sym in BENCHMARKS.items()})
    return symbols


def fetch(
    repo: Path, start: str = HISTORY_START, name: str = CACHE_NAME, weekly: bool = False
) -> None:
    """日足 (調整前の列と調整後終値・分割・配当) と決算日の実績をキャッシュへ保存する。

    yfinance の ``auto_adjust=False`` の ``Close`` は分割だけ遡って調整した値で、
    ``Adj Close`` は配当も調整した値。当時の生の価格は分割の列から戻す (``as_traded()``)。

    Args:
        repo: 運用中のリポジトリ。
        start: 取得の開始日。
        name: キャッシュ名 (``data/<name>/``)。
        weekly: True なら analyze.py と同じ取り方 (``auto_adjust=True``) の週足も
            ``weekly/`` に保存する。日足から作り直した週足との突き合わせに使う。
    """
    import yfinance as yf

    out = cache_dir(repo, name)
    (out / "bars").mkdir(parents=True, exist_ok=True)
    if weekly:
        (out / "weekly").mkdir(parents=True, exist_ok=True)
    (out / "earnings").mkdir(parents=True, exist_ok=True)
    symbols = symbols_to_fetch(repo)
    failures: dict[str, str] = {}
    for sym in sorted(symbols):
        try:
            raw = yf.Ticker(sym).history(
                start=start, interval="1d", auto_adjust=False, actions=True
            )
        except Exception as exc:  # 1 銘柄の失敗で全体を止めない
            failures[sym] = str(exc)[:200]
            continue
        if raw.empty:
            failures[sym] = "empty"
            continue
        bars = raw.rename(
            columns={
                "Open": "open",
                "High": "high",
                "Low": "low",
                "Close": "close",
                "Adj Close": "adj_close",
                "Volume": "volume",
                "Dividends": "dividends",
                "Stock Splits": "splits",
            }
        )
        bars.index = bars.index.date
        bars.index.name = "date"
        cols = ["open", "high", "low", "close", "adj_close", "volume", "dividends", "splits"]
        bars[[c for c in cols if c in bars.columns]].to_csv(out / "bars" / f"{sym}.csv")
        if weekly:
            try:
                wk = yf.Ticker(sym).history(start=start, interval="1wk", auto_adjust=True)
                wk = wk.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]]
                wk.index = wk.index.date
                wk.index.name = "date"
                wk.to_csv(out / "weekly" / f"{sym}.csv")
            except Exception as exc:
                failures[f"{sym} (weekly)"] = str(exc)[:200]
        try:
            ed = yf.Ticker(sym).get_earnings_dates(limit=60)
            stamps = [] if ed is None else [ts.isoformat() for ts in ed.index]
        except Exception as exc:
            stamps = []
            failures[f"{sym} (earnings)"] = str(exc)[:200]
        (out / "earnings" / f"{sym}.json").write_text(json.dumps(stamps, indent=1))
    manifest = {
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "start": start,
        "symbols": symbols,
        "failures": failures,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    print(f"取得 {len(symbols) - len([k for k in failures if '(' not in k])}/{len(symbols)} 銘柄")
    for k, v in failures.items():
        print(f"  [warn] {k}: {v}")


# --- キャッシュの読み込み -----------------------------------------------------


def load_bars(repo: Path, symbol: str, name: str = CACHE_NAME) -> pd.DataFrame:
    """キャッシュの日足を読み、単位の飛び (``repair_unit_jumps``) を直して返す。無ければ空。"""
    path = cache_dir(repo, name) / "bars" / f"{symbol}.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, index_col="date", parse_dates=["date"])
    return repair_unit_jumps(df.dropna(subset=["close"]))[0]


UNIT_FACTORS = (2, 3, 4, 5, 10, 20, 100)
UNIT_TOLERANCE = 0.08
MAX_DAILY_RATIO = 1.8


def repair_unit_jumps(df: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """分割の調整漏れで価格の単位が途中で変わっている区間を、最新の単位に揃える。

    yfinance は分割の前後で一部の日だけ調整を取りこぼすことがある (例: 10 分割の当日と翌日だけ
    1/10 の値、それより前の年だけ 10 倍の値)。終値の前日比が 1.8 倍を超えるか 1/1.8 を下回り、
    かつ分割でよく使う比 (2〜100) かその逆数に 8% 以内で一致する日を単位の飛びとみなし、
    その日より前の全行にその分割比を掛ける。前の行ほど多くの飛びの比が掛かるので、
    最新の単位が正になる。

    Returns:
        (直した日足, 直した飛びの数)。
    """
    ratio = (df["close"] / df["close"].shift(1)).to_numpy()
    jumps = []
    for i, r in enumerate(ratio):
        if not (r > MAX_DAILY_RATIO or r < 1 / MAX_DAILY_RATIO):
            continue
        f = r if r > 1 else 1 / r
        unit = next((k for k in UNIT_FACTORS if abs(f / k - 1) <= UNIT_TOLERANCE), None)
        if unit is not None:
            # 飛びの比そのものではなく分割比を掛ける (その日の実際の値動きを消さないため)
            jumps.append((i, unit if r > 1 else 1 / unit))
    if not jumps:
        return df, 0
    scale = np.ones(len(df))
    for i, factor in jumps:
        scale[:i] *= factor
    out = df.copy()
    for col in ("open", "high", "low", "close", "adj_close"):
        out[col] = df[col] * scale
    out["volume"] = df["volume"] / scale
    return out, len(jumps)


def adjusted(df: pd.DataFrame) -> pd.DataFrame:
    """配当・分割調整済みの OHLCV にする (yfinance の ``auto_adjust=True`` と同じ計算)。"""
    ratio = df["adj_close"] / df["close"]
    out = df[["open", "high", "low", "close"]].mul(ratio, axis=0)
    out["volume"] = df["volume"]
    return out


def as_traded(df: pd.DataFrame) -> pd.DataFrame:
    """当時取引された生の価格に戻した OHLCV にする。

    ``close`` は後の分割で遡って割られているので、その日より後の分割比をすべて掛け戻す。
    出来高は逆に割り戻す。配当は調整しない。
    """
    splits = df["splits"].replace(0, 1.0).fillna(1.0)
    # その日より後 (翌日以降) に起きた分割比の積
    later = splits[::-1].cumprod()[::-1].shift(-1).fillna(1.0)
    out = df[["open", "high", "low", "close"]].mul(later, axis=0)
    out["volume"] = df["volume"] / later
    return out


def load_earnings(repo: Path, symbol: str) -> list[pd.Timestamp]:
    """決算日の実績 (発表時刻つき) を古い順に返す。"""
    path = cache_dir(repo) / "earnings" / f"{symbol}.json"
    if not path.exists():
        return []
    return sorted(pd.Timestamp(s) for s in json.loads(path.read_text()))


# --- 事前登録の値 (docs/backtest/preregistration.md と一対一。結果を見て変えない) ---------

DEV_START = dt.date(2015, 1, 1)
DEV_END = dt.date(2025, 10, 31)
HOLDOUT_START = dt.date(2025, 12, 1)
OPS_START = dt.date(2026, 8, 22)
FORWARD_START = dt.date(2026, 12, 14)
HORIZONS = (5, 10, 20)
PRIMARY_H = 10
COST = {"jp": 0.002, "us": 0.004}
"""往復の取引コスト (比率)。米国株は為替の売買スプレッドを含む。"""
CONTROL_DRAWS = 20
SEED = 20261212
N_BOOT = 5000
MIN_EPISODES = 30
EPISODE_GAP = 5
"""同じ銘柄の通過がこの営業日数以内に続いたら 1 エピソードにまとめる。"""

GRID = {
    "min_move": (1.0, 1.25, 1.5, 2.0, 2.5),
    "min_break": (0.1, 0.2, 0.3, 0.5, 0.75),
    "max_candidates": (3, 5, 8, None),
    "floor_mult": (0.25, 0.5, 1.0, 2.0),
}
WF_TEST_YEARS = tuple(range(2019, 2026))
MIN_FOLD_WINS = 5
ALERT_DAYS_CANDIDATES = (3, 5, 7, 10, 14)
MIN_CAPTURE = 0.8
EMA_WINDOWS = (200, 400, 600, 800)
EMA_REFERENCE_MIN_BARS = 1500
MAX_EMA_FLIP = 0.005

# 「区間の点検と多重比較」(2026-12-13 追加) の値
CALIBRATION_RUNS = 200
"""偽の信号での較正で作る置換の数。"""
CALIBRATION_SEED = 20261213
"""較正の置換と区間の抽出に使う乱数の種。"""
CALIBRATION_BOOT = 1000
"""較正で 1 本の偽の信号ごとに行うブートストラップの回数。"""
MAX_FALSE_POSITIVE = 0.08
"""偽の信号での偽陽性率がこれを超えた区間の取り方は、合格の判定に使わない。"""
REGIME_EMA = 200
"""地合いの分解に使う、指数の終値と比べる EMA の期間。"""
HOLM_ALPHA = 0.05
"""フォワードの 5 検定で、Holm 補正後の p 値がこれ未満なら合格の条件を満たす。"""


class Config(NamedTuple):
    """スクリーナーの閾値の組。``floor_mult`` は流動性フロアの現行比。"""

    min_move: float
    min_break: float
    max_candidates: int | None
    floor_mult: float


CURRENT = Config(MIN_MOVE_IN_ATR, MIN_BREAK_IN_ATR, MAX_CANDIDATES, 1.0)
FLOOR = {"jp": MIN_TURNOVER_JPY, "us": MIN_TURNOVER_USD}


class Member(NamedTuple):
    """検証の母集団の 1 銘柄。"""

    symbol: str
    ticker: str
    market: str
    layer: str


def read_watchlist(repo: Path) -> dict:
    """運用中のリポジトリの ``config/watchlist.py`` を読む。無ければ空。"""
    path = repo / "config" / "watchlist.py"
    return runpy.run_path(str(path)) if path.exists() else {}


def universe_members(repo: Path) -> list[Member]:
    """screen.py の build_universe() と同じ順序と重複除去で母集団を組む (保有の除外はしない)。

    ウォッチリストを先に置き、両方に載る銘柄はウォッチリスト層にする。長期保有枠は除く。
    """
    ns = read_watchlist(repo)
    long_term = {str(e.get("ticker", "")).upper() for e in ns.get("LONG_TERM_STOCKS", [])}
    raw = [(t, "jp", "watch") for t in ns.get("WATCHLIST_JP", [])]
    raw += [(t, "jp", "explore") for t in UNIVERSE_JP]
    raw += [(t, "us", "watch") for t in ns.get("WATCHLIST_US", [])]
    raw += [(t, "us", "explore") for t in UNIVERSE_US]
    out: list[Member] = []
    seen: set[str] = set()
    for ticker, market, layer in raw:
        if ticker in seen or ticker.upper() in long_term:
            continue
        seen.add(ticker)
        out.append(Member(normalize_ticker(ticker, market), ticker, market, layer))
    return out


# --- 特徴量とリターン -------------------------------------------------------------


def features(df: pd.DataFrame) -> pd.DataFrame:
    """screen.judge() が末尾の足について計算する量を、全日について一度に計算する。

    ``judge()`` は直近 60 本を渡されて ``daily_stats()`` を呼ぶ。ATR は末尾 14 本の TR の平均、
    レンジは末尾を除く直前 20 本、売買代金は末尾 20 本の平均なので、どれも窓の先頭に依存せず、
    22 本以上あれば全履歴の rolling と一致する (tests/test_backtest.py で突き合わせている)。

    Args:
        df: 確定足の OHLCV (古い順)。

    Returns:
        日付 index の DataFrame。列は valid / change_pct / atr / move_atr / break_atr /
        turnover。
    """
    h, lo, c, v = df["high"], df["low"], df["close"], df["volume"]
    prev_c = c.shift(1)
    tr = pd.concat([h - lo, (h - prev_c).abs(), (lo - prev_c).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()
    atr_pct = atr / c * 100
    hi20 = h.shift(1).rolling(20).max()
    lo20 = lo.shift(1).rolling(20).min()
    change_pct = (c / prev_c - 1) * 100
    move = (change_pct.abs() / atr_pct).where(atr_pct > 0, 0.0)
    unit = atr.where(atr > 0, 1.0)
    brk = ((c - hi20) / unit).where(c > hi20, ((lo20 - c) / unit).where(c < lo20, 0.0))
    out = pd.DataFrame(
        {
            "change_pct": change_pct,
            "atr_pct": atr_pct,
            "move_atr": move,
            "break_atr": brk,
            "turnover": (c * v).rolling(20).mean(),
        },
        index=df.index,
    )
    out["valid"] = pd.Series(range(len(df)), index=df.index) >= 21
    return out


def forward_returns(df: pd.DataFrame) -> pd.DataFrame:
    """t+1 の始値で買い t+h の終値で売ったリターンを各 h について返す (足りない先は NaN)。"""
    entry = df["open"].shift(-1)
    return pd.DataFrame(
        {f"r{h}": df["close"].shift(-h) / entry - 1 for h in HORIZONS}, index=df.index
    )


def build_panel(repo: Path, members: list[Member], price=None) -> pd.DataFrame:
    """全銘柄・全営業日の特徴量・先のリターン・指数のリターン・無作為対照を 1 表にする。

    Args:
        repo: キャッシュを持つリポジトリ。
        members: 母集団。
        price: 生の日足から判定用の OHLCV を作る関数。既定は ``adjusted``。

    Returns:
        1 行 = 1 銘柄 × 1 営業日。対照 (``c{h}``) は ``add_controls()`` が付ける。
    """
    price = price or adjusted
    bench = {}
    for market, sym in BENCHMARKS.items():
        raw = load_bars(repo, sym)
        bench[market] = forward_returns(adjusted(raw)) if not raw.empty else pd.DataFrame()
    regime = index_regime(repo)
    frames = []
    for m in members:
        raw = load_bars(repo, m.symbol)
        if raw.empty:
            continue
        bars = price(raw)
        f = features(bars).join(forward_returns(adjusted(raw)))
        b = bench[m.market]
        for h in HORIZONS:
            f[f"b{h}"] = b[f"r{h}"].reindex(f.index) if not b.empty else float("nan")
        f["regime"] = regime[m.market].reindex(f.index)
        f["symbol"], f["ticker"], f["market"], f["layer"] = m.symbol, m.ticker, m.market, m.layer
        f["date"] = f.index
        frames.append(f.reset_index(drop=True))
    panel = pd.concat(frames, ignore_index=True)
    us = panel["market"] == "us"
    panel["run_date"] = panel["date"] + pd.to_timedelta(us.astype(int), unit="D")
    return add_controls(panel)


def index_regime(repo: Path) -> dict[str, pd.Series]:
    """市場ごとの地合い (日付 → ``above`` / ``below``)。年ごと・地合いごとの分解に使う。

    その市場の指数 (``BENCHMARKS``) の調整後終値が EMA200 の上なら ``above``、以下なら ``below``。
    EMA は古い足から順に積み上げるので、その日の値はその日までの足だけで決まる。足が
    200 本に満たない日は EMA が定まっていないので値を持たない (分解から外す)。
    """
    out = {}
    for market, sym in BENCHMARKS.items():
        raw = load_bars(repo, sym)
        if raw.empty:
            out[market] = pd.Series(dtype=object)
            continue
        close = adjusted(raw)["close"]
        ema = close.ewm(span=REGIME_EMA, adjust=False).mean()
        regime = pd.Series(np.where(close > ema, "above", "below"), index=close.index, dtype=object)
        regime.iloc[: REGIME_EMA - 1] = None
        out[market] = regime
    return out


def add_controls(panel: pd.DataFrame, seed: int = SEED) -> pd.DataFrame:
    """各行に、同じ日・同じ市場で評価できた他の銘柄から 20 銘柄を復元抽出した平均リターンを付ける。

    抽出は (日付, 市場) の古い順・銘柄順に決定的に行う。対照の母集団は判定できた (valid) 行。
    """
    rng = np.random.default_rng(seed)
    panel = panel.sort_values(["date", "market", "symbol"], ignore_index=True)
    cols = [f"r{h}" for h in HORIZONS]
    rets = panel[cols].to_numpy()
    controls = np.full_like(rets, np.nan)
    for _, idx in panel[panel["valid"]].groupby(["date", "market"]).groups.items():
        idx = np.asarray(idx)
        if len(idx) < 2:
            continue
        # 自分を除く他の銘柄の位置から抽出する (0..n-2 を引き、自分以上の位置を 1 つずらす)
        draws = rng.integers(0, len(idx) - 1, size=(len(idx), CONTROL_DRAWS))
        draws += draws >= np.arange(len(idx))[:, None]
        with np.errstate(invalid="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            controls[idx] = np.nanmean(rets[idx][draws], axis=1)
    for i, h in enumerate(HORIZONS):
        panel[f"c{h}"] = controls[:, i]
    return panel


def passes(panel: pd.DataFrame, cfg: Config) -> pd.Series:
    """閾値の組で通過したかを返す。流動性フロアは探索層だけにかける (ADR-0034)。"""
    floor = panel["market"].map(FLOOR) * cfg.floor_mult
    liquid = (panel["layer"] != "explore") | (panel["turnover"] >= floor)
    event = (panel["move_atr"] >= cfg.min_move) | (panel["break_atr"] >= cfg.min_break)
    return panel["valid"] & liquid & event


def score(panel: pd.DataFrame, cfg: Config) -> pd.Series:
    """通過した条件だけから取った score (judge() と同じ定義)。"""
    move = panel["move_atr"].where(panel["move_atr"] >= cfg.min_move, -np.inf)
    brk = panel["break_atr"].where(panel["break_atr"] >= cfg.min_break, -np.inf)
    return np.maximum(move, brk)


def select(panel: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """通過行を実行日ごとに score の高い順に並べ、上限までを返す (全市場を合わせて上限をかける)。"""
    ev = panel[passes(panel, cfg)].copy()
    ev["score"] = score(ev, cfg)
    ev = ev.sort_values(["run_date", "score"], ascending=[True, False])
    if cfg.max_candidates is not None:
        ev = ev.groupby("run_date", sort=False).head(cfg.max_candidates)
    return ev


def objective_by_date(events: pd.DataFrame, h: int = PRIMARY_H) -> pd.Series:
    """実行日ごとの、選んだ候補の無作為対照比超過リターン (コスト差し引き後) の等加重平均。"""
    net = events[f"r{h}"] - events[f"c{h}"] - events["market"].map(COST)
    return net.groupby(events["run_date"]).mean().dropna()


# --- 統計 -------------------------------------------------------------------------

INTERVALS = ("date", "block")
"""起点日を単位に抽出する区間の取り方 (事前登録「区間の点検と多重比較」)。

``date`` は起点日を 1 日ずつ復元抽出する従来の区間、``block`` は営業日を日付順に並べて
評価期間と同じ営業日数の連続したブロックで引く移動ブロックの区間。"""

SUFFIX = {"date": "", "block": "_block"}
"""区間の取り方ごとの、結果の dict のキーの接尾辞 (従来の区間は接尾辞なし)。"""

MIN_BLOCKS = 2
"""移動ブロックの区間を出すのに要るブロックの数。期間がブロック長の 2 倍に満たないと、
どう引いても標本がほぼ元の並びと同じになり、区間がつぶれるので出さない (判断保留にする)。"""


def business_positions(dates) -> np.ndarray:
    """日付を、最初の日から数えた平日の番号にする (移動ブロックの位置)。

    米国株の実行日は確定足の翌日なので土曜になりうる。土曜と日曜は翌週の月曜と同じ番号になり、
    金曜の米国株と月曜の日本株は隣り合う同じ実行の扱いになる。祝日は番号を持つが、
    その日の値は空になる。
    """
    days = pd.to_datetime(pd.Series(np.asarray(dates))).to_numpy().astype("datetime64[D]")
    return np.busday_count(days.min(), days)


def interval(
    values,
    clusters,
    block: int = 1,
    n_boot: int = N_BOOT,
    seed: int = SEED,
    rng: np.random.Generator | None = None,
) -> dict:
    """クラスタを単位に復元抽出した平均の 95% 信頼区間と両側 p 値。

    Args:
        values: 値。
        clusters: 値ごとのクラスタ。``block`` が 1 なら日付や銘柄、2 以上なら営業日の番号
            (``business_positions()``) にする。
        block: 1 ならクラスタを 1 つずつ引く。2 以上なら移動ブロックで引く (``_boot_means``)。
        n_boot: 復元抽出の回数。
        seed: 乱数の種。``rng`` を渡したときは使わない。
        rng: 乱数生成器。較正のように 1 本の乱数列で何度も引くときに渡す。

    Returns:
        mean・lo・hi・p・n (値の件数)・clusters (クラスタ数)。値が無ければ mean 以外も None。
        移動ブロックで期間が足りなければ lo・hi・p だけ None。
    """
    df = _clustered(values, clusters)
    if df.empty:
        return {"mean": None, "lo": None, "hi": None, "p": None, "n": 0, "clusters": 0}
    rng = rng or np.random.default_rng(seed)
    means = _boot_means(df, rng, n_boot, block)
    means = None if means is None else means[~np.isnan(means)]
    lo, hi = np.percentile(means, [2.5, 97.5]) if means is not None and len(means) else (None,) * 2
    return {
        "mean": float(df["v"].mean()),
        "lo": None if lo is None else float(lo),
        "hi": None if hi is None else float(hi),
        "p": None if lo is None else p_value(means),
        "n": len(df),
        "clusters": int(df["c"].nunique()),
    }


def bootstrap_ci(values, clusters, n_boot: int = N_BOOT, seed: int = SEED) -> tuple:
    """クラスタ (日付や銘柄) を単位に復元抽出した平均の 95% 信頼区間。

    Returns:
        (平均, 下限, 上限, 件数, クラスタ数)。値が無ければ平均以外も None。
    """
    ci = interval(values, clusters, n_boot=n_boot, seed=seed)
    return (ci["mean"], ci["lo"], ci["hi"], ci["n"], ci["clusters"])


def two_intervals(values, dates, h: int) -> dict:
    """起点日を単位にした、従来の区間と移動ブロックの区間 (ブロック長 = 評価期間 ``h``)。

    Returns:
        mean・lo・hi・p・n・dates と、移動ブロックの lo_block・hi_block・p_block。
    """
    ci = interval(values, dates)
    dates = np.asarray(dates)
    mb = interval(values, business_positions(dates) if len(dates) else dates, block=h)
    return {
        "mean": ci["mean"],
        "lo": ci["lo"],
        "hi": ci["hi"],
        "p": ci["p"],
        "n": ci["n"],
        "dates": ci["clusters"],
        "lo_block": mb["lo"],
        "hi_block": mb["hi"],
        "p_block": mb["p"],
    }


def diff_interval(a, a_clusters, b, b_clusters, n_boot: int = N_BOOT, seed: int = SEED) -> dict:
    """2 群の平均の差 (a - b) の 95% 信頼区間と両側 p 値。群ごとにクラスタを単位に復元抽出する。

    Returns:
        mean・lo・hi・p。どちらかの群が空なら値は None。
    """
    da, db = _clustered(a, a_clusters), _clustered(b, b_clusters)
    if da.empty or db.empty:
        return {"mean": None, "lo": None, "hi": None, "p": None}
    rng = np.random.default_rng(seed)
    diffs = _boot_means(da, rng, n_boot) - _boot_means(db, rng, n_boot)
    lo, hi = np.percentile(diffs, [2.5, 97.5])
    return {
        "mean": float(da["v"].mean() - db["v"].mean()),
        "lo": float(lo),
        "hi": float(hi),
        "p": p_value(diffs),
    }


def p_value(dist: np.ndarray) -> float:
    """ブートストラップの分布から出す両側 p 値 (事前登録「多重比較の補正」)。

    0 以下になった割合と 0 以上になった割合の小さいほうの 2 倍。1 を超えたら 1 にする。
    """
    return float(min(1.0, 2 * min((dist <= 0).mean(), (dist >= 0).mean())))


def _clustered(values, clusters) -> pd.DataFrame:
    """値とクラスタを 1 表にし、欠けた行を落とす。"""
    return pd.DataFrame({"v": np.asarray(values, float), "c": np.asarray(clusters)}).dropna()


def _boot_means(
    df: pd.DataFrame, rng: np.random.Generator, n_boot: int, block: int = 1
) -> np.ndarray | None:
    """クラスタを復元抽出して作った標本の平均を ``n_boot`` 個返す。

    ``block`` が 2 以上なら、クラスタは営業日の番号 (``business_positions()``) とし、
    最初の日から最後の日までの営業日 (値の無い日を含む) を並べて、連続した ``block`` 日を
    ブロックにする。ブロックの始点を、ブロックが期間に収まる位置から復元抽出し、元の日数に
    達するまでつなぎ、超えた分を切り捨てる (事前登録の移動ブロックブートストラップ)。
    最後の日と最初の日をつないだブロックは作らない (実在しない並びになるため)。

    Returns:
        平均の配列。値の無い日だけを引いた標本は NaN。移動ブロックで期間が
        ``MIN_BLOCKS`` 本のブロックに満たなければ None。
    """
    g = df.groupby("c")["v"].agg(["sum", "count"])
    sums, counts = g["sum"].to_numpy(), g["count"].to_numpy()
    if block <= 1:
        n = len(g)
        means = []
        for start in range(0, n_boot, 500):
            idx = rng.integers(0, n, size=(min(500, n_boot - start), n))
            means.append(sums[idx].sum(axis=1) / counts[idx].sum(axis=1))
        return np.concatenate(means)
    pos = g.index.to_numpy().astype(int)
    pos -= pos.min()
    n = int(pos.max()) + 1
    if n < MIN_BLOCKS * block:
        return None
    day_sums = np.bincount(pos, weights=sums, minlength=n)
    day_counts = np.bincount(pos, weights=counts, minlength=n)
    # 累積和の差でブロックの和を取る
    cs = np.concatenate([[0.0], np.cumsum(day_sums)])
    cc = np.concatenate([[0.0], np.cumsum(day_counts)])
    k = -(-n // block)
    lengths = np.full(k, block)
    lengths[-1] = n - (k - 1) * block
    means = []
    for start in range(0, n_boot, 500):
        starts = rng.integers(0, n - block + 1, size=(min(500, n_boot - start), k))
        total = (cs[starts + lengths] - cs[starts]).sum(axis=1)
        count = (cc[starts + lengths] - cc[starts]).sum(axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            means.append(total / count)
    return np.concatenate(means)


def holm(pvalues: list[float]) -> list[float]:
    """Holm 補正後の p 値を、渡した順に返す。

    小さい順に i 番目 (0 始まり) の p 値に (検定の数 - i) を掛け、それまでの最大値で単調にし、
    1 を超えたら 1 にする。
    """
    m = len(pvalues)
    order = np.argsort(pvalues, kind="stable")
    adjusted = np.empty(m)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (m - rank) * pvalues[i]))
        adjusted[i] = running
    return [float(x) for x in adjusted]


def episodes(dates: pd.Series, symbols: pd.Series, gap: int = EPISODE_GAP) -> int:
    """同じ銘柄で ``gap`` 営業日以内に続いた通過を 1 件にまとめた件数。

    営業日の間隔は、その銘柄の通過日の並びではなく、パネルの営業日番号で測る。
    """
    n = 0
    for _, d in pd.DataFrame({"d": dates, "s": symbols}).groupby("s")["d"]:
        pos = np.sort(d.to_numpy())
        n += 1 + int((np.diff(pos) > gap).sum()) if len(pos) else 0
    return n


def verdict_of(lo, hi, n_episodes: int) -> str:
    """事前登録の基準で結論を言葉にする。件数が足りなければ判断保留。"""
    if n_episodes < MIN_EPISODES or lo is None:
        return "判断保留 (件数不足)"
    if lo > 0:
        return "予測力あり"
    if hi < 0:
        return "逆の予測力"
    return "予測力を確認できない"


def usable_in_order(usable: Iterable[str]) -> list[str]:
    """使える区間の取り方を ``INTERVALS`` の順に並べる。

    ``usable`` を 1 回だけ読むので、ジェネレータを渡しても取りこぼさない。
    """
    chosen = set(usable)
    return [m for m in INTERVALS if m in chosen]


def interval_verdict(ci: dict, n_episodes: int, usable: Iterable[str] = INTERVALS) -> str:
    """起点日を単位に抽出する項目の結論を、使える区間の取り方すべてで言葉にする。

    事前登録「区間の点検と多重比較」により、合格には使える区間すべてで基準を満たすことを要する。
    一部の区間だけで満たしたら「区間の取り方しだい」とし、規則を変える根拠にしない。

    Args:
        ci: ``two_intervals()`` の戻り値。
        n_episodes: 独立エピソードの件数。
        usable: 偽の信号での較正で使えると分かった区間の取り方 (``INTERVALS`` の部分集合)。
    """
    usable = usable_in_order(usable)
    if n_episodes < MIN_EPISODES or ci["lo"] is None:
        return "判断保留 (件数不足)"
    if not usable:
        return "判断保留 (区間の較正で不合格)"
    bounds = [(ci[f"lo{SUFFIX[m]}"], ci[f"hi{SUFFIX[m]}"]) for m in usable]
    if any(lo is None for lo, _ in bounds):
        return "判断保留 (期間が移動ブロックに足りない)"
    if all(lo > 0 for lo, _ in bounds):
        return "予測力あり"
    if all(hi < 0 for _, hi in bounds):
        return "逆の予測力"
    if any(lo > 0 or hi < 0 for lo, hi in bounds):
        return "区間の取り方しだい"
    return "予測力を確認できない"


def episode_count(ev: pd.DataFrame, bd: dict) -> int:
    """通過イベントの独立エピソードの件数 (市場ごとの営業日番号で間隔を測る)。"""
    if not len(ev):
        return 0
    days = [bd[m][d] for m, d in zip(ev["market"], ev["date"], strict=True)]
    return episodes(pd.Series(days, index=ev.index), ev["symbol"])


def summarize_events(ev: pd.DataFrame, bd: dict, usable: Iterable[str] = INTERVALS) -> dict:
    """通過イベントの、評価期間ごとの無作為対照比・指数比の超過リターンと信頼区間。

    区間は従来の区間と移動ブロックの区間 (ブロック長 = 評価期間) を並べて出す。

    Args:
        ev: 通過イベント (パネルの行)。
        bd: ``business_day_index()`` の戻り値。独立エピソードの間隔に使う。
        usable: 結論に使う区間の取り方 (``interval_verdict()``)。
    """
    n_ep = episode_count(ev, bd)
    out = {"events": len(ev), "episodes": n_ep}
    for h in HORIZONS:
        for key, base in (("vs_control", f"c{h}"), ("vs_index", f"b{h}")):
            out[f"{key}_{h}"] = two_intervals(ev[f"r{h}"] - ev[base], ev["run_date"], h)
        net = ev[f"r{h}"] - ev[f"c{h}"] - ev["market"].map(COST)
        out[f"vs_control_net_{h}"] = two_intervals(net, ev["run_date"], h)
    out["verdict"] = interval_verdict(out[f"vs_control_{PRIMARY_H}"], n_ep, usable)
    return out


def breakdown(ev: pd.DataFrame, bd: dict, h: int = PRIMARY_H) -> dict:
    """通過イベントの t+h の無作為対照比超過リターンを、起点日の年ごとと地合いごとに並べる。

    記述にとどめ、合否を出さない (事前登録「年ごと・地合いごとの分解」)。地合いの分からない
    (指数の足が 200 本に満たない) イベントは地合いの分解から外す。
    """
    out: dict = {"year": {}, "regime": {}}
    if ev.empty:
        return out
    keys = {"year": ev["date"].dt.year, "regime": ev["regime"]}
    for name, key in keys.items():
        for value, g in ev.groupby(key):
            ci = two_intervals(g[f"r{h}"] - g[f"c{h}"], g["run_date"], h)
            out[name][str(value)] = {**ci, "events": len(g), "episodes": episode_count(g, bd)}
    return out


def business_day_index(panel: pd.DataFrame) -> dict[str, dict]:
    """市場 → (日付 → 営業日番号)。エピソードの間隔と H4 の t+10 の判定に使う。

    営業日はその市場の銘柄に足がある日で数える。片方の市場だけが休場の日を、
    休場した市場の営業日に数えないため。
    """
    return {
        market: {pd.Timestamp(d): i for i, d in enumerate(np.sort(g.unique()))}
        for market, g in panel.groupby("market")["date"]
    }


def in_period(panel: pd.DataFrame, start: dt.date, end: dt.date | None) -> pd.Series:
    """起点日が期間内の行。"""
    d = panel["date"].dt.date
    return (d >= start) & ((d <= end) if end else True)


# --- H1: 機械条件 ------------------------------------------------------------------


def h1(
    panel: pd.DataFrame,
    mask: pd.Series,
    cfg: Config = CURRENT,
    usable: Iterable[str] = INTERVALS,
) -> dict:
    """通過イベント (上限前) の超過リターンを、全体・上方向・下方向・層別に出す。

    全体については t+10 の値を年ごと・地合いごとにも分けて並べる (``breakdown``)。
    ``usable`` は結論に使う区間の取り方 (``interval_verdict()``)。
    """
    bd = business_day_index(panel)
    ev = panel[mask & passes(panel, cfg)]
    groups = {
        "all": ev,
        "up": ev[ev["change_pct"] > 0],
        "down": ev[ev["change_pct"] <= 0],
        "explore": ev[ev["layer"] == "explore"],
        "watch": ev[ev["layer"] == "watch"],
        "jp": ev[ev["market"] == "jp"],
        "us": ev[ev["market"] == "us"],
    }
    out = {k: summarize_events(v, bd, usable) for k, v in groups.items()}
    out["breakdown"] = breakdown(ev, bd)
    sel = select(panel[mask], cfg)
    out["selected"] = summarize_events(sel, bd, usable)
    base = panel[mask & panel["valid"]]
    out["pass_rate"] = float(len(ev) / len(base)) if len(base) else None
    return out


# --- ウォークフォワード --------------------------------------------------------------


def all_configs() -> list[Config]:
    """事前登録の候補をすべて並べる。"""
    return [Config(*vals) for vals in itertools.product(*GRID.values())]


def objective_table(panel: pd.DataFrame, configs: list[Config]) -> dict[Config, pd.Series]:
    """閾値の組ごとの、実行日ごとの目的関数の値。"""
    return {cfg: objective_by_date(select(panel, cfg)) for cfg in configs}


def walk_forward(
    panel: pd.DataFrame,
    configs: list[Config] | None = None,
    usable: Iterable[str] = INTERVALS,
) -> dict:
    """拡張窓のウォークフォワードで、選ぶ手順そのものの検証期間成績を現行と比べる。

    各検証年について、それより前の開発期間で目的関数の平均が最大の組を選び、検証年で評価する。
    最後に開発期間の全体で選ばれる組を推奨候補とし、事前登録の条件で変更を推奨するかを決める。
    改善幅の区間は従来と移動ブロックの両方で出し、``usable`` の区間すべての下限が 0 を超えることを
    推奨の条件にする。
    """
    configs = configs or all_configs()
    dev = panel[in_period(panel, DEV_START, DEV_END)]
    table = objective_table(dev, configs)
    folds, diffs, diff_dates = [], [], []
    for year in WF_TEST_YEARS:
        cut = pd.Timestamp(year, 1, 1)
        train = {c: s[s.index < cut].mean() for c, s in table.items()}
        best = max(configs, key=lambda c: (np.nan_to_num(train[c], nan=-np.inf), c == CURRENT))
        test = {
            c: table[c][(table[c].index >= cut) & (table[c].index.year == year)]
            for c in (best, CURRENT)
        }
        both = test[best].index.intersection(test[CURRENT].index)
        d = test[best].reindex(both) - test[CURRENT].reindex(both)
        diffs += list(d)
        diff_dates += list(both)
        folds.append(
            {
                "year": year,
                "chosen": best._asdict(),
                "chosen_test": float(test[best].mean()) if len(test[best]) else None,
                "current_test": float(test[CURRENT].mean()) if len(test[CURRENT]) else None,
                "win": bool(test[best].mean() > test[CURRENT].mean()) if len(both) else False,
                "same_as_current": best == CURRENT,
            }
        )
    full = {c: s.mean() for c, s in table.items()}
    chosen = max(configs, key=lambda c: (np.nan_to_num(full[c], nan=-np.inf), c == CURRENT))
    wins = sum(f["win"] for f in folds)
    improvement = two_intervals(diffs, diff_dates, PRIMARY_H)
    usable = usable_in_order(usable)
    lows = [improvement[f"lo{SUFFIX[m]}"] for m in usable]
    significant = bool(lows) and all(lo is not None and lo > 0 for lo in lows)
    change = chosen != CURRENT and wins >= MIN_FOLD_WINS and significant
    # 使える区間が無い (較正で両方とも不合格) ときと、期間が移動ブロックに足りず区間を出せない
    # ときは、推奨しないのではなく判断を保留している (interval_verdict() と同じ扱い)
    improvement["usable"] = usable
    improvement["withheld"] = not lows or any(lo is None for lo in lows)
    ranked = sorted(configs, key=lambda c: -np.nan_to_num(full[c], nan=-np.inf))
    return {
        "folds": folds,
        "fold_wins": wins,
        "oos_improvement": improvement,
        "dev_best": chosen._asdict(),
        "dev_best_objective": float(full[chosen]),
        "current_objective": float(full[CURRENT]),
        "runner_up": ranked[1]._asdict() if ranked[0] == chosen else ranked[0]._asdict(),
        "top10": [{**c._asdict(), "objective": float(full[c])} for c in ranked[:10]],
        "recommend_change": bool(change),
        "recommended": (chosen if change else CURRENT)._asdict(),
    }


# --- 偽の信号での較正 -------------------------------------------------------------------


class CalibrationTable(NamedTuple):
    """1 市場ぶんの、偽の信号を作るための材料。"""

    excess: np.ndarray
    """(日付, 銘柄) ごとの t+h の無作為対照比超過リターン。評価できない組は NaN。"""
    date_pos: np.ndarray
    """本物の通過イベントの日付の位置。"""
    symbol_pos: np.ndarray
    """本物の通過イベントの銘柄の位置。"""
    run_dates: np.ndarray
    """本物の通過イベントの実行日 (区間の抽出の単位)。"""


def calibration_tables(
    panel: pd.DataFrame, mask: pd.Series, h: int = PRIMARY_H
) -> list[CalibrationTable]:
    """開発期間の H1 の通過イベントを、市場ごとに (日付, 銘柄) の位置で持つ。

    超過リターンは各行に付いた無作為対照 (``c{h}``) との差で、無作為対照はその行の銘柄を除いて
    選んである。そのため、置き換え先の行の値をそのまま使えば「置き換え後の銘柄を除いた対照」になる。
    """
    ev = panel[mask & passes(panel, CURRENT)]
    out = []
    for market, sub in panel[mask].groupby("market"):
        ex = (sub[f"r{h}"] - sub[f"c{h}"]).where(sub["valid"])
        table = pd.Series(ex.to_numpy(), index=pd.MultiIndex.from_frame(sub[["date", "symbol"]]))
        table = table.unstack("symbol")
        e = ev[ev["market"] == market]
        out.append(
            CalibrationTable(
                excess=table.to_numpy(),
                date_pos=table.index.get_indexer(e["date"]),
                symbol_pos=table.columns.get_indexer(e["symbol"]),
                run_dates=e["run_date"].to_numpy(),
            )
        )
    return out


def fake_events(
    tables: list[CalibrationTable], rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray]:
    """銘柄を市場ごとに一対一で置き換えた偽の通過イベントの超過リターンと実行日を返す。

    同じ銘柄が繰り返し通過する並び方は残り、選ばれる銘柄だけが通過条件と無関係になる。
    置き換え先がその日に評価できなければ (値が NaN)、そのイベントを落とす。
    """
    values, dates = [], []
    for t in tables:
        perm = rng.permutation(t.excess.shape[1])
        v = t.excess[t.date_pos, perm[t.symbol_pos]]
        keep = ~np.isnan(v)
        values.append(v[keep])
        dates.append(t.run_dates[keep])
    if not values:
        return np.array([]), np.array([])
    return np.concatenate(values), np.concatenate(dates)


def calibrate(
    panel: pd.DataFrame,
    mask: pd.Series,
    runs: int = CALIBRATION_RUNS,
    seed: int = CALIBRATION_SEED,
    n_boot: int = CALIBRATION_BOOT,
    h: int = PRIMARY_H,
) -> dict:
    """予測力のない偽の信号で、区間が 0 を外れる割合 (偽陽性率) を区間の取り方ごとに出す。

    置換と区間の抽出は 1 本の乱数列 (種 ``seed``) から順に引く。偽陽性率が
    ``MAX_FALSE_POSITIVE`` を超えた取り方は合格の判定に使わない (``usable`` から外す)。

    Returns:
        false_positive_rate (取り方ごと)・usable・runs・平均の偽イベント数。
    """
    tables = calibration_tables(panel, mask, h)
    rng = np.random.default_rng(seed)
    blocks = {"date": 1, "block": h}
    hits = dict.fromkeys(INTERVALS, 0)
    sizes = []
    for _ in range(runs):
        values, dates = fake_events(tables, rng)
        sizes.append(len(values))
        clusters = {"date": dates, "block": business_positions(dates) if len(dates) else dates}
        for method in INTERVALS:
            ci = interval(values, clusters[method], block=blocks[method], n_boot=n_boot, rng=rng)
            if ci["lo"] is not None and (ci["lo"] > 0 or ci["hi"] < 0):
                hits[method] += 1
    rates = {m: hits[m] / runs if runs else None for m in INTERVALS}
    return {
        "runs": runs,
        "horizon": h,
        "false_positive_rate": rates,
        "max_false_positive": MAX_FALSE_POSITIVE,
        "usable": [m for m in INTERVALS if rates[m] is not None and rates[m] <= MAX_FALSE_POSITIVE],
        "mean_fake_events": float(np.mean(sizes)) if sizes else 0.0,
    }


# --- フォワードの多重比較 --------------------------------------------------------------

PASSING = {"予測力あり", "基準率より当たっている"}
"""補正前の結論のうち、合格にあたるもの。"""

H3_TESTED = ("売却", "部分利確", "積増し")
"""フォワードで合否を出す H3 の判断ラベル (事前登録の 5 検定のうち 3 つ)。"""


def forward_tests(result: dict, usable: Iterable[str] = INTERVALS) -> dict:
    """フォワードの 5 検定の両側 p 値に Holm 補正をかけ、合否を出す。

    起点日を単位に抽出する H1 は、``usable`` の区間の p 値のうち大きいほうを使う。
    件数が足りず判断保留になった検定 (と、使える区間が無い H1) も数に含め、p 値を 1 とする。
    合格は、補正前の結論が合格で、かつ補正後の p 値が ``HOLM_ALPHA`` 未満のときだけ。

    Args:
        result: ``forward()`` の途中結果 (h1・h2・h3 を持つ)。
        usable: 偽の信号での較正で使えると分かった区間の取り方。
    """
    h = PRIMARY_H
    tests = []
    h1_all = result.get("h1", {}).get("all", {})
    ci = h1_all.get(f"vs_control_{h}", {})
    ps = [ci.get(f"p{SUFFIX[m]}") for m in usable_in_order(usable)]
    tests.append(("H1 通過条件の無作為対照比", h1_all.get("verdict"), ps))
    h2_out = result.get("h2", {})
    tests.append(
        (
            "H2 買い − 見送り",
            h2_out.get("verdict"),
            [h2_out.get(f"buy_minus_skip_{h}", {}).get("p")],
        )
    )
    calls = result.get("h3", {}).get("calls", {})
    for label in H3_TESTED:
        call = calls.get(label, {})
        tests.append((f"H3 {label}の的中率 − 基準率", call.get("verdict"), [call.get("p")]))
    rows = []
    for name, verdict, ps in tests:
        withheld = verdict is None or verdict.startswith("判断保留") or not ps or None in ps
        rows.append({"test": name, "verdict": verdict, "p": 1.0 if withheld else max(ps)})
    for row, adj in zip(rows, holm([r["p"] for r in rows]), strict=True):
        row["p_holm"] = adj
        row["passed"] = row["verdict"] in PASSING and adj < HOLM_ALPHA
    return {"method": "Holm", "alpha": HOLM_ALPHA, "horizon": h, "tests": rows}


def label_breakdown(df: pd.DataFrame, h: int = PRIMARY_H) -> dict:
    """判断ラベルごとの t+h の指数比超過リターンを、年ごと・地合いごとに並べる (記述のみ)。

    Returns:
        year / regime → 値 → ラベル → rows・mean_excess・down_share (指数比で負けた割合)。
    """
    out: dict = {"year": {}, "regime": {}}
    if df.empty:
        return out
    df = df.dropna(subset=[f"r{h}", f"b{h}"])
    excess = df[f"r{h}"] - df[f"b{h}"]
    keys = {"year": pd.to_datetime(df["bar_date"]).dt.year, "regime": df["regime"]}
    for name, key in keys.items():
        for (value, label), g in excess.groupby([key, df["verdict"]]):
            out[name].setdefault(str(value), {})[label] = {
                "rows": len(g),
                "mean_excess": float(g.mean()),
                "down_share": float((g < 0).mean()),
            }
    return out


# --- H4: 決算 ----------------------------------------------------------------------

OPEN_TIME = {"jp": dt.time(9, 0), "us": dt.time(9, 30)}


def reaction_day(stamp: pd.Timestamp, days: pd.DatetimeIndex, market: str, gaps: pd.Series):
    """決算発表のあと最初に寄り付く営業日 (反応日) を返す。

    yfinance は発表時刻が分からない決算を、自分のタイムゾーンの 0 時で返す。そのときは
    その日付の当日と翌営業日のうち、寄り付きのギャップが大きいほうを反応日とする。

    Args:
        stamp: 決算日の実績 (タイムゾーンつき)。
        days: 銘柄の営業日 (古い順)。
        market: ``jp`` または ``us``。
        gaps: 営業日ごとの寄り付きのギャップ。時刻不明のときの判定にだけ使う。

    Returns:
        反応日。データの範囲外なら None。
    """
    unknown_time = stamp.time() == dt.time(0, 0)
    tz = MARKET_CONFIG[market]["tz"]
    local = stamp if unknown_time else stamp.tz_convert(tz)
    day = pd.Timestamp(local.date())
    pos = days.searchsorted(day)
    if pos >= len(days):
        return None
    same = days[pos] == day
    if unknown_time:
        cands = [days[pos]] + ([days[pos + 1]] if same and pos + 1 < len(days) else [])
        return max(cands, key=lambda d: abs(gaps.get(d, 0.0) or 0.0))
    if same and local.time() >= OPEN_TIME[market]:
        # 場中・引け後の発表は、翌営業日の寄り付きで初めて始値に織り込まれる
        return days[pos + 1] if pos + 1 < len(days) else None
    return days[pos]


def earnings_events(repo: Path, members: list[Member]) -> pd.DataFrame:
    """決算の反応日と、そのギャップ (前日 ATR 単位) を 1 行ずつ返す。"""
    rows = []
    for m in members:
        raw = load_bars(repo, m.symbol)
        stamps = load_earnings(repo, m.symbol)
        if raw.empty or not stamps:
            continue
        bars = adjusted(raw)
        f = features(bars)
        gap = (bars["open"] / bars["close"].shift(1) - 1) * 100 / f["atr_pct"].shift(1)
        for s in stamps:
            r = reaction_day(s, bars.index, m.market, gap)
            if r is None or pd.isna(gap.get(r)):
                continue
            rows.append(
                {
                    "symbol": m.symbol,
                    "market": m.market,
                    "announce": s,
                    "reaction": r,
                    "gap_atr": float(gap[r]),
                }
            )
    return pd.DataFrame(rows)


def warned(event_day: dt.date, announce_days: list[dt.date], days: int) -> bool:
    """lib/earnings.py と同じ規則で、event_day が決算の前後 ``days`` 日以内かを返す。"""
    return any(abs((a - event_day).days) <= days for a in announce_days)


def gap_distribution(earn: pd.Series, normal: pd.Series) -> dict:
    """決算の反応日と平常日のギャップの絶対値を比べる。どちらかが空なら値は None。

    Returns:
        中央値・1 ATR 超の割合・中央値の差の 95% 信頼区間と、分布が区別できるか
        (差の信頼区間の下限が 0 を超えるか)。
    """
    if earn.empty or normal.empty:
        return {
            "gap_median_earnings": None,
            "gap_median_normal": None,
            "gap_share_over_1atr": None,
            "gap_median_diff_ci": None,
            "gap_distinct_from_normal": False,
        }
    rng = np.random.default_rng(SEED)
    diffs = [
        np.median(rng.choice(earn.to_numpy(), len(earn)))
        - np.median(rng.choice(normal.to_numpy(), len(normal)))
        for _ in range(1000)
    ]
    lo, hi = np.percentile(diffs, [2.5, 97.5])
    return {
        "gap_median_earnings": float(earn.median()),
        "gap_median_normal": float(normal.median()),
        "gap_share_over_1atr": {
            "earnings": float((earn > 1).mean()),
            "normal": float((normal > 1).mean()),
        },
        "gap_median_diff_ci": [float(lo), float(hi)],
        "gap_distinct_from_normal": bool(lo > 0),
    }


def recommended_alert_days(per_days: dict, distinct: bool) -> int | None:
    """捕捉率が MIN_CAPTURE 以上になる最小の警告日数。

    決算ギャップが平常日の分布と区別できなければ、日数を変える根拠にしないので None を返す
    (事前登録の H4)。
    """
    ok = [d for d, v in per_days.items() if (v["capture"] or 0) >= MIN_CAPTURE]
    return min(ok) if ok and distinct else None


def h4(repo: Path, panel: pd.DataFrame, members: list[Member], mask: pd.Series) -> dict:
    """決算ギャップの大きさと、警告日数ごとの捕捉率・警告率。

    ギャップの分布も捕捉率も、``mask`` の期間に起点日がある足だけで出す。
    """
    ee = earnings_events(repo, members)
    out: dict = {"symbols_with_earnings": int(ee["symbol"].nunique()) if len(ee) else 0}
    if ee.empty:
        return out
    bd = business_day_index(panel)
    gaps_all = []
    for sym, period in panel.loc[mask].groupby("symbol")["date"]:
        bars = adjusted(load_bars(repo, sym))
        f = features(bars)
        gap = ((bars["open"] / bars["close"].shift(1) - 1) * 100 / f["atr_pct"].shift(1)).abs()
        gap = gap[gap.index.isin(period)]
        react = set(ee.loc[ee["symbol"] == sym, "reaction"])
        gaps_all.append(pd.DataFrame({"gap": gap, "earn": gap.index.isin(list(react))}))
    gaps = pd.concat(gaps_all).dropna() if gaps_all else pd.DataFrame({"gap": [], "earn": []})
    is_earn = gaps["earn"].astype(bool)
    out.update(gap_distribution(gaps.loc[is_earn, "gap"], gaps.loc[~is_earn, "gap"]))
    ev = panel[mask & passes(panel, CURRENT)]
    announce = {s: [a.date() for a in g["announce"]] for s, g in ee.groupby("symbol")}
    react = {s: list(g["reaction"]) for s, g in ee.groupby("symbol")}
    covered = ev[ev["symbol"].isin(announce)]
    hits = []
    for _, row in covered.iterrows():
        days = bd[row["market"]]
        t = days[row["date"]]
        hits.append(any(0 < days.get(r, -99) - t <= PRIMARY_H for r in react[row["symbol"]]))
    covered = covered.assign(hit=hits)
    out["events_covered"] = len(covered)
    out["events_with_earnings_in_horizon"] = int(covered["hit"].sum())
    per_days = {}
    for days in ALERT_DAYS_CANDIDATES:
        w = [warned(r["date"].date(), announce[r["symbol"]], days) for _, r in covered.iterrows()]
        w = pd.Series(w, index=covered.index, dtype=bool)
        hit = covered["hit"]
        per_days[days] = {
            "capture": float((w & hit).sum() / hit.sum()) if hit.sum() else None,
            "warn_rate": float(w.mean()) if len(w) else None,
        }
    out["by_alert_days"] = per_days
    out["recommended_days"] = recommended_alert_days(per_days, out["gap_distinct_from_normal"])
    return out


# --- 運用期間: screen.py の再生と判断ラベル -------------------------------------------


def load_reports(repo: Path, since: dt.date | None = None) -> list[dict]:
    """確定版のレポートを日付順に読む。"""
    out = []
    for path in report_paths(repo):
        report = json.loads(path.read_text())
        if since is None or dt.date.fromisoformat(report["date"]) >= since:
            out.append(report)
    return out


def replay_screen(repo: Path, report: dict, members: list[Member]) -> list[dict]:
    """レポートの生成時刻に時計を戻し、screen.py の judge() で母集団全体を判定し直す。

    形成中の足は ``drop_forming_bar(now=生成時刻)`` で落とす。保有はその日のレポートに
    載った保有を除外する。上限 (MAX_CANDIDATES) をかける前の全候補を返す。上限は
    ``screen.select_candidates()`` と同じく、確定足が更新された市場の候補だけにかける。

    Returns:
        候補ごとの dict。``selected`` は上限内か、``bar_date`` は判定に使った確定足の日。
    """
    generated = pd.Timestamp(report["generated_at"])
    held = {h["ticker"] for h in report.get("holdings", [])}
    rows = []
    for m in members:
        if m.ticker in held:
            continue
        raw = load_bars(repo, m.symbol)
        if raw.empty:
            continue
        tz = MARKET_CONFIG[m.market]["tz"]
        now = generated.tz_convert(tz).to_pydatetime()
        bars = adjusted(raw)
        bars = bars[bars.index.date <= now.date()]
        bars = drop_forming_bar(bars, "1d", m.market, now=now).tail(BARS_FOR_JUDGE)
        outcome = judge(
            bars,
            m.ticker,
            m.market,
            apply_floor=m.layer == "explore",
            min_move_in_atr=MIN_MOVE_IN_ATR,
            min_break_in_atr=MIN_BREAK_IN_ATR,
        )
        if outcome.candidate is None:
            continue
        c = outcome.candidate
        rows.append(
            {
                "report": report["date"],
                "symbol": m.symbol,
                "ticker": m.ticker,
                "market": m.market,
                "layer": m.layer,
                "bar_date": outcome.bar_date,
                "score": c["score"],
                "change_pct": c["change_pct"],
            }
        )
    markets = report_markets(report)
    rows.sort(key=lambda r: -r["score"])
    for r in rows:
        r["selected"] = False
    for r in [r for r in rows if r["market"] in markets][:MAX_CANDIDATES]:
        r["selected"] = True
    return rows


def report_markets(report: dict) -> set[str]:
    """レポートが候補を選んだ市場 (確定足が更新された市場)。

    ``bar_status`` の無いレポートは、全市場から選んでいたので全市場を返す。
    """
    status = report.get("bar_status")
    return active_markets(status) if status else set(MARKETS)


def replay_period(repo: Path, reports: list[dict], members: list[Member]) -> dict:
    """運用期間の各レポートを再生し、レポートの候補と突き合わせる。"""
    replayed, matched, report_only, replay_only, compared = [], 0, 0, 0, 0
    for report in reports:
        rows = replay_screen(repo, report, members)
        markets = report_markets(report)
        verdicts = {c["ticker"]: c.get("verdict") for c in report.get("candidates", [])}
        for r in rows:
            r["verdict"] = verdicts.get(r["ticker"])
        replayed += rows
        got = {r["ticker"] for r in rows if r["selected"]}
        want = {c["ticker"] for c in report.get("candidates", []) if c["market"] in markets}
        matched += len(got & want)
        report_only += len(want - got)
        replay_only += len(got - want)
        compared += 1
    return {
        "rows": replayed,
        "reports": compared,
        "selected_matched": matched,
        "report_only": report_only,
        "replay_only": replay_only,
    }


def attach_forward(repo: Path, rows: list[dict], date_key: str = "bar_date") -> pd.DataFrame:
    """行ごとに、その確定足を起点にした先のリターンと指数比・無作為対照を付ける。"""
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    cache: dict[str, pd.DataFrame] = {}

    def fwd(symbol: str) -> pd.DataFrame:
        if symbol not in cache:
            raw = load_bars(repo, symbol)
            cache[symbol] = forward_returns(adjusted(raw)) if not raw.empty else pd.DataFrame()
        return cache[symbol]

    for h in HORIZONS:
        r, b = [], []
        for _, row in df.iterrows():
            d = pd.Timestamp(row[date_key])
            mine, bench = fwd(row["symbol"]), fwd(BENCHMARKS[row["market"]])
            r.append(mine[f"r{h}"].get(d, np.nan) if not mine.empty else np.nan)
            b.append(bench[f"r{h}"].get(d, np.nan) if not bench.empty else np.nan)
        df[f"r{h}"], df[f"b{h}"] = r, b
    regime = index_regime(repo)
    df["regime"] = [
        regime[m].get(pd.Timestamp(d)) for m, d in zip(df["market"], df[date_key], strict=True)
    ]
    return df


def label_rows(reports: list[dict], kind: str) -> list[dict]:
    """レポートから判断ラベルを 1 行ずつ取り出す。同じ銘柄・同じ確定足の重複は後の版を残す。"""
    rows: dict[tuple, dict] = {}
    for report in reports:
        bars = report.get("bars", {})
        for item in report.get(kind, []):
            market = item.get("market") or market_of_currency(item.get("currency"))
            if kind == "holdings" and (
                item.get("reference_only") or item.get("verdict") in (None, "—")
            ):
                continue
            bar = bars.get(market)
            if not bar:
                continue
            key = (item["ticker"], bar)
            rows[key] = {
                "report": report["date"],
                "ticker": item["ticker"],
                "symbol": normalize_ticker(item["ticker"], market),
                "market": market,
                "bar_date": bar,
                "verdict": item.get("verdict"),
            }
    return list(rows.values())


def streaks(df: pd.DataFrame) -> pd.Series:
    """同じ銘柄で同じラベルが続いた期間ごとに番号を振る (保有判断の独立エピソード)。"""
    df = df.sort_values(["ticker", "bar_date"])
    change = (df["ticker"] != df["ticker"].shift()) | (df["verdict"] != df["verdict"].shift())
    return change.cumsum().reindex(df.index)


def h2(df: pd.DataFrame) -> dict:
    """候補の判断ラベル別の先のリターンと、「買い」と「見送り」の t+10 の差。

    差の信頼区間は、ラベル別の値と同じく銘柄を単位に群ごとに復元抽出する。結論は
    事前登録の H2 の基準 (両群とも独立エピソード 30 件以上、差の下限が 0 超) で出す。
    """
    out = {}
    if df.empty:
        return out
    df = df.assign(episode=streaks(df))
    for label, g in df.groupby("verdict"):
        row = {"rows": len(g), "episodes": int(g["episode"].nunique())}
        for h in HORIZONS:
            row[f"vs_index_{h}"] = bootstrap_ci(g[f"r{h}"] - g[f"b{h}"], g["ticker"])[:3]
        out[label] = row
    buy, skip = df[df["verdict"] == "買い"], df[df["verdict"] == "見送り"]
    h = PRIMARY_H
    diff = diff_interval(
        buy[f"r{h}"] - buy[f"b{h}"], buy["ticker"], skip[f"r{h}"] - skip[f"b{h}"], skip["ticker"]
    )
    out[f"buy_minus_skip_{h}"] = diff
    n = min(buy["episode"].nunique(), skip["episode"].nunique())
    out["verdict"] = verdict_of(diff["lo"], diff["hi"], n)
    return out


HOLD_LABELS = ("ホールド", "積増し", "部分利確", "売却", "保留")
DOWN_CALLS = ("売却", "部分利確")


def h3(df: pd.DataFrame, h: int = PRIMARY_H) -> dict:
    """保有判断の混同行列と的中率。結果は指数比超過リターンの符号で決める。"""
    if df.empty:
        return {}
    df = df.dropna(subset=[f"r{h}", f"b{h}"]).copy()
    df["excess"] = df[f"r{h}"] - df[f"b{h}"]
    df["down"] = df["excess"] < 0
    df["episode"] = streaks(df)
    base_down = float(df["down"].mean())
    matrix = {
        label: {
            "下落": int(g["down"].sum()),
            "上昇": int((~g["down"]).sum()),
            "episodes": int(g["episode"].nunique()),
        }
        for label, g in df.groupby("verdict")
    }
    out = {"horizon": h, "base_rate_down": base_down, "matrix": matrix, "calls": {}}
    for label in HOLD_LABELS:
        g = df[df["verdict"] == label]
        if g.empty:
            out["calls"][label] = {"episodes": 0, "verdict": "判断保留 (件数不足)"}
            continue
        hit = g["down"] if label in DOWN_CALLS else ~g["down"]
        base = base_down if label in DOWN_CALLS else 1 - base_down
        ci = interval(hit.astype(float) - base, g["ticker"])
        lo, hi = ci["lo"], ci["hi"]
        n_ep = int(g["episode"].nunique())
        call = {
            "hit_rate": float(hit.mean()),
            "base_rate": base,
            "diff_ci": [lo, hi],
            "p": ci["p"],
            "episodes": n_ep,
            "rows": len(g),
        }
        if n_ep < MIN_EPISODES:
            call["verdict"] = "判断保留 (件数不足)"
        elif lo > 0:
            call["verdict"] = "基準率より当たっている"
        elif hi < 0:
            call["verdict"] = "基準率より外れている"
        else:
            call["verdict"] = "基準率と区別できない"
        out["calls"][label] = call
    return out


# --- 実約定 ----------------------------------------------------------------------

FILL_PATTERNS = (
    # 初期の書式: **200株を ¥1,000.5 で売却**
    re.compile(r"\*\*(?P<shares>\d+)株を\s*[¥$](?P<price>[\d,\.]+)\s*で(?P<side>売却|購入|買付)"),
    # 現在の書式: 買付 30株 @ ¥2,500 / 単元未満株買取 7株 @ ¥150
    re.compile(
        r"(?P<side>買付|購入|売却|単元未満株買取)\s*(?P<shares>\d+)株\s*@\s*[¥$](?P<price>[\d,\.]+)"
    ),
)
SELL_WORDS = ("売却", "単元未満株買取")


def parse_fill(line: str) -> dict | None:
    """執行の行から売買の向き・株数・約定単価を読む。読めなければ None。"""
    for pattern in FILL_PATTERNS:
        m = pattern.search(line)
        if m:
            return {
                "side": "sell" if m["side"] in SELL_WORDS else "buy",
                "shares": int(m["shares"]),
                "fill": float(m["price"].replace(",", "")),
            }
    return None


def executions(repo: Path, reports: list[dict]) -> list[dict]:
    """ジャーナルの約定と、同じ日の価格・直前の判断・バックテストの前提を並べる。

    バックテストは前日夕方の判断を当日の始値で約定させる。実際の約定単価との差
    (``fill_vs_open``) と、約定から最新の終値までの損益を実約定と前提とで並べる。
    価格は当時の生の価格 (``as_traded``) で比べる。
    """
    path = repo / "journal" / "journal.md"
    if not path.exists():
        return []
    text = path.read_text()
    lines = text.splitlines()
    parsed, _ = parse_executions(text)
    out = []
    for e in parsed:
        fill = parse_fill(lines[e.line_no - 1])
        market = detect_market(e.ticker)
        raw = load_bars(repo, normalize_ticker(e.ticker, market))
        if raw.empty:
            continue
        traded = as_traded(raw)
        day = pd.Timestamp(e.date)
        pos = traded.index.searchsorted(day)
        row = {"date": e.date.isoformat(), "market": market, "remaining": e.remaining}
        row.update(fill or {})
        if pos < len(traded) and traded.index[pos] == day:
            row["close_same_day"] = float(traded["close"].iloc[pos])
            row["open_same_day"] = float(traded["open"].iloc[pos])
            row["prev_close"] = float(traded["close"].iloc[pos - 1])
            adj = adjusted(raw)
            for h in HORIZONS:
                if pos + h < len(adj):
                    row[f"after_{h}"] = float(
                        adj["close"].iloc[pos + h] / adj["close"].iloc[pos] - 1
                    )
        prior = [
            item.get("verdict")
            for r in reports
            if dt.date.fromisoformat(r["date"]) < e.date
            for kind in ("holdings", "candidates")
            for item in r.get(kind, [])
            if item["ticker"] == e.ticker
        ]
        row["last_verdict_before"] = prior[-1] if prior else None
        if "fill" in row and "open_same_day" in row:
            sign = 1 if row["side"] == "buy" else -1
            last = float(traded["close"].iloc[-1])
            row["fill_vs_open"] = row["fill"] / row["open_same_day"] - 1
            row["fill_vs_close"] = row["fill"] / row["close_same_day"] - 1
            # 約定から最新の終値までの損益 (売りは「売らずに持っていた場合」との差を負で表す)
            row["pnl_actual"] = sign * (last / row["fill"] - 1)
            row["pnl_backtest"] = sign * (last / row["open_same_day"] - 1)
        out.append(row)
    return out


# --- バイアスの点検 ------------------------------------------------------------------


def split_lookahead(repo: Path, members: list[Member], mask_dates: tuple) -> dict:
    """遡って調整した価格と当時の価格とで、通過判定が食い違う件数を数える。

    比べるのは 3 つ: 配当・分割調整済み (検証の既定)、分割だけ調整 (yfinance の Close)、
    当時の生の価格 (分割を戻した価格)。
    """
    start, end = mask_dates
    counts = {"rows": 0, "split_only_vs_adjusted": 0, "as_traded_vs_adjusted": 0, "split_days": 0}
    variants = {
        "adjusted": adjusted,
        "split_only": lambda r: r[["open", "high", "low", "close", "volume"]],
        "as_traded": as_traded,
    }
    for m in members:
        raw = load_bars(repo, m.symbol)
        if raw.empty:
            continue
        counts["split_days"] += int((raw["splits"].fillna(0) > 0).sum())
        flags = {}
        for name, fn in variants.items():
            f = features(fn(raw))
            f["market"], f["layer"] = m.market, m.layer
            flags[name] = passes(f, CURRENT)
        d = raw.index.date
        sel = (d >= start) & (d <= end) & flags["adjusted"].index.isin(raw.index)
        sel = pd.Series(sel, index=raw.index) & features(adjusted(raw))["valid"]
        counts["rows"] += int(sel.sum())
        counts["split_only_vs_adjusted"] += int(
            (flags["split_only"] != flags["adjusted"])[sel].sum()
        )
        counts["as_traded_vs_adjusted"] += int((flags["as_traded"] != flags["adjusted"])[sel].sum())
    return counts


def survivorship(panel: pd.DataFrame, mask: pd.Series) -> dict:
    """母集団の等加重リターンと指数の差 (年率)。現在の大型株を過去に当てはめた偏りの大きさ。"""
    p = panel[mask & panel["valid"]].dropna(subset=["r5", "b5"])
    out = {}
    for market, g in p.groupby("market"):
        daily = (g["r5"] - g["b5"]).groupby(g["date"]).mean()
        out[market] = {"excess_per_year": float(daily.mean() / 5 * 252), "days": len(daily)}
    return out


NOTE_DATE = re.compile(r"決算 (\d{4}-\d{2}-\d{2})")


def earnings_date_lookahead(repo: Path, reports: list[dict], last_bar: dt.date) -> dict:
    """レポートに載った決算予定日と、実際の決算日 (yfinance の実績) の食い違いを数える。"""
    pairs = set()
    for report in reports:
        for kind in ("candidates", "holdings"):
            for item in report.get(kind, []):
                note = (item.get("earnings") or {}).get("note", "")
                m = NOTE_DATE.search(note)
                market = item.get("market") or market_of_currency(item.get("currency"))
                if m and dt.date.fromisoformat(m.group(1)) <= last_bar:
                    pairs.add((normalize_ticker(item["ticker"], market), m.group(1)))
    matched = missing = 0
    for symbol, day in pairs:
        actual = {
            s.tz_convert(None).date() if s.tzinfo else s.date() for s in load_earnings(repo, symbol)
        }
        actual |= {d + dt.timedelta(days=k) for d in actual for k in (-1, 1)}
        if not load_earnings(repo, symbol):
            missing += 1
        elif dt.date.fromisoformat(day) in actual:
            matched += 1
    return {"announced": len(pairs), "matched_within_1day": matched, "no_actuals": missing}


def ema_window_flips(repo: Path, members: list[Member], start: dt.date, end: dt.date) -> dict:
    """窓ごとの EMA200 と全履歴の EMA200 とで、終値が上か下かの判定が食い違う割合。"""
    flips = {w: [0, 0] for w in EMA_WINDOWS}
    for m in members:
        raw = load_bars(repo, m.symbol)
        if len(raw) < EMA_REFERENCE_MIN_BARS:
            continue
        c = adjusted(raw)["close"]
        ref = c.ewm(span=200, adjust=False).mean()
        positions = [
            i
            for i, d in enumerate(c.index.date)
            if start <= d <= end and i >= EMA_REFERENCE_MIN_BARS
        ][::5]
        values = c.to_numpy()
        for i in positions:
            above_ref = values[i] > ref.iloc[i]
            for w in EMA_WINDOWS:
                ema = (
                    pd.Series(values[i - w + 1 : i + 1]).ewm(span=200, adjust=False).mean().iloc[-1]
                )
                flips[w][0] += int((values[i] > ema) != above_ref)
                flips[w][1] += 1
    rates = {w: (a / n if n else None) for w, (a, n) in flips.items()}
    ok = [w for w, r in rates.items() if r is not None and r <= MAX_EMA_FLIP]
    return {
        "flip_rate": rates,
        "samples": flips[EMA_WINDOWS[0]][1],
        "recommended": min(ok) if ok else None,
    }


# --- 実行 -------------------------------------------------------------------------


def out_dir(repo: Path) -> Path:
    """結果の置き場 (キャッシュの下なので追跡対象外)。"""
    path = cache_dir(repo) / "out"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_result(repo: Path, name: str, result: dict) -> None:
    """結果を out/ に JSON で書く。"""
    text = json.dumps(result, ensure_ascii=False, indent=1, default=str)
    (out_dir(repo) / name).write_text(text)


def run(repo: Path) -> dict:
    """開発期間だけを使う検証 (H1・ウォークフォワード・H4・EMA200・バイアス) を実行する。

    開発期間より後のデータを見ないので、推奨はホールドアウトや運用期間を見る前に決まる。
    結果は out/results.json に書く。
    """
    members = universe_members(repo)
    panel = build_panel(repo, members)
    dev = in_period(panel, DEV_START, DEV_END)
    usable = usable_intervals(repo, members, panel)
    h1_dev = h1(panel, dev, CURRENT, usable)
    results = {
        "usable_intervals": usable,
        "members": {
            "explore": sum(m.layer == "explore" for m in members),
            "watch": sum(m.layer == "watch" for m in members),
        },
        "panel_rows": len(panel),
        "h1_dev": h1_dev,
        "walk_forward": walk_forward(panel, usable=usable),
        "h4_dev": h4(repo, panel, members, dev),
        "ema200": ema_window_flips(repo, members, DEV_START, DEV_END),
        "bias": {
            "survivorship_dev": survivorship(panel, dev),
            "split_lookahead_dev": split_lookahead(repo, members, (DEV_START, DEV_END)),
            "cost_h1_dev": results_pick(h1_dev["all"], f"vs_control_{PRIMARY_H}"),
        },
    }
    write_result(repo, "results.json", results)
    return results


def ops(repo: Path, since: dt.date = OPS_START, name: str = "ops.json") -> dict:
    """運用期間のレポートを再生し、判断ラベルと実約定を検証する。

    フォワード検証 (``forward``) も同じ手順を FORWARD_START 以降に当てる。
    """
    members = universe_members(repo)
    reports = load_reports(repo, since)
    last_bar = max(load_bars(repo, BENCHMARKS["jp"]).index).date()
    replay = replay_period(repo, reports, members)
    candidates = attach_forward(repo, label_rows(reports, "candidates"))
    holdings = attach_forward(repo, label_rows(reports, "holdings"))
    result = {
        "since": since.isoformat(),
        "reports": len(reports),
        "replay": {k: v for k, v in replay.items() if k != "rows"},
        "replay_events": summarize_events_simple(attach_forward(repo, replay["rows"])),
        "h2": h2(candidates),
        "h3": h3(holdings),
        "h2_breakdown": label_breakdown(candidates),
        "h3_breakdown": label_breakdown(holdings),
        # 運用期間の検証では、レポートより前の約定も含めて全件を並べる
        "executions": [
            e
            for e in executions(repo, load_reports(repo))
            if since == OPS_START or e["date"] >= since.isoformat()
        ],
        "earnings_date_lookahead": earnings_date_lookahead(repo, reports, last_bar),
    }
    write_result(repo, name, result)
    return result


def results_pick(summary: dict, key: str) -> dict:
    """結果の 1 項目を取り出す (総額と差し引き後を並べるため)。"""
    return {"gross": summary[key], "net": summary[key.replace("vs_control", "vs_control_net")]}


def summarize_events_simple(df: pd.DataFrame) -> dict:
    """再生した候補の、選ばれたか・判断ラベル別の指数比超過リターン (件数が少ないので記述のみ)。"""
    if df.empty:
        return {}
    out = {"rows": len(df), "selected": int(df["selected"].sum())}
    for key, g in (("selected", df[df["selected"]]), ("not_selected", df[~df["selected"]])):
        out[key] = {
            f"vs_index_{h}": bootstrap_ci(g[f"r{h}"] - g[f"b{h}"], g["report"])[:3]
            for h in HORIZONS
        }
        out[key]["episodes"] = episodes(
            pd.to_datetime(g["bar_date"]).map(lambda d: d.toordinal() // 1), g["symbol"], gap=7
        )
    return out


def holdout(repo: Path, again: bool = False) -> dict:
    """推奨案・次点・現行をホールドアウトで評価する。評価は 1 回だけにする (事前登録)。

    評価済みの印 (out/holdout.json) があれば止まる。``again`` で再評価すると回数を記録する。
    """
    marker = out_dir(repo) / "holdout.json"
    previous = json.loads(marker.read_text()) if marker.exists() else None
    if previous and not again:
        raise SystemExit(
            f"ホールドアウトは {previous['evaluated_at']} に評価済み。"
            "結果は out/holdout.json にある (--again で再評価すると回数を記録する)"
        )
    wf = json.loads((out_dir(repo) / "results.json").read_text())["walk_forward"]
    members = universe_members(repo)
    panel = build_panel(repo, members)
    usable = usable_intervals(repo, members, panel)
    mask = in_period(panel, HOLDOUT_START, None)
    configs = {
        "current": CURRENT,
        "recommended": Config(**wf["recommended"]),
        "dev_best": Config(**wf["dev_best"]),
        "runner_up": Config(**wf["runner_up"]),
    }
    result = {
        "evaluated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "count": (previous["count"] + 1) if previous else 1,
        "period": [HOLDOUT_START.isoformat(), str(panel["date"].max().date())],
    }
    for name, cfg in configs.items():
        obj = objective_by_date(select(panel[mask], cfg))
        mean, lo, hi, n, _ = bootstrap_ci(obj, obj.index)
        result[name] = {
            "config": cfg._asdict(),
            "objective": {"mean": mean, "lo": lo, "hi": hi, "dates": n},
            "h1": h1(panel, mask, cfg, usable),
        }
    result["h4"] = h4(repo, panel, members, mask)
    marker.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    return result


def forward(repo: Path) -> dict:
    """FORWARD_START 以降のレポートを、事前登録の基準で答え合わせする。

    手順は運用期間の検証 (``ops``) と同じで、起点日だけが違う。先の足が揃っていない判断は
    数えず、件数が足りない項目は判断保留と出す。実行前に ``fetch`` でキャッシュを新しくする。
    運用期間の項目に加え、現行の閾値の通過条件 (H1) と決算警告の捕捉率 (H4) も同じ期間で出す。

    合否は事前登録の 5 検定に Holm 補正をかけて出す (``multiple_comparison``)。H1 の結論に使う
    区間の取り方は、その場で実行し直す偽の信号での較正 (``checks``) の結果に従う。
    """
    members = universe_members(repo)
    panel = build_panel(repo, members)
    usable = usable_intervals(repo, members, panel)
    result = ops(repo, FORWARD_START, "forward.json")
    mask = in_period(panel, FORWARD_START, None)
    result["usable_intervals"] = usable
    result["h1"] = h1(panel, mask, CURRENT, usable)
    result["h4"] = h4(repo, panel, members, mask)
    result["multiple_comparison"] = forward_tests(result, usable)
    write_result(repo, "forward.json", result)
    return result


def checks(
    repo: Path, members: list[Member] | None = None, panel: pd.DataFrame | None = None
) -> dict:
    """区間の点検 (事前登録「区間の点検と多重比較」) を開発期間だけで実行する。

    偽の信号での較正と、開発期間の H1 を従来と移動ブロックの両方の区間で出し直した結果、
    年ごと・地合いごとの分解を out/checks.json に書く。開発期間より後のデータを見ない。

    Args:
        repo: 運用中のリポジトリ。
        members: 母集団。呼び出し側で組んであれば渡す (省くとここで組む)。
        panel: ``build_panel()`` の戻り値。呼び出し側で作ってあれば渡す (省くとここで作る)。
    """
    members = members or universe_members(repo)
    panel = build_panel(repo, members) if panel is None else panel
    dev = in_period(panel, DEV_START, DEV_END)
    calibration = calibrate(panel, dev)
    result = {
        "calibration": calibration,
        "h1_dev": h1(panel, dev, CURRENT, calibration["usable"]),
    }
    write_result(repo, "checks.json", result)
    return result


def usable_intervals(repo: Path, members: list[Member], panel: pd.DataFrame) -> list[str]:
    """偽の信号での較正で使えると分かった区間の取り方。

    合否を出すたびに、今の母集団・定数・実装で ``checks`` を実行し直す (数秒で済む)。
    前回の out/checks.json を読み回すと、母集団や区間の実装が変わっても古い較正で判定してしまう。
    """
    return checks(repo, members, panel)["calibration"]["usable"]


def main(argv: Iterable[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["fetch", "run", "checks", "ops", "holdout", "forward"])
    p.add_argument(
        "--repo", type=Path, default=ROOT, help="reports/ と data/ を持つ運用中のリポジトリ"
    )
    p.add_argument("--again", action="store_true", help="評価済みのホールドアウトを再評価する")
    args = p.parse_args(argv)
    repo = args.repo.expanduser()
    if args.command == "fetch":
        fetch(repo)
        return
    result = {"run": run, "checks": checks, "ops": ops, "forward": forward}.get(args.command)
    out = result(repo) if result else holdout(repo, args.again)
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str)[:4000])
    print(f"... 全文は {out_dir(repo)} にある")


if __name__ == "__main__":
    main()
