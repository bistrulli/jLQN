#!/usr/bin/env bash
# One loader VM for the 3 GCR lanes of the FGCS 2026 campaign (user decisions 2026-12-03: option B, 3 lanes, one VM).
#
#   bash campaign/lane.sh up        prepare the 3 projects + create and bootstrap the loader VM (idempotent; rerun
#                                   to resume; DRY_RUN=1 prints every gcloud/gh command without running it)
#   bash campaign/lane.sh check     read-only: what is missing (exit 1 if anything)
#   bash campaign/lane.sh ssh       open a shell on the loader VM
#   bash campaign/lane.sh pilot     run only the FIRST system of every lane (check its results before `start`)
#   bash campaign/lane.sh start     run every lane to the end as a service on the VM (resumes where it stopped)
#   bash campaign/lane.sh start <lane>   (re)start only that lane, e.g. after its queue changed; the others go on
#   bash campaign/lane.sh status    progress and first results, from the result branches pushed by the VM
#   bash campaign/lane.sh logs <lane>   follow the log of one lane (Ctrl-C to leave)
#   bash campaign/lane.sh stop      stop every lane (a later start resumes)
#   bash campaign/lane.sh reset     after stop: delete every function of the 3 projects and archive the results so
#                                   far under pilot/<date> on the result branches (the next pilot/start is clean)
#   bash campaign/lane.sh why <lane>    show the cause of the last failure (deploy log, service state)
#   bash campaign/lane.sh running   what is still running: lane services and processes on the VM, builds and
#                                   functions in each project (exit 0 only when nothing runs)
#   bash campaign/lane.sh vm-stop   stop the VM (only the disk is billed); vm-start to start it again
#   bash campaign/lane.sh autostop  the VM powers itself off (as vm-stop) once every lane has finished (run it after
#                                   `start`; campaign/autostop.sh on the VM); autostop-cancel undoes it
#   bash campaign/lane.sh bootstrap (runs ON the VM, called by `up`)
#
# Lanes: campaign/lanes/<project>.env (GCP_PROJECT_ID, GCP_REGION, GCP_ZONE, LANE_CLASS). The VM lives in the first
# lane's project, in the same region as the functions (us-central1, as 2025), machine as the paper (c2-standard-16,
# Ubuntu 24.04), on-demand (not spot: no preemption), live migration and automatic restart, deletion protection.
# Monitoring as 2025 (Prometheus + stackdriver-exporter, compute-engine/), one exporter for the 3 projects, plus the
# cold-start prefixes. Run `up` and `check` on a machine with `gcloud auth login` (owner of the 3 projects) and `gh`
# logged in (it adds the VM's deploy key, write access, to github.com/bistrulli/jLQN).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="bistrulli/jLQN"
BRANCH="${BRANCH:-fgcs-campaign}"
VM_NAME="wl-loader"
MACHINE="c2-standard-16"
FN_SA="wl-functions" # runtime SA of the functions in each project (EXPERIMENT_SA_EMAIL); IDs need 6-30 chars
VM_SA="wl-loader"    # SA of the loader VM (in the first project): deploys, invokes, reads Cloud Monitoring/Logging
APIS=(run.googleapis.com cloudfunctions.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
      compute.googleapis.com monitoring.googleapis.com logging.googleapis.com iam.googleapis.com
      iamcredentials.googleapis.com storage.googleapis.com cloudresourcemanager.googleapis.com
      serviceusage.googleapis.com)   # gcloud functions deploy needs Cloud Resource Manager (first pilot, 2026-12-03)
# editor: throwaway projects; run.admin + cloudfunctions.admin: deploy sets the service IAM policy (Editor cannot,
# first pilot 2026-12-03: 403 run.services.setIamPolicy); in 2025 the deploys ran under the owner's account
LOADER_ROLES=(roles/editor roles/run.admin roles/cloudfunctions.admin roles/run.invoker roles/monitoring.viewer
              roles/logging.viewer)
BUILD_ROLES=(roles/cloudbuild.builds.builder roles/logging.logWriter roles/artifactregistry.writer
             roles/storage.objectViewer)
