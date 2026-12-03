"""Tests of campaign/collect.py against a fake HTTP session (no Google API, no credentials).

Run: python -m pytest campaign/tests
"""

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import collect  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
START = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
END = START + timedelta(minutes=10)
SERVICE = "fn1"
METRIC_IN_FILTER = re.compile(r'metric\.type = "run\.googleapis\.com/([^"]+)"')


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    @property
    def text(self) -> str:
        return json.dumps(self.payload)

    def json(self) -> Any:
        return self.payload


class FakeSession:
    """GET timeSeries: the pages of the metric named in the filter; POST entries:list: the log pages.
    A page token is the index of the next page; every call is recorded in `calls`."""

    def __init__(self, metrics: dict[str, list[dict]] | None = None, log_pages: list[dict] | None = None,
                 status_code: int = 200) -> None:
        self.metrics = metrics or {}
        self.log_pages = log_pages or [{}]
        self.status_code = status_code
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url: str, params: dict, timeout: float | None = None) -> FakeResponse:
        self.calls.append(("GET", url, dict(params)))
        if self.status_code != 200:
            return FakeResponse({"error": {"code": self.status_code, "message": "Permission denied"}},
                                self.status_code)
        metric = METRIC_IN_FILTER.search(params["filter"])[1]
        pages = self.metrics.get(metric, [{}])
        return FakeResponse(pages[int(params.get("pageToken", 0))])

    def post(self, url: str, json: dict, timeout: float | None = None) -> FakeResponse:
        self.calls.append(("POST", url, dict(json)))
        return FakeResponse(self.log_pages[int(json.get("pageToken", 0))], self.status_code)

    def params_of(self, metric: str) -> list[dict]:
        return [p for m, _, p in self.calls if m == "GET" and f"run.googleapis.com/{metric}\"" in p["filter"]]


def at(minutes: float) -> str:
    return collect.rfc3339(START + timedelta(minutes=minutes))


def point(minutes: float, value: dict, gauge: bool = False) -> dict:
    """A point ending `minutes` after START; DELTA points span the previous 60 s, gauge points are instants."""
    begin = minutes if gauge else minutes - 1
    return {"interval": {"startTime": at(begin), "endTime": at(minutes)}, "value": value}


def series(points: list[dict], revision: str = "fn1-00001-abc", **labels: str) -> dict:
    return {"metric": {"labels": labels},
            "resource": {"type": "cloud_run_revision", "labels": {"service_name": SERVICE, "revision_name": revision}},
            "points": points}


def dist_value(bounds: list[float], counts: list[int], mean: float) -> dict:
    return {"distributionValue": {"count": str(sum(counts)), "mean": mean,
                                  "bucketOptions": {"explicitBuckets": {"bounds": bounds}},
                                  "bucketCounts": [str(c) for c in counts]}}


def to_distribution(samples: np.ndarray, options: dict) -> dict:
    """Bucket samples as Cloud Monitoring does; trailing empty buckets are dropped as the API may do."""
    bounds = np.array(collect.bucket_bounds(options))
    counts = np.bincount(np.searchsorted(bounds, samples, side="right"), minlength=len(bounds) + 1)
    counts = counts[: np.nonzero(counts)[0].max() + 1]
    return {"count": str(len(samples)), "mean": float(samples.mean()), "bucketOptions": options,
            "bucketCounts": [str(c) for c in counts]}


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


# --- bucket options and histogram ------------------------------------------------------------------------------

@pytest.mark.parametrize("options, want", [
    ({"explicitBuckets": {"bounds": [1, 5, 10]}}, (1.0, 5.0, 10.0)),
    ({"exponentialBuckets": {"numFiniteBuckets": 3, "growthFactor": 2, "scale": 1.5}}, (1.5, 3.0, 6.0, 12.0)),
    ({"linearBuckets": {"numFiniteBuckets": 2, "width": 5}}, (0.0, 5.0, 10.0)),  # offset omitted = 0
    ({"linearBuckets": {"numFiniteBuckets": 1, "width": 2, "offset": 3}}, (3.0, 5.0)),
])
def test_bucket_bounds(options: dict, want: tuple[float, ...]) -> None:
    assert collect.bucket_bounds(options) == pytest.approx(want)


