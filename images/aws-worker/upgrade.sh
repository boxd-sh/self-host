#!/bin/bash
# upgrade.sh: install a new boxd release on a running [[worker_pools]] worker,
# in place. apply runs it on each pool worker in turn (SSM Run Command), from
# the release's worker payload: this script beside bin/, seed/, sbin/ and
# SHA256SUMS.
#
# Like a converge of a static worker: the binaries and the data disk's files
# are replaced, the warm pool is retired and boxd-worker restarts; running
# machines keep running (KillMode=process). The image's seed is replaced too,
# so a new data disk gets this release. If boxd-worker is not healthy within
# HEALTH_SECS, the previous files go back and the script fails.
#
# Exit 0: upgraded, already on this release, or skipped (a worker whose first
# boot failed: the autoscaler replaces it). Prints "installed <file> <sha256>"
# for each binary, for apply to check.
set -euo pipefail

P=$(cd "$(dirname "$0")" && pwd)
# Where things are; overridable for the installer's tests only.
BIN_DIR=${BOXD_BIN_DIR:-/usr/local/bin}
SBIN_DIR=${BOXD_SBIN_DIR:-/usr/local/sbin}
SEED=${BOXD_SEED_DIR:-/usr/share/boxd/seed}
BOOT_STATE=${BOXD_BOOT_STATE_DIR:-/var/lib/boxd-bootstrap}
BACKUP=${BOXD_UPGRADE_BACKUP_DIR:-/var/lib/boxd-upgrade/backup}
HEALTH_SECS=${HEALTH_SECS:-60}
ENROLL_WAIT_SECS=${ENROLL_WAIT_SECS:-600}

log() { echo "boxd-upgrade: $*"; }

cd "$P"
sha256sum -c --quiet SHA256SUMS || { log "the payload does not match its SHA256SUMS"; exit 1; }

# A worker still on its first boot: wait for it, or skip one whose bootstrap failed.
waited=0
while [ ! -e "$BOOT_STATE/enrolled" ]; do
  if [ "$(systemctl show -p ActiveState --value boxd-worker-bootstrap)" = failed ]; then
    log "skipped: its first boot failed (see /var/log/boxd-bootstrap.log)"
    exit 0
  fi
  (( waited < ENROLL_WAIT_SECS )) || { log "not enrolled after ${ENROLL_WAIT_SECS}s"; exit 1; }
  sleep 10
  waited=$((waited + 10))
done

# What goes where: bin/ -> /usr/local/bin, sbin/ -> /usr/local/sbin (and the
# guest firewall's script to /usr/local/bin), seed/ -> the seed and the data disk.
declare -A DEST=()
for f in bin/*; do DEST[$f]=$BIN_DIR/$(basename "$f"); done
for f in sbin/*; do
  case $(basename "$f") in
    boxd-guest-fw) DEST[$f]=$BIN_DIR/boxd-guest-fw ;;
    *) DEST[$f]=$SBIN_DIR/$(basename "$f") ;;
  esac
done
while IFS= read -r f; do
  DEST[$f]=$SEED/${f#seed/}
done < <(find seed -type f | sort)

changed=()
for f in "${!DEST[@]}"; do
  cmp -s "$f" "${DEST[$f]}" 2>/dev/null || changed+=("$f")
done
if (( ${#changed[@]} == 0 )); then
  log "already on this release"
else
  backup=$BACKUP
  rm -rf "$backup"
  mkdir -p "$backup"
  for f in "${changed[@]}"; do
    if [ -e "${DEST[$f]}" ]; then
      mkdir -p "$backup/$(dirname "$f")"
      cp -a "${DEST[$f]}" "$backup/$f"
    fi
  done
  printf '%s\n' "${changed[@]}" >"$backup/CHANGED"

  install_file() {  # install_file <payload file> <dest>: atomically, keeping owner and mode rules
    local src=$1 dst=$2 mode=0755 owner=root
    case $dst in
      "$SEED"/*) owner=boxd
                 case $dst in *.tar.gz|*/vmlinux|*/initrd.img) mode=0644 ;; esac ;;
    esac
    install -d "$(dirname "$dst")"
    install -m "$mode" -o "$owner" -g "$owner" "$src" "$dst.boxd-upgrade"
    mv -f "$dst.boxd-upgrade" "$dst"
  }
  restore() {
    log "restoring the previous files"
    local f
    while IFS= read -r f; do
      if [ -e "$backup/$f" ]; then
        cp -a "$backup/$f" "${DEST[$f]}.boxd-upgrade" && mv -f "${DEST[$f]}.boxd-upgrade" "${DEST[$f]}"
      fi
    done <"$backup/CHANGED"
    setcap "cap_sys_admin,cap_sys_ptrace+ep" "$BIN_DIR/boxd-vmm" || true
    "$SBIN_DIR/boxd-worker-seed" || true
    pkill -f "^$BIN_DIR/boxd-vmm-pool" || true
    systemctl restart boxd-worker || true
  }

  for f in "${changed[@]}"; do install_file "$f" "${DEST[$f]}"; done
  setcap "cap_sys_admin,cap_sys_ptrace+ep" "$BIN_DIR/boxd-vmm"
  "$SBIN_DIR/boxd-worker-seed"

  # A new firewall script reaches the kernel in one atomic batch.
  if printf '%s\n' "${changed[@]}" | grep -qx sbin/boxd-guest-fw; then
    systemctl restart boxd-guest-fw
  fi
  pkill -f "^$BIN_DIR/boxd-vmm-pool" || true
  systemctl restart boxd-worker
  if printf '%s\n' "${changed[@]}" | grep -qx bin/boxd-relay && systemctl -q is-active boxd-relay; then
    systemctl restart boxd-relay
  fi

  healthy=0
  for _ in $(seq 1 "$HEALTH_SECS"); do
    if systemctl -q is-active boxd-worker && curl -fsS -o /dev/null --max-time 2 http://127.0.0.1:9104/metrics; then
      healthy=1
      break
    fi
    sleep 1
  done
  if (( ! healthy )); then
    log "boxd-worker is not healthy ${HEALTH_SECS}s after the restart"
    journalctl -u boxd-worker -n 30 --no-pager || true
    restore
    exit 1
  fi
  log "upgraded ${#changed[@]} file(s)"
fi

for f in bin/*; do
  echo "installed $(basename "$f") $(sha256sum "${DEST[$f]}" | cut -d' ' -f1)"
done