EXPORTER_IMAGE="${EXPORTER_IMAGE:-prometheuscommunity/stackdriver-exporter:latest}"
PREFIXES=(run.googleapis.com/container/instance_count run.googleapis.com/container/billable_instance_time
          run.googleapis.com/request_count run.googleapis.com/container/cpu/usage
          run.googleapis.com/container/cpu/utilizations run.googleapis.com/container/cpu/allocation_time
          run.googleapis.com/request_latencies
          run.googleapis.com/container/startup_latencies run.googleapis.com/request_latency/pending
          run.googleapis.com/request_latency/e2e_latencies)   # 7 of 2025 (GUIDE.md) + 3 for cold starts
GH_HOST_KEY="github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"

die() { echo "lane.sh: $*" >&2; exit 1; }
run() { if [ "${DRY_RUN:-0}" = 1 ]; then echo "DRY_RUN: $*"; else echo "+ $*"; "$@"; fi; }
# IAM is eventually consistent: a service account just created (or the default compute SA right after the Compute
# API is enabled) can be "not found" for a while, so IAM bindings are retried (6 x 15 s)
retry() { local i; for i in 1 2 3 4 5 6; do run "$@" && return 0; [ "${DRY_RUN:-0}" = 1 ] && return 0;
  echo "  retry $i/6 in 15 s"; sleep 15; done; die "failed 6 times: $*"; }
say() { printf '\n== %s\n' "$*"; }

