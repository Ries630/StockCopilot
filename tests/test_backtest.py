"""backtest.py (予測力検証) のテスト (ネットワークアクセスなし)。

検証の数値は「screen.py と同じ判定をしているか」と「未来を見ていないか」に全面的に依存する。
そのため、全日を一度に計算する特徴量が judge() と一致すること、約定を t+1 の始値に置くこと、
再生が drop_forming_bar(now=...) で当時の確定足だけを使うことを固定する。
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import backtest
import screen


def _bars(n: int = 120, seed: int = 0, start: str = "2026-01-01") -> pd.DataFrame:
    """事象がときどき起きる程度に揺れる合成日足 (キャッシュと同じ列)。"""
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.02, n))
    open_ = close * (1 + rng.normal(0, 0.005, n))
    df = pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(open_, close) * 1.01,
            "low": np.minimum(open_, close) * 0.99,
            "close": close,
            "adj_close": close,
            "volume": rng.uniform(5e6, 2e7, n),
            "dividends": 0.0,
            "splits": 0.0,
        },
        index=pd.date_range(start, periods=n, freq="B"),
    )
    df.index.name = "date"
    return df


def _write(repo: Path, symbol: str, df: pd.DataFrame) -> None:
    bars = repo / "data" / "backtest" / "bars"
    bars.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    out.index = out.index.date
    out.index.name = "date"
    out.to_csv(bars / f"{symbol}.csv")


def test_features_match_judge_on_every_day() -> None:
    """全日を一度に計算した特徴量と、screen.judge() に直近 60 本を渡した結果が一致する。"""
    df = _bars(200, seed=1)[["open", "high", "low", "close", "volume"]]
    f = backtest.features(df)
    f["market"], f["layer"] = "us", "explore"
    cfg = backtest.Config(0.8, 0.1, None, 0.0)
    flags = backtest.passes(f, cfg)
    assert flags.any() and not flags[f["valid"]].all()
    for t in range(21, len(df)):
        window = df.iloc[max(0, t + 1 - screen.BARS_FOR_JUDGE) : t + 1]
        outcome = screen.judge(
            window, "X", "us", apply_floor=False, min_move_in_atr=0.8, min_break_in_atr=0.1
        )
        assert bool(flags.iloc[t]) == (outcome.candidate is not None), t
        if outcome.candidate is not None:
            c = outcome.candidate
            assert f["move_atr"].iloc[t] == pytest.approx(c["move_in_atr"])
            assert f["break_atr"].iloc[t] == pytest.approx(c["break_in_atr"])
            assert backtest.score(f.iloc[[t]], cfg).iloc[0] == pytest.approx(c["score"])


def test_features_are_invalid_before_22_bars() -> None:
    """judge() がデータ不足とする本数 (22 本未満) では通過させない。"""
    f = backtest.features(_bars(40)[["open", "high", "low", "close", "volume"]])
    assert not f["valid"].iloc[:21].any()
    assert f["valid"].iloc[21:].all()


def test_forward_return_enters_at_next_open() -> None:
    """夕方の判断は t の終値で買えないので、t+1 の始値で入り t+h の終値で出る。"""
    df = _bars(30)
    r = backtest.forward_returns(df)
    t = 3
    assert r["r5"].iloc[t] == pytest.approx(df["close"].iloc[t + 5] / df["open"].iloc[t + 1] - 1)
    assert r["r20"].iloc[-20:].isna().all()


def test_as_traded_undoes_later_splits() -> None:
    """分割前の日は、後の分割比を掛け戻した当時の価格になる。分割後はそのまま。"""
    df = _bars(10)
    df.loc[df.index[5], "splits"] = 2.0
    traded = backtest.as_traded(df)
    assert traded["close"].iloc[4] == pytest.approx(df["close"].iloc[4] * 2)
    assert traded["close"].iloc[5] == pytest.approx(df["close"].iloc[5])
    assert traded["volume"].iloc[4] == pytest.approx(df["volume"].iloc[4] / 2)


def test_adjusted_scales_ohlc_by_adj_close_ratio() -> None:
    df = _bars(5)
    df["adj_close"] = df["close"] * 0.9
    adj = backtest.adjusted(df)
    assert adj["open"].iloc[2] == pytest.approx(df["open"].iloc[2] * 0.9)
    assert adj["volume"].iloc[2] == df["volume"].iloc[2]


def test_controls_exclude_the_row_itself() -> None:
    """同じ日に 2 銘柄しかなければ、対照は必ずもう一方の銘柄のリターンになる。"""
    days = pd.date_range("2026-01-01", periods=3, freq="B")
    panel = pd.DataFrame(
        {
            "date": list(days) * 2,
            "market": "jp",
            "symbol": ["A"] * 3 + ["B"] * 3,
            "valid": True,
            **{f"r{h}": [0.01, 0.02, 0.03, -0.01, -0.02, -0.03] for h in backtest.HORIZONS},
        }
    )
    out = backtest.add_controls(panel)
    a = out[out["symbol"] == "A"].sort_values("date")
    b = out[out["symbol"] == "B"].sort_values("date")
    assert list(a["c10"]) == pytest.approx(list(b["r10"]))
    assert list(b["c10"]) == pytest.approx(list(a["r10"]))


def test_select_caps_across_markets_by_score() -> None:
    """上限は実行日ごとに全市場を合わせ、score の高い順にかける。米国株の足は翌日の実行に入る。"""
    day = pd.Timestamp("2026-03-03")
    panel = pd.DataFrame(
        {
            "date": [day, day, day - pd.Timedelta(days=1)],
            "market": ["jp", "jp", "us"],
            "layer": "watch",
            "valid": True,
            "turnover": 0.0,
            "move_atr": [2.0, 3.0, 4.0],
            "break_atr": 0.0,
        }
    )
    panel["run_date"] = panel["date"] + pd.to_timedelta((panel["market"] == "us").astype(int), "D")
    sel = backtest.select(panel, backtest.Config(1.5, 0.3, 2, 1.0))
    assert list(sel["move_atr"]) == [4.0, 3.0]


def test_floor_applies_only_to_explore_layer() -> None:
    panel = pd.DataFrame(
        {
            "market": ["jp", "jp"],
            "layer": ["explore", "watch"],
            "valid": True,
            "turnover": [1.0, 1.0],
            "move_atr": [5.0, 5.0],
            "break_atr": 0.0,
        }
    )
    assert list(backtest.passes(panel, backtest.CURRENT)) == [False, True]


def test_bootstrap_ci_of_constant_is_the_constant() -> None:
    mean, lo, hi, n, clusters = backtest.bootstrap_ci([0.01] * 10, list("aabbccddee"))
    assert (mean, lo, hi, n, clusters) == pytest.approx((0.01, 0.01, 0.01, 10, 5))


def test_episodes_merge_passes_within_gap() -> None:
    """同じ銘柄で 5 営業日以内に続いた通過は 1 件、離れていれば別の件に数える。"""
    dates = pd.Series([0, 1, 2, 10, 11, 0])
    symbols = pd.Series(["A", "A", "A", "A", "A", "B"])
    assert backtest.episodes(dates, symbols) == 3


def test_verdict_is_withheld_below_minimum_episodes() -> None:
    assert backtest.verdict_of(0.01, 0.02, 29) == "判断保留 (件数不足)"
    assert backtest.verdict_of(0.01, 0.02, 30) == "予測力あり"
    assert backtest.verdict_of(-0.01, 0.02, 30) == "予測力を確認できない"


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("2026-05-12T08:00:00+09:00", "2026-05-12"),  # 寄り付き前の発表は当日
        ("2026-05-12T15:30:00+09:00", "2026-05-13"),  # 引け後の発表は翌営業日
        ("2026-05-12T02:30:00-04:00", "2026-05-13"),  # 他のタイムゾーンでも市場の時刻で判定する
    ],
)
def test_reaction_day_is_first_open_after_announcement(stamp: str, expected: str) -> None:
    days = pd.date_range("2026-05-11", periods=5, freq="B")
    got = backtest.reaction_day(pd.Timestamp(stamp), days, "jp", pd.Series(dtype=float))
    assert got == pd.Timestamp(expected)


def test_reaction_day_with_unknown_time_takes_larger_gap() -> None:
    """発表時刻が分からない (0 時) 決算は、当日と翌営業日のギャップの大きいほうにする。"""
    days = pd.date_range("2026-05-11", periods=5, freq="B")
    gaps = pd.Series([0.1, 0.2, 3.0, 0.1, 0.1], index=days)
    got = backtest.reaction_day(pd.Timestamp("2026-05-12T00:00:00-04:00"), days, "jp", gaps)
    assert got == pd.Timestamp("2026-05-13")


def test_warned_matches_lib_earnings_window() -> None:
    """lib/earnings.py と同じく、決算の前後 N 日を警告期間とする。"""
    e = [dt.date(2026, 5, 12)]
    assert backtest.warned(dt.date(2026, 5, 5), e, 7)
    assert not backtest.warned(dt.date(2026, 5, 4), e, 7)
    assert backtest.warned(dt.date(2026, 5, 19), e, 7)


def test_replay_uses_only_bars_confirmed_at_generation_time(tmp_path: Path) -> None:
    """生成時刻が引け前なら当日の足を落とし、引け後なら当日の足で判定する。"""
    df = _bars(80, seed=3)
    df.iloc[-1, df.columns.get_loc("close")] = df["close"].iloc[-2] * 1.3  # 最終日だけ大きく動く
    df.iloc[-1, df.columns.get_loc("adj_close")] = df["close"].iloc[-1]
    df.iloc[-1, df.columns.get_loc("high")] = df["close"].iloc[-1] * 1.01
    _write(tmp_path, "AAA", df)
    last = df.index[-1].date()
    member = backtest.Member("AAA", "AAA", "us", "watch")

    def at(hour: int) -> list[dict]:
        ny = pd.Timestamp(dt.datetime(last.year, last.month, last.day, hour), tz="America/New_York")
        report = {"date": str(last), "generated_at": ny.isoformat(), "holdings": []}
        return backtest.replay_screen(tmp_path, report, [member])

    after_close = at(17)
    assert [r["bar_date"] for r in after_close] == [str(last)]
    assert all(r["bar_date"] != str(last) for r in at(15))


def test_replay_excludes_holdings_of_that_day(tmp_path: Path) -> None:
    df = _bars(80, seed=3)
    df.iloc[-1, df.columns.get_loc("close")] = df["close"].iloc[-2] * 1.3
    df.iloc[-1, df.columns.get_loc("adj_close")] = df["close"].iloc[-1]
    _write(tmp_path, "AAA", df)
    report = {
        "date": str(df.index[-1].date()),
        "generated_at": (df.index[-1] + pd.Timedelta(days=1)).tz_localize("UTC").isoformat(),
        "holdings": [{"ticker": "AAA"}],
    }
    member = backtest.Member("AAA", "AAA", "us", "watch")
    assert backtest.replay_screen(tmp_path, report, [member]) == []


def test_hold_confusion_counts_down_moves_against_index() -> None:
    """保有判断の結果は指数比超過リターンの符号で決め、売却は下落を当てた割合を的中とする。"""
    rows = []
    for i in range(4):
        rows.append(
            {
                "ticker": "A",
                "bar_date": f"2026-09-0{i + 1}",
                "verdict": "売却",
                "r10": -0.05,
                "b10": 0.0,
            }
        )
        rows.append(
            {
                "ticker": "B",
                "bar_date": f"2026-09-0{i + 1}",
                "verdict": "ホールド",
                "r10": 0.05,
                "b10": 0.0,
            }
        )
    out = backtest.h3(pd.DataFrame(rows))
    assert out["matrix"]["売却"] == {"下落": 4, "上昇": 0, "episodes": 1}
    assert out["calls"]["売却"]["hit_rate"] == 1.0
    assert out["calls"]["売却"]["verdict"] == "判断保留 (件数不足)"
    assert out["calls"]["積増し"]["episodes"] == 0


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "- **1234** 例 | **200株を ¥1,000.5 で売却** (部分利確)",
            {"side": "sell", "shares": 200, "fill": 1000.5},
        ),
        (
            "- 2026-01-05 | **1234** 例 | 買付 30株 @ ¥2,500 | 約定代金 ¥75,000 | **残 30株**",
            {"side": "buy", "shares": 30, "fill": 2500.0},
        ),
        (
            "- 2026-01-06 | **1234** 例 | 単元未満株買取 7株 @ ¥150 | **残 0株**",
            {"side": "sell", "shares": 7, "fill": 150.0},
        ),
        ("- 2026-01-06 | **1234** 例 | 書式の違う行", None),
    ],
)
def test_parse_fill_reads_both_journal_formats(line: str, expected: dict | None) -> None:
    """ジャーナルの初期の書式と現在の書式の両方から、向き・株数・単価を読む。"""
    assert backtest.parse_fill(line) == expected


def test_holdout_refuses_second_evaluation(tmp_path: Path) -> None:
    """ホールドアウトは 1 回だけ評価する。評価済みの印があれば止まる。"""
    out = tmp_path / "data" / "backtest" / "out"
    out.mkdir(parents=True)
    (out / "holdout.json").write_text(json.dumps({"evaluated_at": "x", "count": 1}))
    with pytest.raises(SystemExit):
        backtest.holdout(tmp_path)


def _flat_panel(days) -> pd.DataFrame:
    """どの日も通過し、無作為対照と同じリターンになる 1 市場のパネル (改善幅が 0 になる)。"""
    return pd.DataFrame(
        {
            "date": days,
            "run_date": days,
            "market": "jp",
            "layer": "watch",
            "valid": True,
            "turnover": 0.0,
            "move_atr": 3.0,
            "break_atr": 1.0,
            "r10": 0.01,
            "c10": 0.01,
        }
    )


def test_walk_forward_keeps_current_without_evidence() -> None:
    """どの組も現行と同じ成績なら、変更を推奨しない (現状維持を優先する)。"""
    panel = _flat_panel(pd.bdate_range("2015-01-05", "2025-10-31", freq="20B"))
    configs = [backtest.CURRENT, backtest.Config(2.0, 0.5, 3, 1.0)]
    wf = backtest.walk_forward(panel, configs)
    assert not wf["recommend_change"]
    assert wf["recommended"] == backtest.CURRENT._asdict()


def test_walk_forward_withholds_when_block_interval_is_missing() -> None:
    """検証年の日数が移動ブロック 2 本に満たなければ、改善幅は「推奨しない」ではなく判断保留にする。"""
    train = pd.bdate_range("2015-01-05", periods=5, freq="20B")
    test = pd.bdate_range("2019-01-02", periods=5)
    panel = _flat_panel(train.append(test))
    configs = [backtest.CURRENT, backtest.Config(2.0, 0.5, 3, 1.0)]
    improvement = backtest.walk_forward(panel, configs)["oos_improvement"]
    assert improvement["lo"] is not None
    assert improvement["lo_block"] is None
    assert improvement["withheld"]


def test_repair_unit_jumps_restores_missed_split_adjustment() -> None:
    """分割の調整漏れで 2 日だけ 1/10 になった区間と、古い年だけ 10 倍の区間を最新の単位に揃える。"""
    df = _bars(30, seed=4)
    df.iloc[:5, :5] *= 10  # 古い区間が調整されていない
    df.iloc[20:22, :5] /= 10  # 分割の当日と翌日だけ二重に調整された
    fixed, n = backtest.repair_unit_jumps(df)
    assert n == 3  # 古い区間の終わり・二重調整の始まりと終わり
    ratio = fixed["close"] / fixed["close"].shift(1)
    assert ratio.dropna().between(0.8, 1.25).all()
    assert fixed["close"].iloc[-1] == df["close"].iloc[-1]


def test_repair_unit_jumps_leaves_clean_bars_untouched() -> None:
    df = _bars(30, seed=4)
    fixed, n = backtest.repair_unit_jumps(df)
    assert n == 0
    pd.testing.assert_frame_equal(fixed, df)


def test_episodes_count_business_days_of_each_market() -> None:
    """日本の休場日に米国だけが開いた日は、日本株の営業日に数えない。

    日本株の通過が暦の上で 6 営業日離れていても、間に日本の休場日があれば 5 営業日なので
    1 件にまとめる。
    """
    us_days = pd.bdate_range("2026-03-02", periods=10)
    jp_days = us_days.drop(us_days[3])
    panel = pd.DataFrame(
        {
            "date": list(jp_days) + list(us_days),
            "market": ["jp"] * len(jp_days) + ["us"] * len(us_days),
            "symbol": ["A"] * len(jp_days) + ["U"] * len(us_days),
        }
    )
    ev = panel[(panel["symbol"] == "A") & panel["date"].isin([us_days[0], us_days[6]])].copy()
    ev["run_date"] = ev["date"]
    for h in backtest.HORIZONS:
        ev[f"r{h}"], ev[f"c{h}"], ev[f"b{h}"] = 0.0, 0.0, 0.0
    out = backtest.summarize_events(ev, backtest.business_day_index(panel))
    assert out["episodes"] == 1


def _passing_bars(jump: float) -> pd.DataFrame:
    """最終日だけ大きく動いて通過条件を満たす日足。"""
    df = _bars(80, seed=3)
    df.iloc[-1, df.columns.get_loc("close")] = df["close"].iloc[-2] * jump
    df.iloc[-1, df.columns.get_loc("adj_close")] = df["close"].iloc[-1]
    df.iloc[-1, df.columns.get_loc("high")] = df["close"].iloc[-1] * 1.01
    return df


def test_replay_caps_only_candidates_of_updated_markets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上限は screen.select_candidates() と同じく、確定足が更新された市場の候補だけにかける。

    未更新の市場の候補は score が高くても枠を使わない。``bar_status`` の無い古いレポートは
    全市場から選ぶ。
    """
    monkeypatch.setattr(backtest, "MAX_CANDIDATES", 1)
    jp, us = _passing_bars(1.5), _passing_bars(1.3)
    _write(tmp_path, "1111.T", jp)
    _write(tmp_path, "AAA", us)
    members = [
        backtest.Member("1111.T", "1111", "jp", "watch"),
        backtest.Member("AAA", "AAA", "us", "watch"),
    ]
    generated = (us.index[-1] + pd.Timedelta(days=2)).tz_localize("UTC").isoformat()
    report = {"date": str(us.index[-1].date()), "generated_at": generated, "holdings": []}

    def selected(rep: dict) -> dict:
        return {r["market"]: r["selected"] for r in backtest.replay_screen(tmp_path, rep, members)}

    stale_jp = {"jp": {"status": "unchanged"}, "us": {"status": "updated"}}
    assert selected({**report, "bar_status": stale_jp}) == {"jp": False, "us": True}
    assert selected(report) == {"jp": True, "us": False}


