"""Tests for resources/driver_tmpl/traceShape.py: trace loading, rescaling, WL_TRACE selection.

locust is not required: a stub ``locust.LoadTestShape`` is injected into sys.modules, so these tests
exercise the pure loading / rescaling / playback logic, not the real Locust runner.

Run (no bytecode or pytest cache written into the repo):
    PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider campaign/tests/test_traceshape.py
"""
from __future__ import annotations

import csv
import importlib.util
import sys
import types
from pathlib import Path

import numpy as np
import pytest
from scipy.io import loadmat

DRIVER_DIR = Path(__file__).resolve().parents[2] / "resources" / "driver_tmpl"
TRACE_SHAPE = DRIVER_DIR / "traceShape.py"
TWITTER_MAT = "twitter_20210101_730-24_freq120sec.mat"
SHIFT, MOD, DURATION = 10, 500, 600


class _StubLoadTestShape:
    """Minimal stand-in for locust.LoadTestShape: only what traceShape uses."""

    def __init__(self) -> None:
        self.run_time = 0.0

    def get_run_time(self) -> float:
        return self.run_time


@pytest.fixture
def trace_shape_cls(monkeypatch: pytest.MonkeyPatch) -> type:
    stub = types.ModuleType("locust")
    stub.LoadTestShape = _StubLoadTestShape
    monkeypatch.setitem(sys.modules, "locust", stub)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # no __pycache__ in driver_tmpl
    monkeypatch.delenv("WL_TRACE", raising=False)
    monkeypatch.delenv("WL_LOAD_SCALE", raising=False)
    spec = importlib.util.spec_from_file_location("traceShape_under_test", TRACE_SHAPE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.traceShape


def rescale_2025(raw: np.ndarray) -> list[float]:
    """The 2025 rescaling, restated independently of the module under test."""
    mx, mn = max(raw), min(raw)
    return [(v - mn) / (mx - mn) * MOD + SHIFT for v in raw]


def read_requests_column(path: Path) -> np.ndarray:
    with path.open(newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["requests"], f"unexpected header in {path}: {rows[0]}"
    return np.array([float(r[0]) for r in rows[1:]])


def twitter_raw() -> np.ndarray:
    return loadmat(str(DRIVER_DIR / TWITTER_MAT))["tweets"][0]


def test_default_is_2025_behaviour(trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(DRIVER_DIR)  # 2025: default traceFile is relative to Locust's CWD
    shape = trace_shape_cls()
    raw = twitter_raw()
    assert shape.traceFile == TWITTER_MAT
    assert len(raw) == 494
    assert shape.maxIndex == len(shape.data) == 494
    assert list(shape.data) == rescale_2025(raw)
    assert min(shape.data) == SHIFT and max(shape.data) == SHIFT + MOD
    assert (shape.mod, shape.shift, shape.duration) == (MOD, SHIFT, DURATION)


@pytest.mark.parametrize("name", ["azure2019", "huawei2023"])
def test_wl_trace_name_loads_csv(
    trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    monkeypatch.chdir(tmp_path)  # names resolve next to traceShape.py, not in the CWD
    monkeypatch.setenv("WL_TRACE", name)
    shape = trace_shape_cls()
    csv_path = DRIVER_DIR / "traces" / f"{name}.csv"
    raw = read_requests_column(csv_path)
    assert Path(shape.traceFile) == csv_path
    assert len(raw) == len(shape.data) == shape.maxIndex == len(twitter_raw())
    assert np.all(raw > 0) and np.all(raw == np.round(raw))  # raw counts, not rescaled
    assert np.allclose(shape.data, rescale_2025(raw), rtol=0, atol=1e-9)
    assert min(shape.data) == SHIFT and max(shape.data) == SHIFT + MOD


def test_wl_trace_twitter_name_matches_default(
    trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WL_TRACE", "twitter")
    shape = trace_shape_cls()
    assert Path(shape.traceFile) == DRIVER_DIR / TWITTER_MAT
    assert list(shape.data) == rescale_2025(twitter_raw())


def test_wl_trace_path_to_csv(trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    trace = tmp_path / "custom.csv"
    trace.write_text("requests\n4\n2\n8\n6\n10\n")
    monkeypatch.setenv("WL_TRACE", str(trace))
    shape = trace_shape_cls()
    assert shape.traceFile == str(trace)
    assert list(shape.data) == [135.0, 10.0, 385.0, 260.0, 510.0]


def test_wl_trace_unknown_name_fails_loudly(trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(DRIVER_DIR)
    monkeypatch.setenv("WL_TRACE", "azure2091")  # typo must not fall back to Twitter
    with pytest.raises(FileNotFoundError):
        trace_shape_cls()


@pytest.mark.parametrize("name", [None, "azure2019", "huawei2023"])
def test_playback_mechanism_unchanged(
    trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch, name: str | None
) -> None:
    monkeypatch.chdir(DRIVER_DIR)
    if name is not None:
        monkeypatch.setenv("WL_TRACE", name)
    shape = trace_shape_cls()
    expected_file = TWITTER_MAT if name is None else f"{name}.csv"
    assert Path(shape.traceFile).name == expected_file
    n = len(shape.data)
    for t, expected_idx in [(0.2, 0), (30.7, 30), (480.0, 480), (510.0, 510 % n), (600.0, 600 % n)]:
        shape.run_time = t
        assert shape.tick() == (shape.data[expected_idx], 1)
    shape.run_time = 31.0  # not a multiple of 30: users unchanged since the last set-point
    assert shape.tick() == (shape.data[600 % n], 1)
    shape.run_time = 601.0
    assert shape.tick() is None


@pytest.mark.parametrize("raw", ["", "1", "1.0"])
def test_load_scale_one_is_2025_behaviour(
    trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.chdir(DRIVER_DIR)
    monkeypatch.setenv("WL_LOAD_SCALE", raw)
    shape = trace_shape_cls()
    assert list(shape.data) == rescale_2025(twitter_raw())
    assert shape.scale == 1.0


@pytest.mark.parametrize("name", [None, "azure2019"])
def test_load_scale_scales_users(
    trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch, name: str | None
) -> None:
    monkeypatch.chdir(DRIVER_DIR)
    if name is not None:
        monkeypatch.setenv("WL_TRACE", name)
    full = list(trace_shape_cls().data)
    monkeypatch.setenv("WL_LOAD_SCALE", "0.2")
    shape = trace_shape_cls()
    assert np.allclose(shape.data, [0.2 * v for v in full], rtol=0, atol=1e-9)
    assert np.isclose(max(shape.data), 0.2 * (SHIFT + MOD)) and np.isclose(min(shape.data), 0.2 * SHIFT)
    shape.run_time = 30.0
    assert shape.tick() == (shape.data[30], 1)


@pytest.mark.parametrize("raw", ["0", "-0.5", "1.5", "abc"])
def test_load_scale_invalid_fails_loudly(
    trace_shape_cls: type, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.chdir(DRIVER_DIR)
    monkeypatch.setenv("WL_LOAD_SCALE", raw)
    with pytest.raises(ValueError):
        trace_shape_cls()