@pytest.mark.parametrize("counts, q, want", [
    ([0, 10, 10, 0], 0.50, 20.0),  # rank 10 = top of [10, 20)
    ([0, 10, 10, 0], 0.25, 15.0),  # rank 5 = middle of [10, 20)
    ([0, 10, 10, 0], 0.95, 29.0),  # rank 19 = 9/10 of [20, 30)
    ([4, 0, 0, 0], 0.50, 5.0),     # underflow bucket interpolated over [0, 10)
    ([0, 0, 0, 4], 0.99, 30.0),    # overflow bucket: last finite bound
])
def test_quantile_interpolation_exact(counts: list[int], q: float, want: float) -> None:
    h = collect.merge_distributions([dist_value([10, 20, 30], counts, 0.0)["distributionValue"]])
    assert h.quantile(q) == pytest.approx(want)


def test_merge_two_revisions_adds_counts_and_weights_means() -> None:
    a = dist_value([10, 20], [1, 3, 0], 12.0)["distributionValue"]
    b = dist_value([10, 20], [0, 1, 5], 22.0)["distributionValue"]
    empty = {"count": "0"}
    h = collect.merge_distributions([a, empty, b])
    assert h.counts == [1, 4, 5]
    assert h.count == 10
    assert h.mean() == pytest.approx((4 * 12.0 + 6 * 22.0) / 10)


def test_merge_rejects_different_bucket_options() -> None:
    a = dist_value([10, 20], [1, 1, 0], 10.0)["distributionValue"]
    b = dist_value([10, 30], [1, 1, 0], 10.0)["distributionValue"]
    with pytest.raises(ValueError, match="different bucket options"):
        collect.merge_distributions([a, b])


def test_empty_histogram() -> None:
    h = collect.merge_distributions([])
    assert (h.count, h.mean(), h.quantile(0.95), h.count_above(1000.0)) == (0, None, None, 0.0)


# The hard check is that the estimate lies in the bucket of the true quantile; rel_tol only bounds the
# interpolation bias, which grows with the bucket width (measured: <= 0.1% for 5-10 ms buckets, 4.7% at p95 for
# exponential buckets 40% wide, where the density falls inside the bucket).
@pytest.mark.parametrize("options, rel_tol", [
    ({"explicitBuckets": {"bounds": list(range(5, 5000, 5))}}, 0.01),
    ({"exponentialBuckets": {"numFiniteBuckets": 40, "growthFactor": 1.4, "scale": 1.0}}, 0.08),
    ({"linearBuckets": {"numFiniteBuckets": 300, "width": 10.0, "offset": 0.0}}, 0.02),
])
def test_quantiles_match_numpy_on_synthetic_latencies(options: dict, rel_tol: float) -> None:
    samples = np.random.default_rng(42).lognormal(mean=np.log(150.0), sigma=0.7, size=100_000)
    # two "revisions" with half of the samples each, merged
    h = collect.merge_distributions([to_distribution(samples[:50_000], options),
                                     to_distribution(samples[50_000:], options)])
    assert h.count == len(samples)
    assert h.mean() == pytest.approx(samples.mean())
    bounds = collect.bucket_bounds(options)
    for q in (0.50, 0.95, 0.99):
        want = float(np.percentile(samples, 100 * q))
        got = h.quantile(q)
        i = int(np.searchsorted(bounds, want, side="right"))
        lo, hi = h.edges(i)
        assert lo <= got <= hi, f"q={q}: {got} outside the bucket [{lo}, {hi}) of the true quantile {want}"
        assert got == pytest.approx(want, rel=rel_tol), f"q={q}"


def test_count_above_threshold_exact() -> None:
    # buckets (-inf, 500), [500, 1500), [1500, inf): 10, 20, 5 -> above 1000 = 20 * 500/1000 + 5
    h = collect.merge_distributions([dist_value([500, 1500], [10, 20, 5], 900.0)["distributionValue"]])
    assert h.count_above(1000.0) == pytest.approx(15.0)
    assert h.count_above(1500.0) == pytest.approx(5.0)
    assert h.count_above(0.0) == pytest.approx(35.0)


