"""Тесты для client.py (все 10 требований задания)."""

import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from client import HttpClient, build_parser, main, split_url


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        if self.path.startswith("/redirect/"):
            status, location = {
                "300": (300, "302"),
                "301": (301, "/echo-headers"),
                "302": (302, "/echo-headers"),
                "303": (303, "/echo-headers"),
                "304": (304, "/echo-headers"),
                "307": (307, "/post"),
                "308": (308, "/post"),
                "loop": (302, "loop"),
                "other-origin": (302, f"http://localhost:{self.server.server_port}/echo-headers"),
            }.get(self.path.removeprefix("/redirect/"), (302, None))
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/echo-headers":
            data = {k.lower(): v for k, v in self.headers.items()}
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/set-cookie":
            self.send_response(200)
            self.send_header("Set-Cookie", "session=xyz123; Path=/")
            self.send_header("Set-Cookie", "theme=dark; Path=/")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        elif self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"hello ", b"chunked ", b"world"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")
        elif self.path == "/slow":
            time.sleep(1.0)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    def do_POST(self):
        body = self._read_body()
        if self.path.startswith("/redirect/"):
            self.do_GET()
            return
        data = {
            "method": self.command,
            "body": body.decode("utf-8", "replace"),
            "headers": {k.lower(): v for k, v in self.headers.items()},
        }
        res = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(res)))
        self.end_headers()
        self.wfile.write(res)


class BaseServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)


class TestHttpClient(BaseServerTest):
    def test_split_url(self):
        scheme, host, port, target, host_header = split_url("http://example.com:8080/path?q=1")
        self.assertEqual(scheme, "http")
        self.assertEqual(host, "example.com")
        self.assertEqual(port, 8080)
        self.assertEqual(target, "/path?q=1")
        self.assertEqual(host_header, "example.com:8080")

    def test_get_request(self):
        client = HttpClient()
        resp = client.send("GET", self.base + "/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.body, b"ok")

    def test_cli_follows_redirect_chain(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main([self.base.removeprefix("http://") + "/redirect/300", "-b", "session=local"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["cookie"], "session=local")

    def test_post_redirect_method_and_body(self):
        client = HttpClient()
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                resp = client.send(
                    "POST", f"{self.base}/redirect/{status}",
                    headers={"Content-Type": "text/plain"}, body=b"payload",
                )
                self.assertEqual(resp.status_code, 200)
                data = json.loads(resp.text)
                if status in (307, 308):
                    self.assertEqual((data["method"], data["body"]), ("POST", "payload"))
                else:
                    self.assertNotIn("content-length", data)
                    self.assertNotIn("content-type", data)

    def test_redirect_to_other_origin_drops_sensitive_headers(self):
        resp = HttpClient().send(
            "GET", self.base + "/redirect/other-origin",
            headers={"Authorization": "Bearer secret", "Cookie": "session=local", "Host": "custom"},
        )
        headers = json.loads(resp.text)
        self.assertNotIn("authorization", headers)
        self.assertNotIn("cookie", headers)
        self.assertEqual(headers["host"], f"localhost:{self.port}")

    def test_redirect_stops_without_location_or_at_limit(self):
        client = HttpClient()
        self.assertEqual(client.send("GET", self.base + "/redirect/missing").status_code, 302)
        self.assertEqual(client.send("GET", self.base + "/redirect/304").status_code, 304)
        with self.assertRaisesRegex(ValueError, "лимит перенаправлений"):
            client.send("GET", self.base + "/redirect/loop")

    def test_post_with_body(self):
        client = HttpClient()
        resp = client.send("POST", self.base + "/post", body=b"test-payload")
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.text)
        self.assertEqual(data["body"], "test-payload")
        self.assertEqual(data["headers"]["content-length"], "12")

    def test_auto_and_custom_headers(self):
        client = HttpClient()
        resp = client.send(
            "GET",
            self.base + "/echo-headers",
            headers={"X-My-Header": "Secret123", "User-Agent": "CustomAgent"},
        )
        data = json.loads(resp.text)
        self.assertIn("host", data)
        self.assertEqual(data["user-agent"], "CustomAgent")
        self.assertEqual(data["x-my-header"], "Secret123")
        self.assertEqual(data["connection"], "close")

    def test_chunked_response(self):
        client = HttpClient()
        resp = client.send("GET", self.base + "/chunked")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.body, b"hello chunked world")

    def test_timeout(self):
        client = HttpClient(timeout=0.2)
        with self.assertRaises(Exception):
            client.send("GET", self.base + "/slow")

    def test_cli_save_to_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = Path(tmpdir) / "output.txt"
            code = main([self.base + "/", "-o", str(out_file)])
            self.assertEqual(code, 0)
            self.assertEqual(out_file.read_bytes(), b"ok")

    def test_cli_cookie_send_and_jar(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            jar_file = Path(tmpdir) / "cookies.txt"

            # Получение и сохранение куки (-c)
            code = main([self.base + "/set-cookie", "-c", str(jar_file)])
            self.assertEqual(code, 0)
            self.assertTrue(jar_file.exists())
            cookies_text = jar_file.read_text(encoding="utf-8")
            self.assertIn("session=xyz123", cookies_text)
            self.assertIn("theme=dark", cookies_text)

            # Отправка куки (-b)
            f_out = io.StringIO()
            with redirect_stdout(f_out):
                code = main([self.base + "/echo-headers", "-b", "token=abc999"])
            self.assertEqual(code, 0)
            headers = json.loads(f_out.getvalue())
            self.assertEqual(headers.get("cookie"), "token=abc999")

            # Отправка куки из сохранённого файла (-b jar_file)
            f_out2 = io.StringIO()
            with redirect_stdout(f_out2):
                code = main([self.base + "/echo-headers", "-b", str(jar_file)])
            self.assertEqual(code, 0)
            headers2 = json.loads(f_out2.getvalue())
            self.assertIn("session=xyz123", headers2.get("cookie", ""))

    def test_cli_verbose_mode(self):
        f_err = io.StringIO()
        with redirect_stderr(f_err):
            code = main([self.base + "/echo-headers", "-v", "-H", "X-Test: 1"])
        self.assertEqual(code, 0)
        output = f_err.getvalue()
        self.assertIn("> GET /echo-headers HTTP/1.1", output)
        self.assertIn("> X-Test: 1", output)
        self.assertIn("< HTTP/1.1 200 OK", output)

    def test_cli_flags_exist(self):
        parser = build_parser()
        args = parser.parse_args(["http://example.com", "-X", "POST", "-d", "data", "-t", "5", "-o", "out", "-b", "c", "-c", "jar", "-v"])
        self.assertEqual(args.url, "http://example.com")
        self.assertEqual(args.method, "POST")
        self.assertEqual(args.data, "data")
        self.assertEqual(args.timeout, 5.0)
        self.assertEqual(args.output, "out")
        self.assertEqual(args.cookie, "c")
        self.assertEqual(args.cookie_jar, "jar")
        self.assertTrue(args.verbose)


if __name__ == "__main__":
    unittest.main()