def _label_rows(verdict: str, n: int, excess: float) -> list[dict]:
    """銘柄ごとに 1 行の判断ラベル (= 独立エピソード n 件)。"""
    return [
        {
            "ticker": f"{verdict}{i}",
            "bar_date": "2026-09-01",
            "verdict": verdict,
            **{f"r{h}": excess for h in backtest.HORIZONS},
            **{f"b{h}": 0.0 for h in backtest.HORIZONS},
        }
        for i in range(n)
    ]


def test_h2_tests_buy_minus_skip_difference() -> None:
    """「買い」と「見送り」の t+10 の差と信頼区間を出し、事前登録の基準で結論を出す。"""
    df = pd.DataFrame(_label_rows("買い", 30, 0.05) + _label_rows("見送り", 30, -0.05))
    out = backtest.h2(df)
    diff = out["buy_minus_skip_10"]
    assert (diff["mean"], diff["lo"], diff["hi"]) == pytest.approx((0.10, 0.10, 0.10))
    assert out["verdict"] == "予測力あり"


def test_h2_withholds_verdict_below_minimum_episodes() -> None:
    df = pd.DataFrame(_label_rows("買い", 29, 0.05) + _label_rows("見送り", 30, -0.05))
    out = backtest.h2(df)
    assert out["buy_minus_skip_10"]["mean"] == pytest.approx(0.10)
    assert out["verdict"] == "判断保留 (件数不足)"


