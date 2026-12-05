"""cost_scan.py against a stub gcloud: HIGH for running/idle-billed resources, LOW for stopped VMs, exit status."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "cost_scan.py"

DATA = {
    "auth list": [{"account": "a", "status": "ACTIVE"}],
    "projects list": [{"projectId": "p1", "lifecycleState": "ACTIVE"}, {"projectId": "p2", "lifecycleState": "ACTIVE"},
                      {"projectId": "gone", "lifecycleState": "DELETE_REQUESTED"}],
    "services list p1": [{"config": {"name": n}} for n in ("compute.googleapis.com", "container.googleapis.com",
                                                           "run.googleapis.com", "sqladmin.googleapis.com")],
    "services list p2": [{"config": {"name": "compute.googleapis.com"}}],
    "compute instances list p1": [
        {"name": "big", "zone": "z/us-central1-a", "status": "RUNNING", "machineType": "m/c2-standard-16",
         "guestAccelerators": [{"acceleratorType": "a/nvidia-t4", "acceleratorCount": 1}], "disks": [{"diskSizeGb": "200"}]},
        {"name": "off", "zone": "z/us-central1-a", "status": "TERMINATED", "machineType": "m/e2-small",
         "disks": [{"diskSizeGb": "50"}]}],
    "compute instances list p2": [],
    "container clusters list p1": [{"name": "k", "location": "europe-west1", "status": "RUNNING", "currentNodeCount": 3}],
    "run services list p1": [
        {"metadata": {"name": "idle", "labels": {"cloud.googleapis.com/location": "us-central1"}},
         "spec": {"template": {"metadata": {"annotations": {}}}}},
        {"metadata": {"name": "warm", "labels": {"cloud.googleapis.com/location": "us-central1"}},
         "spec": {"template": {"metadata": {"annotations": {"autoscaling.knative.dev/minScale": "2"}}}}}],
    "sql instances list p1": [{"name": "db", "state": "RUNNABLE", "region": "us-central1",
                               "settings": {"tier": "db-custom-4-16384", "activationPolicy": "ALWAYS"}}],
}


def stub(tmp: Path, data: dict) -> dict:
    (tmp / "data.json").write_text(json.dumps(data))
    g = tmp / "gcloud"
    g.write_text(f"""#!{sys.executable}
import json, sys
a = [x for x in sys.argv[1:] if not x.startswith("--")]
p = sys.argv[sys.argv.index("--project") + 1] if "--project" in sys.argv else None
key = " ".join(x for x in a if x != p)
key = key + (" " + p if p else "")
for k in (key, " ".join(x for x in a if x != p)):
    d = json.load(open({str(tmp / 'data.json')!r}))
    if k in d:
        print(json.dumps(d[k])); sys.exit(0)
print("ERROR: no stub for " + key, file=sys.stderr); sys.exit(1)
""")
    g.chmod(0o755)
    return {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}


def test_reports_high_and_low(tmp_path: Path) -> None:
    p = subprocess.run([sys.executable, str(SCRIPT), "scan"], env=stub(tmp_path, DATA), capture_output=True, text=True)
    assert p.returncode == 1, p.stdout + p.stderr
    high = [ln for ln in p.stdout.splitlines() if ln.startswith("HIGH")]
    low = [ln for ln in p.stdout.splitlines() if ln.startswith("LOW")]
    assert len(high) == 4  # running VM, GKE cluster, min-instance Cloud Run, SQL on
    assert any("big" in ln and "GPU 1x nvidia-t4" in ln for ln in high)
    assert any("warm" in ln and "min 2" in ln for ln in high)
    assert not any(" idle " in ln for ln in high + low)  # min 0: free when idle, not listed
    assert len(low) == 1 and "off" in low[0]
    assert "2 projects scanned" in p.stdout  # the project being deleted is skipped
    assert "50 GB of disk" in p.stdout


def test_nothing_expensive_exits_0(tmp_path: Path) -> None:
    data = {k: v for k, v in DATA.items() if not k.endswith(" p1")} | {
        "projects list": [{"projectId": "p2", "lifecycleState": "ACTIVE"}]}
    p = subprocess.run([sys.executable, str(SCRIPT), "scan"], env=stub(tmp_path, data), capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "nothing running that costs much" in p.stdout


def test_unreadable_project_is_reported_not_fatal(tmp_path: Path) -> None:
    data = {k: v for k, v in DATA.items() if k != "services list p2"}
    p = subprocess.run([sys.executable, str(SCRIPT), "scan"], env=stub(tmp_path, data), capture_output=True, text=True)
    assert p.returncode == 1
    assert "p2: enabled APIs not readable" in p.stdout
