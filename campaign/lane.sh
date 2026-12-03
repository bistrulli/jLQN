#!/usr/bin/env bash
# Set up one GCR lane (GCP project + loader VM) for the FGCS 2026 campaign, as the 2025 setup in
# compute-engine/README.md and GUIDE.md: region us-central1, c2-standard-16 Ubuntu 24.04 loader VM in the same region,
# Prometheus + stackdriver-exporter (2025 prefixes + 3 cold-start prefixes), functions behind IAM (run.invoker).
#
#   bash campaign/lane.sh check     <lane>   read-only: what is missing in the project (exit 1 if anything)
#   bash campaign/lane.sh setup     <lane>   enable APIs, service accounts, IAM, loader VM (idempotent; DRY_RUN=1 prints)
#   bash campaign/lane.sh vm        <lane>   copy this script to the VM and run bootstrap there (rerun to resume)
#   bash campaign/lane.sh ssh       <lane>   ssh into the loader VM
#   bash campaign/lane.sh bootstrap          ON THE VM: packages, repo, venv, Prometheus, exporter (rerun to resume)
#
# <lane> is campaign/lanes/<lane>.env (GCP_PROJECT_ID, GCP_REGION, GCP_ZONE, LANE_CLASS). Run check/setup/ssh on a
# machine where `gcloud auth login` was done with an owner of the project; run bootstrap on the VM.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO_URL="${REPO_URL:-git@github.com:bistrulli/jLQN.git}"
BRANCH="${BRANCH:-fgcs-campaign}"
VM_NAME="wl-loader"
FN_SA="wl-fn"        # runtime SA of the functions (EXPERIMENT_SA_EMAIL in deploy.sh)
VM_SA="wl-loader"    # SA of the loader VM: deploys, calls the functions, reads Cloud Monitoring
APIS=(run.googleapis.com cloudfunctions.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
      compute.googleapis.com monitoring.googleapis.com logging.googleapis.com iam.googleapis.com
      iamcredentials.googleapis.com storage.googleapis.com)
VM_ROLES=(roles/editor roles/run.invoker roles/monitoring.viewer)  # editor: dedicated throwaway project
FN_ROLES=(roles/run.invoker)
BUILD_ROLES=(roles/cloudbuild.builds.builder roles/logging.logWriter roles/artifactregistry.writer
             roles/storage.objectViewer)
EXPORTER_IMAGE="${EXPORTER_IMAGE:-prometheuscommunity/stackdriver-exporter:latest}"
PREFIXES_2025=(run.googleapis.com/container/instance_count run.googleapis.com/container/billable_instance_time
               run.googleapis.com/request_count run.googleapis.com/container/cpu/usage
               run.googleapis.com/container/cpu/utilizations run.googleapis.com/container/cpu/allocation_time
               run.googleapis.com/request_latencies)
PREFIXES_NEW=(run.googleapis.com/container/startup_latencies run.googleapis.com/request_latency/pending
              run.googleapis.com/request_latency/e2e_latencies)

die() { echo "lane.sh: $*" >&2; exit 1; }
run() { if [ "${DRY_RUN:-0}" = 1 ]; then echo "DRY_RUN: $*"; else echo "+ $*"; "$@"; fi; }

load_lane() {
  local f="$HERE/lanes/${1:-}.env"
  [ -n "${1:-}" ] && [ -f "$f" ] || die "lane file missing: $f (available: $(ls "$HERE/lanes" 2>/dev/null | tr '\n' ' '))"
  # shellcheck disable=SC1090
  source "$f"
  for v in GCP_PROJECT_ID GCP_REGION GCP_ZONE LANE_CLASS; do
    [ -n "${!v:-}" ] || die "$v not set in $f"
  done
  P="$GCP_PROJECT_ID"
  PNUM="$(gcloud projects describe "$P" --format='value(projectNumber)' 2>/dev/null)" ||
    die "project $P not visible to $(gcloud config get-value account 2>/dev/null): gcloud auth login, or create it"
  FN_EMAIL="$FN_SA@$P.iam.gserviceaccount.com"
  VM_EMAIL="$VM_SA@$P.iam.gserviceaccount.com"
  BUILD_EMAIL="$PNUM-compute@developer.gserviceaccount.com"
}

has_role() {  # has_role <member> <role>
  gcloud projects get-iam-policy "$P" --flatten="bindings[].members" \
    --filter="bindings.role=$2 AND bindings.members=$1" --format="value(bindings.role)" 2>/dev/null | grep -q .
}