def test_alert_days_are_not_recommended_when_gaps_are_indistinct() -> None:
    """決算ギャップが平常日と区別できなければ、捕捉率が足りても警告日数を推奨しない。"""
    per_days = {3: {"capture": 0.5}, 7: {"capture": 0.9}, 10: {"capture": 0.95}}
    assert backtest.recommended_alert_days(per_days, distinct=True) == 7
    assert backtest.recommended_alert_days(per_days, distinct=False) is None


def test_h4_gap_distribution_ignores_bars_outside_period(tmp_path: Path) -> None:
    """ギャップの分布は評価期間の足だけで作り、期間より後の足に左右されない。"""
    df = _bars(200, seed=5, start="2025-01-01")
    df.iloc[100:, df.columns.get_loc("open")] *= 1.2  # 期間の後だけ寄り付きのギャップが大きい
    announce = df.index[50].strftime("%Y-%m-%dT00:00:00-05:00")
    member = backtest.Member("AAA", "AAA", "us", "watch")
    gap_keys = ("gap_median_earnings", "gap_median_normal", "gap_median_diff_ci")

    def gaps(repo: Path, bars: pd.DataFrame, end: pd.Timestamp) -> dict:
        _write(repo, "AAA", bars)
        earnings = repo / "data" / "backtest" / "earnings"
        earnings.mkdir(parents=True)
        (earnings / "AAA.json").write_text(json.dumps([announce]))
        panel = backtest.build_panel(repo, [member])
        out = backtest.h4(repo, panel, [member], panel["date"] <= end)
        return {k: out[k] for k in gap_keys}

    end = df.index[99]
    full = gaps(tmp_path / "full", df, end)
    period_only = gaps(tmp_path / "period", df.iloc[:100], end)
    assert full == period_only


