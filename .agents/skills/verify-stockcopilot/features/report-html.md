# HTML レポート

利用者は夕方ブリーフの中間表現 JSON を `report.py` に渡し、ブラウザで開ける自己完結の HTML レポートを受け取る。同時に、次回のシリーズ分析の起点になる `latest.json` が入力と同じフォルダで更新される。

## Sub-features

- `report-render` は中間表現から HTML を書く (既定の出力先は入力と同じ場所の `.html`)
- `report-hero` は冒頭に資金が動く判断の件数と銘柄を出す。無い日は「今回更新分に資金が動く判断なし」
- `report-glossary` は用語ボタンのクリックで説明のポップオーバーを開く
- `report-latest` は入力の日付が既存の `latest.json` 以上なら `latest.json` を入力の写しで置き換える。`--no-latest` で止められる
- `report-contract` は契約違反の入力で止まり、HTML も `latest.json` も書かない

## How to get to it (user POV)

- `uv run report.py <中間表現.json>` を実行する
- 出力先を変えるときは `uv run report.py <中間表現.json> -o <出力.html>`
- `stock-brief` スキルの手順の中で同じコマンドが呼ばれる

## Driving it with verify.sh

Preconditions:

- `verify.sh doctor "$R"` が `ng` を出していない
- `S="$ROOT/.agents/skills/verify-stockcopilot"; E="$R/evidence/report-html"; mkdir -p "$E"`
- `$E` に `latest.json` が無い

- **入力を置く。** 同梱の架空データを写す。`cp "$S/assets/evening-fixture.json" "$E/2026-08-20_evening.json"`。
- **レポートを作る。** `cd "$WT" && { echo "\$ uv run report.py $E/2026-08-20_evening.json"; uv run report.py "$E/2026-08-20_evening.json"; echo "exit=$?"; } 2>&1 | tee "$E/report.transcript.txt"`。
  `[report] …/2026-08-20_evening.html` と `[report] …/latest.json (次回のシリーズ分析の起点)` が出て、`exit=0`。
- **副作用を確かめる。** `cmp "$E/2026-08-20_evening.json" "$E/latest.json" && echo latest-same`。`latest-same` が出る。
- **自己完結を確かめる。** `grep -cE 'src="http|href="http' "$E/2026-08-20_evening.html"` が `0` を出す (一致 0 件なので grep の終了コードは 1 で正常)。
- **画面を撮る。** `node "$S/scripts/screenshot.mjs" "$E/2026-08-20_evening.html" "$E"`。
  `report-dom.json` が `"hero": "資金が動く判断 2 件"`、`"popover": "g-… open=true"`、`"errors": []` を持ち、`report-full.png` と `report-popover.png` ができる。
- **契約違反で止まる。** `sed 's/"verdict": "積増し"/"verdict": "様子見"/' "$E/2026-08-20_evening.json" > "$E/broken/2026-08-21_evening.json"` (先に `mkdir -p "$E/broken"`) を入力に `uv run report.py` を実行する。終了コードが 0 以外で、`$E/broken/` に `.html` と `latest.json` が無い。

## Gotchas

- 入力と同じフォルダの `latest.json` を更新する。利用者の `reports/` にある JSON を入力にすると、利用者の `reports/latest.json` を書き換えてしまう。入力は必ず `$R/evidence/` に写してから渡す
- `latest.json` は日付が古い入力では更新されない (`… はより新しいため更新しない`)。同じ `$E` で日付の古い入力を続けて流すと `report-latest` を確かめられない
- `report-dom.json` の `hero` だけでは不十分。HTML 本体とスクリーンショットも残す
- Playwright が無い環境では `screenshot.mjs` が終了コード 3 で終わる。そのときは画面の検証を未検証として報告し、HTML の grep で代えた範囲を書く
