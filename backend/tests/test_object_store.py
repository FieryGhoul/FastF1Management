import hashlib
from io import BytesIO
from types import SimpleNamespace

import pytest

from app.object_store import ObjectStore


def test_object_read_checks_integrity():
    store = ObjectStore.__new__(ObjectStore)
    payload = b"race data"
    store.client = SimpleNamespace(get_object=lambda **kwargs: {"Body": BytesIO(payload)})
    row = SimpleNamespace(bucket="private", object_key="lap", byte_size=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    assert store.read(row) == payload
    row.sha256 = "0" * 64
    with pytest.raises(ValueError, match="integrity"):
        store.read(row)