# --- 区間の点検と多重比較 (事前登録 2026-12-13 追加) ------------------------------------


def _overlapping(n_days: int = 400, h: int = 10, seed: int = 0) -> np.ndarray:
    """隣り合う日で h-1 日ぶんが重なる t+h リターン (独立な日次リターンの h 日和)。"""
    daily = np.random.default_rng(seed).normal(0, 0.01, n_days + h)
    return np.convolve(daily, np.ones(h), mode="valid")[:n_days]


def test_block_interval_widens_when_returns_overlap() -> None:
    """t+10 の窓が重なると、日を 1 日ずつ引く区間は狭すぎ、移動ブロックの区間は広がる。"""
    values = _overlapping()
    days = np.arange(len(values))
    ci = backtest.interval(values, days)
    mb = backtest.interval(values, days, block=10)
    assert (mb["hi"] - mb["lo"]) > 2 * (ci["hi"] - ci["lo"])
    assert mb["mean"] == ci["mean"]


def test_block_interval_of_constant_is_the_constant() -> None:
    """値がすべて同じなら、移動ブロックの区間もその値 1 点になり、p 値は 0 になる。"""
    ci = backtest.interval([0.01] * 30, list(range(30)), block=10)
    assert (ci["mean"], ci["lo"], ci["hi"], ci["p"]) == pytest.approx((0.01, 0.01, 0.01, 0.0))


