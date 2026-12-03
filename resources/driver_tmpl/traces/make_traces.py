#!/usr/bin/env python3
"""Build the Azure Functions 2019 and Huawei Cloud 2023 load traces played by ../traceShape.py.

Output: azure2019.csv and huawei2023.csv, one column ``requests`` holding RAW invocation counts
summed over all functions and aggregated in 120-s bins. No rescaling here: traceShape.py min-max
rescales every trace to [shift, shift+mod] users.

Layouts (see README.md):
  twitter-window (default)  494 bins of 120 s starting at minute 450 (07:30) of the chosen day,
                            the same layout as twitter_20210101_730-24_freq120sec.mat (494 samples,
                            120-s bins, 07:30-24:00). traceShape.py sets users = data[t % len] every
                            30 s, so equal length and bin width give the same playback positions.
  fullday730                whole day summed into 720 bins of 120 s, then linearly resampled to
                            730 points (np.interp on evenly spaced positions over bins 0..719).

Raw archives are downloaded once into --raw-dir (keep it OUTSIDE the repo) and checked against the
pinned SHA-256 below; extracted members are cached in <raw-dir>/extracted/.

Usage:
    python3 make_traces.py --raw-dir /path/outside/repo [--out-dir DIR] [--layout twitter-window]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import shutil
import sys
import tarfile
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

MINUTES_PER_DAY = 1440
BIN_MINUTES = 2  # 120-s bins, as the Twitter trace

# Layout of the 2025 Twitter trace (read from the .mat: 494 samples; window inferred from its name).
TWITTER_MAT = "twitter_20210101_730-24_freq120sec.mat"
TWITTER_START_MINUTE = 450  # 07:30
TWITTER_N_BINS = 494
FULLDAY_N_POINTS = 730

# traceShape.py defaults (used only to report which users the 600-s run actually plays).
SHAPE_SHIFT, SHAPE_MOD, SHAPE_DURATION, SHAPE_PERIOD = 10, 500, 600, 30

HUAWEI_N_DAYS = 26


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    archive: str
    sha256: str


AZURE = Source(
    name="azure2019",
    url=(
        "https://github.com/Azure/AzurePublicDataset/releases/download/dataset-functions-2019/"
        "azurefunctions_dataset2019_azurefunctions-dataset2019.tar.xz"
    ),
    archive="azurefunctions-dataset2019.tar.xz",
    sha256="aff8b3ca7240a41a109e4ee598e0a96e45fcb92e7b8395ac19cb3748cd260d89",
)
AZURE_MEMBER = "invocations_per_function_md.anon.d{day:02d}.csv"

HUAWEI = Source(
    name="huawei2023",
    # Google Drive file 1RfkSxt9TddpOHiybEJFwUXfWqpsJyqSK ("Requests per minute", Huawei Public),
    # linked from https://github.com/sir-lab/data-release/blob/main/README_data_release_2023.md
    url=(
        "https://drive.usercontent.google.com/download?"
        "id=1RfkSxt9TddpOHiybEJFwUXfWqpsJyqSK&export=download&confirm=t"
    ),
    archive="public_dataset.zip",
    sha256="3806661b87d9f855336b8cdf2c5fc0a6595fa8ffaa2da792708826a7affe0f93",
)
HUAWEI_MEMBER = "public_dataset/csv_files/requests_minute/day_{day:02d}.csv"


@dataclass(frozen=True)
class DayMinutes:
    """Per-minute request totals of one day, summed over all functions."""

    minutes: np.ndarray  # shape (1440,)
    member: str
    member_sha256: str
    n_functions: int


@dataclass(frozen=True)
class Shape:
    n_points: int
    peak_trough: float
    burst_bin: float
    burst_minute: float | None
    played_users_min: float
    played_users_max: float


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "make_traces/1.0"})
    with urllib.request.urlopen(request, timeout=120) as resp:
        content_type = resp.headers.get("Content-Type", "")
        if content_type.startswith("text/html"):
            raise RuntimeError(f"{url} returned an HTML page instead of the archive (moved or blocked?)")
        with tmp.open("wb") as out:
            shutil.copyfileobj(resp, out, length=1 << 20)
    tmp.replace(dest)


def ensure_archive(raw_dir: Path, source: Source, check_hash: bool) -> tuple[Path, str]:
    path = raw_dir / source.archive
    if not path.exists():
        print(f"[{source.name}] downloading {source.url}", file=sys.stderr)
        download(source.url, path)
    digest = sha256_file(path)
    if check_hash and digest != source.sha256:
        raise RuntimeError(
            f"[{source.name}] sha256 mismatch for {path}: got {digest}, expected {source.sha256}. "
            "The upstream file changed; re-check provenance or pass --skip-hash-check."
        )
    return path, digest


def azure_day(archive: Path, raw_dir: Path, day: int) -> DayMinutes:
    """Sum invocations_per_function_md.anon.dNN.csv over all functions -> 1440 per-minute totals."""
    member = AZURE_MEMBER.format(day=day)
    cached = raw_dir / "extracted" / member  # fixed name: no path taken from the archive
    if not cached.exists():
        cached.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, mode="r:xz") as tar:
            src = tar.extractfile(member)  # raises KeyError if the member is absent
            if src is None:
                raise RuntimeError(f"{member} in {archive} is not a regular file")
            tmp = cached.with_name(cached.name + ".part")
            with tmp.open("wb") as out:
                shutil.copyfileobj(src, out, length=1 << 20)
            tmp.replace(cached)

    expected_cols = [str(m) for m in range(1, MINUTES_PER_DAY + 1)]
    totals = np.zeros(MINUTES_PER_DAY, dtype=np.int64)
    n_rows = 0
    with cached.open(newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        first = header.index("1")
        if header[first:] != expected_cols:
            raise ValueError(f"{member}: expected minute columns 1..1440 after {header[:first]}")
        for row in reader:
            totals += np.array(row[first:], dtype=np.int64)
            n_rows += 1
    return DayMinutes(totals, member, sha256_file(cached), n_rows)


def huawei_parse_day(raw: bytes, day: int) -> tuple[np.ndarray, int, bool, str]:
    """Return (per-minute totals, n_functions, complete?, reason). NaN cells (no data) count as 0."""
    reader = csv.reader(io.StringIO(raw.decode("utf-8")))
    header = next(reader)
    time_col, day_col = header.index("time"), header.index("day")
    func_cols = [i for i in range(len(header)) if i not in (time_col, day_col)]
    totals: list[float] = []
    times: list[int] = []
    empty_minutes = 0
    for row in reader:
        times.append(int(float(row[time_col])))
        cells = [row[i] for i in func_cols]
        values = [float(c) for c in cells if c != ""]
        if not values:
            empty_minutes += 1
        totals.append(float(np.sum(values)) if values else 0.0)
    expected_times = [day * 86400 + 60 * k for k in range(MINUTES_PER_DAY)]
    if times != expected_times:
        return np.asarray(totals), len(func_cols), False, f"{len(times)} rows / non-contiguous minutes"
    if empty_minutes:
        return np.asarray(totals), len(func_cols), False, f"{empty_minutes} minutes without any data"
    return np.asarray(totals), len(func_cols), True, "1440 contiguous minutes, none empty"


def huawei_day(archive: Path, day: int | None) -> tuple[DayMinutes, int, str]:
    """Load one day (or, with day=None, the first complete day) of Huawei Public requests_minute."""
    candidates = range(HUAWEI_N_DAYS) if day is None else [day]
    with zipfile.ZipFile(archive) as zf:
        for d in candidates:
            member = HUAWEI_MEMBER.format(day=d)
            raw = zf.read(member)
            totals, n_functions, complete, reason = huawei_parse_day(raw, d)
            print(f"[huawei2023] day_{d:02d}: {reason}", file=sys.stderr)
            if complete or day is not None:
                return DayMinutes(totals, member, sha256_bytes(raw), n_functions), d, reason
    raise RuntimeError("no complete day found in the Huawei Public requests_minute files")


def to_layout(minutes: np.ndarray, layout: str) -> np.ndarray:
    if minutes.shape != (MINUTES_PER_DAY,):
        raise ValueError(f"expected 1440 per-minute values, got shape {minutes.shape}")
    if layout == "twitter-window":
        stop = TWITTER_START_MINUTE + TWITTER_N_BINS * BIN_MINUTES
        return minutes[TWITTER_START_MINUTE:stop].reshape(TWITTER_N_BINS, BIN_MINUTES).sum(axis=1)
    if layout == "fullday730":
        bins = minutes.reshape(-1, BIN_MINUTES).sum(axis=1)  # 720 bins
        positions = np.linspace(0, len(bins) - 1, FULLDAY_N_POINTS)
        return np.interp(positions, np.arange(len(bins)), bins)
    raise ValueError(f"unknown layout {layout!r}")


def window_minutes(minutes: np.ndarray, layout: str) -> np.ndarray:
    """Per-minute data covered by the layout (for the per-minute burstiness)."""
    if layout == "twitter-window":
        return minutes[TWITTER_START_MINUTE : TWITTER_START_MINUTE + TWITTER_N_BINS * BIN_MINUTES]
    return minutes


def shape_stats(series: np.ndarray, minutes: np.ndarray | None = None) -> Shape:
    """Peak/trough = max/min; burstiness = max |x[i+1]-x[i]| / mean(x) (per bin and per minute);
    played users = what traceShape.py sets during a 600-s run (data[t % n] every 30 s, rescaled)."""
    x = np.asarray(series, dtype=float)
    if x.min() <= 0:
        raise ValueError("trace has a non-positive bin: peak/trough undefined")
    burst_minute = None
    if minutes is not None:
        m = np.asarray(minutes, dtype=float)
        burst_minute = float(np.abs(np.diff(m)).max() / m.mean())
    users = (x - x.min()) / (x.max() - x.min()) * SHAPE_MOD + SHAPE_SHIFT
    played = users[[t % len(x) for t in range(0, SHAPE_DURATION + 1, SHAPE_PERIOD)]]
    return Shape(
        n_points=len(x),
        peak_trough=float(x.max() / x.min()),
        burst_bin=float(np.abs(np.diff(x)).max() / x.mean()),
        burst_minute=burst_minute,
        played_users_min=float(played.min()),
        played_users_max=float(played.max()),
    )


def write_trace_csv(path: Path, values: np.ndarray) -> None:
    integral = bool(np.all(values == np.round(values)))
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(["requests"])
        for v in values:
            writer.writerow([int(round(v))] if integral else [f"{v:.3f}"])


def twitter_series(driver_dir: Path) -> np.ndarray | None:
    try:
        from scipy.io import loadmat
    except ImportError:
        print("scipy not available: Twitter stats skipped", file=sys.stderr)
        return None
    return np.asarray(loadmat(str(driver_dir / TWITTER_MAT))["tweets"][0], dtype=float)


def fmt_shape(label: str, s: Shape) -> str:
    minute = "n/a" if s.burst_minute is None else f"{s.burst_minute:.3f}"
    return (
        f"| {label} | {s.n_points} | {s.peak_trough:.2f} | {s.burst_bin:.3f} | {minute} | "
        f"{s.played_users_min:.0f}-{s.played_users_max:.0f} |"
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--raw-dir", type=Path, required=True, help="cache for raw archives (outside the repo)")
    parser.add_argument("--out-dir", type=Path, default=here, help="where to write the CSVs (default: this dir)")
    parser.add_argument("--layout", choices=["twitter-window", "fullday730"], default="twitter-window")
    parser.add_argument("--azure-day", type=int, default=1, help="Azure day file dNN, 1..14 (default 1)")
    parser.add_argument(
        "--huawei-day", type=int, default=None, help="Huawei day_NN, 0..25 (default: first complete day)"
    )
    parser.add_argument("--skip-hash-check", action="store_true", help="do not enforce the pinned archive sha256")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    raw_dir: Path = args.raw_dir.expanduser().resolve()
    out_dir: Path = args.out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    check_hash = not args.skip_hash_check

    azure_archive, azure_sha = ensure_archive(raw_dir / "azure", AZURE, check_hash)
    azure = azure_day(azure_archive, raw_dir / "azure", args.azure_day)

    huawei_archive, huawei_sha = ensure_archive(raw_dir / "huawei", HUAWEI, check_hash)
    huawei, huawei_day_used, huawei_reason = huawei_day(huawei_archive, args.huawei_day)

    rows = []
    print(f"layout: {args.layout}")
    for source, archive_sha, day_label, data in (
        (AZURE, azure_sha, f"d{args.azure_day:02d}", azure),
        (HUAWEI, huawei_sha, f"day_{huawei_day_used:02d} ({huawei_reason})", huawei),
    ):
        series = to_layout(data.minutes, args.layout)
        out = out_dir / f"{source.name}.csv"
        write_trace_csv(out, series)
        print(f"[{source.name}] archive {source.archive} sha256 {archive_sha}")
        print(f"[{source.name}] member  {data.member} sha256 {data.member_sha256} ({data.n_functions} functions)")
        print(f"[{source.name}] day {day_label}; per-minute total min/max {data.minutes.min():.0f}/{data.minutes.max():.0f}")
        print(f"[{source.name}] wrote {out} ({len(series)} rows) sha256 {sha256_file(out)}")
        rows.append(fmt_shape(source.name, shape_stats(series, window_minutes(data.minutes, args.layout))))

    tw = twitter_series(Path(__file__).resolve().parent.parent)
    if tw is not None:
        rows.insert(0, fmt_shape("twitter (2025)", shape_stats(tw)))
    print("| trace | points | peak/trough | burst per 120-s bin | burst per minute | played users (600-s run) |")
    print("|---|---|---|---|---|---|")
    print("\n".join(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