def test_count_above_matches_numpy_share() -> None:
    samples = np.random.default_rng(7).lognormal(mean=np.log(400.0), sigma=1.0, size=100_000)
    options = {"exponentialBuckets": {"numFiniteBuckets": 40, "growthFactor": 1.4, "scale": 1.0}}
    h = collect.merge_distributions([to_distribution(samples, options)])
    assert h.count_above(1000.0) / h.count == pytest.approx(float((samples > 1000.0).mean()), abs=0.01)


# --- Cloud Monitoring through collect() --------------------------------------------------------------------------

def run_collect(session: FakeSession, **kwargs: Any) -> dict:
    return collect.collect("wasteless1", [SERVICE], START, END, session=session, **kwargs)["services"][SERVICE]


def test_request_count_pagination_and_revisions() -> None:
    session = FakeSession({collect.REQUEST_COUNT: load("request_count_pages.json")})
    out = run_collect(session)
    calls = session.params_of(collect.REQUEST_COUNT)
    assert len(calls) == 2 and "pageToken" not in calls[0] and calls[1]["pageToken"] == "1"
    assert {k: out[k] for k in ("requests_total", "requests_2xx", "requests_4xx", "requests_5xx", "requests_429",
                                "requests_by_code")} == {
        "requests_total": 182, "requests_2xx": 174, "requests_4xx": 7, "requests_5xx": 1, "requests_429": 5,
        "requests_by_code": {"200": 174, "404": 2, "429": 5, "500": 1},
    }
    assert out["share_2xx"] == pytest.approx(174 / 182)
    assert collect.REQUEST_COUNT not in out["incomplete"]  # latest point ends 15:11 = end + 60 s


SCHEMA = {
    "requests_total", "requests_2xx", "requests_4xx", "requests_5xx", "requests_429", "share_2xx",
    "requests_by_code", "latency_count", "latency_mean_ms", "latency_p50_ms", "latency_p95_ms", "latency_p99_ms",
    "billable_instance_seconds", "instances_max", "instances_active_max", "instances_at_start",
    "starts", "startup_mean_ms", "startup_p95_ms", "pending_count", "pending_p95_ms", "pending_over_1s",
    "pending_over_1s_frac", "e2e_count", "e2e_mean_ms", "e2e_p95_ms", "e2e_429", "missing", "incomplete",
}
LOG_KEYS = {"log_n", "log_truncated", "log_cpu_mean_s", "log_cpu_p50_s", "log_cpu_p95_s", "log_rt_mean_s"}


@pytest.mark.parametrize("logs", [False, True])
def test_output_schema(logs: bool) -> None:
    """The flat keys, also when every metric is missing; campaign.py reads billable_instance_seconds, starts,
    instances_max, requests_2xx, log_cpu_mean_s and incomplete."""
    out = run_collect(FakeSession(log_pages=[{}]), logs=logs)
    assert set(out) == SCHEMA | (LOG_KEYS if logs else set())
    assert len(out["missing"]) == 7 and out["missing"] == out["incomplete"]


def test_query_windows_and_filter() -> None:
    session = FakeSession()
    run_collect(session)
    delta = session.params_of(collect.REQUEST_COUNT)[0]
    assert delta["interval.startTime"] == "2026-12-03T14:59:00Z"
    assert delta["interval.endTime"] == "2026-12-03T15:16:00Z"
    assert 'resource.type = "cloud_run_revision"' in delta["filter"]
    assert 'resource.labels.service_name = "fn1"' in delta["filter"]
    gauge = session.params_of(collect.INSTANCE_COUNT)[0]
    assert gauge["interval.startTime"] == "2026-12-03T14:58:00Z"
    assert session.calls[0][1] == "https://monitoring.googleapis.com/v3/projects/wasteless1/timeSeries"


def test_billable_time_is_the_sum_of_delta_points() -> None:
    billable = [
        series([point(m, {"doubleValue": v}) for m, v in [(1, 30.0), (2, 60.0), (11, 45.5)]], "fn1-00001-abc"),
        series([point(m, {"doubleValue": v}) for m, v in [(3, 12.25), (4, 0.75)]], "fn1-00002-def"),
    ]
    out = run_collect(FakeSession({collect.BILLABLE_TIME: [{"timeSeries": billable}]}))
    assert out["billable_instance_seconds"] == pytest.approx(148.5)
    assert collect.BILLABLE_TIME not in out["incomplete"]


