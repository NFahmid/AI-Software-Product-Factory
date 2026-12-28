#!/bin/bash
# Nightly dump of the factory database; keeps the 7 newest files. Run as the factory user.
set -euo pipefail
# provision_vm.sh writes the settings to /etc/default/gtaf-backup.
[ -f /etc/default/gtaf-backup ] && . /etc/default/gtaf-backup
DIR=${BACKUP_DIR:-/var/backups/gtaf-factory}
CONTAINER=${BACKUP_CONTAINER:-gtaf-postgres}
DB=${BACKUP_DB:-gtaf_product_factory}
mkdir -p "$DIR"; chmod 700 "$DIR"
OUT=$DIR/gtaf-$(date -u +%Y%m%dT%H%M%SZ).sql.gz
docker exec "$CONTAINER" pg_dump -U gtaf "$DB" | gzip > "$OUT.tmp"
mv "$OUT.tmp" "$OUT"
ls -1t "$DIR"/gtaf-*.sql.gz | tail -n +8 | xargs -r rm -f
echo "wrote $OUT ($(du -h "$OUT" | cut -f1))"
