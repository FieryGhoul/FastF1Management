from app.metrics import Metrics


def test_metrics_are_bounded_and_p95_uses_nearest_rank():
    metrics = Metrics(max_samples=20)
    for value in range(1, 22):
        metrics.observe("GET /api/v1/test/{id}", value, value * 10, 500 if value == 21 else 200)
    report = metrics.snapshot()["routes"]["GET /api/v1/test/{id}"]
    assert report["samples"] == 20
    assert report["p50_ms"] == 11.5
    assert report["p95_ms"] == 20
    assert report["p95_response_bytes"] == 200
    assert report["errors_5xx"] == 1
