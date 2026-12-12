# StockCopilot 検証マップ

StockCopilot の利用者から見える機能を、実物で確かめるための正。駆動する前にこの索引を読み、該当する機能のファイルを手順として使う。

## 前提状態

- `verify.sh launch` で作った RUN と worktree を使う。`. "$R/run.env"` で `WT` と `R` を読み込んでおく
- `verify.sh doctor "$R"` が `ng` を出していない。`screen.py` / `analyze.py` の機能は `--network` つきで `ng` が無いこと
- worktree には `.env`・`config/watchlist.py`・`journal/journal.md`・`reports/`・`data/` が無い (ウォッチリスト空・前回結果なし・決算日の記録なしの状態)
- この RUN が起動したもの以外 (利用者の `reports/latest.json`・定期実行中のプロセス) を駆動しない

## 駆動の決まり

- コマンドは `cd "$WT"` してから、書かれたとおりに実行する。入力と出力のパスは `$R/evidence/<機能 ID>/` を指す
- 銘柄は引数で明示する。引数なしの保有モードは使わない (実保有が証拠に入る)
- 同梱データ (`assets/*.json`) は直接書き換えず、`$R/evidence/<機能 ID>/` へ写してから入力にする
- Slack に届く経路は `verify.sh sink-start` の受け口に向ける。本物の Webhook URL を使わない

## 証拠と未検証の報告

- コマンド・標準出力・標準エラー・終了コードを `<名前>.transcript.txt` に残す
- 画面の出力だけでなく、書かれたファイル・受け口に届いた POST などの副作用を残す
- 証拠には機能 ID と使った入口 (コマンド) を添える
- 動かせなかった入口は、試したコマンドと満たせなかった前提 (例: Yahoo Finance に届かない) を書いて「未検証」と報告する。別の入口で確かめたものを、その入口の検証済みとして報告しない

## 機能ファイルの形

各ファイルは H1 と、利用者から見た振る舞いを書いた 1 段落で始め、次の 4 つの H2 をこの順に持つ。

1. `Sub-features`: 短い ID と 1 行の説明
2. `How to get to it (user POV)`: 利用者の入口 (コマンド)
3. `Driving it with verify.sh`: `Preconditions:` で始め、操作・コマンド・観測できる結果を組にした箇条書き
4. `Gotchas`: 検証を無駄にしたり無効にしたりする罠

## 機能

| ID | ファイル | ネットワーク | 内容 |
|---|---|---|---|
| `report-html` | [report-html.md](report-html.md) | 不要 | 中間表現 JSON から HTML レポートと `latest.json` を作る |
| `slack-notify` | [slack-notify.md](slack-notify.md) | 不要 (受け口) | 中間表現 JSON から Slack 本文を作り、Webhook へ投稿する |
| `finalize-brief` | [finalize-brief.md](finalize-brief.md) | 不要 | 市場別の更新状態に従い、前回結果を合流して中間表現を確定する |
| `analyze` | [analyze.md](analyze.md) | Yahoo Finance | 指定銘柄の日足・週足テクニカル分析と決算注記 |
| `screen` | [screen.md](screen.md) | Yahoo Finance | 母集団から事象の起きた銘柄を候補として機械抽出する |

LLM が回す `stock-brief` / `stock-check` / `stock-screen` スキルは、上の機能を束ねる手順であり、このマップの対象外とする。
