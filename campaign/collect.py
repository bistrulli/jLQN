#!/usr/bin/env python3
"""Cloud Run metrics of one load-test run of the FGCS 2026 WasteLess campaign.

A run is a time window [start, end] on a set of Cloud Run services (Cloud Run functions gen2) of one project.
For each service the raw points of these Cloud Monitoring v3 metrics (timeSeries.list) are read and aggregated
here across revisions and labels:

  request_count                     requests in the window, by response code class, and the 429s
  request_latencies                 merged latency distribution: count, mean, p50/p95/p99 (ms)
  container/billable_instance_time  billable instance-seconds = plain SUM of the delta points
  container/instance_count          peak instances (all, active) and the sample at or before `start`
  container/startup_latencies       container starts and their mean/p95 startup latency (ms)
  request_latency/pending           pending-time distribution, share of requests pending > 1 s
  request_latency/e2e_latencies     end-to-end latency distribution and its 429s

With logs=True it also reads (Cloud Logging v2 entries:list) the per-request "cpu:=<ns>  rt:=<ns>" lines that
every function writes (resources/f_tmpl/.../Logic.vm, handleRequest), to compare the measured CPU time per request
with the model demand D.

DELTA/DISTRIBUTION metrics are sampled every 60 s and become visible up to 120 s later, so they are read over
[start - 60 s, end + 360 s]. A metric whose latest point ends before end + 60 s is listed in "incomplete" (collect
again later); a metric with no series at all is also listed in "missing" and its keys are None. Each service gets
one flat dict (keys in collect_service), read as such by campaign/campaign.py.

  python campaign/collect.py --project P --services a,b,c --start 2026-12-03T15:00:00Z \\
      --end 2026-12-03T15:10:00Z --out run_cloud.json [--logs] [--log-limit N]

Exit 1 on an HTTP error (the response text is printed), 0 otherwise, also when some metric is missing.
"""

import argparse
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import numpy as np

MONITORING_URL = "https://monitoring.googleapis.com/v3/projects/{project}/timeSeries"
LOGGING_URL = "https://logging.googleapis.com/v2/entries:list"
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
METRIC_PREFIX = "run.googleapis.com/"

REQUEST_COUNT = "request_count"
REQUEST_LATENCIES = "request_latencies"
BILLABLE_TIME = "container/billable_instance_time"
INSTANCE_COUNT = "container/instance_count"
STARTUP_LATENCIES = "container/startup_latencies"
PENDING = "request_latency/pending"
E2E_LATENCIES = "request_latency/e2e_latencies"

SAMPLE_PERIOD = timedelta(seconds=60)  # Cloud Run metrics: one point per 60 s
PAD_AFTER = timedelta(seconds=360)  # points become visible up to 120 s late; generous margin
GAUGE_LOOKBACK = 2 * SAMPLE_PERIOD  # how old the "at or before start" gauge sample may be
PENDING_THRESHOLD_MS = 1000.0
HTTP_TIMEOUT_S = 60
LOG_PAGE_SIZE = 1000

CPU_LINE = re.compile(r"cpu:=(\d+)\s+rt:=(\d+)")
SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")  # also keeps quotes out of the API filters
PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")


class Session(Protocol):
    """What collect() needs from an HTTP session: requests.Session / google AuthorizedSession, or a fake."""

    def get(self, url: str, **kwargs: Any) -> Any: ...

    def post(self, url: str, **kwargs: Any) -> Any: ...


class CollectError(RuntimeError):
    """A Google API answered with an HTTP error; the message carries status, URL and response text."""


# ---------------------------------------------------------------------------------------------------------------
# Times
# ---------------------------------------------------------------------------------------------------------------

def parse_time(text: str) -> datetime:
    """ISO 8601 / RFC 3339 timestamp ("Z" suffix and nanoseconds allowed) -> timezone-aware UTC datetime."""
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {text!r} (use e.g. 2026-12-03T15:00:00Z)")
    return dt.astimezone(UTC)


def rfc3339(dt: datetime) -> str:
    """Aware datetime -> RFC 3339 UTC string with a Z suffix, as the Google APIs expect."""
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def check_inputs(project: str, services: list[str], start: datetime, end: datetime) -> None:
    """Reject inputs that would build a wrong or unsafe API request."""
    if not PROJECT_ID.fullmatch(project):
        raise ValueError(f"invalid project id {project!r}")
    if not services:
        raise ValueError("no services given")
    for name in services:
        if not SERVICE_NAME.fullmatch(name):
            raise ValueError(f"invalid Cloud Run service name {name!r}")
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must be timezone-aware datetimes")
    if end <= start:
        raise ValueError(f"end {rfc3339(end)} is not after start {rfc3339(start)}")


