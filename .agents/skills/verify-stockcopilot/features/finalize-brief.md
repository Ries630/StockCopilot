# 中間表現の確定

利用者 (実際には `stock-brief` スキル) は、確定足が更新された市場だけを分析した今回の JSON を `finalize_report.py` に渡す。更新されなかった市場の候補と分析は前回の `latest.json` から引き継がれ、更新なしの警告が付いた最終 JSON が書き出される。

## Sub-features

- `finalize-initial` は前回が無いとき、今回分をそのまま契約検証して書き出す
- `finalize-carry` は `unchanged` の市場の候補を前回から引き継ぎ、`warnings` に更新なしの行を足す
- `finalize-previous` は前回の既定を出力先と同じフォルダの `latest.json` とし、`--previous` で差し替えられる

## How to get to it (user POV)

- `uv run finalize_report.py <今回.json> -o <出力.json>` を実行する
- 前回を指定するときは `--previous <前回.json>` を足す

## Driving it with verify.sh

Preconditions:

- `verify.sh doctor "$R"` が `ng` を出していない
- `S="$ROOT/.agents/skills/verify-stockcopilot"; E="$R/evidence/finalize-brief"; mkdir -p "$E"`

- **前回を置く。** 前日の確定済みブリーフを `latest.json` として置く。`cp "$S/assets/evening-fixture.json" "$E/latest.json"`。
- **確定する。** `cd "$WT" && uv run finalize_report.py "$S/assets/evening-us-unchanged.json" -o "$E/2026-08-21_evening.json" > "$E/finalize.transcript.txt" 2>&1; echo "exit=$?" >> "$E/finalize.transcript.txt"`。
  `[finalize] …/2026-08-21_evening.json` と `exit=0` が出る。
- **引き継ぎを確かめる。** 出力の `candidates` に、今回分に無かった US の `AAAA` (買い) と `BBBB` (見送り) がある。
  `warnings` に `US: 確定足は前回から更新なし` で始まる行がある。`grep -c '"AAAA"' "$E/2026-08-21_evening.json"` が 1 以上。
- **レポートまで流す。** `cd "$WT" && uv run report.py "$E/2026-08-21_evening.json"`。HTML が書かれ、`$E/latest.json` が 2026-08-21 の内容に置き換わる。

## Gotchas

- 前回の既定は `-o` の出力先と同じフォルダの `latest.json`。`-o` を利用者の `reports/` に向けると、利用者の前回結果を読み、書き込みも利用者のフォルダに入る
- 同梱の `evening-us-unchanged.json` は `evening-fixture.json` の翌日を前提にしている。片方だけを作り直すと日付と `previous` が合わなくなる
- 引き継いだ候補の判断は前回のもの。資金が動く判断として再びメンションの対象になるかは `slack-notify` 側で別に確かめる
