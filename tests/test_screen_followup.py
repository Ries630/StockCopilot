"""screen_followup.py (通過条件の事後検証) のテスト (ネットワークアクセスなし)。

事後検証は判定日より後の足を判定に使うと、通過群のリターンが未来を見た値になり、
比較そのものが意味を失う (ADR-0005)。そのため先読みが無いことを固定する。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import screen
import screen_followup


def _random_walk(bars: int = 80, seed: int = 0) -> pd.DataFrame:
    """事象がときどき起きる程度に揺れる合成日足。"""
    rng = np.random.default_rng(seed)
    closes = 100 * np.cumprod(1 + rng.normal(0, 0.02, bars))
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "volume": np.full(bars, 1e7),
        },
        index=pd.date_range("2026-01-01", periods=bars, freq="B"),
    )


def test_judgement_at_t_ignores_bars_after_t() -> None:
    """t より後の足を削っても、t を起点にした判定は変わらない。"""
    df = _random_walk()
    full = [o.passed for o in screen_followup.observe(df, "TEST", "us", 0.5, 0.1)]
    assert any(full) and not all(full)  # 通過と非通過の両方が出る閾値で確かめる
    for t in range(screen.BARS_FOR_JUDGE - 1, len(df)):
        truncated = list(screen_followup.observe(df.iloc[: t + 1], "TEST", "us", 0.5, 0.1))
        assert truncated[-1].passed == full[t + 1 - screen.BARS_FOR_JUDGE]


def test_observe_judges_like_screen() -> None:
    """各起点の判定は、直近 BARS_FOR_JUDGE 本を screen.judge にかけた結果と一致する。"""
    df = _random_walk()
    observed = list(screen_followup.observe(df, "TEST", "us", 0.5, 0.1))
    for i, obs in enumerate(observed):
        t = screen.BARS_FOR_JUDGE - 1 + i
        outcome = screen.judge(
            df.iloc[t + 1 - screen.BARS_FOR_JUDGE : t + 1],
            "TEST",
            "us",
            apply_floor=True,
            min_move_in_atr=0.5,
            min_break_in_atr=0.1,
        )
        assert obs.passed == (outcome.candidate is not None)


def test_forward_returns_use_close_after_horizon() -> None:
    """リターンは起点の終値から h 営業日後の終値まで。足が足りない先は持たない。"""
    df = _random_walk()
    observed = list(screen_followup.observe(df, "TEST", "us", 0.5, 0.1))
    first_t = screen.BARS_FOR_JUDGE - 1
    closes = df["close"].to_numpy()
    assert observed[0].returns[5] == pytest.approx(closes[first_t + 5] / closes[first_t] - 1)
    assert observed[0].returns[20] == pytest.approx(closes[first_t + 20] / closes[first_t] - 1)
    assert 20 not in observed[-1].returns and 5 not in observed[-1].returns


def test_threshold_arguments_change_pass_count() -> None:
    """閾値を上げると通過は減り、ベースラインの件数は変わらない。"""
    df = _random_walk()
    loose = screen_followup.compare(list(screen_followup.observe(df, "TEST", "us", 0.5, 0.1)))
    strict = screen_followup.compare(list(screen_followup.observe(df, "TEST", "us", 99.0, 99.0)))
    assert strict[5]["passed"]["count"] == 0 < loose[5]["passed"]["count"]
    assert strict[5]["baseline"]["count"] == loose[5]["baseline"]["count"]


def test_illiquid_days_are_baseline_but_not_passed() -> None:
    """流動性フロア未満の日は通過しないが、ベースラインには入る。"""
    df = _random_walk().assign(volume=1.0)
    result = screen_followup.compare(list(screen_followup.observe(df, "TEST", "us", 0.0, 0.0)))
    assert result[5]["passed"]["count"] == 0
    assert result[5]["baseline"]["count"] > 0


def test_summarize_reports_mean_median_win_rate_and_count() -> None:
    """平均・中央値・勝率 (正の割合)・件数を出し、空なら件数 0 で統計を持たない。"""
    assert screen_followup.summarize([0.1, -0.2, 0.3, 0.0]) == {
        "mean": pytest.approx(0.05),
        "median": pytest.approx(0.05),
        "win_rate": 0.5,
        "count": 4,
    }
    assert screen_followup.summarize([]) == {
        "mean": None,
        "median": None,
        "win_rate": None,
        "count": 0,
    }


def test_observation_keeps_ticker_and_bar_date() -> None:
    """観測は銘柄と起点日を持ち、詳細表示には通過した観測だけが並ぶ。"""
    df = _random_walk()
    observed = list(screen_followup.observe(df, "TEST", "us", 0.5, 0.1))
    first_t = screen.BARS_FOR_JUDGE - 1
    assert observed[0].ticker == "TEST"
    assert observed[0].date == df.index[first_t].date().isoformat()
    rows = screen_followup.format_details(observed)
    assert len(rows) - 1 == sum(o.passed for o in observed)
    passed_dates = [o.date for o in observed if o.passed]
    assert all(row.split()[1] == d for row, d in zip(rows[1:], passed_dates, strict=True))


def test_main_continues_after_fetch_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """1 銘柄の取得で例外が出ても、残りの銘柄を検証して失敗を出力に残す。"""
    df = _random_walk()

    def fake_fetch(ticker: str, **_: object) -> pd.DataFrame:
        if ticker == "BAD":
            raise ConnectionError("timeout")
        return df

    monkeypatch.setattr(screen_followup, "UNIVERSE_JP", [])
    monkeypatch.setattr(screen_followup, "UNIVERSE_US", ["BAD", "GOOD"])
    monkeypatch.setattr(screen_followup, "fetch_ohlcv", fake_fetch)
    monkeypatch.setattr("sys.argv", ["screen_followup.py", "--market", "us"])
    screen_followup.main()
    out = capsys.readouterr().out
    assert "現在の探索ユニバース 1 銘柄" in out
    assert "取得できず: BAD (timeout)" in out
