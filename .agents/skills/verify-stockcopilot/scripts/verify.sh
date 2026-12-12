#!/usr/bin/env bash
# StockCopilot の検証用インスタンス (使い捨ての git worktree) を管理する。
#
#   verify.sh launch               作業ツリーの現状を worktree に写し、依存を解決する
#   verify.sh doctor RUN [--network] 駆動してよいかを読み取りだけで診断する
#   verify.sh sink-start RUN       Slack Webhook の代わりのローカル受け口を起動する
#   verify.sh sink-stop RUN        受け口を止める (launch したプロセスだけ)
#   verify.sh cleanup RUN          受け口と worktree を消す。証拠 (RUN/evidence) は残す
#
# RUN は launch が出す `reports/verify/<id>` のパス。reports/ は .gitignore 済み。
# macOS 標準の bash 3.2 でも動くよう、連想配列などの bash 4 機能は使わない。
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ROOT="$(git -C "$SKILL_DIR" rev-parse --show-toplevel)"

die() { echo "error: $*" >&2; exit 2; }

# run.env を読み、RUN の変数を読み込む
load_run() {
  RUN="${1:-}"
  [ -n "$RUN" ] || die "RUN (reports/verify/<id>) を指定すること"
  RUN="$(cd "$RUN" 2>/dev/null && pwd)" || die "RUN が無い: $1"
  [ -f "$RUN/run.env" ] || die "$RUN/run.env が無い (launch の出力か確かめること)"
  # shellcheck disable=SC1091
  . "$RUN/run.env"
}

cmd_launch() {
  local id run snap commit dirty tmp wt
  id="$(date +%Y%m%d-%H%M%S)-$$"
  run="$ROOT/reports/verify/$id"
  mkdir -p "$run/evidence"
  # 未コミットの変更を含めて検証するため、追跡ファイルの作業ツリーを stash コミットに固める
  snap="$(git -C "$ROOT" stash create)"
  if [ -n "$snap" ]; then commit="$snap"; dirty=yes; else commit="$(git -C "$ROOT" rev-parse HEAD)"; dirty=no; fi
  # macOS の TMPDIR は /var (→ /private/var の symlink) 配下で末尾に / が付く。
  # git worktree list は実パスを返すので、doctor の照合が一致するよう実パスにそろえる
  tmp="$(cd "$(mktemp -d "${TMPDIR:-/tmp}/stockcopilot-verify.XXXXXX")" && pwd -P)"
  wt="$tmp/wt"
  git -C "$ROOT" worktree add --detach --quiet "$wt" "$commit"
  # 追跡前の新規ファイル (ignore 対象を除く) も写す。.env・watchlist・journal は ignore 済みなので写らない
  (cd "$ROOT" && git ls-files --others --exclude-standard -z | tar --null -T - -cf -) | (cd "$wt" && tar -xf -)
  if [ "$(cd "$ROOT" && git ls-files --others --exclude-standard | wc -l | tr -d ' ')" != "0" ]; then dirty=yes; fi
  cat > "$run/run.env" <<EOF
ROOT='$ROOT'
WT='$wt'
TMP='$tmp'
WT_COMMIT='$commit'
SOURCE_HEAD='$(git -C "$ROOT" rev-parse HEAD)'
DIRTY='$dirty'
CREATED='$(date '+%Y-%m-%dT%H:%M:%S%z')'
EOF
  # 依存の解決と import まで済ませる。--help が通れば各スクリプトはすぐ使える
  for s in report.py notify.py finalize_report.py analyze.py screen.py; do
    (cd "$wt" && uv run "$s" --help) >> "$run/launch.log" 2>&1 || die "$s の起動に失敗 ($run/launch.log)"
  done
  echo "READY run=$run wt=$wt commit=$commit dirty=$dirty"
}

