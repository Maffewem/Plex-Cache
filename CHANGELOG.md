# Changelog

The version is shown on the status page (`/plexcache/`) and by
`python3 /opt/plex-precache/plex_precache.py --version`.

## 1.6.0 (28 Dec 2026)

- A film or episode too big for the space left is no longer skipped: as much of its start as fits is cached, plus the last 16 MB where the file's index can be. It starts playing without the initial buffering, and the rest downloads as it's watched. This applies to Pre-cache now, upcoming episodes and Continue Watching. Caching now shows "first 12 GB of 30 GB" for these, and the search panel says so before you pick. Set the minimum worth caching under Settings (1024 MB by default; 0 turns it off).
- Downloads, including the one for what's playing, now wait while the disk is below its free-space floor instead of filling it, since rclone can't free space held by a file that's open. Caching now shows "waiting for disk space".
- Speculative downloads now also respect the cache size (`CACHE_MAX_SIZE`), not just free disk.

## 1.5.2 (26 Dec 2026)

- Fixed: the Plex-Cache tile on the Swizzin panel showed no icon, because the image was copied to a folder the panel doesn't serve.

## 1.5.1 (26 Dec 2026)

- Fixed: 1.5.0 didn't start on Python older than 3.12 (Ubuntu 22.04 has 3.10), so the status page gave a 502. The installer and Update now also check that a new version runs on this server's Python before installing it.
- The mount now recovers by itself when rclone stopped without unmounting, for example after the media server restarts. Before, every retry failed with "directory already mounted" and the mount stayed down until it was cleared by hand.
- Health shows a **Media mount** check: whether the media folder is mounted and answering, a dead mount, or the mount service failing or retrying (with how many times). When the mount is down, a **Restart mount** button sits right beside it.
- Fixed: running the installer or an update while the mount was dead stopped part-way.

## 1.5.0 (23 Dec 2026)

- **In the cache**: a new list on the Status tab of what's stored, grouped by show or film with sizes and when each was last used, with a filter, sorting and **Remove**. Removing restarts the mount for a few seconds, so it waits until nothing is playing.
- **Caching now** shows time left and queue position, with **Cancel**, **Do first**, **Pause all** and **Cancel all waiting**.
- **Pre-cache now** searches your Plex library: pick a film, the next 3 unwatched episodes, a season or a whole show, and see the size and whether it fits first. Typing a folder still works.
- Posters and proper titles ("The Expanse S2 E3 · Static") in Streams, Caching now, Recently cached and In the cache.
- Health folds into one line when every check passes. The mount details line moved to Settings, Cache.
- Hover over, or tap, the 24-hour graphs to read the time and value.

## 1.4.3 (23 Dec 2026)

- Updates now install published releases (version tags such as `v1.4.3`) instead of whatever is newest on `main`.
- A media server that isn't in `known_hosts` has to be confirmed before Plex-Cache connects to it. The status page shows its fingerprints with a box to tick; `plex-cache-switch` prints them and takes `--trust-host`. Existing mounts keep working, and Health says if the server's identity isn't being checked.
- Fixed: `plex-cache-switch` could stop part-way when run again after a first switch.
- Two settings saves at the same moment can no longer mix, and settings that don't load are put back.
- "Pre-cache now" stops queueing when the cache would be full and says how many files didn't fit. Upcoming episodes also allow for downloads already queued.

## 1.4.2 (22 Dec 2026)

- Fixed: something playing could be missing from the page, and never pre-cached, when Plex didn't include the file's location (which can happen while transcoding). The file is now looked up in the Plex library.
- Fixed: for items with several versions, the first version could be pre-cached instead of the one playing.
- Anything playing that isn't pre-cached is now listed under Streams with the reason, such as live TV, a file that can't be found or a read that failed.

## 1.4.1 (23 Oct 2026)

Security fixes:

