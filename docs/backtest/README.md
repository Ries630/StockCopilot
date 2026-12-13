# 予測力の検証 (backtest.py)

`screen.py` の通過条件と夕方ブリーフの判断ラベルが、その後の値動きを予測しているかを確かめる。
仮説・指標・合格基準・期間は [事前登録](preregistration.md) に固定してあり、`backtest.py` は
その基準どおりに数値を出すだけで、基準を持たない。

## 手順

運用中のリポジトリ (reports/・journal/・config/watchlist.py を持つもの) を `--repo` で渡す。
取得 (`fetch`) だけがネットワークを使い、残りはキャッシュ `data/backtest/` (追跡対象外) だけで動く。

| コマンド | 使うデータ | 結果 |
|---|---|---|
| `uv run backtest.py fetch --repo <運用中のリポジトリ>` | yfinance | `data/backtest/bars/`・`earnings/` |
| `uv run backtest.py run --repo …` | 開発期間だけ | `data/backtest/out/results.json` |
| `uv run backtest.py checks --repo …` | 開発期間だけ | `out/checks.json` |
| `uv run backtest.py ops --repo …` | 運用期間のレポートとジャーナル | `out/ops.json` |
| `uv run backtest.py holdout --repo …` | ホールドアウト | `out/holdout.json` (2 回目は止まる) |
| `uv run backtest.py forward --repo …` | 2026-12-14 以降のレポート | `out/forward.json` |

`run` は開発期間より後のデータを見ないので、閾値の推奨はホールドアウトと運用期間を見る前に決まる。
`holdout` は評価済みの記録 (`out/holdout.json`) があると止まる。`--again` を付けると再評価し、評価した回数を記録に残す。

`checks` は、事前登録の[区間の点検と多重比較](preregistration.md#区間の点検と多重比較2026-12-13-追加)のうち、
開発期間で済む点検を行う。偽の信号で従来の区間と移動ブロックの区間それぞれの偽陽性率を出し、
開発期間の H1 を両方の区間で出し直して、年ごと・地合いごとに分けて並べる。
`run`・`holdout`・`forward` は、合否を出す前に `checks` を実行し直し、較正で使えると分かった区間の取り方で判定する。
前回の `out/checks.json` は読まないので、母集団や実装を変えたあとも古い較正では判定しない。

## analyze の指標の検証 (backtest_indicators.py)

analyze.py の指標の読み方の予測力は、別の [事前登録](indicators-preregistration.md) に固定して
`backtest_indicators.py` で測る。本番と同じ 600 本の窓で指標を作るため、2000 年からの日足と週足を
別のキャッシュ `data/backtest-long/` (追跡対象外) に取る。

| コマンド | 結果 |
|---|---|
| `uv run backtest_indicators.py fetch --repo <運用中のリポジトリ>` | `data/backtest-long/bars/`・`weekly/` |
| `uv run backtest_indicators.py parity --repo …` | 本番の `compute()` との差 (`out/parity.json`) |
| `uv run backtest_indicators.py calibrate --repo …` | 偽の信号での偽陽性率と効果の回復 (`out/calibrate.json`) |
| `uv run backtest_indicators.py candidates --repo …` | κ と検出できる最小の効果量 (`out/candidates.json`) |
| `uv run backtest_indicators.py measure --repo …` | 事前登録した条件の開発期間の結果 (`out/measure.json`) |

開発期間の結果 (2026-12-13) は [indicators-results.md](indicators-results.md) にある。34 件の条件に合格はなかった。

## フォワード検証

2026-12-14 以降の夕方ブリーフのレポートを、事前登録と同じ基準で答え合わせする。判断の記録は
これまでどおり `reports/YYYY-MM-DD_evening.json` に残り、上限をかける前の全候補は `forward` が
当時の時刻で `screen.py` を再生して作り直すので、新しい記録の仕組みは足していない。
判断ラベルと実約定に加えて、現行の閾値での通過条件の予測力 (H1) と決算警告の捕捉率 (H4) も
同じ期間で出す。

数週間後に次を実行する。

```bash
uv run backtest.py fetch   --repo ~/Repositories/StockCopilot
uv run backtest.py forward --repo ~/Repositories/StockCopilot
```

合否は `forward.json` の `multiple_comparison` で見る。事前登録の 5 検定に Holm 補正をかけた結果で、
`passed` は補正前の結論と補正後の p 値の両方が事前登録の基準を満たした検定だけが true になる。

独立エピソードが 30 件に届かない項目は「判断保留」と出る。届くまでは規則を変える根拠にしない。

## 結果の扱い

キャッシュと結果には保有・ウォッチリストの銘柄が入るので、コミットしない
([ADR-0008](../adr/0008-no-holdings-in-repo.md))。リポジトリに残すのは集計値だけにする。
