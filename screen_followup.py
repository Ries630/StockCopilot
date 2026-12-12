# /// script
# requires-python = ">=3.10"
# dependencies = ["yfinance>=0.2.40", "pandas", "numpy", "ta"]
# ///
"""screen.py の通過条件の事後検証 (シグナルの事後検証)。

過去の各営業日 t について、探索ユニバースの各銘柄に screen.py と同じ通過条件を
かけ直し、通過した日を起点にした t+5 / t+20 営業日リターンを、同じ銘柄・同じ期間の
全営業日を起点にしたリターン (ベースライン) と並べる。閾値を決める材料を出すだけで、
閾値の最適化はしない。建玉や資金曲線を再現するフルバックテストも作らない
(docs/adr/0013-no-full-backtest.md)。

- 判定は screen.judge() をそのまま呼び、通過条件を再実装しない。
- t の判定には t 以前の確定足 BARS_FOR_JUDGE 本だけを渡す (docs/adr/0005-completed-bars-only.md)。
- 母集団は探索ユニバースだけにし、本番と同じく流動性フロアをかける。ウォッチリストは
  変更履歴が残らず、過去の母集団として再現できないので含めない。
- 母集団は現在の探索ユニバースを過去の各日にそのまま当てはめたもので、過去時点の母集団では
  ない。途中で外した銘柄や上場廃止した銘柄は入らず、生き残った銘柄だけの結果になる。
  この偏りは通過群とベースラインの両方に同じようにかかる。
- 通過は MAX_CANDIDATES の上限をかける前の件数で数える。
- 件数は起点日の数で、独立した事象の数ではない。同じ突破が数日続けて通過すると、
  ほぼ同じ区間のリターンを重ねて数える。

使い方:
    uv run screen_followup.py                                  # 設定値の閾値、約 3 年分
    uv run screen_followup.py --min-move 2.0 --min-break 0.5   # 閾値を変えて比べる
    uv run screen_followup.py --market jp --bars 500
    uv run screen_followup.py --details                        # 通過した銘柄と日も 1 行ずつ出す
"""

import argparse
import statistics
from collections.abc import Iterable, Iterator
from typing import NamedTuple

import pandas as pd

from config.universe import MIN_BREAK_IN_ATR, MIN_MOVE_IN_ATR, UNIVERSE_JP, UNIVERSE_US
from lib.datasource import fetch_ohlcv
from lib.market_observation import MARKETS
from screen import BARS_FOR_JUDGE, Rejection, judge

HORIZONS = (5, 20)
"""起点から何営業日後の終値でリターンを測るか。"""


class Observation(NamedTuple):
    """1銘柄・1営業日を起点にした観測。

    Attributes:
        ticker: 生ティッカー。
        date: 起点の営業日 (判定に使った末尾の確定足の日付)。
        passed: 通過条件を満たしたか。
        returns: 先の営業日数 → 起点の終値からのリターン (比率)。足が足りない先は持たない。
    """

    ticker: str
    date: str
    passed: bool
    returns: dict[int, float]


def observe(
    df: pd.DataFrame, ticker: str, market: str, min_move_in_atr: float, min_break_in_atr: float
) -> Iterator[Observation]:
    """1銘柄の日足を、判定できる各営業日を起点に判定し直す。

    t の判定には t までの直近 BARS_FOR_JUDGE 本だけを渡し、t+1 以降の足は
    リターンの計測にだけ使う。データ不足の日はベースラインにも入れない。

    Args:
        df: 確定足の OHLCV (古い順)。
        ticker: 生ティッカー。観測に添えるだけで判定には使わない。
        market: ``jp`` または ``us``。流動性フロアの通貨を決める。
        min_move_in_atr: 直近足の変化率の下限 (日次 ATR 単位)。
        min_break_in_atr: 20 日レンジ突破幅の下限 (ATR 単位)。

    Yields:
        起点の古い順の観測。
    """
    closes = df["close"].to_numpy()
    for t in range(BARS_FOR_JUDGE - 1, len(df)):
        outcome = judge(
            df.iloc[t + 1 - BARS_FOR_JUDGE : t + 1],
            ticker,
            market,
            apply_floor=True,
            min_move_in_atr=min_move_in_atr,
            min_break_in_atr=min_break_in_atr,
        )
        if outcome.rejection is Rejection.INSUFFICIENT:
            continue
        returns = {h: closes[t + h] / closes[t] - 1 for h in HORIZONS if t + h < len(closes)}
        yield Observation(ticker, outcome.bar_date, outcome.candidate is not None, returns)


