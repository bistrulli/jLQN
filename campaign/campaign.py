"""FGCS 2026 GCR campaign runner, option B: one process per lane on the loader VM (systemd unit wl-lane@<lane>).

    python3 campaign/campaign.py run <lane> [--dry-run] [--only SID ...] [--include-optional]
    python3 campaign/campaign.py status [--results DIR]

Queue: campaign/queue/<lane>.json (frozen on the Mac by Wless/audit/2026-12-03/campaign/make_queue.py). For each
system, in queue order:
  1. generate every variant (configuration) with the 2025 generator jar and its own name prefix (e.g. s05nc-entr1);
  2. deploy every function of every variant with the 2025 deploy.sh (1 vCPU, 1024MB, max 100, min 0), then the 2025
     update.sh with the configuration (concurrency, max 400, min 0; PRCP also --cpu/--memory), then check it with
     `gcloud run services describe` (the configuration actually applied is what the cost uses);
     the next system is generated and deployed in the background while the current one runs;
  3. for each run (variant, trace), in the frozen order: wait until every service of the variant has 0 instances
     (Cloud Monitoring instance_count), run Locust exactly as the 2025 profile.sh trace branch (SimpleWorkload.py +
     traceShape.py, WL_TRACE selects the trace), export the 2025 Prometheus metrics (export_function_metrics.py
     --prefix), and at t1 + 540 s collect the run from Cloud Monitoring/Logging (collect.py), compute the gates and
     commit + push the run to the branch results-<lane> (results-2026/<lane>/<sid>/<label>_*);
  4. delete the system's functions after its last collection.
Rerun to resume: a run with its <label>_cloud.json already in the results is skipped; one with only its _window.json
(it ran, its collection was lost) is collected, not run again; deployed functions are reused. A system gets its DONE
marker only when every run is collected, so the next start completes an INCOMPLETE one. Transient Google API errors
in the zero-instance check are retried (retry()).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")
REPO =Path(__file__).resolve().parents[1]
JAR = REPO / "target" / "jLQN-0.0.1-SNAPSHOT.jar"
HOME = Path.home()
P_CPU, P_GIB = 0.000024, 0.0000025  # Cloud Run Tier 1, request-based billing, $ per vCPU-s and GiB-s
RUN_S, COLLECT_AFTER_S, ZERO_WAIT_S, SETTLE_S = 600, 540, 1800, 240
DEPLOY_WORKERS = 6
CORE_METRICS = {"request_count", "container/billable_instance_time"}
GATES = ("not_from_zero", "short_run", "incomplete", "delivery_low", "service_time_off", "loader_cpu", "censored",
         "throttled")


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def transient(e: BaseException) -> bool:
    """A Google API error worth retrying: HTTP 429/5xx, a connection error or timeout, a token-refresh hiccup."""
    code = getattr(getattr(e, "response", None), "status_code", None)
    if code is not None:
        return code == 429 or code >= 500
    return isinstance(e, OSError) or type(e).__name__ in ("TransportError", "RefreshError")


def retry(fn: Callable[[], T], what: str, log: Callable[[str], None], attempts: int = 5, first_wait_s: float = 30,
          sleep: Callable[[float], None] = time.sleep) -> T:
    """fn() retried on transient errors (waits 30, 60, 120, 240 s); any other error is raised at once.
    Campaign 2026-12-04: one HTTP 503 from Cloud Monitoring in the zero-instance check skipped a19 NC_twitter."""
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if not transient(e) or i == attempts - 1:
                raise
            wait = first_wait_s * 2 ** i
            log(f"{what} failed ({str(e)[:160]}); retry {i + 2}/{attempts} in {wait:.0f} s")
            sleep(wait)
    raise ValueError(f"retry: attempts must be >= 1, got {attempts}")


class Lane:
    def __init__(self, lane: str, dry: bool):
        self.lane, self.dry = lane, dry
        self.q = json.loads((REPO / "campaign" / "queue" / f"{lane}.json").read_text())
        self.project, self.region = self.q["project"], self.q["region"]
        self.base = HOME / "lanes" / lane
        self.work = self.base / "work"
        self.res_repo = self.base / "results"
        self.res_root = self.res_repo / "results-2026" / lane
        self.fn_sa = f"wl-functions@{self.project}.iam.gserviceaccount.com"
        self.git_lock = threading.Lock()
        self.ready_at: dict[str, float] = {}  # sid -> time the last update of its deploy finished
        self.log_lock = threading.Lock()
        self.base.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- utilities
    def log(self, msg: str) -> None:
        line = f"{iso(now())} [{self.lane}] {msg}"
        with self.log_lock:
            print(line, flush=True)
            with (self.base / "campaign.log").open("a") as fh:
                fh.write(line + "\n")

    def sh(self, cmd: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int = 1800,
           check: bool = True, out: Path | None = None) -> subprocess.CompletedProcess:
        if self.dry:  # every external command is printed, not run (generation runs for real, not through sh)
            self.log("DRY " + " ".join(cmd) + (f"  (cwd {cwd})" if cwd else ""))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        # one gcloud config dir per thread: many gcloud processes sharing ~/.config/gcloud crash on its sqlite
        # caches (first pilot); on the VM a fresh dir uses the metadata-server credentials of the loader SA
        cfg = self.base / "gcloud" / f"t{threading.get_ident()}"
        cfg.mkdir(parents=True, exist_ok=True)
        full_env = {**os.environ, "CLOUDSDK_CONFIG": str(cfg), "CLOUDSDK_CORE_DISABLE_PROMPTS": "1", **(env or {})}
        r = subprocess.run(cmd, cwd=cwd, env=full_env, timeout=timeout, capture_output=True, text=True)
        if out is not None:
            out.write_text(r.stdout + "\n--- stderr ---\n" + r.stderr)
        if check and r.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd[:4])}... exit {r.returncode}: {r.stderr[-800:]}")
        return r

    # ---------------------------------------------------------------- results branch
    def prepare_results(self) -> None:
        if self.dry:
            self.res_root.mkdir(parents=True, exist_ok=True)
            return
        branch = f"results-{self.lane}"
        if not (self.res_repo / ".git").exists():
            url = "git@github.com:bistrulli/jLQN.git"
            r = subprocess.run(["git", "clone", "-q", "-b", branch, url, str(self.res_repo)], capture_output=True, text=True)
            if r.returncode != 0:  # first time: start the branch from the campaign branch
                self.sh(["git", "clone", "-q", "-b", "fgcs-campaign", url, str(self.res_repo)])
                self.sh(["git", "checkout", "-q", "-b", branch], cwd=self.res_repo)
            self.sh(["git", "config", "user.name", f"wl-loader-{self.lane}"], cwd=self.res_repo)
            self.sh(["git", "config", "user.email", "wl-loader@users.noreply.github.com"], cwd=self.res_repo)
        self.res_root.mkdir(parents=True, exist_ok=True)

    def push(self, paths: list[Path], message: str) -> None:
        with self.git_lock:
            if self.dry:
                self.log(f"DRY git commit+push: {message}")
                return
            self.sh(["git", "add", "-A", *[str(p) for p in paths]], cwd=self.res_repo)
            if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=self.res_repo).returncode == 0:
                return
            self.sh(["git", "commit", "-q", "-m", message], cwd=self.res_repo)
            for attempt in range(5):
                r = subprocess.run(["git", "push", "-q", "origin", f"HEAD:results-{self.lane}"], cwd=self.res_repo,
                                   capture_output=True, text=True)
                if r.returncode == 0:
                    return
                time.sleep(30 * (attempt + 1))
            self.log(f"WARNING push failed (committed locally, next push retries): {r.stderr[-300:]}")

    # ---------------------------------------------------------------- generation and deploy
    def variant_dir(self, s: dict, v: str) -> Path:
        out = self.work / s["sid"] / v
        subdirs = [d for d in out.iterdir() if d.is_dir()] if out.exists() else []
        if len(subdirs) != 1:
            raise RuntimeError(f"{out}: expected one generated system, found {len(subdirs)}")
        return subdirs[0]

    def generate(self, s: dict) -> None:
        src = REPO / s["model"]
        indir = self.work / s["sid"] / "_model"
        indir.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, indir / src.name)
        for v, spec in s["variants"].items():
            out = self.work / s["sid"] / v
            if out.exists() and any(out.iterdir()):
                continue
            r = subprocess.run(["java", "-jar", str(JAR), "-p", self.project, "-r", self.region, "-pi", "127.0.0.1",
                                "-l", str(indir), "-o", str(out), "-x", spec["prefix"]],
                               capture_output=True, text=True, timeout=600)
            if r.returncode != 0 or not out.exists():
                raise RuntimeError(f"generation of {s['sid']}/{v} failed: {r.stderr[-500:]}")

    def functions(self, s: dict) -> list[str]:
        return sorted(s["demands"], key=lambda f: int(f.removeprefix("Entr")))

    def service(self, s: dict, v: str, f: str) -> str:
        return s["variants"][v]["prefix"] + f.lower()

    def deploy_one(self, s: dict, v: str, f: str) -> dict:
        name = self.service(s, v, f)
        fdir = self.variant_dir(s, v) / f
        spec = s["variants"][v]["functions"][f]
        exists = self.sh(["gcloud", "functions", "describe", name, "--gen2", "--region", self.region, "--project",
                          self.project, "--format=value(state)"], check=False)
        if self.dry or exists.returncode != 0 or "ACTIVE" not in exists.stdout:
            for attempt in range(3):
                r = self.sh(["bash", "deploy.sh"], cwd=fdir, env={"EXPERIMENT_SA_EMAIL": self.fn_sa}, timeout=1800,
                            check=False, out=fdir / "deploy.log")
                if r.returncode == 0:
                    break
                why = [ln for ln in (r.stderr or "").splitlines() if ln.strip()][-3:]
                self.log(f"deploy {name} failed (attempt {attempt + 1}/3): {' | '.join(why)[-600:]}")
                time.sleep(60)
            else:
                raise RuntimeError(f"deploy {name} failed 3 times, see {fdir / 'deploy.log'}")
        args = [str(spec["concurrency"]), "400", "0"]
        if v == "prcp":
            args += [f"{spec['cpu']:g}", f"{spec['memory_mib']}Mi"]
        for attempt in range(3):  # gcloud on the VM is occasionally SIGTERMed (exit 143): retry, as for deploy.sh
            try:
                self.sh(["bash", "update.sh", *args], cwd=fdir, out=fdir / "update.log")
                return self.describe(name, spec, check_memory=(v == "prcp"))
            except RuntimeError as e:
                if attempt == 2:
                    raise
                self.log(f"update {name} failed (attempt {attempt + 1}/3): {str(e)[-300:]}")
                time.sleep(30)
        raise RuntimeError(f"update {name} failed")

    def describe(self, name: str, spec: dict, check_memory: bool) -> dict:
        if self.dry:
            return {"service": name, **spec, "max": 400, "min": 0, "ok": True}
        r = self.sh(["gcloud", "run", "services", "describe", name, "--region", self.region, "--project",
                     self.project, "--format=json"])
        d = json.loads(r.stdout)
        tmpl = d["spec"]["template"]
        ann = tmpl["metadata"].get("annotations", {})
        # every max-instances limit anywhere in the service (service level from the functions deploy, revision level
        # from update.sh): Cloud Run applies the smallest (pilot: deploy.sh max 100 capped the services at ~100)
        def max_limits(node, path=""):
            if isinstance(node, dict):
                for k, val in node.items():
                    yield from max_limits(val, f"{path}/{k}")
            elif isinstance(node, list):
                for i, val in enumerate(node):
                    yield from max_limits(val, f"{path}/{i}")
            elif isinstance(node, (str, int)) and str(node).isdigit() and any(
                    t in path.lower() for t in ("maxscale", "max-instances", "maxinstance", "max_instance")):
                yield path, int(node)
        limits = dict(max_limits(d))
        lim = tmpl["spec"]["containers"][0]["resources"]["limits"]
        got = {"service": name, "revision": d.get("status", {}).get("latestReadyRevisionName"),
               "concurrency": int(tmpl["spec"].get("containerConcurrency", 0)), "cpu": lim.get("cpu"),
               "memory": lim.get("memory"), "max": int(ann.get("autoscaling.knative.dev/maxScale", -1)),
               "min": int(ann.get("autoscaling.knative.dev/minScale", 0)), "max_limits": limits,
               "max_effective": min(limits.values()) if limits else None}
        mem_mib = {"Mi": 1, "Gi": 1024, "M": 1e6 / 2 ** 20, "G": 1e9 / 2 ** 20}
        unit = next((u for u in ("Mi", "Gi", "M", "G") if str(got["memory"]).endswith(u)), None)
        got["memory_mib"] = round(float(str(got["memory"])[: -len(unit)]) * mem_mib[unit]) if unit else None
        cpu = str(got["cpu"])
        got["cpu_v"] = float(cpu[:-1]) / 1000 if cpu.endswith("m") else float(cpu)
        got["ok"] = (got["concurrency"] == spec["concurrency"] and abs(got["cpu_v"] - spec["cpu"]) < 1e-6
                     and got["max"] == 400 and got["min"] == 0 and (got["max_effective"] or 0) >= 400
                     and (not check_memory or (got["memory_mib"] is not None
                                               and abs(got["memory_mib"] - spec["memory_mib"]) <= 2)))
        if not got["ok"]:
            raise RuntimeError(f"configuration not applied on {name}: want {spec}, got {got}")
        return got

    def deploy(self, s: dict) -> dict:
        t0 = time.time()
        self.generate(s)
        jobs = [(v, f) for v in s["variants"] for f in self.functions(s)]
        applied = {}
        # the first deploy alone: in a fresh project the parallel deploys race to create the GCF source bucket (409)
        v0, f0 = jobs[0]
        applied[self.service(s, v0, f0)] = self.deploy_one(s, v0, f0)
        with ThreadPoolExecutor(DEPLOY_WORKERS) as ex:
            for (v, f), got in zip(jobs[1:], ex.map(lambda vf: self.deploy_one(s, *vf), jobs[1:])):
                applied[self.service(s, v, f)] = got
        d = self.res_root / s["sid"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "config_applied.json").write_text(json.dumps(applied, indent=1))
        self.ready_at[s["sid"]] = time.time()
        self.log(f"{s['sid']}: {len(jobs)} functions deployed and configured in {time.time() - t0:.0f} s")
        return applied

    def delete(self, s: dict) -> None:
        names = [self.service(s, v, f) for v in s["variants"] for f in self.functions(s)]
        with ThreadPoolExecutor(DEPLOY_WORKERS) as ex:
            list(ex.map(lambda n: self.sh(["gcloud", "functions", "delete", n, "--gen2", "--region", self.region,
                                           "--project", self.project, "--quiet"], check=False), names))
        self.log(f"{s['sid']}: {len(names)} functions deleted")

    # ---------------------------------------------------------------- runs
    def session(self):
        from google.auth import default  # noqa: PLC0415
        from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415
        creds, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return AuthorizedSession(creds)

    def instances_now(self, services: list[str]) -> dict[str, int]:
        """Latest instance_count (all states) per service over the last 3 minutes; 0 when no point."""
        if self.dry:
            return {n: 0 for n in services}
        sess, t1 = self.session(), now()
        t0 = t1 - dt.timedelta(minutes=3)
        out = {}
        for n in services:
            r = sess.get(f"https://monitoring.googleapis.com/v3/projects/{self.project}/timeSeries", params={
                "filter": f'metric.type="run.googleapis.com/container/instance_count" AND '
                          f'resource.type="cloud_run_revision" AND resource.labels.service_name="{n}"',
                "interval.startTime": iso(t0), "interval.endTime": iso(t1)}, timeout=60)
            r.raise_for_status()
            total = 0
            for ts in r.json().get("timeSeries", []):
                pts = ts.get("points", [])
                if pts:  # points are newest first
                    total += int(pts[0]["value"].get("int64Value", 0))
            out[n] = total
        return out

    def wait_zero(self, services: list[str]) -> bool:
        deadline = time.time() + ZERO_WAIT_S
        while True:
            counts = retry(lambda: self.instances_now(services), "zero-instance check", self.log)
            busy = {k: c for k, c in counts.items() if c > 0}
            if not busy:
                return True
            if time.time() > deadline:
                self.log(f"WARNING instances not at 0 after {ZERO_WAIT_S} s: {busy}")
                return False
            time.sleep(60)

    def run_one(self, s: dict, run: dict, pending: list[Future], ex: ThreadPoolExecutor) -> None:
        v, trace, label = run["variant"], run["trace"], run["label"]
        d = self.res_root / s["sid"]
        d.mkdir(parents=True, exist_ok=True)
        if (d / f"{label}_cloud.json").exists():
            self.log(f"{s['sid']} {label}: already collected, skipped")
            return
        if (d / f"{label}_window.json").exists():  # it ran, its collection was lost (restart, API error): collect it
            meta = json.loads((d / f"{label}_window.json").read_text())
            self.log(f"{s['sid']} {label}: ran at {meta['t0']} but not collected: collecting it, not running it again")
            pending.append(ex.submit(self.collect_later, s, meta))
            return
        services =[self.service(s, v, f) for f in self.functions(s)]
        # metrics are visible up to 2 min late: give the instance started by the last update time to show up
        settle = self.ready_at.get(s["sid"], 0) + SETTLE_S - time.time()
        if settle > 0 and not self.dry:
            time.sleep(settle)
        zero = self.wait_zero(services)
        entr0 = self.variant_dir(s, v) / "Entr0"
        t0 = now()
        scale = float(s.get("load_scale", 1.0))  # par systems above the CPU quota at full load (make_queue.py)
        self.log(f"{s['sid']} {label}: start (variant {v}, trace {trace}"
                 + (f", users x{scale:g})" if scale != 1.0 else ")"))
        locust = str(REPO / ".venv" / "bin" / "locust")
        r = self.sh([locust, "--headless", "--csv", str(d / label), "-f", "SimpleWorkload.py,traceShape.py",
                     "--users", "1", f"--host=https://{self.region}-{self.project}.cloudfunctions.net/"],
                    cwd=entr0, env={"WL_TRACE": trace, "WL_LOAD_SCALE": repr(scale)}, timeout=RUN_S + 600, check=False, out=d / f"{label}_locust.log")
        t1 = now()
        if (entr0 / "clientrt.txt").exists():
            shutil.move(str(entr0 / "clientrt.txt"), str(d / f"{label}_clientrt.txt"))
        self.sh([str(REPO / ".venv" / "bin" / "python"), "export_function_metrics.py", "--minutes", "10", "--output",
                 str(d / f"{label}_metrics.csv"), "--prefix", s["variants"][v]["prefix"], "--entries",
                 *self.functions(s)], cwd=entr0, check=False, out=d / f"{label}_metrics.log")
        meta = {"sid": s["sid"], "cls": s["cls"], "model": s["model"], "label": label, "variant": v, "trace": trace,
                "cfg": s["variants"][v]["cfg"], "prefix": s["variants"][v]["prefix"], "t0": iso(t0), "t1": iso(t1),
                "from_zero": zero, "locust_exit": r.returncode, "services": services, "load_scale": scale}
        (d / f"{label}_window.json").write_text(json.dumps(meta, indent=1))
        self.log(f"{s['sid']} {label}: done in {(t1 - t0).total_seconds():.0f} s, collection at t1 + {COLLECT_AFTER_S} s")
        pending.append(ex.submit(self.collect_later, s, meta))

    def collect_later(self, s: dict, meta: dict) -> None:
        d = self.res_root / s["sid"]
        label = meta["label"]
        t1 = dt.datetime.strptime(meta["t1"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        if not self.dry:
            time.sleep(max(0.0, (t1 + dt.timedelta(seconds=COLLECT_AFTER_S) - now()).total_seconds()))
        t0 = dt.datetime.strptime(meta["t0"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        try:
            if self.dry:
                cloud = {"services": {n: {} for n in meta["services"]}, "dry": True}
            else:
                sys.path.insert(0, str(REPO / "campaign"))
                from collect import collect  # noqa: PLC0415
                for attempt in range(3):  # e.g. a Cloud Logging read quota (HTTP 429): wait and retry
                    try:
                        cloud = collect(self.project, meta["services"], t0, t1, logs=True, log_limit=1000)
                        break
                    except (SystemExit, Exception) as e:  # noqa: BLE001
                        if attempt == 2:
                            raise
                        self.log(f"collection {s['sid']} {label} failed ({e}); retry in 120 s")
                        time.sleep(120)
            (d / f"{label}_cloud.json").write_text(json.dumps(cloud, indent=1, default=str))
            verdict = self.verdict(s, meta, cloud)
            (d / f"{label}_verdict.json").write_text(json.dumps(verdict, indent=1))
            self.append_row(s, meta, verdict)
            self.push([d, self.res_root / "runs.csv"], f"{self.lane} {s['sid']} {label}")
            self.log(f"{s['sid']} {label}: collected; flags {[g for g in GATES if verdict.get(g)] or 'none'}")
        except Exception as e:  # noqa: BLE001 (keep the lane going; the run can be re-collected later)
            self.log(f"ERROR collection {s['sid']} {label}: {e}")

    # ---------------------------------------------------------------- gates and summary
    def verdict(self, s: dict, meta: dict, cloud: dict) -> dict:
        sv = cloud.get("services", {})
        d = self.res_root / s["sid"]
        applied = json.loads((d / "config_applied.json").read_text()) if (d / "config_applied.json").exists() else {}
        loc = self.locust_aggregate(d / f"{meta['label']}_stats.csv")
        dur = (dt.datetime.strptime(meta["t1"], "%Y-%m-%dT%H:%M:%SZ")
               - dt.datetime.strptime(meta["t0"], "%Y-%m-%dT%H:%M:%SZ")).total_seconds()
        fn = {f: sv.get(self.service(s, meta["variant"], f), {}) for f in self.functions(s)}
        cost, billable, starts, inst_max = 0.0, 0.0, 0, 0
        for f, m in fn.items():
            a = applied.get(self.service(s, meta["variant"], f), {})
            b = m.get("billable_instance_seconds") or 0.0
            billable += b
            cost += b * (float(a.get("cpu_v", 1.0)) * P_CPU + float(a.get("memory_mib") or 1024) / 1024 * P_GIB)
            starts += int(m.get("starts") or 0)
            inst_max = max(inst_max, int(m.get("instances_max") or 0))
        ok1 = (fn.get("Entr1", {}).get("requests_2xx") or 0)
        delivery = []
        for f, m in fn.items():
            exp = ok1 * (s["visits"].get(f) or 0)
            if exp >= 200:
                delivery.append((m.get("requests_2xx") or 0) / exp)
        st_dev = [abs(m["log_cpu_mean_s"] / s["demands"][f] - 1) for f, m in fn.items()
                  if m.get("log_cpu_mean_s") and s["demands"].get(f)]
        # off = more than 25% AND more than 0.1 s away from D: each call adds ~0.05 s of client CPU (pilot: D 0.13 s,
        # 0.19 s measured), which is not an error of the service time
        st_off = [f for f, m in fn.items() if m.get("log_cpu_mean_s") and s["demands"].get(f)
                  and abs(m["log_cpu_mean_s"] - s["demands"][f]) > max(0.25 * s["demands"][f], 0.1)]
        r429 = [(m.get("requests_429") or 0) / m["requests_total"] for m in fn.values() if m.get("requests_total")]
        loader_log = (d / f"{meta['label']}_locust.log")
        return {"label": meta["label"], "duration_s": dur, "locust": loc, "billable_s": billable, "cost_usd": cost,
                "starts": starts, "instances_max": inst_max, "delivery_min": min(delivery) if delivery else None,
                "service_time_max_dev": max(st_dev) if st_dev else None,
                "not_from_zero": not meta["from_zero"], "short_run": abs(dur - RUN_S) > 30,
                # gate only on the two indispensable metrics having no data at all; the full incomplete/missing
                # lists stay in <label>_cloud.json and every run is collected again before the analysis (backfill)
                "incomplete": any(set(m.get("missing") or []) & CORE_METRICS or not m for m in fn.values()),
                "delivery_low": bool(delivery) and min(delivery) < 0.9,
                "service_time_off": bool(st_off), "requests_429_max_share": max(r429) if r429 else None,
                "throttled": bool(r429) and max(r429) > 0.01,
                "loader_cpu": loader_log.exists() and "CPU usage above" in loader_log.read_text(errors="ignore"),
                "censored": inst_max >= 400}

    @staticmethod
    def locust_aggregate(path: Path) -> dict:
        if not path.exists():
            return {}
        with path.open() as fh:
            for r in csv.DictReader(fh):
                if r.get("Name") == "Aggregated":
                    return {"requests": int(float(r.get("Request Count", 0))), "failures": int(float(r.get("Failure Count", 0))),
                            "rt_mean_ms": float(r.get("Average Response Time", 0) or 0), "rt_p95_ms": float(r.get("95%", 0) or 0)}
        return {}

    def append_row(self, s: dict, meta: dict, v: dict) -> None:
        path = self.res_root / "runs.csv"
        row = {"lane": self.lane, "sid": s["sid"], "cls": s["cls"], "label": meta["label"], "cfg": meta["cfg"],
               "trace": meta["trace"], "t0": meta["t0"], "requests": v["locust"].get("requests"),
               "failures": v["locust"].get("failures"), "rt_mean_ms": v["locust"].get("rt_mean_ms"),
               "rt_p95_ms": v["locust"].get("rt_p95_ms"), "billable_s": round(v["billable_s"], 1),
               "cost_usd": round(v["cost_usd"], 4), "starts": v["starts"], "instances_max": v["instances_max"],
               "delivery_min": v["delivery_min"], "flags": ";".join(g for g in GATES if v.get(g))}
        with self.git_lock:
            new = not path.exists()
            with path.open("a", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(row))
                if new:
                    w.writeheader()
                w.writerow(row)

    # ---------------------------------------------------------------- lane log on the branch
    def publish_log(self) -> None:
        """Copy the last 400 lines of the lane log to results-2026/<lane>/lane.log and push it (if it changed), so
        progress and errors are visible from the branch without ssh."""
        src = self.base / "campaign.log"
        if not src.exists():
            return
        lines = src.read_text(errors="ignore").splitlines()[-400:]
        dst = self.res_root / "lane.log"
        text = "\n".join(lines) + "\n"
        if dst.exists() and dst.read_text(errors="ignore") == text:
            return
        dst.write_text(text)
        self.push([dst], f"{self.lane} log")

    def heartbeat(self, stop: threading.Event) -> None:
        while not stop.wait(120):
            try:
                self.publish_log()
            except Exception as e:  # noqa: BLE001 (never let the log publisher stop the lane)
                print(f"log publish failed: {e}", flush=True)

    # ---------------------------------------------------------------- main loop
    def run(self, only: list[str] | None, include_optional: bool) -> None:
        stop = threading.Event()
        hb = threading.Thread(target=self.heartbeat, args=(stop,), daemon=True)
        try:
            self.prepare_results()
            hb.start()
            self._run(only, include_optional)
        finally:
            stop.set()
            try:
                self.publish_log()
            except Exception:  # noqa: BLE001
                pass

    def _run(self, only: list[str] | None, include_optional: bool) -> None:
        if not JAR.exists():
            raise SystemExit(f"generator jar missing: {JAR} (mvn -q -DskipTests package in {REPO})")
        systems = [s for s in self.q["systems"] if (not only or s["sid"] in only)
                   and (include_optional or not s.get("optional"))]
        self.log(f"start: {len(systems)} systems, {sum(len(s['runs']) for s in systems)} runs (dry={self.dry})")
        bg = ThreadPoolExecutor(1)        # deploys the next system while the current one runs
        collectors = ThreadPoolExecutor(16)  # collections (one per run, each waits 9 min) + system finishers
        nxt: Future | None = None
        finishing: list[Future] = []
        failed_in_a_row = 0
        for i, s in enumerate(systems):
            done = self.res_root / s["sid"] / "DONE"
            if done.exists():
                continue
            try:
                (nxt.result() if nxt is not None else self.deploy(s))
            except Exception as e:  # noqa: BLE001
                self.log(f"ERROR deploy {s['sid']}: {e}; retrying once in the foreground")
                try:
                    self.deploy(s)
                except Exception as e2:  # noqa: BLE001
                    failed_in_a_row += 1
                    self.log(f"FAILED {s['sid']}: {e2}")
                    if failed_in_a_row >= 2:  # systematic (permissions, quota, gcloud): stop, do not burn the queue
                        self.log("STOPPED: 2 systems in a row failed to deploy; fix the cause, then pilot/start again")
                        return
                    nxt = None
                    continue
            failed_in_a_row = 0
            nxt = bg.submit(self.deploy, systems[i + 1]) if i + 1 < len(systems) else None
            pending: list[Future] = []
            for run in s["runs"]:
                try:
                    self.run_one(s, run, pending, collectors)
                except Exception as e:  # noqa: BLE001
                    self.log(f"ERROR run {s['sid']} {run['label']}: {e}")
            # finish the system in the background (its collections end 9 min after its last run, then the delete and
            # the DONE marker), so the next system, already deployed, starts right away
            finishing.append(collectors.submit(self.finish, s, pending, done))
        for f in finishing:
            f.result()
        self.log("lane finished")

    def finish(self, s: dict, pending: list[Future], done: Path) -> None:
        for f in pending:
            f.result()
        self.delete(s)
        d = self.res_root / s["sid"]
        missing = [r["label"] for r in s["runs"] if not (d / f"{r['label']}_cloud.json").exists()]
        if missing:  # no DONE: the next start of the lane deploys the system again and completes only these runs
            self.log(f"INCOMPLETE {s['sid']}: {missing} not collected; the next start of the lane completes them")
            return
        done.parent.mkdir(parents=True, exist_ok=True)
        done.write_text(iso(now()))
        self.push([done], f"{self.lane} {s['sid']} DONE")


def reset(lane: str, dry: bool, tag: str) -> None:
    """Delete every function of the lane's project/region (as the 2025 delete_gcf_functions.sh) and move the lane's
    results to pilot/<tag>/<lane> on its branch, so the next run starts clean (nothing is lost)."""
    L = Lane(lane, dry)
    L.prepare_results()
    r = L.sh(["gcloud", "functions", "list", "--regions", L.region, "--project", L.project,
              "--format=value(name.basename())"])
    names = [n for n in r.stdout.split() if n]
    with ThreadPoolExecutor(DEPLOY_WORKERS) as ex:
        list(ex.map(lambda n: L.sh(["gcloud", "functions", "delete", n, "--gen2", "--region", L.region, "--project",
                                    L.project, "--quiet"], check=False), names))
    L.log(f"reset: {len(names)} functions deleted")
    src, dst = L.res_root, L.res_repo / "pilot" / tag / lane
    if src.exists() and any(src.iterdir()) and not dry:
        dst.parent.mkdir(parents=True, exist_ok=True)
        L.sh(["git", "mv", str(src), str(dst)], cwd=L.res_repo)
        L.push([dst.parent, L.res_repo / "results-2026"], f"{lane}: pilot {tag} archived, results reset")
    shutil.rmtree(L.work, ignore_errors=True)  # regenerate with the current generator/templates
    L.log(f"reset: results moved to pilot/{tag}/{lane}; work dir cleared")


def status(results: Path) -> None:
    rows = []
    for p in sorted(results.glob("results-2026/*/runs.csv")):
        with p.open() as fh:
            rows += list(csv.DictReader(fh))
    queues = {p.stem: json.loads(p.read_text()) for p in (REPO / "campaign" / "queue").glob("*.json")}
    for lane in sorted(queues):
        log = results / "results-2026" / lane / "lane.log"
        if not log.exists():
            print(f"{lane}: no lane log on the branch yet")
            continue
        lines = log.read_text(errors="ignore").splitlines()
        starts = [i for i, ln in enumerate(lines) if " start: " in ln]
        cur = lines[starts[-1]:] if starts else lines
        bad = [ln for ln in cur if any(k in ln for k in ("ERROR", "FAILED", "STOPPED", "failed (attempt", "WARNING"))]
        print(f"{lane}: last log line {cur[-1][:19] if cur else '-'} | problems since the last start: {len(bad)}")
        for ln in bad[-3:]:
            print(f"   ! {ln[:200]}")
        for ln in cur[-2:]:
            print(f"   . {ln[:200]}")
    print()
    print(f"{'lane':11s} {'runs done':>9s} {'planned':>8s} {'flagged':>8s}  last run")
    for lane, q in sorted(queues.items()):
        lr = [r for r in rows if r["lane"] == lane]
        planned = sum(len(s["runs"]) for s in q["systems"] if not s.get("optional"))
        print(f"{lane:11s} {len(lr):9d} {planned:8d} {sum(bool(r['flags']) for r in lr):8d}  "
              f"{(lr[-1]['sid'] + ' ' + lr[-1]['label'] + ' ' + lr[-1]['t0']) if lr else '-'}")
    by = {}
    for r in rows:
        if r["trace"] == "twitter":
            by.setdefault((r["lane"], r["sid"]), {})[r["cfg"]] = r
    print(f"\n{'system':8s} {'WL cost vs NC':>14s} {'WL RT vs NC':>12s} {'PRCP cost vs NC':>16s} {'starts WL/NC':>13s}")
    for (lane, sid), c in sorted(by.items()):
        if "NC" in c and "WL_0.5" in c and float(c["NC"]["cost_usd"] or 0) > 0:
            nc, wl = c["NC"], c["WL_0.5"]
            pr = c.get("PRCP")
            print(f"{sid:8s} {float(wl['cost_usd']) / float(nc['cost_usd']) - 1:+14.1%} "
                  f"{float(wl['rt_mean_ms']) / float(nc['rt_mean_ms']) - 1:+12.1%} "
                  f"{(float(pr['cost_usd']) / float(nc['cost_usd']) - 1) if pr else float('nan'):+16.1%} "
                  f"{wl['starts']:>6s}/{nc['starts']:<6s}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("lane")
    r.add_argument("--dry-run", action="store_true", help="generate for real, print every cloud/git/locust command")
    r.add_argument("--only", nargs="+", help="only these system ids (e.g. s05)")
    r.add_argument("--include-optional", action="store_true", help="also the optional Async100 systems")
    rs = sub.add_parser("reset", help="delete the lane's functions and archive its results (before a new start)")
    rs.add_argument("lane")
    rs.add_argument("--tag", required=True, help="archive name, e.g. 2026-12-03a")
    rs.add_argument("--dry-run", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("--results", type=Path, default=REPO, help="a checkout that contains results-2026/<lane>/runs.csv")
    a = ap.parse_args()
    if a.cmd == "run":
        Lane(a.lane, a.dry_run).run(a.only, a.include_optional)
    elif a.cmd == "reset":
        reset(a.lane, a.dry_run, a.tag)
    else:
        status(a.results)


if __name__ == "__main__":
    main()
