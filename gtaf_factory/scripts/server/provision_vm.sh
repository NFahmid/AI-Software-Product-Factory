#!/bin/bash
# Prepare a DEDICATED Ubuntu machine (22.04/24.04, about 8 GB RAM, 4 CPU, 100 GB disk) for the
# factory with full automation. Run once on the VM as root:
#
#   scp -r gtaf_factory/scripts/server ubuntu@<vm>:/tmp/gtaf-server
#   ssh ubuntu@<vm> sudo bash /tmp/gtaf-server/provision_vm.sh
#
# Then, from a developer PC in the factory repository:
#
#   gtaf_factory/scripts/deploy_wheel.sh --slice gtaf-factory.slice --env-file <your vm .env> ubuntu@<vm>
#   ssh ubuntu@<vm> sudo systemctl enable --now gtaf-factory-automation
#
# This machine runs only the factory. What it sets up (idempotent; running it again changes nothing that exists):
#
#   Docker Engine, uv (for the ubuntu user), the PostgreSQL container gtaf-postgres
#   (127.0.0.1:5432, volume gtaf-pgdata; its password is written to /root/gtaf-postgres.password
#   on the first run and printed as the DATABASE_URL to put in the settings file)
#   /etc/systemd/system/gtaf-factory.slice                the factory's limits
#   gtaf-factory-automation.service                       the automation service (installed, not started)
#   gtaf-factory-api.service                              the control API on 127.0.0.1:18000
#   gtaf-watchdog.service, gtaf-pgdump.service/.timer     safety net and nightly backup
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
SRC=$(cd "$(dirname "$0")" && pwd)
USER_NAME=${GTAF_USER:-ubuntu}
id "$USER_NAME" >/dev/null 2>&1 || { echo "no user $USER_NAME (set GTAF_USER)" >&2; exit 1; }
USER_HOME=$(getent passwd "$USER_NAME" | cut -d: -f6)

echo "== packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q docker.io curl git ca-certificates gzip
systemctl enable --now docker
usermod -aG docker "$USER_NAME"
if [ ! -x "$USER_HOME/.local/bin/uv" ]; then
  sudo -u "$USER_NAME" -H bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi

echo "== folders"
install -d -o root -g docker -m 750 /etc/gtaf-factory
install -d -o root -g docker -m 2775 /var/lib/gtaf-factory
install -d -o "$USER_NAME" -g docker -m 755 /opt/gtaf-factory
install -d /opt/gtaf
install -d -o "$USER_NAME" -g "$USER_NAME" -m 700 /var/backups/gtaf-factory

echo "== database"
if ! docker inspect gtaf-postgres >/dev/null 2>&1; then
  PASSWORD_FILE=/root/gtaf-postgres.password
  [ -f "$PASSWORD_FILE" ] || { umask 077; head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' > "$PASSWORD_FILE"; }
  docker run -d --name gtaf-postgres --restart unless-stopped \
    -e POSTGRES_USER=gtaf -e POSTGRES_DB=gtaf_product_factory \
    -e POSTGRES_PASSWORD="$(cat "$PASSWORD_FILE")" \
    -v gtaf-pgdata:/var/lib/postgresql/data -p 127.0.0.1:5432:5432 \
    --memory 1g postgres:16
  echo "PostgreSQL started. Put this in the settings file (--env-file of deploy_wheel.sh):"
  echo "  DATABASE_URL=postgresql+psycopg://gtaf:$(cat "$PASSWORD_FILE")@127.0.0.1:5432/gtaf_product_factory"
else
  echo "gtaf-postgres exists; left as it is"
fi

echo "== services"
install -m 644 "$SRC/gtaf-factory.slice" /etc/systemd/system/gtaf-factory.slice
install -m 644 "$SRC/gtaf-factory-automation.service" /etc/systemd/system/gtaf-factory-automation.service
sed -i "s/^User=ubuntu/User=$USER_NAME/; s#/home/ubuntu#$USER_HOME#g" \
  /etc/systemd/system/gtaf-factory-automation.service
# The API from the wheel install.
cat > /etc/systemd/system/gtaf-factory-api.service <<EOF
[Unit]
Description=GTAF factory control API (127.0.0.1 only, no authentication)
After=network.target docker.service

[Service]
User=$USER_NAME
Slice=gtaf-factory.slice
Environment=GTAF_FACTORY_HOME=/var/lib/gtaf-factory
Environment=GTAF_FACTORY_ENV=/etc/gtaf-factory/env
WorkingDirectory=/var/lib/gtaf-factory
ExecStart=/opt/gtaf-factory/venv/bin/uvicorn gtaf_factory.api.main:app --host 127.0.0.1 --port 18000
Restart=on-failure
RestartSec=10
MemoryMax=400M

[Install]
WantedBy=multi-user.target
EOF
install -m 755 "$SRC/watchdog.sh" /opt/gtaf/watchdog.sh
install -m 755 "$SRC/pg_backup.sh" /opt/gtaf/pg_backup.sh
install -m 644 "$SRC/gtaf-watchdog.service" /etc/systemd/system/gtaf-watchdog.service
install -m 644 "$SRC/gtaf-pgdump.service" /etc/systemd/system/gtaf-pgdump.service
install -m 644 "$SRC/gtaf-pgdump.timer" /etc/systemd/system/gtaf-pgdump.timer
sed -i "s/^User=ubuntu/User=$USER_NAME/" /etc/systemd/system/gtaf-pgdump.service
cat > /etc/default/gtaf-watchdog <<'EOF'
# The dedicated VM: no other apps, so no front door to probe; stop the factory only when the
# machine itself runs short.
WATCHDOG_FRONT_DOOR=
WATCHDOG_MIN_MEM_MB=400
WATCHDOG_MIN_DISK_GB=10
WATCHDOG_SLICE=gtaf-factory.slice
EOF
cat > /etc/default/gtaf-backup <<'EOF'
BACKUP_DIR=/var/backups/gtaf-factory
BACKUP_CONTAINER=gtaf-postgres
BACKUP_DB=gtaf_product_factory
EOF
[ -f "$SRC/gtaf-logrotate.conf" ] && install -m 644 "$SRC/gtaf-logrotate.conf" /etc/logrotate.d/gtaf

systemctl daemon-reload
systemctl enable --now gtaf-watchdog.service gtaf-pgdump.timer
systemctl enable gtaf-factory-api.service gtaf-factory-automation.service

cat <<EOF

Done. Next steps:
  1. From a developer PC: gtaf_factory/scripts/deploy_wheel.sh --slice gtaf-factory.slice \\
       --env-file <settings file with DATABASE_URL, OPENROUTER_API_KEY, GitLab bot, CLICKUP_*> $USER_NAME@<this vm>
  2. On this VM, as $USER_NAME: factory setup   (Docker images, proxies, checks)
  3. Connect each repository in the menu (Workspace > Repositories), then in
     Full automation > Repositories enable it and link its ClickUp backlog list.
  4. sudo systemctl start gtaf-factory-api gtaf-factory-automation
  5. Turn full automation ON in the menu (or: factory automation on --actor <your name>).
EOF
