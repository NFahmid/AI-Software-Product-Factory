#!/usr/bin/env bash
# Install (or upgrade) the factory on a server from a wheel, for everyone who can log in.
#
#   gtaf_factory/scripts/deploy_wheel.sh [--wheel path.whl] [--slice NAME] [--env-file PATH] [--dry-run] user@host
#
# --slice     the systemd slice the factory runs in (default gtaf-factory.slice, from provision_vm.sh)
# --env-file  a local settings file to install as /etc/gtaf-factory/env when the server has none yet
#
# Without --wheel the wheel is built here first (python -m build). What it sets up on the server
# (it does not touch any other application):
#
#   /opt/gtaf-factory/{python,venv}   Python 3.12 (uv) and the virtualenv holding the wheel; readable by all
#   /etc/gtaf-factory/env             the one shared settings file (keys, GitLab bot, DATABASE_URL), group docker, 640
#   /var/lib/gtaf-factory/            the factory home: local copies of repositories, validation configs
#   /usr/local/bin/factory            `factory ...` for any user; runs inside the capped slice gtaf-factory.slice
#
# Shared keys now, bring-your-own later: a person who creates ~/.config/gtaf-factory/.env (or points
# GTAF_FACTORY_USER_ENV at a file) overrides the shared values for themselves only.
# Upgrading is the same command again: the settings file and the home are kept, migrations run.
set -euo pipefail

WHEEL="" DRY=0 SERVER="" SLICE="gtaf-factory.slice" ENV_FILE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --wheel) WHEEL="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --slice) SLICE="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    -*) echo "unknown option $1" >&2; exit 2 ;;
    *) SERVER="$1"; shift ;;
  esac
done
[ -n "$SERVER" ] || { echo "usage: $0 [--wheel path.whl] [--slice NAME] [--env-file PATH] [--dry-run] user@host" >&2; exit 2; }
case "$SLICE" in *[!A-Za-z0-9._-]*|"") echo "bad slice name: $SLICE" >&2; exit 2 ;; esac
[ -z "$ENV_FILE" ] || [ -f "$ENV_FILE" ] || { echo "no such settings file: $ENV_FILE" >&2; exit 2; }

if [ -z "$WHEEL" ]; then
  cd "$(git rev-parse --show-toplevel)"
  OUT=$(mktemp -d -t gtaf-wheel.XXXXXX)
  python -m build --wheel --outdir "$OUT" . >/dev/null
  WHEEL=$(ls "$OUT"/*.whl)
fi
[ -f "$WHEEL" ] || { echo "no such wheel: $WHEEL" >&2; exit 2; }
NAME=$(basename "$WHEEL")
echo "wheel: $NAME ($(du -h "$WHEEL" | cut -f1))"
[ "$DRY" = 1 ] && { echo "dry run: nothing sent"; exit 0; }

scp -o BatchMode=yes -q "$WHEEL" "$SERVER:/tmp/$NAME"
SEED=""
if [ -n "$ENV_FILE" ]; then
  SEED=/tmp/gtaf-seed-env.$$
  scp -o BatchMode=yes -q "$ENV_FILE" "$SERVER:$SEED"
fi

ssh -o BatchMode=yes "$SERVER" bash -s -- "$NAME" "$SLICE" "$SEED" <<'REMOTE'
set -euo pipefail
NAME=$1; WHEEL=/tmp/$NAME; SLICE=$2; SEED=${3:-}
PREFIX=/opt/gtaf-factory; CONF=/etc/gtaf-factory; HOME_DIR=/var/lib/gtaf-factory
UV=$HOME/.local/bin/uv
# `systemd-run --uid` drops the supplementary groups (docker), which the shared settings file needs;
# going through `sudo -u` keeps them.
capped_groups() { sudo -n systemd-run --scope --quiet --slice="$SLICE" --   sudo -n -u "$(id -un)" -H env "PATH=$PATH" "$@"; }
[ -x "$UV" ] || { echo "uv is missing at $UV" >&2; exit 1; }
capped() { sudo -n systemd-run --scope --quiet --slice="$SLICE" --uid="$(id -u)" --gid="$(id -g)" \
  --setenv=HOME="$HOME" --setenv=PATH="$PATH" -- "$@"; }

sudo -n install -d -o "$(id -u)" -g docker -m 755 "$PREFIX"
sudo -n install -d -o root -g docker -m 750 "$CONF"
sudo -n install -d -o root -g docker -m 2775 "$HOME_DIR"

# Python 3.12 and the virtualenv live under /opt, not in anyone's home, so every user can run them.
capped env UV_PYTHON_INSTALL_DIR="$PREFIX/python" "$UV" python install 3.12
[ -x "$PREFIX/venv/bin/python" ] || capped env UV_PYTHON_INSTALL_DIR="$PREFIX/python" "$UV" venv --python 3.12 "$PREFIX/venv"
capped "$UV" pip install --quiet --python "$PREFIX/venv/bin/python" --reinstall-package gtaf-product-factory "$WHEEL"
chmod -R a+rX,go-w "$PREFIX/venv" "$PREFIX/python" 2>/dev/null || true

# Shared settings: created once from --env-file; never overwritten afterwards.
if [ ! -f "$CONF/env" ]; then
  if [ -n "$SEED" ] && [ -f "$SEED" ]; then
    sudo -n install -m 640 -o root -g docker "$SEED" "$CONF/env"
    echo "created $CONF/env from the --env-file"
  else
    echo "there is no $CONF/env yet: pass --env-file or create it by hand" >&2; exit 1
  fi
fi
[ -z "$SEED" ] || rm -f "$SEED"

# The command everybody runs: inside the capped slice, keeping the docker group.
sudo -n tee /usr/local/bin/factory >/dev/null <<'WRAP'
#!/bin/bash
# factory: the AI Software Factory CLI (installed by deploy_wheel.sh).
export GTAF_FACTORY_HOME=/var/lib/gtaf-factory
export GTAF_FACTORY_ENV=/etc/gtaf-factory/env
exec sudo -n systemd-run --scope --quiet --slice=__SLICE__ -- \
  sudo -n -u "$(id -un)" -H env "PATH=$HOME/.opencode/bin:/opt/gtaf-factory/venv/bin:$PATH" \
  "GTAF_FACTORY_HOME=$GTAF_FACTORY_HOME" "GTAF_FACTORY_ENV=$GTAF_FACTORY_ENV" \
  /opt/gtaf-factory/venv/bin/factory "$@"
WRAP
sudo -n sed -i "s/__SLICE__/$SLICE/" /usr/local/bin/factory
sudo -n chmod 755 /usr/local/bin/factory

# Migrations (a no-op when the database is already at head), then a smoke test.
INI=$("$PREFIX/venv/bin/python" -c 'import gtaf_factory.cli.setup as s; print(s.ALEMBIC_INI)')
capped_groups env GTAF_FACTORY_ENV="$CONF/env" GTAF_FACTORY_HOME="$HOME_DIR" \
  "$PREFIX/venv/bin/python" -m alembic -c "$INI" upgrade head
"$PREFIX/venv/bin/factory" --version
rm -f "$WHEEL"
echo "installed $NAME (shared settings: $CONF/env)"
REMOTE
