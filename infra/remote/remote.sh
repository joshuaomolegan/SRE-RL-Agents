#!/usr/bin/env bash
# Drive a disposable cloud VM that runs the incident environments.
#
#   infra/remote/remote.sh up aws|azure|azure-pack   create the VM (terraform apply)
#   infra/remote/remote.sh wait             wait for cloud-init to finish installing tools
#   infra/remote/remote.sh sync             copy this repo to the VM (no runs/, no .venv)
#   infra/remote/remote.sh run <args...>    uv run python incidents/inc-001/run.py <args> on the VM
#   infra/remote/remote.sh bg <args...>     same, detached (nohup); log in ~/sre-lab-bg.log
#   infra/remote/remote.sh oncall           open the responder's shell (oncall container)
#   infra/remote/remote.sh ssh              plain SSH to the VM
#   infra/remote/remote.sh tunnel           forward localhost:30080 (API) and :30090 (Prometheus)
#   infra/remote/remote.sh pull             copy runs/ (results, raw validation data) back here
#   infra/remote/remote.sh down             destroy the VM and everything terraform created
#
# With two VMs, set REMOTE_ENV=<file> to keep the second VM's address apart.
# Terraform variables come from infra/remote/terraform/<cloud>/terraform.tfvars
# (see terraform.tfvars.example). Nothing is exposed except SSH from your IP.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
ENVFILE="${REMOTE_ENV:-$HERE/.remote-env}"  # one file per VM
INCIDENT="${INCIDENT:-inc-001}"

load() {
  [ -f "$ENVFILE" ] || { echo "no VM recorded; run: $0 up aws|azure" >&2; exit 2; }
  # shellcheck disable=SC1090
  source "$ENVFILE"
  SSH=(ssh -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 "$SSH_USER@$SSH_HOST")
}

cmd="${1:-}"; shift || true
case "$cmd" in
  up)
    cloud="${1:?usage: up aws|azure|azure-pack}"
    tf="$HERE/terraform/$cloud"
    [ -f "$tf/terraform.tfvars" ] || { echo "create $tf/terraform.tfvars first (see .example)" >&2; exit 2; }
    terraform -chdir="$tf" init -input=false
    terraform -chdir="$tf" apply -input=false
    {
      echo "CLOUD=$cloud"
      echo "SSH_HOST=$(terraform -chdir="$tf" output -raw ssh_host)"
      echo "SSH_USER=$(terraform -chdir="$tf" output -raw ssh_user)"
    } > "$ENVFILE"
    cat "$ENVFILE"
    ;;
  wait)
    load
    for _ in $(seq 1 60); do "${SSH[@]}" true 2>/dev/null && break; sleep 5; done
    "${SSH[@]}" 'cloud-init status --wait >/dev/null; test -f /var/lib/cloud/instance/sre-lab-ready && echo ready || { cloud-init status --long; exit 1; }'
    "${SSH[@]}" 'docker version --format "docker {{.Server.Version}}"; kind version; kubectl version --client | head -1; helm version --short; ~/.local/bin/uv --version; nproc; free -g | head -2; df -h / | tail -1'
    ;;
  sync)
    load
    rsync -az --delete --exclude '.git/' --exclude '.venv/' --exclude 'runs/' \
      --exclude '.DS_Store' --exclude 'infra/remote/.remote-env*' \
      --exclude 'infra/remote/terraform/*/.terraform*' --exclude '*.tfstate*' \
      --exclude '*.tfvars' "$REPO/" "$SSH_USER@$SSH_HOST:sre-lab/"
    "${SSH[@]}" 'cd sre-lab && ~/.local/bin/uv sync -q && echo synced'
    ;;
  run)
    load
    "${SSH[@]}" -t "cd sre-lab && ~/.local/bin/uv run python incidents/$INCIDENT/run.py $*"
    ;;
  bg)
    load
    "${SSH[@]}" "cd sre-lab && nohup ~/.local/bin/uv run python incidents/$INCIDENT/run.py $* > ~/sre-lab-bg.log 2>&1 < /dev/null & echo started; echo 'follow: $0 ssh -- tail -f ~/sre-lab-bg.log'"
    ;;
  oncall)
    load
    "${SSH[@]}" -t 'docker exec -it sre-lab-oncall bash -l'
    ;;
  ssh)
    load
    [ "${1:-}" = "--" ] && shift
    "${SSH[@]}" "$@"
    ;;
  tunnel)
    load
    echo "API on http://127.0.0.1:30080, Prometheus on http://127.0.0.1:30090 (Ctrl-C to stop)"
    # Prometheus has no host port mapping; reach its NodePort on the kind node.
    "${SSH[@]}" -N -L 30080:127.0.0.1:30080 \
      -L "30090:$("${SSH[@]}" "docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' sre-lab-control-plane"):30090"
    ;;
  pull)
    load
    mkdir -p "$REPO/runs/remote-$CLOUD"
    rsync -az "$SSH_USER@$SSH_HOST:sre-lab/runs/" "$REPO/runs/remote-$CLOUD/"
    echo "copied to runs/remote-$CLOUD/"
    ;;
  down)
    load
    terraform -chdir="$HERE/terraform/$CLOUD" destroy -input=false
    rm -f "$ENVFILE"
    ;;
  *)
    sed -n '2,18p' "$0"; exit 2 ;;
esac
