# テクニカル分析

利用者は銘柄コードを `analyze.py` に渡し、確定足だけで計算した日足・週足のテクニカル指標と決算注記を受け取る。日本株は 4 桁コードを `.T` 付きに直して取得し、出力には日本語名を併記する。

## Sub-features

- `analyze-text` は銘柄ごとに `########## <ticker> <名前> ##########` で始まる人間向けの分析を出す
- `analyze-json` は `--json` で構造化データだけを出す
- `analyze-earnings` は個別株に決算注記を付け、取得した決算日を `data/earnings_seen.json` に記録する。ETF には付けない。`--no-earnings` で取得を止める
- `analyze-market` は `--market jp|us` で対象市場を絞る

## How to get to it (user POV)

- `uv run analyze.py 7203 AAPL` のように銘柄を引数で渡す
- `uv run analyze.py --json 7203` で JSON を受け取る
- `stock-check` / `stock-screen` スキルの手順の中で同じコマンドが呼ばれる

## Driving it with verify.sh

Preconditions:

- `verify.sh doctor "$R" --network` が `ng` を出していない (Yahoo Finance に届く)
- `E="$R/evidence/analyze"; mkdir -p "$E"`
- `$WT/data/` が無い

- **分析する。** `cd "$WT" && { echo '$ uv run analyze.py 7203 AAPL'; uv run analyze.py 7203 AAPL; echo "exit=$?"; } > "$E/analyze.transcript.txt" 2>&1`。
  `########## 7203 トヨタ自動車 ##########` と `########## AAPL` で始まる見出しが出て、`exit=0`。
- **JSON を受け取る。** `cd "$WT" && uv run analyze.py --json 7203 AAPL > "$E/analyze.json" 2> "$E/analyze-json.stderr.txt"`。
  `analyze.json` が JSON として読め、`holdings` が `null` (引数モードなので保有を読んでいない)、銘柄 2 件を持つ。
- **決算日の記録を確かめる。** `ls "$WT/data/earnings_seen.json" && cp "$WT/data/earnings_seen.json" "$E/"`。
  ファイルがあり、`7203` か `AAPL` の決算日を持つ。cleanup の前に写す (worktree ごと消えるため)。
- **市場で絞る。** `cd "$WT" && uv run analyze.py --market us 7203 AAPL` の見出しが `AAPL` だけになる。

## Gotchas

- 引数なしで動かすと保有モードになり、`~/AgentProjects/Investment/output` と `journal/journal.md` の実保有を読む。検証では使わない
- 結果は実行日と市場の状態で変わる。指標の値ではなく、見出し・確定足の日付・決算注記の有無・終了コードを判定に使う
- 米国株の名前は yfinance の英語名を引く。引けないと見出しは `########## AAPL  ##########` (名前が空) になり、`--json` の `name` は `null`。名前の欠落は日本株 (`NAMES_JP` が正) でだけ不具合として扱う
- 決算日を取れなかった個別株は「不明」の行が出る (ADR-0016)。ETF で行が出ないのは正常
- `data/earnings_seen.json` は worktree の中に書かれる。利用者の `data/` にできていたら、worktree の外で動かしている