- The installer, `plex-cache-resize` and the uninstaller no longer run `rclone-mount.env` as root code. That file is writable by the service user, so a value like `$(command)` in it ran as root. They now read it as text and refuse system folders as `CACHE_DIR` or `MOUNTPOINT`; the switch script does the same for `MOUNTPOINT`.
- The status page now needs the key nginx sends after its login (`/etc/plex-precache/status.key`, created by the installer). Other users on the box can no longer use port 8789 directly. Without the key file the page behaves as before.
- "Extra rclone flags" only accepts mount-tuning flags (`--bwlimit`, `--vfs-*`, a few `--sftp-*` speed settings and similar). Flags that run programs, open ports or change the server are refused.
- The page can't be shown inside another site's frame, and a bad request length no longer ties up the server.

Fixes:

- A file you start watching part-way through is no longer shown as "Fully cached"; only the part from where you started counts, and watching it from the start still downloads it.
- The red "can't keep a disk cache" warning goes away after switching from SSHFS, without restarting.
- Plex restarting mid-reply no longer stops the service.
- A save message appears only on the page that saved, not on another open tab.
- `plex-cache-resize` accepts decimal sizes like 10.5G.

## 1.4.0 (17 Oct 2026)

- Restarts and updates no longer forget what has been cached, the recent downloads list or the graphs. They're saved in /var/lib/plex-precache/state.json.
- New "Last 24 hours" graphs on the status page: cache size, pre-cache download speed, and streams playing, marked in red wherever one was buffering.

## 1.3.1 (10 Oct 2026)

- Fixed: an episode whose start had already been pre-cached as "next episode" wasn't downloaded in full when you played it.
- Fixed: music wasn't picked up at all.

## 1.3.0 (10 Oct 2026)

- Each change now bumps the version number.
- Removed the "Go back to SSHFS" button. `sudo plex-cache-switch --back` still works from SSH.
- Each stream now shows how fast Plex is reading it, and whether it is transcoding.
- Pre-caching slows down once nobody is watching, then stops. Set the speed under "...and meanwhile slow it to (MB/s)".
- Refreshed the buttons and added a light/dark mode switch.
- The page reloads by itself once an update finishes.
- Added an icon for the browser tab and the Swizzin panel tile.

## 1.2.0 (10 Oct 2026)

- Switch from SSHFS to a cached rclone SFTP mount from the status page or with
  `sudo plex-cache-switch`. It checks rclone is new enough and sees the same
  folders, puts SSHFS back if the new mount doesn't show your files, and can
  switch back later.
- Status and Settings are separate tabs, and each settings panel folds away.
- Saving a setting keeps your place on the page and shows the result in a
  pop-up at the bottom instead of jumping to the top.
- The SFTP connection (server, user, port, folder, mount location, SSH key)
  and advanced rclone settings can be changed from the status page. Changes
  are tested first and rolled back if the mount won't start.
- Fix: an `EXTRA_ARGS` value with spaces broke the installer and
  `plex-cache-resize`; values are now quoted, and updates fix existing files.

## 1.1.0 (10 Oct 2026)

- Status page grades each stream and the server as Good, Borderline or
  Struggling, updates live, and has a Live/Paused toggle.
- Settings can be changed from the status page, including one-click
  recommended settings worked out from the server's disk, RAM and CPU.
- Fresh installs are tuned to the server automatically.
- Updates: `sudo plex-cache-update`, an Update button on the page, or
  nightly automatic updates. The updater never installs an older version than
  the one running.
- Switch from SSHFS to a cached rclone SFTP mount with
  `install.sh --sftp ... --replace-sshfs`.
- Pre-caching pauses on mounts that can't cache (such as SSHFS) instead of
  competing with Plex for bandwidth.
- Downloads stop once nobody has watched the stream for 10 minutes
  (adjustable).
- `plex-cache-resize --max-age` sets how long unwatched files stay cached.

## 1.0.0 (10 Oct 2026)

- Cached rclone mount, Plex-aware prefetcher, Swizzin installer, panel tile
  and status page, adjustable cache size.
