# Slack 通知

利用者は中間表現 JSON を `notify.py` に渡し、夕方ブリーフの要約を Slack の Incoming Webhook へ投稿する。資金が動く判断 (買い / 積増し / 売却) がある日だけ本人へのメンションが付き、`--dry-run` では送らずに本文だけを確かめられる。

## Sub-features

- `notify-dry-run` は送信せずに `mention=yes|no` と本文を出す
- `notify-send` は Webhook へ JSON (`text` と `blocks`) を POST し、`sent (メンションあり|なし)` を出す
- `notify-mention` は資金が動く判断がある日だけ本文の先頭に `<@SLACK_USER_ID>` を付ける
- `notify-skip` は `SLACK_WEBHOOK_URL` が無いとき落ちずに `skip:` を出す

## How to get to it (user POV)

- `uv run notify.py <中間表現.json> --dry-run` を実行する
- `.env` か環境変数に `SLACK_WEBHOOK_URL` と `SLACK_USER_ID` を置いて `uv run notify.py <中間表現.json>` を実行する
- `stock-brief` スキルの手順の中で同じコマンドが呼ばれる

## Driving it with verify.sh

Preconditions:

- `verify.sh sink-start "$R"` が `READY url=…` を出し、`verify.sh doctor "$R"` が受け口を `ok` と出す
- `S="$ROOT/.agents/skills/verify-stockcopilot"; E="$R/evidence/slack-notify"; mkdir -p "$E"`
- `cp "$S/assets/evening-fixture.json" "$E/2026-08-20_evening.json"`
- `export SLACK_WEBHOOK_URL="$(cat "$R/sink.url")" SLACK_USER_ID=UVERIFY0001`

- **dry-run が送らないことを確かめる。** `before=$(wc -l < "$R/evidence/webhook-requests.jsonl")`、
  `cd "$WT" && uv run notify.py "$E/2026-08-20_evening.json" --dry-run > "$E/dry-run.transcript.txt" 2>&1; echo "exit=$?" >> "$E/dry-run.transcript.txt"`、
  `after=$(wc -l < "$R/evidence/webhook-requests.jsonl")`。`[Slack] dry-run: mention=yes` と `<@UVERIFY0001>` が出て、`before` と `after` が等しい。
- **送信する。** `cd "$WT" && uv run notify.py "$E/2026-08-20_evening.json" > "$E/send.transcript.txt" 2>&1; echo "exit=$?" >> "$E/send.transcript.txt"`。
  `[Slack] sent (メンションあり)` と `exit=0` が出る。
- **届いた本文を確かめる。** `tail -1 "$R/evidence/webhook-requests.jsonl"` の `json.text` が `<@UVERIFY0001>` で始まり、
  `資金が動く判断 2 件` を含み、`json.blocks` が配列である。行数は送信前より 1 増えている。
- **未設定で落ちない。** `cd "$WT" && env -u SLACK_WEBHOOK_URL uv run notify.py "$E/2026-08-20_evening.json"` が
  `[Slack] skip: SLACK_WEBHOOK_URL 未設定` を出して終了コード 0。受け口の行数は増えない。

## Gotchas

- `notify.py` は環境変数を `.env` より優先する。利用者のシェルに本物の `SLACK_WEBHOOK_URL` が入っていると、受け口ではなく本物の Slack に届く。`export` で受け口の URL を必ず上書きしてから送る
- worktree に `.env` は写らない。`.env` を手で写すと本物の Webhook に向く
- 送信の失敗は終了コード 0 のまま `fail: …` を出す (通知の失敗でブリーフを落とさない設計)。終了コードではなく `[Slack]` の行と受け口の記録で判定する
- HTTP(S) プロキシを強制する環境では、`127.0.0.1` が `NO_PROXY` に入っていないと受け口に届かない
