#!/bin/bash
# Safety net for a machine that runs the factory. Runs as root every 20 s.
# If free memory or disk is too low, or a front door you name stops answering, it stops everything the factory
# started (sandbox containers and the capped slice). It never touches the other apps.
# h1 is the factory's own API health (127.0.0.1:18000/health): logged for information only, it never
# triggers a stop (stopping the factory because the factory is down helps nobody). It must NOT probe
# any other app. h2 is the optional front door of the other apps on the same machine.
#
# provision_vm.sh writes the settings to /etc/default/gtaf-watchdog.
[ -f /etc/default/gtaf-watchdog ] && . /etc/default/gtaf-watchdog
LOG=${WATCHDOG_LOG:-/var/log/gtaf-watchdog.log}
MIN_MEM_MB=${WATCHDOG_MIN_MEM_MB:-250}
MIN_DISK_GB=${WATCHDOG_MIN_DISK_GB:-10}
FRONT_DOOR=${WATCHDOG_FRONT_DOOR-}   # empty: do not probe
SLICE=${WATCHDOG_SLICE:-gtaf-factory.slice}
while true; do
  avail=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
  disk=$(df --output=avail -BG / | tail -1 | tr -dc 0-9)
  h1=$(curl -s -m 8 -o /dev/null -w "%{http_code}" http://127.0.0.1:18000/health)
  h2=-
  [ -n "$FRONT_DOOR" ] && h2=$(curl -sk -m 8 -o /dev/null -w "%{http_code}" "$FRONT_DOOR")
  bad=0
  [ "$avail" -lt "$MIN_MEM_MB" ] && bad=1
  [ "$disk" -lt "$MIN_DISK_GB" ] && bad=1
  [ -n "$FRONT_DOOR" ] && [ "$h2" != "200" ] && bad=1
  echo "$(date -u +%FT%TZ) avail=${avail}M disk=${disk}G h1=$h1 h2=$h2 bad=$bad" >> "$LOG"
  if [ "$bad" = 1 ]; then
    echo "$(date -u +%FT%TZ) THRESHOLD HIT - stopping the factory's containers and slice" >> "$LOG"
    docker ps -q --filter label=ai-factory.workflow_id | xargs -r docker stop -t 5
    systemctl kill --signal=SIGKILL "$SLICE" 2>/dev/null
  fi
  sleep 20
done
