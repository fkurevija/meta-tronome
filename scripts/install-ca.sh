#!/usr/bin/env bash
# Install the meta-tronome transparent-HTTPS CA into the Linux system trust store.
#
# Usage: sudo ./install-ca.sh [--apply] [CA_CERT]
#   CA_CERT defaults to /data/transparent-ca/ca.crt
#   Without --apply this is a DRY RUN: it prints what it would do.
#
# This installs into the HOST trust store for host-run clients. For containers,
# mount the CA dir and set SSL_CERT_FILE / REQUESTS_CA_BUNDLE instead (see
# docs/ca-install-and-onboarding.md). The manual commands in that doc are the
# source of truth; this is a convenience for common distros.
set -euo pipefail

APPLY=0
CA_CERT="/data/transparent-ca/ca.crt"
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) CA_CERT="$arg" ;;
  esac
done

if [ ! -f "$CA_CERT" ]; then
  echo "error: CA cert not found: $CA_CERT" >&2
  exit 1
fi

run() {
  if [ "$APPLY" = 1 ]; then
    "$@"
  else
    printf '+ %s\n' "$*"
  fi
}

ID=""; ID_LIKE=""
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  ID="${ID:-}"
  ID_LIKE="${ID_LIKE:-}"
fi

case "$ID $ID_LIKE" in
  *debian*|*ubuntu*)
    DST="/usr/local/share/ca-certificates/meta-tronome-ca.crt"
    run install -m 644 "$CA_CERT" "$DST"
    run update-ca-certificates
    ;;
  *rhel*|*fedora*|*centos*|*ol*)
    DST="/etc/pki/ca-trust/source/anchors/meta-tronome-ca.crt"
    run install -m 644 "$CA_CERT" "$DST"
    run update-ca-trust extract
    ;;
  *arch*)
    DST="/etc/ca-certificates/trust-source/anchors/meta-tronome-ca.crt"
    run install -m 644 "$CA_CERT" "$DST"
    run trust extract-compat
    ;;
  *)
    echo "error: unsupported distro (ID='$ID'). Install manually per docs/ca-install-and-onboarding.md" >&2
    exit 1
    ;;
esac

if [ "$APPLY" = 1 ]; then
  echo "Installed meta-tronome CA from $CA_CERT into the system trust store."
  echo "Verify: curl --cacert $CA_CERT https://<routed-host>/ ... (no cert error)"
else
  echo "DRY RUN - re-run with --apply to install. (commands shown above)"
fi