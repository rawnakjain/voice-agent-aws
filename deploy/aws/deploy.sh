#!/usr/bin/env bash
# Push the repo to the EC2 box and run bootstrap there.
#
#   ./deploy/aws/deploy.sh                          # host from state.json
#   DOMAIN=sip.example.com EMAIL=you@example.com \
#     ./deploy/aws/deploy.sh                        # also issue LE cert
#   ./deploy/aws/deploy.sh 13.54.x.x                # explicit host
#
# Re-run it after any code/config change; it is idempotent.
set -euo pipefail
cd "$(dirname "$0")/../.."

STATE=deploy/aws/state.json
HOST="${1:-${HOST:-}}"
KEY="${KEY_PATH:-}"
if [ -f "$STATE" ]; then
  HOST="${HOST:-$(python3 -c 'import json;print(json.load(open("deploy/aws/state.json"))["public_ip"])')}"
  KEY="${KEY:-$(python3 -c 'import json;print(json.load(open("deploy/aws/state.json"))["key_path"])')}"
fi
DOMAIN="${DOMAIN:-}"
EMAIL="${EMAIL:-}"

[ -n "$HOST" ] || { echo "no host: run provision.py or pass an IP" >&2; exit 1; }
[ -n "$KEY" ] || { echo "no key: set KEY_PATH or run provision.py" >&2; exit 1; }
[ -f "$KEY" ] || { echo "key not found: $KEY" >&2; exit 1; }

SSH=(ssh -i "$KEY" -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30)
RSYNC=(rsync -az --delete -e "ssh -i $KEY -o StrictHostKeyChecking=accept-new")
EXCLUDES=(
  --exclude .git --exclude .venv --exclude __pycache__
  --exclude .ruff_cache --exclude .idea
  --exclude 'sip/certs' --exclude 'sip/.env'
  --exclude 'deploy/aws/state.json' --exclude 'deploy/aws/*.pem'
  --exclude 'assets/greeting.wav' --exclude 'assets/greetings'
)

echo "==> waiting for cloud-init on ubuntu@$HOST"
"${SSH[@]}" "ubuntu@$HOST" "sudo cloud-init status --wait || true"

echo "==> syncing to ubuntu@$HOST:/home/ubuntu/app"
"${SSH[@]}" "ubuntu@$HOST" "mkdir -p /home/ubuntu/app"
"${RSYNC[@]}" "${EXCLUDES[@]}" ./ "ubuntu@$HOST:/home/ubuntu/app/"

if [ -f deploy/gcp-sa.json ]; then
  echo "==> uploading Vertex service-account key"
  scp -q -i "$KEY" -o StrictHostKeyChecking=accept-new \
    deploy/gcp-sa.json "ubuntu@$HOST:/home/ubuntu/app/deploy/gcp-sa.json"
fi

echo "==> running bootstrap"
"${SSH[@]}" -t "ubuntu@$HOST" \
  "sudo bash /home/ubuntu/app/deploy/aws/bootstrap.sh --domain '$DOMAIN' --email '$EMAIL'"

echo
echo "logs:  ssh -i $KEY ubuntu@$HOST 'sudo journalctl -u voice-agent -f'"
echo "sip:   ssh -i $KEY ubuntu@$HOST 'cd /opt/livekit-voice-agent/sip && sudo docker compose logs -f sip'"
