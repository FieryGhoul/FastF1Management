from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import requests
import requests_cache
from requests.adapters import HTTPAdapter

from app.import_metrics import observe_import


def test_counts_network_adapter_calls_and_restores_hooks():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response({"/limited": 429, "/unauthorized": 401, "/missing": 404}.get(self.path, 200))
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
        assert metrics["duration_seconds"] >= 0
        assert HTTPAdapter.send is original
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
