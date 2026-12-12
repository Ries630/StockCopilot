---
name: verify-stockcopilot
description: StockCopilot の CLI (screen.py / analyze.py / finalize_report.py / report.py / notify.py) を使い捨ての git worktree で実際に動かし、変更が利用者の経路で動くことを証拠つきで確かめる。テストだけでなく実物で動作を示すとき、PR の前後で出力・HTML・Slack 本文を確認するときに使う。
---

# StockCopilot の動作検証

StockCopilot の利用面は `uv run <script>.py` で叩く CLI だけで、常駐するサーバーは無い。
検証では作業ツリーの現状を使い捨ての git worktree に写して、そこで各スクリプトを動かす。
worktree へ写すのは、スクリプトが自分の置き場所を基準に読み書きするファイル
(`data/earnings_seen.json`・`reports/latest.json`・`journal/journal.md`) を、利用者の実データから切り離すためである。

機能ごとの手順は [`features/README.md`](features/README.md) を正とする。この文書は起動・診断・証拠・後始末の共通部分だけを書く。

## 守ること

- **証拠は `reports/verify/<id>/evidence/` にだけ置く。** `reports/` は `.gitignore` 済み。
  証拠の中身 (銘柄・判断・Slack 本文) を Issue・PR・コミットに貼らない
  ([ADR-0008](../../../docs/adr/0008-no-holdings-in-repo.md))。PR には「どの機能をどの手順で確かめ、何が観測できたか」を書く
- **ティッカーは引数で明示する。** `analyze.py` を引数なしで動かすと、実際の保有
  (`~/AgentProjects/Investment/output` + ジャーナル) を読みにいく。検証は公開の銘柄 (`7203`・`AAPL` など) か同梱の架空データで行う
- **Slack へは送らない。** 送信経路は同梱のローカル受け口で受ける。`.env` は worktree に写らない
- **利用者が自分で動かしている `reports/latest.json`・`data/` を触らない。** 検証はすべて worktree と RUN の中で完結させる

## 起動 (launch)

リポジトリのルートで実行する。

```bash
V=.agents/skills/verify-stockcopilot/scripts/verify.sh
$V launch
# → READY run=<ROOT>/reports/verify/<id> wt=<TMPDIR>/stockcopilot-verify.XXXX/wt commit=<sha> dirty=yes|no
```

- 追跡ファイルの未コミット変更は `git stash create` のコミットとして、新規ファイル (ignore 対象を除く) はそのまま worktree に写る。
  `.env`・`config/watchlist.py`・`journal/journal.md`・`reports/`・`data/` は写らない
- 5 本のスクリプトを `uv run <script> --help` で起動し、依存の解決と import まで済ませる。
  `READY` の行が出たら使える。失敗したら `RUN/launch.log` を読む
- 以降のコマンドは worktree の中で動かす。`RUN` と `WT` は `RUN/run.env` から読める:

```bash
R=<READY が出した run のパス>; . "$R/run.env"   # ROOT, WT, WT_COMMIT, DIRTY が入る
```

複数の RUN を同時に立ててよい。worktree・証拠・受け口のポートは RUN ごとに別になる。

## 診断 (doctor)

様子がおかしいとき、また駆動を始める前に必ず 1 回実行する。読み取りだけで、何も書き換えない。

```bash
$V doctor "$R"            # worktree・commit・個人データの混入・受け口
$V doctor "$R" --network  # 上に加え、Yahoo Finance に届くか (screen.py / analyze.py の前提)
```

`ng:` の行が 1 つでもあれば終了コード 1。`ng` のまま駆動しない。
Yahoo Finance に届かない環境 (許可リストつきのクラウドコンテナなど) では、
`screen.py` / `analyze.py` の機能は「未検証 (ネットワーク不可)」と報告し、オフラインで動く機能だけを確かめる。

## 駆動 (drive)

[`features/README.md`](features/README.md) から確かめる機能を選び、その手順どおりに動かす。各機能の手順は、
利用者と同じコマンド (`uv run report.py …` など) を worktree の中で叩き、出力を RUN の証拠フォルダへ書かせる。

Slack 送信を確かめる機能では、先にローカル受け口を起動する:

```bash
$V sink-start "$R"   # → READY url=http://127.0.0.1:<port>/hook pid=<pid>
# 受けた POST は $R/evidence/webhook-requests.jsonl に 1 行 1 件で記録される
```

## 証拠 (evidence)

機能ごとに `$R/evidence/<機能 ID>/` を作り、次を残す。

- 実行したコマンドと標準出力・標準エラー・終了コード (`<名前>.transcript.txt`)
- スクリプトが書いたファイルそのもの (HTML・JSON・`latest.json`・`data/earnings_seen.json` の写し)
- HTML は `node scripts/screenshot.mjs <html> <出力先>` でスクリーンショットと DOM の要約 (`report-dom.json`) を撮る。
  Playwright が無い環境では終了コード 3 で終わるので、HTML 本体と grep の結果で代え、その旨を報告する

証拠の基準:

- 利用者の経路 (CLI の引数・入力ファイル・環境変数) だけで動かす。関数を直接呼ぶ、テスト用のヘルパーで状態を作る、といった近道は使わない
- 操作と、その結果の状態を両方残す。最後の出力だけでは足りない
- 画面に出る出力だけでなく副作用も確かめる。`report.py` なら `latest.json` の更新、`notify.py` なら受け口に届いた POST、
  `analyze.py` / `screen.py --earnings` なら `$WT/data/earnings_seen.json`
- モックを使ってよいのは、本番でも境界になっている外部システムだけ。このリポジトリでは Slack Webhook の URL がそれに当たる
  (環境変数 `SLACK_WEBHOOK_URL` を受け口へ向ける)。Yahoo Finance は差し替えない
- `notify.py --dry-run` のような安全側のモードは、名前を信じずに観測で確かめる。dry-run の前後で受け口の記録が増えていないことを数える

## 後始末 (cleanup)

```bash
$V cleanup "$R"
```

記録した pid の受け口だけを止め、worktree と一時フォルダを消し、`run.env` に `CLEANED` を追記する。
**`$R/evidence/` は消さない。** 後始末のあとで `ls "$R/evidence"` を見て、証拠が残っていることを確かめてから報告する。
失敗した試行のあとも必ず cleanup する (worktree と受け口のプロセスが残るため)。

プロセスを名前で止めない。止めるのは、この RUN が起動して pid を記録したものだけである。
古い RUN の証拠を消すのは利用者が頼んだときだけにする (`reports/verify/<id>` ごと消す)。

## 補助スクリプト

| スクリプト | 使い方 |
|---|---|
| `scripts/verify.sh` | `launch` / `doctor RUN [--network]` / `sink-start RUN` / `sink-stop RUN` / `cleanup RUN`。引数なしで使い方を出す |
| `scripts/webhook_sink.py` | Slack Webhook の代わりの受け口。`verify.sh sink-start` が起動する。単体では `uv run scripts/webhook_sink.py --out <jsonl>` |
| `scripts/screenshot.mjs` | `node scripts/screenshot.mjs <report.html> <出力先>`。全面と用語ポップオーバーを開いた状態を撮る |
| `assets/evening-fixture.json` | 契約検証を通る架空の中間表現 (2026-08-20、資金が動く判断 2 件)。実在の保有ではない |
| `assets/evening-us-unchanged.json` | 翌日に US の確定足が更新されなかった想定の今回分 (2026-08-21) |

同梱データの契約が古くなると `report.py` / `notify.py` が契約違反で止まる。そのときは
`tests/test_report.py` の `base_data()` などに合わせて作り直し、機能マップの期待値も直す。
