#!/bin/sh
# Our own CA and a broker certificate (INTERFACES.md §4.1).
#
#   sh cloud/certs/make_certs.sh [broker-hostname ...]
#
# Default names: broker, localhost. On a cloud VM, pass its DNS name / IP too.
# Commit ca.crt only. ca.key and broker.key never leave this folder (.gitignore).
set -eu
cd "$(dirname "$0")"
[ $# -gt 0 ] || set -- broker localhost

SAN=""
for name in "$@"; do
    case "$name" in
        *[!0-9.]*) SAN="${SAN:+$SAN,}DNS:$name" ;;
        *)         SAN="${SAN:+$SAN,}IP:$name" ;;
    esac
done

if [ ! -f ca.key ]; then
    openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -subj "/CN=smt-line CA" \
        -keyout ca.key -out ca.crt
fi
openssl req -newkey rsa:2048 -nodes -subj "/CN=$1" -keyout broker.key -out broker.csr
printf "subjectAltName=%s\nextendedKeyUsage=serverAuth\n" "$SAN" > broker.ext
openssl x509 -req -in broker.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 825 \
    -extfile broker.ext -out broker.crt
rm -f broker.csr broker.ext
chmod 644 broker.key   # the mosquitto container user must read it
echo "ca.crt, broker.crt, broker.key for: $SAN"