cmd_check() {
  load_lane "$1"
  local missing=0
  echo "== lane $1: project $P ($PNUM), region $GCP_REGION, zone $GCP_ZONE, class $LANE_CLASS"
  [ "$(gcloud billing projects describe "$P" --format='value(billingEnabled)' 2>/dev/null)" = "True" ] ||
    { echo "MISSING billing: link a billing account to $P"; missing=1; }
  local enabled; enabled="$(gcloud services list --enabled --project "$P" --format='value(config.name)' 2>/dev/null)"
  for a in "${APIS[@]}"; do grep -qx "$a" <<<"$enabled" || { echo "MISSING api $a"; missing=1; }; done
  for sa in "$FN_EMAIL" "$VM_EMAIL"; do
    gcloud iam service-accounts describe "$sa" --project "$P" >/dev/null 2>&1 || { echo "MISSING sa $sa"; missing=1; }
  done
  for r in "${VM_ROLES[@]}"; do has_role "serviceAccount:$VM_EMAIL" "$r" || { echo "MISSING $r for $VM_EMAIL"; missing=1; }; done
  for r in "${FN_ROLES[@]}"; do has_role "serviceAccount:$FN_EMAIL" "$r" || { echo "MISSING $r for $FN_EMAIL"; missing=1; }; done
  for r in "${BUILD_ROLES[@]}"; do has_role "serviceAccount:$BUILD_EMAIL" "$r" || { echo "MISSING $r for $BUILD_EMAIL"; missing=1; }; done
  if gcloud compute instances describe "$VM_NAME" --zone "$GCP_ZONE" --project "$P" >/dev/null 2>&1; then
    echo "vm $VM_NAME: $(gcloud compute instances describe "$VM_NAME" --zone "$GCP_ZONE" --project "$P" \
      --format='value(status,machineType.basename(),networkInterfaces[0].accessConfigs[0].natIP)')"
  else
    echo "MISSING vm $VM_NAME in $GCP_ZONE"; missing=1
  fi
  echo "quotas to check by hand (Cloud Run CPU and memory per region, target >= 2,200 vCPU and >= 2,300 GiB):"
  echo "  https://console.cloud.google.com/iam-admin/quotas?project=$P&pageState=(%22allQuotasTable%22:(%22f%22:%22%255B%257B_22k_22_3A_22Service_22_2C_22t_22_3A10_2C_22v_22_3A_22_5C_22run.googleapis.com_5C_22_22%257D%255D%22))"
  [ "$missing" = 0 ] && echo "OK: lane $1 ready (apart from quotas and bootstrap)" || { echo "lane $1 NOT ready: run setup"; exit 1; }
}

cmd_setup() {
  load_lane "$1"
  [ "$(gcloud billing projects describe "$P" --format='value(billingEnabled)' 2>/dev/null)" = "True" ] ||
    die "billing is not enabled on $P: link a billing account first (console > Billing)"
  run gcloud services enable "${APIS[@]}" --project "$P"
  for sa in "$FN_SA" "$VM_SA"; do
    gcloud iam service-accounts describe "$sa@$P.iam.gserviceaccount.com" --project "$P" >/dev/null 2>&1 ||
      run gcloud iam service-accounts create "$sa" --project "$P" --display-name "WasteLess campaign $sa"
  done
  for r in "${VM_ROLES[@]}"; do
    run gcloud projects add-iam-policy-binding "$P" --member "serviceAccount:$VM_EMAIL" --role "$r" --condition=None -q --format=none
  done
  # actAs only on the functions' SA (deploy --service-account), not project-wide
  run gcloud iam service-accounts add-iam-policy-binding "$FN_EMAIL" --project "$P" \
    --member "serviceAccount:$VM_EMAIL" --role roles/iam.serviceAccountUser -q --format=none
  for r in "${FN_ROLES[@]}"; do
    run gcloud projects add-iam-policy-binding "$P" --member "serviceAccount:$FN_EMAIL" --role "$r" --condition=None -q --format=none
  done
  for r in "${BUILD_ROLES[@]}"; do  # gen2 builds run as the default compute SA in projects created after 2024
    run gcloud projects add-iam-policy-binding "$P" --member "serviceAccount:$BUILD_EMAIL" --role "$r" --condition=None -q --format=none
  done
  if ! gcloud compute instances describe "$VM_NAME" --zone "$GCP_ZONE" --project "$P" >/dev/null 2>&1; then
    run gcloud compute instances create "$VM_NAME" --project "$P" --zone "$GCP_ZONE" \
      --machine-type c2-standard-16 --image-family ubuntu-2404-lts-amd64 --image-project ubuntu-os-cloud \
      --boot-disk-size 100GB --service-account "$VM_EMAIL" --scopes cloud-platform \
      --metadata "lane=$1,lane-class=$LANE_CLASS,project=$P,region=$GCP_REGION,zone=$GCP_ZONE"
  fi
  [ "${DRY_RUN:-0}" = 1 ] || cmd_check "$1"
}

cmd_vm() {
  load_lane "$1"
  run gcloud compute scp "$0" "$VM_NAME:~/lane.sh" --zone "$GCP_ZONE" --project "$P"
  run gcloud compute ssh "$VM_NAME" --zone "$GCP_ZONE" --project "$P" --command "bash ~/lane.sh bootstrap"
}

