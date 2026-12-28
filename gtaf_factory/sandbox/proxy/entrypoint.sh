#!/bin/sh
# Render the Squid domain allow-list from EGRESS_ALLOWLIST (comma-separated domains) and the
# registry mirrors from EGRESS_MIRRORS (comma-separated PORT=host), then start Squid in the
# foreground. Each allow-listed domain matches itself and its subdomains; everything else is
# denied (http_access deny all). A mirror forwards only to its one host, which must itself be on
# the allow-list.
set -eu

ALLOWLIST="${EGRESS_ALLOWLIST:-}"
MIRRORS="${EGRESS_MIRRORS:-}"
OUT_DIR=/tmp/squid
mkdir -p "$OUT_DIR"
: > "$OUT_DIR/allowed"
: > "$OUT_DIR/mirrors.conf"
printf '127.0.0.1 localhost\n' > "$OUT_DIR/hosts"

OLD_IFS=$IFS
IFS=','
for domain in $ALLOWLIST; do
  domain=$(printf '%s' "$domain" | tr -d '[:space:]' | tr 'A-Z' 'a-z')
  [ -z "$domain" ] && continue
  case "$domain" in
    *[!a-z0-9.-]*) echo "entrypoint: refusing invalid domain '$domain'" >&2; exit 1 ;;
  esac
  printf '.%s\n' "$domain" >> "$OUT_DIR/allowed"
done

for mirror in $MIRRORS; do
  mirror=$(printf '%s' "$mirror" | tr -d '[:space:]' | tr 'A-Z' 'a-z')
  [ -z "$mirror" ] && continue
  port=${mirror%%=*}
  host=${mirror#*=}
  case "$port" in
    ''|*[!0-9]*) echo "entrypoint: refusing mirror '$mirror' (port)" >&2; exit 1 ;;
  esac
  case "$host" in
    ''|*[!a-z0-9.-]*) echo "entrypoint: refusing mirror '$mirror' (host)" >&2; exit 1 ;;
  esac
  if [ "$port" -lt 1024 ] || [ "$port" -gt 65535 ] || [ "$port" -eq 8888 ]; then
    echo "entrypoint: refusing mirror '$mirror' (port range)" >&2; exit 1
  fi
  if ! grep -qx "\.$host" "$OUT_DIR/allowed"; then
    # Never wider than the allow-list: a mirror of a host it does not allow is left out.
    echo "entrypoint: skipping mirror '$mirror': $host is not on EGRESS_ALLOWLIST" >&2
    continue
  fi
  # IPv4 only: Squid keeps at most 10 addresses per cache_peer, and a host such as
  # registry.npmjs.org returns 12 IPv6 addresses first. On a network without IPv6 every one of
  # those fails, the peer is marked dead and every request gets 502. Squid reads hosts_file
  # before DNS, so pinning the IPv4 addresses here keeps the peer on reachable addresses.
  v4=$(getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}' | sort -u | head -n 10)
  if [ -n "$v4" ]; then
    printf '%s\n' "$v4" | while read -r ip; do printf '%s %s\n' "$ip" "$host"; done >> "$OUT_DIR/hosts"
  else
    echo "entrypoint: no IPv4 address for $host yet; Squid will use DNS" >&2
  fi
  {
    printf 'http_port %s accel defaultsite=%s no-vhost\n' "$port" "$host"
    # tls-domain: the name sent in the TLS handshake (SNI) and checked against the certificate.
    printf 'cache_peer %s parent 443 0 no-query no-digest originserver tls tls-default-ca tls-domain=%s name=mirror_%s\n' "$host" "$host" "$port"
    printf 'acl mirror_port_%s localport %s\n' "$port" "$port"
    printf 'cache_peer_access mirror_%s allow mirror_port_%s\n' "$port" "$port"
    printf 'cache_peer_access mirror_%s deny all\n' "$port"
    printf 'never_direct allow mirror_port_%s\n' "$port"
  } >> "$OUT_DIR/mirrors.conf"
done
IFS=$OLD_IFS
printf 'hosts_file %s/hosts\n' "$OUT_DIR" >> "$OUT_DIR/mirrors.conf"

if [ ! -s "$OUT_DIR/allowed" ]; then
  echo "entrypoint: EGRESS_ALLOWLIST is empty; all egress will be denied" >&2
  # A reserved name that never resolves keeps the deny-all behaviour.
  printf '.denied.invalid\n' > "$OUT_DIR/allowed"
fi

cp /etc/ai-factory/squid.conf.template "$OUT_DIR/squid.conf"
echo "entrypoint: allowlist -> $(tr '\n' ' ' < "$OUT_DIR/allowed")"
[ -s "$OUT_DIR/mirrors.conf" ] && echo "entrypoint: mirrors -> $MIRRORS"
exec squid -N -f "$OUT_DIR/squid.conf"
