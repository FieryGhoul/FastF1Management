from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from datetime import datetime, timezone

import requests
import requests_cache
from requests.adapters import HTTPAdapter

from app.import_metrics import observe_import, retry_after_seconds


def test_counts_network_adapter_calls_and_restores_hooks():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response({"/limited": 429, "/unauthorized": 401, "/missing": 404}.get(self.path, 200))
            if self.path == "/limited":
                self.send_header("Retry-After", "3600")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original = HTTPAdapter.send
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with observe_import() as metrics:
            with requests_cache.CachedSession(backend="memory") as session:
                session.get(base + "/cached")
                assert session.get(base + "/cached").from_cache
                requests.get(base + "/limited")
                requests.get(base + "/unauthorized")
                requests.get(base + "/missing")
        assert metrics["requests_adapter_calls"] == 4
        assert metrics["http_429"] == 1
        assert metrics["http_4xx"] == 3
        assert metrics["http_error_statuses"] == {"401": 1, "404": 1, "429": 1}
        assert metrics["retry_after_seconds"] == 3600
        assert metrics["duration_seconds"] >= 0
        assert HTTPAdapter.send is original
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_retry_after_dates_and_malformed_values():
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert retry_after_seconds("Wed, 01 Jan 2025 00:30:00 GMT", now) == 1800
    assert retry_after_seconds("nonsense", now) == 0
    assert retry_after_seconds("999999999", now) == 7 * 86400
