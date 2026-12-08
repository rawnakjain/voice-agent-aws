#!/usr/bin/env bash
# Public CA certificate for Stage 2 (Meta validates it).
#
#   sudo ./scripts/get-cert.sh --http        # needs TCP 80 forwarded
#   sudo ./scripts/get-cert.sh               # manual DNS-01 TXT record
#
# Then restart the SIP service so it picks up the new files:
#   docker compose restart sip
set -euo pipefail
cd "$(dirname "$0")/.."

[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
[ -f .env ] || { echo "sip/.env missing" >&2; exit 1; }
set -a; . ./.env; set +a
: "${SIP_HOSTNAME:?set SIP_HOSTNAME in sip/.env}"
: "${LETSENCRYPT_EMAIL:?set LETSENCRYPT_EMAIL (or export it)}"

if [[ "$SIP_HOSTNAME" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "SIP_HOSTNAME is an IP; Meta requires a hostname with a valid cert" >&2
  exit 1
fi

mode="${1:---dns}"
if [ "$mode" = "--http" ]; then
  certbot certonly --standalone --preferred-challenges http \
    -d "$SIP_HOSTNAME" --agree-tos -m "$LETSENCRYPT_EMAIL" --non-interactive
else
  cat <<EOF

certbot will print a TXT record. Add it at your registrar, wait for propagation
(dig +short TXT _acme-challenge.$SIP_HOSTNAME), then press Enter.
EOF
  certbot certonly --manual --preferred-challenges dns \
    -d "$SIP_HOSTNAME" --agree-tos -m "$LETSENCRYPT_EMAIL"
fi

live="/etc/letsencrypt/live/$SIP_HOSTNAME"
install -m 644 "$live/fullchain.pem" certs/fullchain.pem
install -m 600 "$live/privkey.pem" certs/privkey.pem
chown "${SUDO_UID:-0}:${SUDO_GID:-0}" certs/fullchain.pem certs/privkey.pem 2>/dev/null || true

openssl x509 -in certs/fullchain.pem -noout -subject -dates -ext subjectAltName
echo
echo "Restart the SIP service: docker compose restart sip"
echo "Renewal: certbot renew, then re-copy the two files and restart sip."