# ---------------------------------------------------------------------------------------------------------------
# Distributions
# ---------------------------------------------------------------------------------------------------------------

def bucket_bounds(options: dict) -> tuple[float, ...]:
    """Finite bucket boundaries b_0 < ... < b_{K-1} of a Cloud Monitoring BucketOptions.

    The K boundaries define K+1 buckets: (-inf, b_0), [b_0, b_1), ..., [b_{K-1}, +inf). linear/exponential with
    N finite buckets have N+1 boundaries (offset + width*i, scale * growthFactor**i, i = 0..N); explicit lists
    them. Fields equal to zero (e.g. offset) are omitted by the proto3 JSON encoding.
    """
    if "explicitBuckets" in options:
        bounds = tuple(float(b) for b in options["explicitBuckets"].get("bounds", []))
    elif "exponentialBuckets" in options:
        e = options["exponentialBuckets"]
        n, growth, scale = int(e["numFiniteBuckets"]), float(e["growthFactor"]), float(e["scale"])
        bounds = tuple(scale * growth**i for i in range(n + 1))
    elif "linearBuckets" in options:
        lin = options["linearBuckets"]
        n, width, offset = int(lin["numFiniteBuckets"]), float(lin["width"]), float(lin.get("offset", 0.0))
        bounds = tuple(offset + width * i for i in range(n + 1))
    else:
        raise ValueError(f"unsupported bucketOptions: {options}")
    if not bounds:
        raise ValueError(f"bucketOptions without finite bounds: {options}")
    return bounds


@dataclass
class Histogram:
    """A merged distribution: bucket counts over `bounds` (see bucket_bounds), sample count and sample sum."""

    bounds: tuple[float, ...] = ()
    counts: list[int] = field(default_factory=lambda: [0])
    count: int = 0
    total: float = 0.0  # sum of the samples, rebuilt as count * mean of each merged distribution

    def edges(self, i: int) -> tuple[float, float]:
        """Interpolation range of bucket i. The underflow bucket starts at 0 (latencies are >= 0); the overflow
        bucket, unbounded above, collapses onto the last finite bound (as Prometheus histogram_quantile does)."""
        b = self.bounds
        lo = b[i - 1] if i > 0 else min(0.0, b[0])
        hi = b[i] if i < len(b) else b[-1]
        return lo, hi

    def mean(self) -> float | None:
        return self.total / self.count if self.count else None

    def quantile(self, q: float) -> float | None:
        """q-quantile, linearly interpolated inside the bucket that holds rank q * n (n = bucketed samples)."""
        if not 0.0 <= q <= 1.0:
            raise ValueError(f"quantile {q} outside [0, 1]")
        n = sum(self.counts)
        if n == 0:
            return None
        rank, cum = q * n, 0
        for i, c in enumerate(self.counts):
            if c and cum + c >= rank:
                lo, hi = self.edges(i)
                return lo + (hi - lo) * (rank - cum) / c
            cum += c
        raise AssertionError("unreachable: the last non-empty bucket reaches rank n")

    def count_above(self, x: float) -> float:
        """Samples above x: buckets whose lower bound is >= x, plus the linear share (hi - x) / (hi - lo) of the
        bucket containing x. If x falls in the overflow bucket that bucket is counted whole (an upper estimate)."""
        above = 0.0
        for i, c in enumerate(self.counts):
            if not c:
                continue
            lo, hi = self.edges(i)
            if lo >= x or i == len(self.bounds):
                above += c
            elif hi > x:
                above += c * (hi - x) / (hi - lo)
        return above


def merge_distributions(values: Iterable[dict]) -> Histogram:
    """Merge Cloud Monitoring distributionValues that share the same bucket options (empty ones are skipped)."""
    hist = Histogram()
    for d in values:
        n = int(d.get("count", 0))
        if n == 0:
            continue
        bounds = bucket_bounds(d["bucketOptions"])
        if not hist.bounds:
            hist = Histogram(bounds, [0] * (len(bounds) + 1), hist.count, hist.total)
        elif bounds != hist.bounds:
            raise ValueError("cannot merge distributions with different bucket options")
        counts = [int(c) for c in d.get("bucketCounts", [])]  # trailing zero buckets may be omitted
        if len(counts) > len(hist.counts):
            raise ValueError(f"{len(counts)} bucket counts for {len(hist.counts)} buckets")
        for i, c in enumerate(counts):
            hist.counts[i] += c
        hist.count += n
        hist.total += n * float(d.get("mean", 0.0))
    return hist