def test_instance_count_peaks_and_value_at_start() -> None:
    gauge = [
        series([point(m, {"int64Value": str(v)}, gauge=True)
                for m, v in [(-1.5, 2), (-0.5, 0), (1, 3), (5, 7), (11, 0), (13, 0)]], "fn1-00001-abc", state="active"),
        series([point(m, {"int64Value": str(v)}, gauge=True)
                for m, v in [(-0.5, 1), (1, 0), (5, 1), (11, 8), (13, 20)]], "fn1-00001-abc", state="idle"),
        series([point(5 + 20 / 60, {"int64Value": "4"}, gauge=True)], "fn1-00002-def", state="active"),
    ]
    out = run_collect(FakeSession({collect.INSTANCE_COUNT: [{"timeSeries": gauge}]}))
    # minute 15:05: 7 + 1 + 4 (the second revision samples 20 s later); 15:13 is after end + 60 s
    assert out["instances_max"] == 12
    assert out["instances_active_max"] == 11
    assert out["instances_at_start"] == 1  # latest samples <= start: active 0 and idle 1 at 14:59:30


@pytest.mark.parametrize("points, want", [
    ([(-1, 5), (0, 0), (2, 3)], 0),   # a sample exactly at start counts
    ([(-5, 2), (2, 3)], None),        # only a sample older than start - 120 s
    ([(1, 3), (11, 0)], None),        # no sample before start
])
def test_instances_at_start(points: list[tuple[float, int]], want: int | None) -> None:
    gauge = [series([point(m, {"int64Value": str(v)}, gauge=True) for m, v in points], state="idle")]
    assert run_collect(FakeSession({collect.INSTANCE_COUNT: [{"timeSeries": gauge}]}))["instances_at_start"] == want


def test_incomplete_and_missing_flags() -> None:
    latency = [series([point(m, dist_value([100, 200], [5, 5, 0], 150.0)) for m in (1, 10)], response_code="200")]
    billable = [series([point(m, {"doubleValue": 1.0}) for m in (1, 11)])]
    out = run_collect(FakeSession({collect.REQUEST_LATENCIES: [{"timeSeries": latency}],
                                   collect.BILLABLE_TIME: [{"timeSeries": billable}]}))
    assert collect.REQUEST_LATENCIES in out["incomplete"]  # latest point ends at 15:10 < end + 60 s
    assert collect.REQUEST_LATENCIES not in out["missing"]
    assert collect.BILLABLE_TIME not in out["incomplete"]
    assert collect.STARTUP_LATENCIES in out["missing"] and collect.STARTUP_LATENCIES in out["incomplete"]
    assert out["starts"] is None and out["requests_total"] is None and out["instances_max"] is None
    assert out["latency_count"] == 20


def test_distribution_metrics_through_collect() -> None:
    bounds = [500, 1500]
    pending = [series([point(1, dist_value(bounds, [10, 0, 0], 100.0)),
                       point(11, dist_value(bounds, [0, 20, 5], 1500.0))], "fn1-00001-abc"),
               series([point(2, {"distributionValue": {"count": "0"}})], "fn1-00002-def")]
    startups = [series([point(1, dist_value([1000, 2000, 4000], [0, 2, 1, 0], 2500.0))])]
    e2e = [series([point(11, dist_value([100, 1000], [0, 90, 0], 300.0))], response_code="200"),
           series([point(11, dist_value([100, 1000], [10, 0, 0], 5.0))], "fn1-00002-def", response_code="429")]
    out = run_collect(FakeSession({collect.PENDING: [{"timeSeries": pending}],
                                   collect.STARTUP_LATENCIES: [{"timeSeries": startups}],
                                   collect.E2E_LATENCIES: [{"timeSeries": e2e}]}))
    assert out["pending_count"] == 35
    assert out["pending_over_1s"] == pytest.approx(15.0)
    assert out["pending_over_1s_frac"] == pytest.approx(15 / 35)
    assert out["starts"] == 3
    assert out["startup_mean_ms"] == pytest.approx(2500.0) and out["startup_p95_ms"] == pytest.approx(3700.0)
    assert out["e2e_count"] == 100 and out["e2e_429"] == 10
    assert out["e2e_mean_ms"] == pytest.approx((90 * 300.0 + 10 * 5.0) / 100)