cmd_doctor() {
  load_run "${1:-}"
  local network="${2:-}" ng=0 head
  ok() { echo "ok: $*"; }
  bad() { echo "ng: $*"; ng=1; }
  command -v uv > /dev/null && ok "uv $(uv --version | awk '{print $2}')" || bad "uv が無い"
  if [ -n "${CLEANED:-}" ]; then bad "この RUN は cleanup 済み ($CLEANED)。launch し直すこと"; fi
  if git -C "$ROOT" worktree list --porcelain | grep -qx "worktree $WT"; then ok "worktree $WT"; else bad "worktree が登録されていない: $WT"; fi
  head="$(git -C "$WT" rev-parse HEAD 2>/dev/null || echo none)"
  [ "$head" = "$WT_COMMIT" ] && ok "commit $WT_COMMIT (dirty=$DIRTY)" || bad "HEAD $head が launch 時の $WT_COMMIT と違う"
  local f
  for f in .env config/watchlist.py journal/journal.md; do
    [ -e "$WT/$f" ] && bad "$f が worktree にある (個人データを証拠に混ぜない)" || ok "$f なし"
  done
  if [ -f "$RUN/sink.pid" ]; then
    local pid; pid="$(cat "$RUN/sink.pid")"
    if kill -0 "$pid" 2>/dev/null && ps -p "$pid" -o command= | grep -q webhook_sink.py; then
      ok "受け口 pid=$pid $(cat "$RUN/sink.url")"
    else
      bad "受け口 pid=$pid が生きていない"
    fi
  else
    ok "受け口は未起動"
  fi
  if [ "$network" = "--network" ]; then
    # 株価を 1 本読むだけ。lib/datasource.py は書き込みをしない
    if (cd "$WT" && uv run lib/datasource.py --ticker AAPL --limit 1) > "$RUN/doctor-network.log" 2>&1; then
      ok "Yahoo Finance に届く"
    else
      bad "Yahoo Finance に届かない ($RUN/doctor-network.log)。screen.py / analyze.py は駆動できない"
    fi
  fi
  return "$ng"
}

cmd_sink_start() {
  load_run "${1:-}"
  [ ! -f "$RUN/sink.pid" ] || die "受け口は起動済み (pid $(cat "$RUN/sink.pid"))"
  nohup uv run "$SKILL_DIR/scripts/webhook_sink.py" --out "$RUN/evidence/webhook-requests.jsonl" \
    > "$RUN/sink.log" 2>&1 &
  echo $! > "$RUN/sink.pid"
  local i
  for i in $(seq 1 60); do
    if grep -q '^READY ' "$RUN/sink.log"; then
      grep '^READY ' "$RUN/sink.log" | awk '{print $2}' > "$RUN/sink.url"
      echo "READY url=$(cat "$RUN/sink.url") pid=$(cat "$RUN/sink.pid")"
      return 0
    fi
    sleep 0.5
  done
  die "受け口が 30 秒で READY にならない ($RUN/sink.log)"
}

cmd_sink_stop() {
  load_run "${1:-}"
  [ -f "$RUN/sink.pid" ] || { echo "受け口は起動していない"; return 0; }
  local pid; pid="$(cat "$RUN/sink.pid")"
  # uv run は子の python を起動するので、記録した pid の子も止める (名前では殺さない)
  if kill -0 "$pid" 2>/dev/null; then
    pkill -P "$pid" 2>/dev/null || true
    kill "$pid" 2>/dev/null || true
  fi
  rm -f "$RUN/sink.pid"
  echo "stopped sink pid=$pid"
}

cmd_cleanup() {
  load_run "${1:-}"
  cmd_sink_stop "$RUN"
  if [ -d "$WT" ]; then git -C "$ROOT" worktree remove --force "$WT"; fi
  git -C "$ROOT" worktree prune
  case "$TMP" in
    */stockcopilot-verify.*) rm -rf "$TMP" ;;
    *) echo "warn: 想定外の TMP=$TMP は消さない" >&2 ;;
  esac
  echo "CLEANED='$(date '+%Y-%m-%dT%H:%M:%S%z')'" >> "$RUN/run.env"
  echo "証拠は残っている: $RUN/evidence"
  ls -la "$RUN/evidence"
}

case "${1:-}" in
  launch) cmd_launch ;;
  doctor) shift; cmd_doctor "$@" ;;
  sink-start) shift; cmd_sink_start "$@" ;;
  sink-stop) shift; cmd_sink_stop "$@" ;;
  cleanup) shift; cmd_cleanup "$@" ;;
  *) sed -n '2,11p' "$0"; exit 2 ;;
esac