def test_block_interval_needs_two_blocks_of_business_days() -> None:
    """期間がブロック長の 2 倍に満たなければ、区間がつぶれるので出さない。"""
    short = backtest.interval([0.01] * 19, list(range(19)), block=10)
    assert short["mean"] == pytest.approx(0.01)
    assert (short["lo"], short["hi"], short["p"]) == (None, None, None)
    assert backtest.interval([0.01] * 20, list(range(20)), block=10)["lo"] == pytest.approx(0.01)


def test_block_never_joins_last_day_to_first() -> None:
    """ブロックは期間に収まる連続した日だけで作り、最後の日と最初の日を 1 本につながない。

    20 日のうち最初と最後の日だけが 1 で、ほかは 0。10 日のブロックにはどちらか 1 日しか入らないので、
    2 本で引いた標本の平均は 2/20 を超えない。最後と最初をつなぐと 1 本に 2 日入り、4/20 まで出る。
    """
    values = [1.0] + [0.0] * 18 + [1.0]
    ci = backtest.interval(values, list(range(20)), block=10)
    assert ci["hi"] <= 2 / 20 + 1e-12


def test_block_counts_business_days_not_event_days() -> None:
    """ブロックは値のある日ではなく営業日で数え、値の無い日もブロックの長さに含める。

    20 営業日のうち値は最初と最後の日だけ。値のある日で数えると 2 日しかないので区間を出せない。
    営業日で数えれば 2 ブロック分の期間があるので区間が出る。
    """
    days = pd.bdate_range("2026-03-02", periods=20)
    two = backtest.two_intervals([0.01, 0.03], [days[0], days[-1]], 10)
    assert two["lo_block"] is not None
    assert backtest.business_positions([days[0], days[-1]]).tolist() == [0, 19]


