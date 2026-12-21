import pytest

from app.postgres_worker import MODERN_DATASETS, validate_modern_session_bundle


def test_modern_session_rejects_failed_or_empty_core_data():
    bundle = {kind: {"availability": "available", "data": ([{"value": 1}] if kind in ("results", "laps") else [])} for kind in MODERN_DATASETS}
    validate_modern_session_bundle(bundle)
    for kind in MODERN_DATASETS:
        partial = {**bundle, kind: {"availability": "unavailable", "data": []}}
        with pytest.raises(RuntimeError, match=kind):
            validate_modern_session_bundle(partial)
    for kind in ("results", "laps"):
        partial = {**bundle, kind: {"availability": "available", "data": []}}
        with pytest.raises(RuntimeError, match=f"{kind} is empty"):
            validate_modern_session_bundle(partial)