load_lanes() {
  LANES=(); CLASSES=()
  for f in "$HERE"/lanes/*.env; do
    [ -f "$f" ] || die "no lane files in $HERE/lanes"
    # shellcheck disable=SC1090
    ( source "$f"; for v in GCP_PROJECT_ID GCP_REGION GCP_ZONE LANE_CLASS; do [ -n "${!v:-}" ] || exit 1; done ) ||
      die "incomplete lane file $f (needs GCP_PROJECT_ID GCP_REGION GCP_ZONE LANE_CLASS)"
    LANES+=("$(. "$f"; echo "$GCP_PROJECT_ID")"); CLASSES+=("$(. "$f"; echo "$LANE_CLASS")")
  done
  # shellcheck disable=SC1090
  . "$HERE/lanes/${LANES[0]}.env"
  CTRL="$GCP_PROJECT_ID"; REGION="$GCP_REGION"; ZONE="$GCP_ZONE"
  LOADER="$VM_SA@$CTRL.iam.gserviceaccount.com"
}

need_tools() {
  command -v gcloud >/dev/null || die "gcloud not found (install the Google Cloud SDK)"
  [ "${DRY_RUN:-0}" = 1 ] || gcloud auth list --filter=status:ACTIVE --format='value(account)' | grep -q . ||
    die "no active gcloud account: run gcloud auth login"
  command -v gh >/dev/null || die "gh not found (brew install gh; gh auth login)"
}

pnum() { gcloud projects describe "$1" --format='value(projectNumber)' 2>/dev/null || die "project $1 not visible to $(gcloud config get-value account 2>/dev/null)"; }
billing_on() { [ "$(gcloud billing projects describe "$1" --format='value(billingEnabled)' 2>/dev/null)" = "True" ]; }
has_role() {  # has_role <project> <member> <role>
  gcloud projects get-iam-policy "$1" --flatten="bindings[].members" \
    --filter="bindings.role=$3 AND bindings.members=$2" --format="value(bindings.role)" 2>/dev/null | grep -q .
}
sa_exists() { gcloud iam service-accounts describe "$1" --project "$2" >/dev/null 2>&1; }
vm_exists() { gcloud compute instances describe "$VM_NAME" --zone "$ZONE" --project "$CTRL" >/dev/null 2>&1; }

cmd_check() {
  load_lanes; need_tools
  local missing=0
  say "lanes: ${LANES[*]} (classes ${CLASSES[*]}), VM $VM_NAME in $CTRL/$ZONE"
  for P in "${LANES[@]}"; do
    local N; N="$(pnum "$P")"
    billing_on "$P" || { echo "MISSING [$P] billing account"; missing=1; }
    local enabled; enabled="$(gcloud services list --enabled --project "$P" --format='value(config.name)' 2>/dev/null)"
    for a in "${APIS[@]}"; do grep -qx "$a" <<<"$enabled" || { echo "MISSING [$P] api $a"; missing=1; }; done
    sa_exists "$FN_SA@$P.iam.gserviceaccount.com" "$P" || { echo "MISSING [$P] sa $FN_SA"; missing=1; }
    has_role "$P" "serviceAccount:$FN_SA@$P.iam.gserviceaccount.com" roles/run.invoker || { echo "MISSING [$P] run.invoker for $FN_SA"; missing=1; }
    for r in "${LOADER_ROLES[@]}"; do has_role "$P" "serviceAccount:$LOADER" "$r" || { echo "MISSING [$P] $r for $LOADER"; missing=1; }; done
    for r in "${BUILD_ROLES[@]}"; do has_role "$P" "serviceAccount:$N-compute@developer.gserviceaccount.com" "$r" || { echo "MISSING [$P] $r for the build SA"; missing=1; }; done
    echo "quota [$P] Cloud Run CPU and memory per region (target >= 2,200 vCPU and >= 2,300 GiB): https://console.cloud.google.com/iam-admin/quotas?project=$P&service=run.googleapis.com"
  done
  sa_exists "$LOADER" "$CTRL" || { echo "MISSING loader sa $LOADER"; missing=1; }
  if vm_exists; then
    echo "vm: $(gcloud compute instances describe "$VM_NAME" --zone "$ZONE" --project "$CTRL" --format='value(status,machineType.basename())')"
  else
    echo "MISSING vm $VM_NAME"; missing=1
  fi
  gh repo deploy-key list -R "$REPO" 2>/dev/null | grep -q "$VM_NAME" || { echo "MISSING deploy key $VM_NAME on $REPO"; missing=1; }
  [ "$missing" = 0 ] && echo "OK: everything in place" || { echo "NOT READY: run  bash campaign/lane.sh up"; exit 1; }
}

cmd_up() {
  load_lanes; need_tools
  for P in "${LANES[@]}"; do
    billing_on "$P" || [ "${DRY_RUN:-0}" = 1 ] || die "billing not enabled on $P: link a billing account (console > Billing > My projects), then rerun"
  done
  say "loader service account in $CTRL"
  run gcloud services enable iam.googleapis.com compute.googleapis.com --project "$CTRL"
  sa_exists "$LOADER" "$CTRL" || run gcloud iam service-accounts create "$VM_SA" --project "$CTRL" --display-name "WasteLess loader VM"
  for P in "${LANES[@]}"; do
    say "project $P"
    local N; N="$(pnum "$P")"
    run gcloud services enable "${APIS[@]}" --project "$P"
    sa_exists "$FN_SA@$P.iam.gserviceaccount.com" "$P" ||
      run gcloud iam service-accounts create "$FN_SA" --project "$P" --display-name "WasteLess functions"
    retry gcloud projects add-iam-policy-binding "$P" --member "serviceAccount:$FN_SA@$P.iam.gserviceaccount.com" \
      --role roles/run.invoker --condition=None -q --format=none
    for r in "${LOADER_ROLES[@]}"; do
      retry gcloud projects add-iam-policy-binding "$P" --member "serviceAccount:$LOADER" --role "$r" --condition=None -q --format=none
    done
    # actAs only on the functions' SA (deploy --service-account) and on the gen2 build SA, not project-wide
    retry gcloud iam service-accounts add-iam-policy-binding "$FN_SA@$P.iam.gserviceaccount.com" --project "$P" \
      --member "serviceAccount:$LOADER" --role roles/iam.serviceAccountUser -q --format=none
    retry gcloud iam service-accounts add-iam-policy-binding "$N-compute@developer.gserviceaccount.com" --project "$P" \
      --member "serviceAccount:$LOADER" --role roles/iam.serviceAccountUser -q --format=none
    for r in "${BUILD_ROLES[@]}"; do  # gen2 builds run as the default compute SA in projects created after 2024
      retry gcloud projects add-iam-policy-binding "$P" --member "serviceAccount:$N-compute@developer.gserviceaccount.com" \
        --role "$r" --condition=None -q --format=none
    done
  done
  say "loader VM $VM_NAME ($MACHINE, on-demand) in $CTRL/$ZONE"
  if ! vm_exists; then
    run gcloud compute instances create "$VM_NAME" --project "$CTRL" --zone "$ZONE" --machine-type "$MACHINE" \
      --image-family ubuntu-2404-lts-amd64 --image-project ubuntu-os-cloud --boot-disk-size 200GB \
      --boot-disk-type pd-balanced --service-account "$LOADER" --scopes cloud-platform \
      --maintenance-policy MIGRATE --restart-on-failure --deletion-protection \
      --metadata "lanes=$(IFS=:; echo "${LANES[*]}"),classes=$(IFS=:; echo "${CLASSES[*]}"),region=$REGION,branch=$BRANCH"
  fi
  [ "${DRY_RUN:-0}" = 1 ] && { echo "DRY_RUN: copy lane.sh to the VM, run bootstrap, add its deploy key"; return; }
  say "waiting for SSH on $VM_NAME"
  for _ in $(seq 1 30); do
    gcloud compute ssh "$VM_NAME" --zone "$ZONE" --project "$CTRL" --command true -q >/dev/null 2>&1 && break
    sleep 10
  done
  gcloud compute scp "$0" "$VM_NAME:~/lane.sh" --zone "$ZONE" --project "$CTRL" -q
  gcloud compute ssh "$VM_NAME" --zone "$ZONE" --project "$CTRL" -q --command "bash ~/lane.sh bootstrap"
  say "deploy key of the VM on $REPO (write access, for the result pushes)"
  if ! gh repo deploy-key list -R "$REPO" | grep -q "$VM_NAME"; then
    local key; key="$(mktemp)"
    gcloud compute ssh "$VM_NAME" --zone "$ZONE" --project "$CTRL" -q --command "cat ~/.ssh/id_ed25519.pub" > "$key"
    gh repo deploy-key add "$key" --allow-write --title "$VM_NAME" -R "$REPO"
    rm -f "$key"
  fi
  gcloud compute ssh "$VM_NAME" --zone "$ZONE" --project "$CTRL" -q --command \
    "cd ~/jLQN && git push --dry-run origin HEAD:refs/heads/$BRANCH >/dev/null 2>&1 && echo 'push from the VM: OK' || echo 'push from the VM: FAILED'"
  cmd_check
}

meta() { curl -sf -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/$1"; }

cmd_bootstrap() {
  meta "instance/name" >/dev/null 2>&1 || die "bootstrap runs on the loader VM (no GCE metadata server here)"
  local lanes region branch
  lanes="$(meta instance/attributes/lanes | tr : ,)"; region="$(meta instance/attributes/region)"; branch="$(meta instance/attributes/branch)"
  say "bootstrap on $(hostname): lanes $lanes, region $region, branch $branch"
  if ! command -v mvn >/dev/null || ! command -v java >/dev/null || ! command -v tmux >/dev/null; then
    run sudo apt-get update -y
    run sudo apt-get install -y openjdk-17-jdk maven python3-venv git jq tmux
  fi
  [ -f "$HOME/.ssh/id_ed25519" ] || ssh-keygen -t ed25519 -N "" -C "wl-loader" -f "$HOME/.ssh/id_ed25519" >/dev/null
  grep -qxF "$GH_HOST_KEY" "$HOME/.ssh/known_hosts" 2>/dev/null || echo "$GH_HOST_KEY" >> "$HOME/.ssh/known_hosts"
  [ -d "$HOME/jLQN/.git" ] || run git clone -b "$branch" "https://github.com/$REPO.git" "$HOME/jLQN"
  cd "$HOME/jLQN"
  git remote set-url --push origin "git@github.com:$REPO.git"
  git config user.name "wl-loader"; git config user.email "wl-loader@users.noreply.github.com"
  run git pull -q --ff-only
  # gcloud is a snap on Ubuntu: an automatic snap refresh kills running gcloud processes (first pilot: "Terminated",
  # "gcloud crashed" in the middle of builds), so refreshes are held for the whole campaign
  run sudo snap refresh --hold
  # ssh sessions must not take running gcloud (snap) processes down with them (pilot: 'Terminated' at session end)
  run sudo loginctl enable-linger "$USER"
  command -v docker >/dev/null || run sudo bash compute-engine/install_docker.sh
  [ -x .venv/bin/python ] || run python3 -m venv .venv
  run .venv/bin/pip install -q -r compute-engine/requirements.txt
  [ -f target/jLQN-0.0.1-SNAPSHOT.jar ] || run mvn -q -DskipTests package
  run bash "$PWD/compute-engine/prometheus/run_prometheus.sh"  # absolute: the script bind-mounts $(dirname "$0")/prometheus.yml
  sudo docker rm -f stackdriver-exporter >/dev/null 2>&1 || true
  local args=()
  for p in "${PREFIXES[@]}"; do args+=(--monitoring.metrics-prefixes="$p"); done
  run sudo docker run -d --name stackdriver-exporter -p 9255:9255 --restart=unless-stopped \
    --network prometheus_network "$EXPORTER_IMAGE" --google.project-ids="$lanes" "${args[@]}" \
    --monitoring.filters='resource.type = "cloud_run_revision"' --monitoring.metrics-interval="1m" \
    --monitoring.aggregate-deltas --web.listen-address=":9255"
  sleep 5
  echo "exporter image: $(sudo docker inspect --format='{{index .RepoDigests 0}}' "$EXPORTER_IMAGE")"
  sudo docker logs stackdriver-exporter 2>&1 | tail -2
  cat > "$HOME/lanes.env" <<EOF
export WL_LANES="$lanes"
export GCP_REGION="$region"
EOF
  grep -q "lanes.env" "$HOME/.bashrc" || echo 'source "$HOME/lanes.env"; source "$HOME/jLQN/.venv/bin/activate"' >> "$HOME/.bashrc"
  # deploy.sh uses `gcloud beta functions deploy` (2025): beta must be there and nothing may prompt
  CLOUDSDK_CORE_DISABLE_PROMPTS=1 gcloud beta functions --help >/dev/null 2>&1 ||
    die "gcloud beta is missing on the VM (sudo snap refresh google-cloud-cli, or install the beta component)"
  # one systemd service per lane: restarts on failure and after a reboot, resumes from the results
  local unit
  unit="[Unit]
Description=WasteLess FGCS 2026 campaign lane %i
After=network-online.target docker.service

[Service]
User=$USER
WorkingDirectory=$HOME/jLQN
EnvironmentFile=-$HOME/lanes/%i/env
Environment=PATH=$HOME/jLQN/.venv/bin:/snap/bin:/usr/local/bin:/usr/bin:/bin
Environment=CLOUDSDK_CORE_DISABLE_PROMPTS=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$HOME/jLQN/.venv/bin/python campaign/campaign.py run %i \$WL_ARGS
Restart=on-failure
RestartSec=120
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target"
  echo "$unit" | sudo tee /etc/systemd/system/wl-lane@.service >/dev/null
  sudo systemctl daemon-reload
  echo "OK: bootstrap done (Prometheus :9090, exporter :9255 for $lanes; service wl-lane@<lane>)"
}

on_vm() { gcloud compute ssh "$VM_NAME" --zone "$ZONE" --project "$CTRL" -q --command "$1"; }

cmd_lanes() {  # pilot | start | stop [lane]
  load_lanes; need_tools
  local remote L first
  if [ -n "${2:-}" ]; then  # only that lane: the running service of the others is not touched
    [[ " ${LANES[*]} " == *" $2 "* ]] || die "unknown lane '$2' (one of: ${LANES[*]})"
    LANES=("$2")
  fi
  if [ "$1" = stop ]; then
    remote=""
    for L in "${LANES[@]}"; do remote+="sudo systemctl stop wl-lane@$L || true; "; done
  else
    # linger: gcloud is a snap, started while an ssh session is open it lands in the user's systemd manager,
    # which is stopped (SIGTERM to gcloud: 'Terminated') when the last ssh session closes; linger keeps it alive
    # rebuild the generator only if its sources changed: the other lanes may be running it (java -jar) right now
    remote="set -e; sudo loginctl enable-linger \$USER; cd ~/jLQN; old=\$(git rev-parse HEAD); git pull -q --ff-only; if ! git diff --quiet \$old HEAD -- src pom.xml || ! ls target/*.jar >/dev/null 2>&1; then mvn -q -DskipTests package; fi; mkdir -p ~/lanes"
    for L in "${LANES[@]}"; do
      first="$(python3 -c "import json; print(json.load(open('$HERE/queue/$L.json'))['systems'][0]['sid'])")"
      if [ "$1" = pilot ]; then
        remote+="; mkdir -p ~/lanes/$L && echo 'WL_ARGS=--only $first' > ~/lanes/$L/env && sudo systemctl restart wl-lane@$L"
      else
        remote+="; mkdir -p ~/lanes/$L && : > ~/lanes/$L/env && sudo systemctl enable -q wl-lane@$L && sudo systemctl restart wl-lane@$L"
      fi
    done
  fi
  [ "${DRY_RUN:-0}" = 1 ] && { echo "DRY_RUN on $VM_NAME: $remote"; return; }
  on_vm "$remote"
  on_vm "systemctl --no-pager --plain list-units 'wl-lane@*' | head -5"
  case "$1" in
    pilot) echo "pilot started (first system of each lane). Watch: bash campaign/lane.sh status ; bash campaign/lane.sh logs <lane>" ;;
    start) echo "campaign started. Watch: bash campaign/lane.sh status ; bash campaign/lane.sh logs <lane>" ;;
    stop) echo "lanes stopped (start resumes); checking:"; cmd_running ;;
  esac
}

cmd_reset() {
  load_lanes; need_tools
  local tag remote L
  tag="$(date -u +%Y-%m-%dT%H%M)"
  remote="set -e; cd ~/jLQN && git pull -q --ff-only && mvn -q -DskipTests package"
  for L in "${LANES[@]}"; do
    remote+="; systemctl is-active -q wl-lane@$L && { echo 'lane $L still running: bash campaign/lane.sh stop first'; exit 1; } || true"
  done
  for L in "${LANES[@]}"; do
    remote+="; CLOUDSDK_CORE_DISABLE_PROMPTS=1 .venv/bin/python campaign/campaign.py reset $L --tag $tag"
  done
  [ "${DRY_RUN:-0}" = 1 ] && { echo "DRY_RUN on $VM_NAME: $remote"; return; }
  on_vm "$remote"
  echo "reset done (archive pilot/$tag on the result branches). Next: bash campaign/lane.sh pilot"
}

cmd_status() {
  load_lanes
  local tmp L
  tmp="$(mktemp -d)"
  git -C "$HERE/.." fetch -q origin "+refs/heads/results-*:refs/remotes/origin/results-*" 2>/dev/null || true
  for L in "${LANES[@]}"; do
    mkdir -p "$tmp/results-2026/$L"
    git -C "$HERE/.." show "origin/results-$L:results-2026/$L/runs.csv" > "$tmp/results-2026/$L/runs.csv" 2>/dev/null ||
      rm -f "$tmp/results-2026/$L/runs.csv"
    git -C "$HERE/.." show "origin/results-$L:results-2026/$L/lane.log" > "$tmp/results-2026/$L/lane.log" 2>/dev/null ||
      rm -f "$tmp/results-2026/$L/lane.log"
  done
  python3 "$HERE/campaign.py" status --results "$tmp"
  rm -rf "$tmp"
}

cmd_logs() {
  load_lanes; need_tools
  [ -n "${1:-}" ] || die "usage: lane.sh logs <lane> (one of: ${LANES[*]})"
  # only the current attempt: from the last 'start:' line of the lane log, then follow
  exec gcloud compute ssh "$VM_NAME" --zone "$ZONE" --project "$CTRL" -- \
    "f=~/lanes/$1/campaign.log; n=\$(grep -n ' start: ' \$f 2>/dev/null | tail -1 | cut -d: -f1); tail -n +\${n:-1} -F \$f"
}

cmd_why() {
  load_lanes; need_tools
  local L="${1:-${LANES[0]}}"
  on_vm "echo '== service'; systemctl --no-pager --plain status wl-lane@$L 2>&1 | head -4;
    echo '== last lines of the lane log'; tail -n 5 ~/lanes/$L/campaign.log 2>/dev/null;
    f=\$(ls -t ~/lanes/$L/work/*/*/*/Entr*/deploy.log 2>/dev/null | head -1);
    echo \"== newest deploy log: \$f\"; [ -n \"\$f\" ] && grep -v '^\s*\$' \"\$f\" | tail -n 25;
    echo '== gcloud on the VM'; gcloud --version 2>&1 | head -3; gcloud config list 2>&1 | grep -E 'account|project';
    echo '== snapd (refreshes kill running gcloud)'; snap refresh --time 2>&1 | head -4; snap changes 2>&1 | tail -4"
}