def test_us_saturday_run_date_shares_position_with_next_monday() -> None:
    """米国株の金曜の足は土曜の実行日になり、翌週月曜の日本株と同じ位置に並ぶ。"""
    dates = pd.to_datetime(["2026-03-06", "2026-03-07", "2026-03-09"])  # 金・土・月
    assert backtest.business_positions(dates).tolist() == [0, 1, 1]


def test_interval_verdict_withholds_when_block_interval_is_missing() -> None:
    ci = _ci(0.01, 0.02, None, None)
    assert backtest.interval_verdict(ci, 30) == "判断保留 (期間が移動ブロックに足りない)"
    assert backtest.interval_verdict(ci, 30, usable=["date"]) == "予測力あり"


def test_bootstrap_ci_is_unchanged_by_the_block_option() -> None:
    """従来の区間は移動ブロックを足す前と同じ乱数の引き方のまま (既存の結果を再現できる)。"""
    values = _overlapping(seed=1)
    days = np.arange(len(values))
    df = backtest._clustered(values, days)
    means = backtest._boot_means(df, np.random.default_rng(backtest.SEED), backtest.N_BOOT)
    old = np.percentile(means, [2.5, 97.5])
    _, lo, hi, _, _ = backtest.bootstrap_ci(values, days)
    assert (lo, hi) == pytest.approx(tuple(old))


def test_p_value_is_two_sided_share_beyond_zero() -> None:
    """0 以下と 0 以上の割合の小さいほうの 2 倍を、1 を上限にして返す。"""
    assert backtest.p_value(np.array([0.1, 0.2, 0.3, 0.4])) == 0.0
    assert backtest.p_value(np.array([-0.1, 0.1, 0.2, 0.3])) == pytest.approx(0.5)
    assert backtest.p_value(np.array([-0.1, 0.1])) == 1.0


def _ci(lo: float, hi: float, lo_block: float | None, hi_block: float | None) -> dict:
    """``interval_verdict()`` が読む、従来と移動ブロックの区間の上下限だけを持つ dict。"""
    return {"lo": lo, "hi": hi, "lo_block": lo_block, "hi_block": hi_block}


