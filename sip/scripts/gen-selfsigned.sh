#!/usr/bin/env bash
# Self-signed cert for Stage 1 (softphone testing).
# Meta will reject this in Stage 2 -- use get-cert.sh there.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] && set -a && . ./.env && set +a
HOST="${SIP_HOSTNAME:?set SIP_HOSTNAME in sip/.env}"
mkdir -p certs

if [ -f certs/fullchain.pem ]; then
  echo "certs already exist; delete sip/certs/* to regenerate" >&2
  exit 1
fi

SAN="DNS:sip.local,DNS:$HOST"
# Add the hostname as an IP SAN too when it looks like an address.
if [[ "$HOST" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  SAN="$SAN,IP:$HOST"
fi

openssl req -x509 -newkey rsa:2048 -sha256 -days 365 -nodes \
  -keyout certs/privkey.pem -out certs/fullchain.pem \
  -subj "/CN=$HOST" \
  -addext "subjectAltName=$SAN" \
  -addext "keyUsage=digitalSignature,keyEncipherment" \
  -addext "extendedKeyUsage=serverAuth" 2>/dev/null

chmod 600 certs/privkey.pem
openssl x509 -in certs/fullchain.pem -noout -subject -ext subjectAltName
