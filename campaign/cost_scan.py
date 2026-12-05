"""Read-only scan of EVERY Google Cloud project of the logged-in account for resources that cost money while running.

Usage (on a machine with `gcloud auth login`; nothing is created, changed, enabled or deleted):
    python3 campaign/cost_scan.py scan [--project ID ...]      DRY_RUN=1 prints the gcloud calls without running them

Looks only at the APIs a project has enabled (no "enable the API?" prompt can appear) and reports:
  HIGH  running VMs (machine type, GPUs, spot or not), GKE clusters (cluster fee + nodes), Cloud SQL instances that are
        on, Memorystore Redis instances, Cloud Run services / Cloud Functions with min instances > 0 (billed when idle)
  LOW   stopped VMs (only their disks are billed), with the disk size
Not covered: Vertex AI endpoints, BigQuery, storage buckets, network egress (see the Billing reports for those).
Exit status: 0 nothing HIGH, 1 something HIGH (listed under WHAT TO LOOK AT), 2 gcloud missing or not logged in.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

DRY = os.environ.get("DRY_RUN") == "1"


@dataclass
class Finding:
    level: str  # HIGH | LOW
    project: str
    kind: str
    name: str
    where: str
    state: str
    detail: str


def gcloud(*args: str) -> tuple[Any, str]:
    """Run a read-only gcloud call with JSON output -> (parsed, error first line)."""
    cmd = ["gcloud", *args, "--format=json", "--quiet"]
    if DRY:
        print("DRY_RUN:", " ".join(cmd))
        return [], ""
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                       env={**os.environ, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"})
    if p.returncode != 0:
        return None, (p.stderr.strip().splitlines() or ["error"])[-1][:160]
    try:
        return json.loads(p.stdout or "[]"), ""
    except json.JSONDecodeError:
        return None, "unreadable output"


def tail(url: str) -> str:
    return (url or "").rstrip("/").split("/")[-1]


def scan_project(pid: str, out: list[Finding], errors: list[str]) -> None:
    svc, err = gcloud("services", "list", "--enabled", "--project", pid)
    if svc is None:
        errors.append(f"{pid}: enabled APIs not readable ({err})")
        return
    on = {s.get("config", {}).get("name", "") for s in svc} if not DRY else {
        "compute.googleapis.com", "container.googleapis.com", "run.googleapis.com", "cloudfunctions.googleapis.com",
        "sqladmin.googleapis.com", "redis.googleapis.com"}

    def call(api: str, *args: str) -> list:
        if api not in on:
            return []
        res, e = gcloud(*args, "--project", pid)
        if res is None:
            errors.append(f"{pid}: {api} not readable ({e})")
            return []
        return res if isinstance(res, list) else []

    for vm in call("compute.googleapis.com", "compute", "instances", "list"):
        gpus = ", ".join(f"{g.get('acceleratorCount')}x {tail(g.get('acceleratorType', ''))}"
                         for g in vm.get("guestAccelerators") or [])
        disk = sum(int(d.get("diskSizeGb") or 0) for d in vm.get("disks") or [])
        spot = (vm.get("scheduling") or {}).get("provisioningModel") == "SPOT" or (vm.get("scheduling") or {}).get("preemptible")
        detail = f"{tail(vm.get('machineType', ''))}{' SPOT' if spot else ''}{', GPU ' + gpus if gpus else ''}, disk {disk} GB"
        running = vm.get("status") in ("RUNNING", "PROVISIONING", "STAGING", "REPAIRING")
        out.append(Finding("HIGH" if running else "LOW", pid, "VM", vm.get("name", "?"), tail(vm.get("zone", "")),
                           vm.get("status", "?"), detail))
    for c in call("container.googleapis.com", "container", "clusters", "list"):
        auto = (c.get("autopilot") or {}).get("enabled")
        out.append(Finding("HIGH", pid, "GKE", c.get("name", "?"), c.get("location", "?"), c.get("status", "?"),
                           f"{'autopilot' if auto else 'standard'}, nodes {c.get('currentNodeCount', '?')}"))
    for s in call("run.googleapis.com", "run", "services", "list"):
        md = s.get("metadata") or {}
        tmpl = ((s.get("spec") or {}).get("template") or {}).get("metadata") or {}
        ann, tann = md.get("annotations") or {}, tmpl.get("annotations") or {}
        mins = max(int(ann.get("run.googleapis.com/minScale") or 0), int(tann.get("autoscaling.knative.dev/minScale") or 0))
        if mins > 0:
            always = tann.get("run.googleapis.com/cpu-throttling") == "false"
            out.append(Finding("HIGH", pid, "Cloud Run", md.get("name", "?"),
                               (md.get("labels") or {}).get("cloud.googleapis.com/location", "?"), "min instances",
                               f"min {mins}{', CPU always allocated' if always else ''}"))
    for f in call("cloudfunctions.googleapis.com", "functions", "list"):
        mins = max(int(f.get("minInstances") or 0), int((f.get("serviceConfig") or {}).get("minInstanceCount") or 0))
        if mins > 0:
            out.append(Finding("HIGH", pid, "Function", tail(f.get("name", "?")), f.get("environment", "?"),
                               "min instances", f"min {mins}"))
    for db in call("sqladmin.googleapis.com", "sql", "instances", "list"):
        st = db.get("settings") or {}
        on_now = db.get("state") == "RUNNABLE" and st.get("activationPolicy", "ALWAYS") != "NEVER"
        out.append(Finding("HIGH" if on_now else "LOW", pid, "Cloud SQL", db.get("name", "?"), db.get("region", "?"),
                           f"{db.get('state', '?')}/{st.get('activationPolicy', '?')}", st.get("tier", "?")))
    for r in call("redis.googleapis.com", "redis", "instances", "list", "--region=-"):
        out.append(Finding("HIGH", pid, "Redis", tail(r.get("name", "?")), r.get("locationId", "?"), r.get("state", "?"),
                           f"{r.get('tier', '?')}, {r.get('memorySizeGb', '?')} GB"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scan", help="scan every project (or only --project ID ...)")
    sc.add_argument("--project", nargs="*", help="only these project IDs")
    a = ap.parse_args()
    if not shutil.which("gcloud"):
        print("cost_scan: gcloud not found (install the Google Cloud SDK)", file=sys.stderr)
        return 2
    if not DRY:
        acct, _ = gcloud("auth", "list", "--filter=status:ACTIVE")
        if not acct:
            print("cost_scan: no active gcloud account: run gcloud auth login", file=sys.stderr)
            return 2
    if a.project:
        pids = a.project
    else:
        projs, err = gcloud("projects", "list")
        if projs is None:
            print(f"cost_scan: cannot list projects ({err})", file=sys.stderr)
            return 2
        pids = sorted(p["projectId"] for p in projs if p.get("lifecycleState", "ACTIVE") == "ACTIVE") if not DRY else ["PROJECT"]
    out: list[Finding] = []
    errors: list[str] = []
    for i, pid in enumerate(pids, 1):
        print(f"[{i}/{len(pids)}] {pid}", file=sys.stderr)
        scan_project(pid, out, errors)
    if DRY:
        return 0
    out.sort(key=lambda f: (f.level != "HIGH", f.project, f.kind, f.name))
    print(f"\n{len(pids)} projects scanned")
    if out:
        w = [max(len(getattr(f, k)) for f in out) for k in ("project", "kind", "name", "where", "state")]
        print(f"{'LEVEL':5s}  {'PROJECT':{w[0]}s}  {'TYPE':{w[1]}s}  {'NAME':{w[2]}s}  {'WHERE':{w[3]}s}  {'STATE':{w[4]}s}  DETAIL")
        for f in out:
            print(f"{f.level:5s}  {f.project:{w[0]}s}  {f.kind:{w[1]}s}  {f.name:{w[2]}s}  {f.where:{w[3]}s}  {f.state:{w[4]}s}  {f.detail}")
    high = [f for f in out if f.level == "HIGH"]
    low = [f for f in out if f.level == "LOW"]
    print("\nWHAT TO LOOK AT")
    if high:
        print(f"  {len(high)} item(s) billed while running or idle (HIGH above): stop or delete them if not needed")
    else:
        print("  nothing running that costs much (no running VM, GKE cluster, SQL/Redis, min-instance service)")
    if low:
        print(f"  {len(low)} stopped VM(s)/database(s): only disks billed, {sum(int(f.detail.rsplit('disk ', 1)[-1].split()[0]) for f in low if 'disk ' in f.detail)} GB of disk in all")
    if errors:
        print(f"  {len(errors)} part(s) not readable (permissions?):")
        for e in errors:
            print(f"    {e}")
    return 1 if high else 0


if __name__ == "__main__":
    sys.exit(main())
