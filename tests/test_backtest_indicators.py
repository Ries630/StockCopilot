"""backtest_indicators.py (指標の予測力検証) のテスト (ネットワークアクセスなし)。

検証の数値は「analyze.py と同じ指標を見ているか」と「起点日より後の足を見ていないか」に
全面的に依存する。そのため、全日を一度に計算した指標が本番と同じ 600 本の窓の
``indicators.compute()`` と一致すること、起点日より後の足を書き換えても起点日の行が
変わらないことを固定する。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import backtest_indicators as bi
from lib.indicators import compute

OHLCV = ["open", "high", "low", "close", "volume"]


def _bars(n: int, seed: int = 0, start: str = "2020-01-01") -> pd.DataFrame:
    """トレンドと揺れのある合成日足 (キャッシュと同じ列)。"""
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + rng.normal(0.0005, 0.02, n))
    open_ = close * (1 + rng.normal(0, 0.005, n))
    df = pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(open_, close) * (1 + rng.uniform(0, 0.02, n)),
            "low": np.minimum(open_, close) * (1 - rng.uniform(0, 0.02, n)),
            "close": close,
            "adj_close": close,
            "volume": rng.uniform(5e6, 2e7, n),
            "dividends": 0.0,
            "splits": 0.0,
        },
        index=pd.bdate_range(start, periods=n),
    )
    df.index.name = "date"
    return df


def _write(repo: Path, symbol: str, daily: pd.DataFrame) -> None:
    """日足と、それを月曜始まりにまとめた週足を長い履歴のキャッシュへ書く。"""
    root = repo / "data" / bi.LONG_CACHE
    (root / "bars").mkdir(parents=True, exist_ok=True)
    (root / "weekly").mkdir(parents=True, exist_ok=True)
    out = daily.copy()
    out.index = out.index.date
    out.index.name = "date"
    out.to_csv(root / "bars" / f"{symbol}.csv")
    wk = bi.weekly_from_daily(daily[OHLCV])[OHLCV]
    wk.index = wk.index.date
    wk.index.name = "date"
    wk.to_csv(root / "weekly" / f"{symbol}.csv")


@pytest.mark.parametrize("n", [150, 700])
def test_indicator_frame_matches_compute_on_production_window(n: int) -> None:
    """全日を一度に計算した値が、各日の末尾 600 本を compute() にかけた値と一致する。

    EMA200 は 600 本を超えると窓の先頭が変わるので、700 本の系列で窓が動く区間も確かめる。
    OBV は累積の起点が窓の先頭で変わるので、水準ではなく 10 本の増減で比べる。
    """
    df = _bars(n, seed=n)[OHLCV]
    ind = bi.indicator_frame(df)
    for i in range(29, n, 7):
        prod = compute(df.iloc[: i + 1].tail(bi.HISTORY_BARS))
        row = ind.iloc[i]
        for k in bi.INDICATORS:
            if k in ("obv", "obv_prev10"):
                continue
            if prod[k] is None:
                assert pd.isna(row[k]), (i, k)
            else:
                assert row[k] == pytest.approx(prod[k], rel=1e-6, abs=1e-5), (i, k)
        obv_change = row["obv"] - row["obv_prev10"]
        assert obv_change == pytest.approx(prod["obv"] - prod["obv_prev10"], abs=1e-3), i


def test_indicator_frame_is_empty_below_30_bars() -> None:
    """compute() がデータ不足とする 30 本未満の日は値を持たない。"""
    ind = bi.indicator_frame(_bars(40)[OHLCV])
    assert ind.iloc[:29].isna().all().all()
    assert ind.iloc[29:]["rsi"].notna().all()


def test_windowed_ema_equals_recursion_restarted_at_window_start() -> None:
    """窓が埋まった日の値は、窓の先頭から再帰をやり直した EMA の末尾と等しい。"""
    s = _bars(400, seed=3)["close"]
    got = bi.windowed_ema(s, 50, 120)
    for i in (119, 200, 399):
        want = s.iloc[i - 119 : i + 1].ewm(span=50, adjust=False).mean().iloc[-1]
        assert got.iloc[i] == pytest.approx(want, rel=1e-12)


@pytest.mark.parametrize(
    ("day", "week"),
    [
        ("2026-12-09", "2026-11-30"),  # 水曜: 今週は形成中なので前の週
        ("2026-12-11", "2026-12-07"),  # 金曜: 引けのあとは今週が確定
        ("2026-12-14", "2026-12-07"),  # 月曜: 前の週
    ],
)
def test_confirmed_week_follows_drop_forming_bar(day: str, week: str) -> None:
    """金曜の引けのあとだけ、その週の週足が確定している (drop_forming_bar と同じ)。"""
    got = bi.confirmed_week(pd.DatetimeIndex([day]))[0]
    assert got == pd.Timestamp(week)


def test_panel_row_ignores_bars_after_the_signal_day(tmp_path: Path) -> None:
    """起点日より後の足 (同じ週の残りを含む) を書き換えても、起点日の指標は変わらない。"""
    daily = _bars(900, seed=7)
    t = daily.index[700]
    assert t.day_of_week < 4, "週の途中の日で、同じ週の残りが書き換わることを確かめる"
    _write(tmp_path / "a", "X", daily)
    changed = daily.copy()
    later = changed.index > t
    shock = np.random.default_rng(8).uniform(0.7, 1.4, later.sum())
    for col in ("open", "high", "low", "close", "adj_close"):
        changed.loc[later, col] *= shock
    changed.loc[later, "volume"] *= 3
    _write(tmp_path / "b", "X", changed)
    a = bi.symbol_panel(tmp_path / "a", "X")
    b = bi.symbol_panel(tmp_path / "b", "X")
    signal_cols = [c for c in a.columns if c.startswith(("d_", "w_", "f_"))]
    pd.testing.assert_series_equal(a.loc[t, signal_cols], b.loc[t, signal_cols])
    # 先のリターンは書き換えた足を使うので変わる (比べ方が効いていることの確認)
    assert a.loc[t, "r10"] != b.loc[t, "r10"]


def test_load_weekly_moves_saturday_labels_to_monday(tmp_path: Path) -> None:
    """土曜の日付で付いた週足を、次の月曜始まりの週として読む。"""
    root = tmp_path / "data" / bi.LONG_CACHE / "weekly"
    root.mkdir(parents=True)
    pd.DataFrame(
        {
            "open": [1.0, 1.0],
            "high": [1.0, 1.0],
            "low": [1.0, 1.0],
            "close": [1.0, 1.0],
            "volume": [1.0, 1.0],
        },
        index=pd.Index(["2026-11-28", "2026-12-05"], name="date"),
    ).to_csv(root / "X.csv")
    got = bi.load_weekly(tmp_path, "X")
    assert list(got.index) == [pd.Timestamp("2026-11-30"), pd.Timestamp("2026-12-07")]


def test_daily_shuffle_permutes_within_each_day_and_market() -> None:
    """日ごとの入れ替えは、同じ (日, 市場) の値の集まりを保ったまま並びだけを変える。"""
    rng = np.random.default_rng(0)
    panel = pd.DataFrame(
        {
            "date": np.repeat(pd.bdate_range("2020-01-01", periods=30), 6),
            "market": np.tile(["jp", "jp", "jp", "us", "us", "us"], 30),
            "symbol": np.tile(list("ABCDEF"), 30),
            "x": rng.normal(size=180),
        }
    )
    out = bi.shuffled(panel, "x", np.random.default_rng(1), persistent=False)
    for _, idx in panel.groupby(["date", "market"]).groups.items():
        assert sorted(out.loc[idx]) == sorted(panel.loc[idx, "x"])
    assert not np.allclose(out, panel["x"])


def test_ema200_readings_are_missing_until_the_minimum_bars() -> None:
    """EMA200 を使う読みは、収束に要る本数に満たない行で欠ける。ほかの読みは残る。"""
    daily = _bars(450)
    r = bi.readings(bi.indicator_frame(daily), daily["volume"], ema200_min=400)
    short = r["bars"] < 400
    assert r.loc[short, "close_ema200"].isna().all()
    assert r.loc[r["bars"] >= 400, "close_ema200"].notna().all()
    assert not r.loc[short, "bull_stack"].fillna(False).astype(bool).any()
    assert r.loc[short & r["bars"].notna(), "close_ema20"].notna().all()


def test_kappa_is_one_on_agreement_and_zero_on_independent_labels() -> None:
    """κ は完全一致で 1、評価を無関係に並べ替えるとほぼ 0 になる。"""
    rng = np.random.default_rng(0)
    a = pd.Series(rng.choice(["good", "warn", "bad"], 3000))
    assert bi.kappa(a, a)[0] == pytest.approx(1.0)
    k, n = bi.kappa(a, pd.Series(rng.permutation(a.to_numpy())))
    assert n == 3000
    assert abs(k) < 0.05
