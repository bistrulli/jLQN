"""Robustness of the lane runner (user 2026-12-04 13:34): retries on transient Google API errors, collection of a run
that ran but was not collected, DONE only for a complete system.

    /usr/bin/python3 -m pytest -q campaign/tests/test_robust.py
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import campaign as C  # noqa: E402


class _Resp:
    def __init__(self, code: int):
        self.status_code = code


class _HTTPError(OSError):  # requests.HTTPError is an OSError with a .response
    def __init__(self, code: int):
        super().__init__(f"{code} Server Error")
        self.response = _Resp(code)


class TransportError(Exception):  # google.auth.exceptions.TransportError, matched by name
    pass


@pytest.mark.parametrize("err, want", [
    (_HTTPError(503), True), (_HTTPError(500), True), (_HTTPError(429), True),
    (_HTTPError(403), False), (_HTTPError(404), False),
    (ConnectionResetError("reset"), True), (TimeoutError("slow"), True), (OSError("net"), True),
    (TransportError("metadata"), True), (ValueError("bad"), False), (KeyError("x"), False),
])
def test_transient(err, want):
    assert C.transient(err) is want


def _flaky(errors: list[BaseException], value: int = 7):
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if errors:
            raise errors.pop(0)
        return value
    return fn, calls


def test_retry_recovers_from_transient_errors():
    sleeps, logs = [], []
    fn, calls = _flaky([_HTTPError(503), _HTTPError(503)])
    assert C.retry(fn, "check", logs.append, sleep=sleeps.append) == 7
    assert calls["n"] == 3 and sleeps == [30, 60] and len(logs) == 2


def test_retry_raises_permanent_errors_at_once():
    sleeps = []
    fn, calls = _flaky([_HTTPError(403)])
    with pytest.raises(OSError):
        C.retry(fn, "check", lambda m: None, sleep=sleeps.append)
    assert calls["n"] == 1 and sleeps == []


def test_retry_gives_up_after_the_last_attempt():
    sleeps = []
    fn, calls = _flaky([_HTTPError(503)] * 9)
    with pytest.raises(OSError):
        C.retry(fn, "check", lambda m: None, attempts=5, sleep=sleeps.append)
    assert calls["n"] == 5 and sleeps == [30, 60, 120, 240]


def _lane(tmp_path: Path) -> C.Lane:
    lane = object.__new__(C.Lane)
    lane.lane, lane.dry, lane.base = "wl", True, tmp_path
    lane.res_root = tmp_path / "res"
    lane.log_lock, lane.git_lock = threading.Lock(), threading.Lock()
    lane.ready_at = {}
    lane.deleted, lane.pushed = [], []
    lane.delete = lambda s: lane.deleted.append(s["sid"])
    lane.push = lambda paths, msg: lane.pushed.append(msg)
    return lane


SYSTEM = {"sid": "a19", "runs": [{"variant": "nc", "trace": "twitter", "label": "NC_twitter"},
                                 {"variant": "gcr", "trace": "twitter", "label": "GCR_twitter"}]}


def test_finish_writes_done_only_when_every_run_is_collected(tmp_path):
    lane = _lane(tmp_path)
    d = lane.res_root / "a19"
    d.mkdir(parents=True)
    (d / "NC_twitter_cloud.json").write_text("{}")
    lane.finish(SYSTEM, [], d / "DONE")
    assert not (d / "DONE").exists() and lane.deleted == ["a19"]
    assert "INCOMPLETE a19: ['GCR_twitter']" in (tmp_path / "campaign.log").read_text()
    (d / "GCR_twitter_cloud.json").write_text("{}")
    lane.finish(SYSTEM, [], d / "DONE")
    assert (d / "DONE").exists() and lane.pushed == ["wl a19 DONE"]


class _Ex:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *args):
        self.calls.append((fn, args))
        return "future"


def test_a_run_that_ran_but_was_not_collected_is_collected_not_rerun(tmp_path):
    lane = _lane(tmp_path)
    lane.sh = lambda *a, **k: pytest.fail("the run must not be executed again")
    d = lane.res_root / "a19"
    d.mkdir(parents=True)
    meta = {"label": "NC_twitter", "t0": "2026-12-04T06:44:06Z", "t1": "2026-12-04T06:54:07Z", "services": ["x"]}
    (d / "NC_twitter_window.json").write_text(json.dumps(meta))
    pending, ex = [], _Ex()
    lane.run_one(SYSTEM, SYSTEM["runs"][0], pending, ex)
    assert pending == ["future"] and ex.calls == [(lane.collect_later, (SYSTEM, meta))]