def summarize(values: Iterable[float]) -> dict:
    """リターンの平均・中央値・勝率 (正の割合)・件数を返す。件数 0 なら統計は None。"""
    values = list(values)
    if not values:
        return {"mean": None, "median": None, "win_rate": None, "count": 0}
    return {
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "win_rate": sum(v > 0 for v in values) / len(values),
        "count": len(values),
    }


def compare(observations: list[Observation]) -> dict[int, dict[str, dict]]:
    """先の営業日数ごとに、通過群とベースライン (全起点) の統計を並べる。"""
    return {
        h: {
            "passed": summarize(o.returns[h] for o in observations if o.passed and h in o.returns),
            "baseline": summarize(o.returns[h] for o in observations if h in o.returns),
        }
        for h in HORIZONS
    }


def format_table(result: dict[int, dict[str, dict]]) -> list[str]:
    """比較結果を表示用の行にする。"""

    def pct(x: float | None) -> str:
        return "-" if x is None else f"{x * 100:+.2f}%"

    lines = [f"{'':>6} {'群':<8} {'平均':>8} {'中央値':>8} {'勝率':>6} {'件数':>6}"]
    for h, groups in result.items():
        for key, label in (("passed", "通過"), ("baseline", "全営業日")):
            s = groups[key]
            win = "-" if s["win_rate"] is None else f"{s['win_rate'] * 100:.0f}%"
            lines.append(
                f"{'t+' + str(h):>6} {label:<8} {pct(s['mean']):>8} {pct(s['median']):>8}"
                f" {win:>6} {s['count']:>6}"
            )
    return lines


def format_details(observations: Iterable[Observation]) -> list[str]:
    """通過した観測を、銘柄・起点日・先の営業日ごとのリターンの行にする。"""

    def ret(o: Observation, h: int) -> str:
        return f"{o.returns[h] * 100:+.2f}%" if h in o.returns else "-"

    lines = [f"{'銘柄':<8} {'起点日':<10} " + " ".join(f"{'t+' + str(h):>8}" for h in HORIZONS)]
    for o in observations:
        if o.passed:
            cells = " ".join(f"{ret(o, h):>8}" for h in HORIZONS)
            lines.append(f"{o.ticker:<8} {o.date:<10} {cells}")
    return lines


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--market", choices=[*MARKETS, "all"], default="all")
    p.add_argument("--min-move", type=float, default=MIN_MOVE_IN_ATR, help="MIN_MOVE_IN_ATR")
    p.add_argument("--min-break", type=float, default=MIN_BREAK_IN_ATR, help="MIN_BREAK_IN_ATR")
    p.add_argument("--bars", type=int, default=750, help="銘柄ごとに取得する確定足の本数")
    p.add_argument("--details", action="store_true", help="通過した銘柄と起点日も 1 行ずつ出す")
    args = p.parse_args()

    members = []
    if args.market in ("jp", "all"):
        members += [(t, "jp") for t in UNIVERSE_JP]
    if args.market in ("us", "all"):
        members += [(t, "us") for t in UNIVERSE_US]

    observations: list[Observation] = []
    failures = []
    for ticker, market in members:
        try:
            df = fetch_ohlcv(ticker, market=market, interval="1d", limit=args.bars)
        except Exception as exc:  # 1 銘柄の失敗で検証全体を止めない (screen.py と同じ扱い)
            failures.append(f"{ticker} ({str(exc)[:100]})")
            continue
        if df.empty:
            failures.append(ticker)
            continue
        observations += observe(df, ticker, market, args.min_move, args.min_break)

    print(
        f"閾値: MIN_MOVE_IN_ATR={args.min_move} / MIN_BREAK_IN_ATR={args.min_break}"
        f"  母集団: 現在の探索ユニバース {len(members) - len(failures)} 銘柄"
        " (過去時点の母集団ではない)"
    )
    if failures:
        print(f"取得できず: {', '.join(failures)}")
    print("件数は起点日の数で、連続した通過と重なった区間を含む (独立した事象の数ではない)")
    print("\n".join(format_table(compare(observations))))
    if args.details:
        print()
        print("\n".join(format_details(observations)))


if __name__ == "__main__":
    main()