def test_interval_verdict_requires_every_usable_interval() -> None:
    """合格には使える区間すべてで基準を満たすことを要し、一部だけなら「区間の取り方しだい」。"""
    verdict = backtest.interval_verdict
    assert verdict(_ci(0.01, 0.02, 0.005, 0.03), 30) == "予測力あり"
    assert verdict(_ci(0.01, 0.02, -0.01, 0.03), 30) == "区間の取り方しだい"
    assert verdict(_ci(-0.02, -0.01, -0.03, 0.01), 30) == "区間の取り方しだい"
    assert verdict(_ci(-0.02, -0.01, -0.03, -0.005), 30) == "逆の予測力"
    assert verdict(_ci(-0.01, 0.02, -0.02, 0.03), 30) == "予測力を確認できない"
    assert verdict(_ci(0.01, 0.02, 0.005, 0.03), 29) == "判断保留 (件数不足)"


def test_interval_verdict_ignores_intervals_that_failed_calibration() -> None:
    """較正で外れた取り方は判定に使わず、両方とも外れたら判断保留にする。"""
    verdict = backtest.interval_verdict
    ci = _ci(0.01, 0.02, -0.01, 0.03)
    assert verdict(ci, 30, usable=["block"]) == "予測力を確認できない"
    assert verdict(ci, 30, usable=["date"]) == "予測力あり"
    assert verdict(ci, 30, usable=[]) == "判断保留 (区間の較正で不合格)"


def test_interval_verdict_reads_a_generator_of_usable_intervals_whole() -> None:
    """使える取り方をジェネレータで渡しても、2 つ目の取り方を落とさない。"""
    ci = _ci(0.01, 0.02, -0.01, 0.03)
    usable = (m for m in ["date", "block"])
    assert backtest.interval_verdict(ci, 30, usable=usable) == "区間の取り方しだい"


def test_holm_matches_hand_calculation() -> None:
    """小さい順に 5, 4, 3, 2, 1 倍し、それまでの最大値で単調にする。"""
    adjusted = backtest.holm([0.01, 0.04, 0.03, 0.5, 1.0])
    assert adjusted == pytest.approx([0.05, 0.12, 0.12, 1.0, 1.0])


def _forward_result(h1_p: float, h1_p_block: float) -> dict:
    """H1 だけが合格の結論で、H2 と H3 は判断保留のフォワードの途中結果。"""
    withheld = {"verdict": "判断保留 (件数不足)"}
    return {
        "h1": {
            "all": {
                "verdict": "予測力あり",
                "vs_control_10": {"p": h1_p, "p_block": h1_p_block},
            }
        },
        "h2": {"verdict": "判断保留 (件数不足)", "buy_minus_skip_10": {"p": 0.001}},
        "h3": {"calls": {label: withheld for label in backtest.H3_TESTED}},
    }


def test_forward_tests_count_withheld_tests_with_p_of_one() -> None:
    """判断保留の 4 検定も補正の数に含め、H1 は使える区間の p 値のうち大きいほうを使う。"""
    out = backtest.forward_tests(_forward_result(0.001, 0.008))
    assert len(out["tests"]) == 5
    h1 = out["tests"][0]
    assert h1["p"] == pytest.approx(0.008)
    assert h1["p_holm"] == pytest.approx(0.04)
    assert h1["passed"]
    assert all(r["p"] == 1.0 and not r["passed"] for r in out["tests"][1:])


def test_forward_tests_fail_when_holm_adjusted_p_is_too_large() -> None:
    """補正前の区間で合格でも、補正後の p 値が 0.05 以上なら合格にしない。"""
    out = backtest.forward_tests(_forward_result(0.001, 0.02))
    assert out["tests"][0]["p_holm"] == pytest.approx(0.1)
    assert not out["tests"][0]["passed"]
    only_date = backtest.forward_tests(_forward_result(0.001, 0.02), usable=["date"])
    assert only_date["tests"][0]["passed"]


def _calibration_panel() -> pd.DataFrame:
    """銘柄ごとに超過リターンが一定 (A=0, B=1, C=2) で、通過は A だけの 1 市場のパネル。"""
    days = pd.bdate_range("2016-01-04", periods=4)
    rows = []
    for k, sym in enumerate("ABC"):
        for d in days:
            rows.append(
                {
                    "date": d,
                    "run_date": d,
                    "market": "jp",
                    "symbol": sym,
                    "layer": "watch",
                    "valid": not (sym == "C" and d == days[0]),
                    "turnover": 0.0,
                    "move_atr": 9.0 if sym == "A" else 0.0,
                    "break_atr": 0.0,
                    "r10": float(k),
                    "c10": 0.0,
                }
            )
    return pd.DataFrame(rows)


