# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Slack Incoming Webhook の代わりに POST を受けて記録するローカルの受け口。

notify.py の送信経路を、Slack へ出さずに本番と同じ urllib の POST で確かめるために使う。
受けた本文は 1 行 1 件の JSON Lines で記録し、Slack と同じく 200 と "ok" を返す。

    uv run scripts/webhook_sink.py --out <evidence>/webhook-requests.jsonl

--port を省くと空いているポートを OS に選ばせる。起動できたら標準出力に
`READY http://127.0.0.1:<port>/hook` を出す。
127.0.0.1 だけで待ち受け、外部からは届かない。
"""

import argparse
import json
import pathlib
from http.server import BaseHTTPRequestHandler, HTTPServer


def make_handler(out: pathlib.Path) -> type[BaseHTTPRequestHandler]:
    """記録先を閉じ込めたリクエストハンドラのクラスを作る。

    Args:
        out: 受けた POST を追記する JSON Lines ファイル。

    Returns:
        HTTPServer に渡すハンドラのクラス。
    """

    class Handler(BaseHTTPRequestHandler):
        """POST の本文を記録し、Slack と同じ 200 "ok" を返す。"""

        def do_POST(self) -> None:  # noqa: N802 http.server の命名規約に従う
            """受けた本文を path とともに 1 行追記する。"""
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = None
            record = {"path": self.path, "json": parsed, "raw": None if parsed else body}
            with out.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            """既定の標準エラーへのアクセスログを止める (記録はファイルが正)。"""

    return Handler


def main() -> None:
    """引数のポートで待ち受け、終了されるまで POST を記録する。"""
    ap = argparse.ArgumentParser(description="Webhook の POST を記録するローカルの受け口")
    ap.add_argument("--port", type=int, default=0, help="待ち受けポート (既定: 空きを自動で選ぶ)")
    ap.add_argument("--out", required=True, help="記録先の JSON Lines")
    args = ap.parse_args()
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.touch()
    server = HTTPServer(("127.0.0.1", args.port), make_handler(out))
    port = server.server_address[1]
    print(f"READY http://127.0.0.1:{port}/hook", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
