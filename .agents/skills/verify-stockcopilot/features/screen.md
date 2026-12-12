# 候補スクリーニング

利用者は `screen.py` を実行し、探索ユニバースとウォッチリストのうち、直近の確定足で値動きかレンジ突破の事象が起きた銘柄を候補として受け取る。買い判断はせず、採否は `analyze.py` の分析に回す。保有銘柄は既定で母集団から外れる。

## Sub-features

- `screen-text` は母集団の件数・市場ごとの確定足の状態・候補の一覧を出す
- `screen-json` は `--json` で `bars`・`bar_status`・`screen`・`candidates` などを出す。保有とウォッチリストの銘柄は件数だけ
- `screen-market` は `--market jp|us` で対象市場を絞る
- `screen-earnings` は `--earnings` で候補に決算注記を付ける
- `screen-bar-status` は `reports/latest.json` の前回確定足と比べて、市場ごとに `initial` / `updated` / `unchanged` / `unavailable` を決める

## How to get to it (user POV)

- `uv run screen.py` (日本株と米国株の全ユニバース)
- `uv run screen.py --market jp`、`uv run screen.py --earnings`、`uv run screen.py --json`
- `stock-screen` / `stock-brief` スキルの手順の中で同じコマンドが呼ばれる

## Driving it with verify.sh

Preconditions:

- `verify.sh doctor "$R" --network` が `ng` を出していない (Yahoo Finance に届く)
- `E="$R/evidence/screen"; mkdir -p "$E"`
- `$WT/reports/latest.json` が無い (前回結果なし)

- **日本株を絞り込む。** `cd "$WT" && { echo '$ uv run screen.py --market jp'; uv run screen.py --market jp; echo "exit=$?"; } > "$E/screen-jp.transcript.txt" 2>&1`。
  `母集団 <N> 銘柄 (market=jp) / 取得失敗 <M> 件` と `JP <日付> (initial)` が出て、`exit=0`。
- **JSON を受け取る。** `cd "$WT" && uv run screen.py --market jp --json > "$E/screen-jp.json" 2> "$E/screen-jp.stderr.txt"`。
  JSON として読め、`bar_status.jp.status` が `initial`、`screen.jp.evaluated` が 1 以上。
- **前回比較を確かめる。** 直前の `screen-jp.json` の `bars.jp` と `bars.us` の日付を手で差し込み、`mkdir -p "$WT/reports" && printf '{"bars": {"jp": "%s", "us": "%s"}}\n' <bars.jp> <bars.us> > "$WT/reports/latest.json"` を置いて同じコマンドを再実行し、
  `bar_status.jp.status` が `unchanged` になることを `$E/screen-jp-rerun.json` に残す。

## Gotchas

- 母集団の保有除外は `~/AgentProjects/Investment/output` の実保有を読む。出力には件数しか出ないが、証拠は `reports/verify/` の外へ持ち出さない
- worktree には `config/watchlist.py` が無いので、ウォッチリストは空として動く。ウォッチリスト層の振る舞いを確かめるときは `config/watchlist.example.py` を `$WT/config/watchlist.py` へ写し、利用者のウォッチリストは写さない
- 候補が 0 件の日もある。候補の有無ではなく、確定足の状態・評価件数・取得失敗件数で判定する
- `reports/latest.json` は `screen.py` の置き場所を基準に読む。利用者のチェックアウトで動かすと利用者の前回結果と比べてしまう
- `--earnings` は `$WT/data/earnings_seen.json` に書く。cleanup の前に証拠へ写す