def test_e2e_without_response_code_label_has_no_429_count() -> None:
    e2e = [series([point(11, dist_value([100, 1000], [0, 9, 0], 300.0))])]
    assert run_collect(FakeSession({collect.E2E_LATENCIES: [{"timeSeries": e2e}]}))["e2e_429"] is None


def test_http_error_raises_with_response_text() -> None:
    with pytest.raises(collect.CollectError, match="HTTP 403.*Permission denied"):
        run_collect(FakeSession(status_code=403))


@pytest.mark.parametrize("project, services, start", [
    ("wasteless1", ['fn1" OR x'], START),
    ("wasteless1", [], START),
    ("Bad Project", ["fn1"], START),
    ("wasteless1", ["fn1"], START.replace(tzinfo=None)),
    ("wasteless1", ["fn1"], END),
])
def test_invalid_inputs_rejected(project: str, services: list[str], start: datetime) -> None:
    with pytest.raises(ValueError):
        collect.collect(project, services, start, END, session=FakeSession())


# --- Cloud Logging -----------------------------------------------------------------------------------------------

def test_log_lines_in_both_payload_shapes() -> None:
    session = FakeSession(log_pages=load("log_entries_pages.json"))
    logs = run_collect(session, logs=True)
    assert logs["log_n"] == 3 and logs["log_truncated"] is False
    assert logs["log_cpu_mean_s"] == pytest.approx(2.0)
    assert logs["log_rt_mean_s"] == pytest.approx(8.0 / 3)
    assert logs["log_cpu_p50_s"] == pytest.approx(2.0)
    assert logs["log_cpu_p95_s"] == pytest.approx(np.percentile([1.0, 2.0, 3.0], 95))
    posts = [body for m, _, body in session.calls if m == "POST"]
    assert len(posts) == 2 and posts[1]["pageToken"] == "1"
    assert posts[0]["resourceNames"] == ["projects/wasteless1"]
    for part in ('resource.labels.service_name="fn1"', 'textPayload:"cpu:="', 'jsonPayload.message:"cpu:="',
                 'timestamp>="2026-12-03T15:00:00Z"', 'timestamp<="2026-12-03T15:10:00Z"'):
        assert part in posts[0]["filter"]


def test_log_limit_caps_lines_and_stops_paging() -> None:
    session = FakeSession(log_pages=load("log_entries_pages.json"))
    logs = run_collect(session, logs=True, log_limit=2)
    posts = [body for m, _, body in session.calls if m == "POST"]
    assert len(posts) == 1 and posts[0]["pageSize"] == 2
    assert logs["log_n"] == 2 and logs["log_truncated"] is True
    assert logs["log_cpu_mean_s"] == pytest.approx(1.5)


def test_no_log_lines() -> None:
    logs = run_collect(FakeSession(log_pages=[{}]), logs=True)
    assert {k: v for k, v in logs.items() if k.startswith("log_")} == {
        "log_n": 0, "log_truncated": False, "log_cpu_mean_s": None, "log_cpu_p50_s": None, "log_cpu_p95_s": None,
        "log_rt_mean_s": None}


# --- CLI ---------------------------------------------------------------------------------------------------------

CLI_ARGS = ["--project", "wasteless1", "--services", "fn1,fn2", "--start", "2026-12-03T15:00:00Z",
            "--end", "2026-12-03T15:10:00Z"]


def test_cli_writes_json_and_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    session = FakeSession({collect.REQUEST_COUNT: load("request_count_pages.json")},
                          log_pages=load("log_entries_pages.json"))
    monkeypatch.setattr(collect, "build_session", lambda: session)
    out = tmp_path / "run_cloud.json"
    assert collect.main(CLI_ARGS + ["--out", str(out), "--logs"]) == 0
    result = json.loads(out.read_text())
    assert result["start"] == "2026-12-03T15:00:00Z" and set(result["services"]) == {"fn1", "fn2"}
    assert result["services"]["fn1"]["requests_total"] == 182
    table = capsys.readouterr().out
    assert "fn2" in table and "182" in table and "2.0000" in table


def test_cli_exits_1_on_http_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(collect, "build_session", lambda: FakeSession(status_code=403))
    out = tmp_path / "run_cloud.json"
    assert collect.main(CLI_ARGS + ["--out", str(out)]) == 1
    assert "Permission denied" in capsys.readouterr().err
    assert not out.exists()
