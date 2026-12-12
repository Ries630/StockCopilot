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
    uv run backtest.py holdout --repo ~/Repositories/StockCopilot # ホールドアウトを1回だけ評価
    uv run backtest.py forward --repo ~/Repositories/StockCopilot # 2026-12-14 以降の答え合わせ
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import runpy
from collections.abc import Iterable
from pathlib import Path

import pandas as pd

from config.universe import UNIVERSE_JP, UNIVERSE_US
from lib.datasource import normalize_ticker

ROOT = Path(__file__).resolve().parent

HISTORY_START = "2014-01-01"
"""取得する日足の開始日。開発期間 (2015-01-01〜) の判定に要る 60 本の助走を含む。"""

BENCHMARKS = {"jp": "1306.T", "us": "SPY"}
"""市場ごとの持ち続けの比較対象。TOPIX 連動 ETF と S&P500 連動 ETF (配当込みで比べるため ETF)。"""


# --- 取得 -------------------------------------------------------------------


def cache_dir(repo: Path) -> Path:
    """キャッシュの置き場。``data/`` は追跡対象外なのでここに置く。"""
    return repo / "data" / "backtest"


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


def fetch(repo: Path) -> None:
    """日足 (調整前の列と調整後終値・分割・配当) と決算日の実績をキャッシュへ保存する。

    yfinance の ``auto_adjust=False`` の ``Close`` は分割だけ遡って調整した値で、
    ``Adj Close`` は配当も調整した値。当時の生の価格は分割の列から戻す (``as_traded()``)。
    """
    import yfinance as yf

    out = cache_dir(repo)
    (out / "bars").mkdir(parents=True, exist_ok=True)
    (out / "earnings").mkdir(parents=True, exist_ok=True)
    symbols = symbols_to_fetch(repo)
    failures: dict[str, str] = {}
    for sym in sorted(symbols):
        try:
            raw = yf.Ticker(sym).history(
                start=HISTORY_START, interval="1d", auto_adjust=False, actions=True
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
        try:
            ed = yf.Ticker(sym).get_earnings_dates(limit=60)
            stamps = [] if ed is None else [ts.isoformat() for ts in ed.index]
        except Exception as exc:
            stamps = []
            failures[f"{sym} (earnings)"] = str(exc)[:200]
        (out / "earnings" / f"{sym}.json").write_text(json.dumps(stamps, indent=1))
    manifest = {
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "start": HISTORY_START,
        "symbols": symbols,
        "failures": failures,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    print(f"取得 {len(symbols) - len([k for k in failures if '(' not in k])}/{len(symbols)} 銘柄")
    for k, v in failures.items():
        print(f"  [warn] {k}: {v}")


# --- キャッシュの読み込み -----------------------------------------------------


def load_bars(repo: Path, symbol: str) -> pd.DataFrame:
    """キャッシュの日足を読む。無ければ空の DataFrame。"""
    path = cache_dir(repo) / "bars" / f"{symbol}.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, index_col="date", parse_dates=["date"])
    return df.dropna(subset=["close"])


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


def main(argv: Iterable[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["fetch"])
    p.add_argument(
        "--repo", type=Path, default=ROOT, help="reports/ と data/ を持つ運用中のリポジトリ"
    )
    args = p.parse_args(argv)
    if args.command == "fetch":
        fetch(args.repo.expanduser())


if __name__ == "__main__":
    main()