# ---------------------------------------------------------------------------------------------------------------
# Cloud Monitoring
# ---------------------------------------------------------------------------------------------------------------

def _json_or_raise(resp: Any, url: str) -> dict:
    if not 200 <= resp.status_code < 300:
        raise CollectError(f"HTTP {resp.status_code} from {url}: {resp.text}")
    return resp.json()


def list_time_series(session: Session, project: str, metric: str, service: str,
                     begin: datetime, end: datetime) -> list[dict]:
    """All raw series of run.googleapis.com/<metric> of one service with points in [begin, end].

    Follows nextPageToken; a series split across pages (same metric and resource labels) is merged into one.
    """
    url = MONITORING_URL.format(project=project)
    params = {
        "filter": (f'metric.type = "{METRIC_PREFIX}{metric}" AND resource.type = "cloud_run_revision" '
                   f'AND resource.labels.service_name = "{service}"'),
        "interval.startTime": rfc3339(begin),
        "interval.endTime": rfc3339(end),
        "view": "FULL",
    }
    merged: dict[tuple, dict] = {}
    while True:
        data = _json_or_raise(session.get(url, params=params, timeout=HTTP_TIMEOUT_S), url)
        for ts in data.get("timeSeries", []):
            key = (tuple(sorted(ts.get("metric", {}).get("labels", {}).items())),
                   tuple(sorted(ts.get("resource", {}).get("labels", {}).items())))
            if key in merged:
                merged[key]["points"] = merged[key].get("points", []) + ts.get("points", [])
            else:
                merged[key] = dict(ts)
        token = data.get("nextPageToken")
        if not token:
            return list(merged.values())
        params = {**params, "pageToken": token}


def _points(series: list[dict]) -> Iterator[tuple[dict, dict]]:
    """(metric labels, point) for every point of every series."""
    for ts in series:
        labels = ts.get("metric", {}).get("labels", {})
        for p in ts.get("points", []):
            yield labels, p


def _end_time(point: dict) -> datetime:
    return parse_time(point["interval"]["endTime"])


