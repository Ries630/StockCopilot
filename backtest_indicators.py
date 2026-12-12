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
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from pathlib import Path

import backtest as bt

ROOT = Path(__file__).resolve().parent

LONG_START = "2000-01-01"
"""長い履歴の取得開始日。analyze.py は日足・週足とも 600 本で指標を計算するので、開発期間の
最初の起点日で本番と同じ窓を作るには、週足で約 11 年半前からの履歴が要る。"""

LONG_CACHE = "backtest-long"
"""長い履歴のキャッシュ名。PR #115 の検証が使う ``data/backtest/`` とは分けて持つ。"""


def main(argv: Iterable[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["fetch"])
    p.add_argument(
        "--repo", type=Path, default=ROOT, help="reports/ と data/ を持つ運用中のリポジトリ"
    )
    args = p.parse_args(argv)
    repo = args.repo.expanduser()
    if args.command == "fetch":
        bt.fetch(repo, start=LONG_START, name=LONG_CACHE, weekly=True)


if __name__ == "__main__":
    main()
