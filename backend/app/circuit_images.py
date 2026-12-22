"""Populate source-attributed circuit diagram thumbnails from Wikipedia pages."""

from __future__ import annotations

import json
import time
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from .database import Circuit, db_session, utcnow


USER_AGENT = "RaceData/1.0 (local circuit image index)"


def wikipedia_title(source_url: str | None) -> str | None:
    if not source_url:
        return None
    parsed = urlparse(source_url)
    if parsed.netloc not in {"en.wikipedia.org", "www.wikipedia.org"}:
        return None
    marker = "/wiki/"
    if marker not in parsed.path:
        return None
    return unquote(parsed.path.split(marker, 1)[1]).replace(" ", "_") or None


def fetch_thumbnail(title: str) -> tuple[str, str] | None:
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{title}"
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    last_error = None
    for attempt in range(3):
        try:
            with urlopen(request, timeout=20) as response:  # noqa: S310 - fixed Wikipedia API URL
                payload = json.load(response)
            break
        except Exception as exc:
            last_error = exc
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    else:  # pragma: no cover - defensive; the loop either breaks or raises.
        raise last_error
    image = payload.get("originalimage") or payload.get("thumbnail") or {}
    image_url = image.get("source")
    if not isinstance(image_url, str) or not image_url.startswith("https://"):
        return None
    return image_url, payload.get("content_urls", {}).get("desktop", {}).get("page") or url


def populate() -> dict[str, int]:
    """Store one diagram/photo URL per circuit without downloading image bytes."""
    updated = skipped = failed = 0
    with db_session() as db:
        circuits = list(db.query(Circuit).order_by(Circuit.name))
        for circuit in circuits:
            title = wikipedia_title(circuit.payload.get("source_url"))
            if not title:
                skipped += 1
                continue
            try:
                result = fetch_thumbnail(title)
            except Exception:
                failed += 1
                continue
            if result is None:
                skipped += 1
                continue
            image_url, attribution = result
            payload = dict(circuit.payload)
            if payload.get("image_url") == image_url:
                skipped += 1
                continue
            payload.update({
                "image_url": image_url,
                "image_source_url": attribution,
                "image_source_attribution": "Wikipedia / Wikimedia Commons",
            })
            circuit.payload, circuit.updated_at = payload, utcnow()
            updated += 1
            # Avoid burst traffic to the community endpoint.
            time.sleep(0.3)
    return {"updated": updated, "skipped": skipped, "failed": failed}


if __name__ == "__main__":
    print(json.dumps(populate()))