cmd_ssh() {
  load_lane "$1"
  exec gcloud compute ssh "$VM_NAME" --zone "$GCP_ZONE" --project "$P"
}

meta() { curl -sf -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/$1"; }

cmd_bootstrap() {
  meta "instance/name" >/dev/null 2>&1 || die "bootstrap runs on the loader VM (no GCE metadata server here)"
  local P REGION ZONE LANE
  P="$(meta instance/attributes/project)"; REGION="$(meta instance/attributes/region)"
  ZONE="$(meta instance/attributes/zone)"; LANE="$(meta instance/attributes/lane)"
  echo "== bootstrap lane $LANE on $(hostname): project $P region $REGION"
  # 1. packages (as compute-engine/README.md: maven, docker, python venv; Java 17 for the functions' build)
  if ! command -v mvn >/dev/null || ! command -v java >/dev/null; then
    run sudo apt-get update -y
    run sudo apt-get install -y openjdk-17-jdk maven python3-venv git jq
  fi
  # 2. deploy key for clone + result pushes (decision 12): add it to GitHub with write access, then rerun
  if [ ! -f "$HOME/.ssh/id_ed25519" ]; then
    ssh-keygen -t ed25519 -N "" -C "wl-loader-$LANE" -f "$HOME/.ssh/id_ed25519" >/dev/null
  fi
  # GitHub's published ed25519 host key (docs.github.com, "GitHub's SSH key fingerprints"), not ssh-keyscan
  local gh_key="github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
  grep -qxF "$gh_key" "$HOME/.ssh/known_hosts" 2>/dev/null || echo "$gh_key" >> "$HOME/.ssh/known_hosts"
  if [ ! -d "$HOME/jLQN/.git" ]; then
    if ! git clone -b "$BRANCH" "$REPO_URL" "$HOME/jLQN" 2>/dev/null; then
      echo "Add this public key as a deploy key WITH WRITE ACCESS to github.com/bistrulli/jLQN (Settings > Deploy keys),"
      echo "title wl-loader-$LANE, then rerun: bash campaign/lane.sh bootstrap"
      cat "$HOME/.ssh/id_ed25519.pub"
      exit 1
    fi
  fi
  cd "$HOME/jLQN"
  git config user.name "wl-loader-$LANE"; git config user.email "wl-loader-$LANE@users.noreply.github.com"
  # 3. docker (2025 script) and python venv (2025 requirements)
  command -v docker >/dev/null || run sudo bash compute-engine/install_docker.sh
  [ -x .venv/bin/python ] || run python3 -m venv .venv
  run .venv/bin/pip install -q -r compute-engine/requirements.txt
  # 4. build the generator jar (as 2025)
  [ -f target/jLQN-0.0.1-SNAPSHOT.jar ] || run mvn -q -DskipTests package
  # 5. Prometheus (2025 script) + stackdriver-exporter with the 2025 prefixes + the cold-start ones
  run bash compute-engine/prometheus/run_prometheus.sh
  sudo docker rm -f stackdriver-exporter >/dev/null 2>&1 || true
  local args=()
  for p in "${PREFIXES_2025[@]}" "${PREFIXES_NEW[@]}"; do args+=(--monitoring.metrics-prefixes="$p"); done
  run sudo docker run -d --name stackdriver-exporter -p 9255:9255 --restart=unless-stopped \
    --network prometheus_network "$EXPORTER_IMAGE" --google.project-ids="$P" "${args[@]}" \
    --monitoring.filters='resource.type = "cloud_run_revision"' --monitoring.metrics-interval="1m" \
    --monitoring.aggregate-deltas --web.listen-address=":9255"
  sleep 5
  echo "exporter image digest: $(sudo docker inspect --format='{{index .RepoDigests 0}}' "$EXPORTER_IMAGE")"
  sudo docker logs stackdriver-exporter 2>&1 | tail -3
  cat > "$HOME/lane.env" <<EOF
export GCP_PROJECT_ID="$P"
export GCP_REGION="$REGION"
export GCP_ZONE="$ZONE"
export EXPERIMENT_SA_EMAIL="$FN_SA@$P.iam.gserviceaccount.com"
export LANE="$LANE"
EOF
  grep -q "lane.env" "$HOME/.bashrc" || echo 'source "$HOME/lane.env"; source "$HOME/jLQN/.venv/bin/activate"' >> "$HOME/.bashrc"
  echo "OK: bootstrap done on lane $LANE (Prometheus :9090, exporter :9255, env in ~/lane.env)"
}

case "${1:-}" in
  check) cmd_check "${2:-}" ;;
  setup) cmd_setup "${2:-}" ;;
  vm) cmd_vm "${2:-}" ;;
  ssh) cmd_ssh "${2:-}" ;;
  bootstrap) cmd_bootstrap ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