cmd_running() {
  load_lanes; need_tools
  local busy=0 L out
  say "loader VM $VM_NAME"
  out="$(on_vm "for L in ${LANES[*]}; do printf '%s %s\n' \$L \$(systemctl is-active wl-lane@\$L 2>/dev/null); done;
    printf 'processes campaign.py=%s locust=%s gcloud=%s\n' \$(pgrep -fc '[c]ampaign/campaign.py run' || true) \
      \$(pgrep -fc '[b]in/locust' || true) \$(pgrep -fc '[g]oogle-cloud-sdk|/snap/bin/[g]cloud|[g]cloud.py' || true)")" || die "cannot reach the VM"
  echo "$out"
  grep -Eq ' (active|activating|reloading)$' <<<"$out" && busy=1
  grep -Eq 'campaign.py=[1-9]|locust=[1-9]|gcloud=[1-9]' <<<"$out" && busy=1
  for P in "${LANES[@]}"; do
    say "project $P"
    local builds fns
    builds="$(gcloud builds list --project "$P" --region "$REGION" --ongoing --format='value(id)' 2>/dev/null | wc -l | tr -d ' ')"
    fns="$(gcloud functions list --project "$P" --regions "$REGION" --format='value(name)' 2>/dev/null | wc -l | tr -d ' ')"
    echo "builds in progress: $builds   deployed functions: $fns (idle functions with min-instances 0 cost nothing)"
    [ "$builds" = 0 ] || busy=1
  done
  if [ "$busy" = 0 ]; then echo; echo "NOTHING RUNNING"; else echo; echo "STILL RUNNING (see above)"; exit 1; fi
}

