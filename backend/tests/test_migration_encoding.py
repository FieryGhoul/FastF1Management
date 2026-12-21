import gzip

from bson import Binary, json_util


def test_telemetry_extended_json_preserves_binary_and_is_repeatable():
    document = {"_id": "lap-1", "car_points_compressed": Binary(b"\x00\xffcompressed")}

    def encode():
        return gzip.compress(json_util.dumps(document, sort_keys=True, separators=(",", ":")).encode(), mtime=0)

    first = encode()
    assert first == encode()
    assert bytes(json_util.loads(gzip.decompress(first))["car_points_compressed"]) == bytes(document["car_points_compressed"])
