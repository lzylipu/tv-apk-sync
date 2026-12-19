#!/usr/bin/env python3
"""GitHub 请求/下载中途被掐断（IncompleteRead）时的重试测试。

跑法：python3 -m unittest tests.network_retry
"""
import http.client
import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="tvtest-"))
os.environ["DATA_DIR"] = str(_TMP)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app  # noqa: E402


_ORIG_HTTP_JSON = app.http_json
_ORIG_DOWNLOAD = app.download
_ORIG_SLEEP = app.time.sleep


class _TruncatingServer:
    """前 truncate_first 次请求只发一半 body 就断开，之后正常返回。"""

    def __init__(self, body, truncate_first):
        self.body = body
        self.truncate_first = truncate_first
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                self.send_response(200)
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                if outer.hits <= outer.truncate_first:
                    self.wfile.write(outer.body[:1000])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.wfile.write(outer.body)

            def log_message(self, *args):
                pass

        self.server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class HttpRetryTests(unittest.TestCase):
    def setUp(self):
        # 其它测试模块会直接改 app.http_json/app.download 且不还原，这里每次重置回真实现
        app.http_json = _ORIG_HTTP_JSON
        app.download = _ORIG_DOWNLOAD
        app.time.sleep = lambda *_: None

    def tearDown(self):
        app.time.sleep = _ORIG_SLEEP
        app.http_json = _ORIG_HTTP_JSON
        app.download = _ORIG_DOWNLOAD

    def test_json_retries_after_truncation(self):
        body = json.dumps({"ok": True, "pad": "x" * 4000}).encode()
        with _TruncatingServer(body, truncate_first=1) as srv:
            out = app.http_json(f"http://127.0.0.1:{srv.port}/releases")
            self.assertEqual(srv.hits, 2)
            self.assertTrue(out["ok"])

    def test_json_gives_human_error_after_all_attempts(self):
        body = json.dumps({"ok": True, "pad": "x" * 4000}).encode()
        with _TruncatingServer(body, truncate_first=99) as srv:
            with self.assertRaises(http.client.IncompleteRead) as ctx:
                app.http_json(f"http://127.0.0.1:{srv.port}/releases", attempts=3)
            self.assertEqual(srv.hits, 3)
            self.assertIn("中断", app.readable_error(ctx.exception))

    def test_download_retries_after_truncation(self):
        body = b"PK\x03\x04" + b"a" * 4000
        dest = _TMP / "apk" / "app.apk"
        with _TruncatingServer(body, truncate_first=1) as srv:
            app.download(f"http://127.0.0.1:{srv.port}/app.apk", dest)
            self.assertEqual(srv.hits, 2)
            self.assertEqual(dest.read_bytes(), body)
            self.assertFalse(dest.with_name(dest.name + ".part").exists())


if __name__ == "__main__":
    unittest.main()