def test_fake_events_swap_symbols_and_drop_unevaluable_targets() -> None:
    """偽の通過は A の通過日のまま銘柄だけを置き換え、置き換え先が評価できない日は落とす。"""
    panel = _calibration_panel()
    tables = backtest.calibration_tables(panel, pd.Series(True, index=panel.index))
    rng = np.random.default_rng(0)
    seen = set()
    for _ in range(30):
        values, dates = backtest.fake_events(tables, rng)
        assert len(set(values)) == 1  # 同じ置換の中では A はずっと同じ銘柄になる
        target = values[0]
        seen.add(target)
        assert len(values) == (3 if target == 2.0 else 4)  # C は初日に評価できない
        assert len(dates) == len(values)
    assert seen == {0.0, 1.0, 2.0}


def test_calibrate_reports_false_positive_rates_and_usable_intervals() -> None:
    """予測力のない雑音のパネルで、取り方ごとの偽陽性率と、使える取り方を出す。"""
    rng = np.random.default_rng(3)
    days = pd.bdate_range("2016-01-04", periods=60)
    symbols = [f"S{i}" for i in range(8)]
    panel = pd.DataFrame(
        [
            {
                "date": d,
                "run_date": d,
                "market": "us",
                "symbol": s,
                "layer": "watch",
                "valid": True,
                "turnover": 0.0,
                "move_atr": float(rng.uniform(0, 2)),
                "break_atr": 0.0,
                "r10": float(rng.normal(0, 0.02)),
                "c10": 0.0,
            }
            for d in days
            for s in symbols
        ]
    )
    mask = pd.Series(True, index=panel.index)
    out = backtest.calibrate(panel, mask, runs=20, n_boot=200)
    assert set(out["false_positive_rate"]) == set(backtest.INTERVALS)
    assert all(0 <= r <= 1 for r in out["false_positive_rate"].values())
    assert out["usable"] == [
        m for m, r in out["false_positive_rate"].items() if r <= backtest.MAX_FALSE_POSITIVE
    ]
    assert backtest.calibrate(panel, mask, runs=20, n_boot=200) == out  # 種を固定すれば再現する


def test_index_regime_uses_only_bars_up_to_each_day(tmp_path: Path) -> None:
    """地合いはその日までの足だけで決まり、EMA200 の定まらない最初の 199 日は値を持たない。"""
    df = _bars(400, seed=7, start="2020-01-01")
    _write(tmp_path / "full", "SPY", df)
    _write(tmp_path / "cut", "SPY", df.iloc[:300])
    full = backtest.index_regime(tmp_path / "full")["us"]
    cut = backtest.index_regime(tmp_path / "cut")["us"]
    assert full.iloc[:199].isna().all()
    assert full.iloc[199:].isin(["above", "below"]).all()
    pd.testing.assert_series_equal(full.iloc[:300], cut)


def test_h1_breaks_down_primary_horizon_by_year_and_regime() -> None:
    """全体の通過イベントを、起点日の年ごとと地合いごとに分ける (地合い不明は外す)。"""
    days = pd.bdate_range("2019-12-02", "2020-01-31")
    n = len(days)
    regime = ["above"] * (n // 2) + ["below"] * (n - n // 2 - 1) + [None]
    panel = pd.DataFrame(
        {
            "date": days,
            "run_date": days,
            "market": "jp",
            "symbol": "A",
            "layer": "watch",
            "valid": True,
            "turnover": 0.0,
            "move_atr": 3.0,
            "break_atr": 0.0,
            "change_pct": 1.0,
            "regime": regime,
            **{f"{k}{h}": 0.0 for k in "rcb" for h in backtest.HORIZONS},
        }
    )
    out = backtest.h1(panel, pd.Series(True, index=panel.index))["breakdown"]
    years = {y: v["events"] for y, v in out["year"].items()}
    assert years == {"2019": int((days.year == 2019).sum()), "2020": int((days.year == 2020).sum())}
    assert {k: v["events"] for k, v in out["regime"].items()} == {
        "above": n // 2,
        "below": n - n // 2 - 1,
    }
    assert {"lo_block", "hi_block", "episodes"} <= set(out["year"]["2019"])


def test_label_breakdown_groups_verdicts_by_regime() -> None:
    """判断ラベルごとの行数・平均・下落の割合を、地合いごとと年ごとに並べる。"""
    rows = _label_rows("買い", 3, 0.02) + _label_rows("見送り", 2, -0.01)
    df = pd.DataFrame(rows).assign(regime=["above", "above", "below", "below", "below"])
    out = backtest.label_breakdown(df)
    assert out["regime"]["above"]["買い"] == {"rows": 2, "mean_excess": 0.02, "down_share": 0.0}
    assert out["regime"]["below"]["見送り"]["down_share"] == 1.0
    assert out["year"]["2026"]["買い"]["rows"] == 3