cmd_autostop() {  # autostop | autostop-cancel
  load_lanes; need_tools
  local remote="sudo systemctl stop wl-autostop 2>/dev/null || true; sudo systemctl reset-failed wl-autostop 2>/dev/null || true"
  if [ "$1" = autostop ]; then
    remote="set -e; cd ~/jLQN; git pull -q --ff-only; $remote; sudo systemd-run --unit wl-autostop --description 'power off when every lane has finished' /bin/bash \$HOME/jLQN/campaign/autostop.sh ${LANES[*]}"
  fi
  [ "${DRY_RUN:-0}" = 1 ] && { echo "DRY_RUN on $VM_NAME: $remote"; return; }
  on_vm "$remote"
  on_vm "systemctl --no-pager --plain status wl-autostop 2>&1 | head -3 || true"
  [ "$1" = autostop ] && echo "the VM powers itself off once every lane has finished (log: sudo journalctl -u wl-autostop)"
  [ "$1" = autostop-cancel ] && echo "autostop cancelled"
  return 0
}

cmd_vm() {  # vm-start | vm-stop | ssh
  load_lanes; need_tools
  case "$1" in
    ssh) exec gcloud compute ssh "$VM_NAME" --zone "$ZONE" --project "$CTRL" ;;
    vm-stop) run gcloud compute instances stop "$VM_NAME" --zone "$ZONE" --project "$CTRL" ;;
    vm-start) run gcloud compute instances start "$VM_NAME" --zone "$ZONE" --project "$CTRL" ;;
  esac
}

case "${1:-}" in
  up) cmd_up ;;
  check) cmd_check ;;
  ssh|vm-stop|vm-start) cmd_vm "$1" ;;
  autostop|autostop-cancel) cmd_autostop "$1" ;;
  pilot|start|stop) cmd_lanes "$1" "${2:-}" ;;
  status) cmd_status ;;
  logs) cmd_logs "${2:-}" ;;
  why) cmd_why "${2:-}" ;;
  running) cmd_running ;;
  reset) cmd_reset ;;
  bootstrap) cmd_bootstrap ;;
  *) sed -n '2,31p' "$0"; exit 2 ;;
esac
