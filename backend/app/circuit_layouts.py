"""Index consistently styled, source-attributed SVG circuit layouts."""
from __future__ import annotations

import json
from urllib.request import Request, urlopen

from .database import Circuit, db_session, utcnow


CATALOG_URL = "https://raw.githubusercontent.com/MisterSix2295/f1-circuits-svg/main/circuits.json"
SVG_URL = "https://raw.githubusercontent.com/MisterSix2295/f1-circuits-svg/main/circuits/black-outline/{layout_id}.svg"
USER_AGENT = "RaceData/1.0 (local circuit layout index)"

# Ergast/Jolpica identifiers and the layout catalogue differ at some venues.
# Explicit aliases prevent a merely similar circuit from being substituted.
ALIASES = {
    "albert-park": "melbourne", "americas": "austin", "charade": "clermont-ferrand",
    "essarts": "rouen", "galvez": "buenos-aires", "george": "east-london",
    "las-vegas": "caesars-palace", "losail": "lusail", "okayama": "aida",
    "red-bull-ring": "spielberg", "ricard": "paul-ricard", "rodriguez": "mexico-city",
    "spa": "spa-francorchamps", "tremblant": "mont-tremblant", "vegas": "las-vegas",
    "villeneuve": "montreal",
}


def layouts() -> dict[str, str]:
    request = Request(CATALOG_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=30) as response:  # noqa: S310 - fixed public catalogue URL
        rows = json.load(response)
    if not isinstance(rows, list):
        raise RuntimeError("Circuit layout catalogue returned an unexpected payload")
    output = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        entries = row.get("layouts")
        if isinstance(entries, list) and entries and isinstance(entries[-1], dict):
            layout_id = entries[-1].get("layoutId")
            if isinstance(layout_id, str):
                output[row["id"]] = layout_id
    return output


def populate() -> dict[str, int]:
    available, updated, unavailable = layouts(), 0, 0
    with db_session() as db:
        for circuit in db.query(Circuit).order_by(Circuit.name):
            layout_id = available.get(ALIASES.get(circuit.id, circuit.id))
            payload = dict(circuit.payload)
            if not layout_id:
                for key in ("track_svg_url", "track_svg_source_url", "track_svg_attribution"):
                    payload.pop(key, None)
                unavailable += 1
            else:
                payload.update({
                    "track_svg_url": SVG_URL.format(layout_id=layout_id),
                    "track_svg_source_url": "https://github.com/MisterSix2295/f1-circuits-svg",
                    "track_svg_attribution": "F1 Circuits SVG (CC BY 4.0)",
                })
                updated += 1
            circuit.payload, circuit.updated_at = payload, utcnow()
    return {"updated": updated, "unavailable": unavailable}


if __name__ == "__main__":
    print(json.dumps(populate()))