def _scalar(point: dict) -> int | float:
    """Value of an INT64 (JSON string) or DOUBLE point."""
    value = point["value"]
    if "int64Value" in value:
        return int(value["int64Value"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    raise ValueError(f"not a scalar point value: {value}")


def _distributions(series: list[dict]) -> Iterator[dict]:
    for _, p in _points(series):
        yield p["value"].get("distributionValue", {})


def latest_end(series: list[dict]) -> datetime | None:
    """End time of the most recent point of any series (None if there are no points)."""
    return max((_end_time(p) for _, p in _points(series)), default=None)


def request_stats(series: list[dict]) -> dict:
    """request_count (DELTA INT64): totals by response_code_class (or the first digit of response_code)."""
    by_code: dict[str, int] = defaultdict(int)
    by_class: dict[str, int] = defaultdict(int)
    for labels, p in _points(series):
        code = labels.get("response_code", "")
        code_class = labels.get("response_code_class") or (f"{code[0]}xx" if code else "unknown")
        n = int(_scalar(p))
        by_code[code or "unknown"] += n
        by_class[code_class] += n
    total = sum(by_class.values())
    return {
        "requests_total": total,
        "requests_2xx": by_class.get("2xx", 0),
        "requests_4xx": by_class.get("4xx", 0),
        "requests_5xx": by_class.get("5xx", 0),
        "requests_429": by_code.get("429", 0),
        "share_2xx": by_class.get("2xx", 0) / total if total else None,
        "requests_by_code": dict(sorted(by_code.items())),
    }


def instance_stats(series: list[dict], start: datetime, end: datetime) -> dict:
    """container/instance_count (GAUGE, label state = active|idle), summed across revisions and states.

    Peaks: points with endTime in [start, end + 60 s] are grouped by UTC minute (revisions are not sampled at the
    same second); in each minute every series contributes its max, the series are summed, and the peak over the
    minutes is reported for all states and for state="active". At start: each series' last sample in
    [start - 120 s, start], summed; None if no series has one.
    """
    at_start: int | float | None = None
    total_by_min: dict[int, int | float] = defaultdict(int)
    active_by_min: dict[int, int | float] = defaultdict(int)
    for ts in series:
        is_active = ts.get("metric", {}).get("labels", {}).get("state") == "active"
        points = [(_end_time(p), _scalar(p)) for p in ts.get("points", [])]
        before = [(t, v) for t, v in points if start - GAUGE_LOOKBACK <= t <= start]
        if before:
            at_start = (at_start or 0) + max(before)[1]
        per_min: dict[int, int | float] = {}
        for t, v in points:
            if start <= t <= end + SAMPLE_PERIOD:
                minute = int(t.timestamp() // 60)
                per_min[minute] = max(per_min.get(minute, v), v)
        for minute, v in per_min.items():
            total_by_min[minute] += v
            if is_active:
                active_by_min[minute] += v
    return {
        "instances_max": max(total_by_min.values(), default=None),
        "instances_active_max": max(active_by_min.values(), default=0) if total_by_min else None,
        "instances_at_start": at_start,
    }


# ---------------------------------------------------------------------------------------------------------------
# Cloud Logging
# ---------------------------------------------------------------------------------------------------------------

def parse_cpu_line(entry: dict) -> tuple[int, int] | None:
    """(cpu ns, rt ns) from a log entry whose textPayload or jsonPayload.message holds "cpu:=<ns>  rt:=<ns>"."""
    text = entry.get("textPayload") or entry.get("jsonPayload", {}).get("message")
    match = CPU_LINE.search(text) if isinstance(text, str) else None
    return (int(match[1]), int(match[2])) if match else None


def read_cpu_logs(session: Session, project: str, service: str, start: datetime, end: datetime,
                  limit: int) -> dict:
    """Per-request CPU and response time of one service from its log lines in [start, end], at most `limit`
    lines (oldest first). truncated = the cap cut lines off."""
    body: dict[str, Any] = {
        "resourceNames": [f"projects/{project}"],
        "filter": (f'resource.type="cloud_run_revision" AND resource.labels.service_name="{service}" '
                   f'AND (textPayload:"cpu:=" OR jsonPayload.message:"cpu:=") '
                   f'AND timestamp>="{rfc3339(start)}" AND timestamp<="{rfc3339(end)}"'),
        "orderBy": "timestamp asc",
        "pageSize": min(LOG_PAGE_SIZE, limit),
    }
    samples: list[tuple[int, int]] = []
    truncated = False
    while True:
        data = _json_or_raise(session.post(LOGGING_URL, json=body, timeout=HTTP_TIMEOUT_S), LOGGING_URL)
        samples += [s for s in map(parse_cpu_line, data.get("entries", [])) if s is not None]
        token = data.get("nextPageToken")
        if len(samples) >= limit:
            truncated = len(samples) > limit or bool(token)
            samples = samples[:limit]
            break
        if not token:
            break
        body = {**body, "pageToken": token}
    if not samples:
        return {"log_n": 0, "log_truncated": False, "log_cpu_mean_s": None, "log_cpu_p50_s": None,
                "log_cpu_p95_s": None, "log_rt_mean_s": None}
    cpu = np.array([c for c, _ in samples], dtype=float) / 1e9
    rt = np.array([r for _, r in samples], dtype=float) / 1e9
    return {
        "log_n": len(samples),
        "log_truncated": truncated,
        "log_cpu_mean_s": float(cpu.mean()),
        "log_cpu_p50_s": float(np.percentile(cpu, 50)),
        "log_cpu_p95_s": float(np.percentile(cpu, 95)),
        "log_rt_mean_s": float(rt.mean()),
    }


# ---------------------------------------------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------------------------------------------

def build_session() -> Session:
    """google.auth Application Default Credentials session (imported here so tests do not need google-auth)."""
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    credentials, _ = google.auth.default(scopes=SCOPES)
    return AuthorizedSession(credentials)


def collect_service(session: Session, project: str, service: str, start: datetime, end: datetime,
                    logs: bool = False, log_limit: int = 3000) -> dict:
    """All metrics of one service for the run [start, end] as one flat dict (see the module docstring).

    The keys of a metric with no series at all are None and the metric is listed in "missing".
    """
    missing: list[str] = []
    incomplete: list[str] = []
    out: dict[str, Any] = {}

    def fetch(metric: str, begin: datetime) -> list[dict]:
        series = list_time_series(session, project, metric, service, begin, end + PAD_AFTER)
        if not series:
            missing.append(metric)
        latest = latest_end(series)
        if latest is None or latest < end + SAMPLE_PERIOD:
            incomplete.append(metric)
        return series

    def put(series: list[dict], values: dict[str, Any]) -> None:
        out.update(values if series else dict.fromkeys(values))

    delta_begin = start - SAMPLE_PERIOD

    series = fetch(REQUEST_COUNT, delta_begin)
    put(series, request_stats(series))

    series = fetch(REQUEST_LATENCIES, delta_begin)
    h = merge_distributions(_distributions(series))
    put(series, {"latency_count": h.count, "latency_mean_ms": h.mean(), "latency_p50_ms": h.quantile(0.50),
                 "latency_p95_ms": h.quantile(0.95), "latency_p99_ms": h.quantile(0.99)})

    series = fetch(BILLABLE_TIME, delta_begin)
    put(series, {"billable_instance_seconds": float(sum(_scalar(p) for _, p in _points(series)))})

    series = fetch(INSTANCE_COUNT, start - GAUGE_LOOKBACK)
    put(series, instance_stats(series, start, end))

    series = fetch(STARTUP_LATENCIES, delta_begin)
    h = merge_distributions(_distributions(series))
    put(series, {"starts": h.count, "startup_mean_ms": h.mean(), "startup_p95_ms": h.quantile(0.95)})

    series = fetch(PENDING, delta_begin)
    h = merge_distributions(_distributions(series))
    over = h.count_above(PENDING_THRESHOLD_MS)
    put(series, {"pending_count": h.count, "pending_p95_ms": h.quantile(0.95), "pending_over_1s": over,
                 "pending_over_1s_frac": over / h.count if h.count else None})

    series = fetch(E2E_LATENCIES, delta_begin)
    h = merge_distributions(_distributions(series))
    has_code = any("response_code" in labels for labels, _ in _points(series))
    n_429 = sum(int(p["value"].get("distributionValue", {}).get("count", 0))
                for labels, p in _points(series) if labels.get("response_code") == "429")
    put(series, {"e2e_count": h.count, "e2e_mean_ms": h.mean(), "e2e_p95_ms": h.quantile(0.95),
                 "e2e_429": n_429 if has_code else None})

    if logs:
        out.update(read_cpu_logs(session, project, service, start, end, log_limit))
    out["missing"] = missing
    out["incomplete"] = incomplete
    return out


def collect(project: str, services: list[str], start: datetime, end: datetime, session: Session | None = None,
            logs: bool = False, log_limit: int = 3000) -> dict:
    """Metrics of every service for the run [start, end]; raises CollectError on an HTTP error."""
    check_inputs(project, services, start, end)
    if session is None:
        session = build_session()
    return {
        "project": project,
        "start": rfc3339(start),
        "end": rfc3339(end),
        "collected_at": rfc3339(datetime.now(UTC)),
        "services": {name: collect_service(session, project, name, start, end, logs, log_limit)
                     for name in services},
    }


# ---------------------------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------------------------

def _fmt(value: Any, spec: str) -> str:
    return "-" if value is None else format(value, spec)


def format_table(result: dict) -> str:
    """Compact per-service summary of a collect() result (incomplete = how many metrics; names in the JSON)."""
    header = (f"{'service':<24} {'requests':>9} {'2xx%':>6} {'billable_s':>11} {'starts':>6} {'inst_max':>8} "
              f"{'pend>1s%':>8} {'cpu_mean_s':>10} {'incomplete':>10}")
    lines = [header, "-" * len(header)]
    for name, s in result["services"].items():
        share, pending = s["share_2xx"], s["pending_over_1s_frac"]
        lines.append(
            f"{name:<24} {_fmt(s['requests_total'], 'd'):>9} {_fmt(share and 100 * share, '.1f'):>6} "
            f"{_fmt(s['billable_instance_seconds'], '.1f'):>11} {_fmt(s['starts'], 'd'):>6} "
            f"{_fmt(s['instances_max'], 'g'):>8} {_fmt(pending and 100 * pending, '.2f'):>8} "
            f"{_fmt(s.get('log_cpu_mean_s'), '.4f'):>10} {len(s['incomplete']):>10}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--project", required=True, help="GCP project id")
    parser.add_argument("--services", required=True, help="comma-separated Cloud Run service names")
    parser.add_argument("--start", required=True, type=parse_time, help="run start, e.g. 2026-12-03T15:00:00Z")
    parser.add_argument("--end", required=True, type=parse_time, help="run end, e.g. 2026-12-03T15:10:00Z")
    parser.add_argument("--out", required=True, type=Path, help="output JSON file")
    parser.add_argument("--logs", action="store_true", help="also read the per-request cpu:= / rt:= log lines")
    parser.add_argument("--log-limit", type=int, default=3000, help="max log lines per service (default 3000)")
    args = parser.parse_args(argv)
    services = [s.strip() for s in args.services.split(",") if s.strip()]
    try:
        check_inputs(args.project, services, args.start, args.end)
    except ValueError as e:
        parser.error(str(e))
    if args.log_limit < 1:
        parser.error("--log-limit must be >= 1")
    try:
        result = collect(args.project, services, args.start, args.end, logs=args.logs, log_limit=args.log_limit)
    except CollectError as e:
        print(f"collect.py: {e}", file=sys.stderr)
        return 1
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(format_table(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
