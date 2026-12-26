#!/usr/bin/env bash
# Remove Plex-Cache. Keeps /etc/plex-precache and the cache contents unless --purge.
#   sudo /opt/plex-precache/uninstall.sh [--purge]     (or: sudo box remove plexcache)
set -uo pipefail

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

CACHE_DIR=""
if [ -f /etc/plex-precache/rclone-mount.env ]; then
  CACHE_DIR="$(sed -n 's/^CACHE_DIR=//p' /etc/plex-precache/rclone-mount.env | tail -1)"
  # That file is writable by the service user; never delete a system folder because of it.
  case "${CACHE_DIR%/}" in
    ""|/|/bin|/boot|/dev|/etc|/home|/lib|/lib64|/media|/mnt|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/var|/var/lib|/var/cache|\
    /bin/*|/boot/*|/dev/*|/etc/*|/lib/*|/lib64/*|/proc/*|/root/*|/run/*|/sbin/*|/sys/*|/usr/*|*..*|[!/]*)
      CACHE_DIR="" ;;
  esac
fi

# Put SSHFS back first if Plex-Cache replaced it, so Plex keeps its media.
if grep -q "^# disabled by Plex-Cache: " /etc/fstab 2>/dev/null && [ -x /usr/local/sbin/plex-cache-switch ]; then
  /usr/local/sbin/plex-cache-switch --back
fi

for unit in plex-precache.service plex-cache-mount.service plex-cache-autoupdate.timer \
            plex-cache-autoupdate.service plex-cache-update.service \
            plex-cache-switch.service plex-cache-switch-back.service; do
  systemctl disable --now "$unit" 2>/dev/null
  rm -f "/etc/systemd/system/$unit"
done
systemctl daemon-reload

if [ -f /etc/nginx/apps/plexcache.conf ]; then
  rm -f /etc/nginx/apps/plexcache.conf
  systemctl reload nginx 2>/dev/null
fi

PROFILES=/opt/swizzin/core/custom/profiles.py
if [ -f "$PROFILES" ] && grep -q "BEGIN plex-cache" "$PROFILES"; then
  sed -i '/# BEGIN plex-cache/,/# END plex-cache/d' "$PROFILES"
  systemctl restart panel 2>/dev/null
fi
rm -f /opt/swizzin/static/img/apps/plexcache.png /opt/swizzin/core/static/img/apps/plexcache.png
rm -f /install/.plexcache.lock /etc/swizzin/scripts/remove/plexcache.sh
rm -f /usr/local/bin/plex-cache-resize /usr/local/sbin/plex-cache-update /usr/local/sbin/plex-cache-switch /etc/sudoers.d/plex-cache
rm -rf /opt/plex-precache

if [ "$PURGE" -eq 1 ]; then
  rm -rf /etc/plex-precache
  [ -n "$CACHE_DIR" ] && rm -rf "$CACHE_DIR"
  echo "Removed Plex-Cache, its config and cached files."
else
  echo "Removed Plex-Cache. Config kept in /etc/plex-precache${CACHE_DIR:+, cached files in $CACHE_DIR}."
fi
