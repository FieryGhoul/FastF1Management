"""Best-effort HTTP activity observed inside a single worker process."""
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from time import monotonic
from urllib import request

from requests.adapters import HTTPAdapter


def retry_after_seconds(value, now=None):
    """Parse HTTP Retry-After, bounding malformed or extreme responses."""
    if not value:
        return 0
    try:
        seconds = int(value)
    except (ValueError, TypeError):
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                return 0
            seconds = int((parsed - (now or datetime.now(timezone.utc))).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0
    return max(0, min(seconds, 7 * 24 * 60 * 60))


@contextmanager
def observe_import():
    counts = {"requests_adapter_calls": 0, "urllib_urlopen_calls": 0, "http_4xx": 0, "http_429": 0, "http_5xx": 0, "http_exceptions": 0, "http_error_statuses": {}, "retry_after_seconds": 0}
    lock = Lock()
    original_send, original_urlopen = HTTPAdapter.send, request.urlopen
    started = monotonic()

    def record_status(status, headers=None):
        with lock:
            if status and 400 <= status < 600:
                key = str(status)
                counts["http_error_statuses"][key] = counts["http_error_statuses"].get(key, 0) + 1
            if status and 400 <= status < 500:
                counts["http_4xx"] += 1
            if status == 429:
                counts["http_429"] += 1
                counts["retry_after_seconds"] = max(counts["retry_after_seconds"], retry_after_seconds((headers or {}).get("Retry-After")))
            elif status and 500 <= status < 600:
                counts["http_5xx"] += 1

    def send(adapter, *args, **kwargs):
        with lock:
            counts["requests_adapter_calls"] += 1
        try:
            response = original_send(adapter, *args, **kwargs)
        except Exception:
            with lock:
                counts["http_exceptions"] += 1
            raise
        record_status(response.status_code, response.headers)
        return response

    def urlopen(*args, **kwargs):
        with lock:
            counts["urllib_urlopen_calls"] += 1
        try:
            response = original_urlopen(*args, **kwargs)
        except Exception as exc:
            record_status(getattr(exc, "code", None), getattr(exc, "headers", None))
            with lock:
                counts["http_exceptions"] += 1
            raise
        record_status(response.status, response.headers)
        return response

    HTTPAdapter.send, request.urlopen = send, urlopen
    try:
        yield counts
    finally:
        HTTPAdapter.send, request.urlopen = original_send, original_urlopen
        counts["duration_seconds"] = round(monotonic() - started, 3)
