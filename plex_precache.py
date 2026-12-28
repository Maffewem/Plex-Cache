#!/usr/bin/env python3
"""plex-precache: pull media into the local cache before Plex needs it.

Polls Plex for active sessions and reads the playing file (from the current
playhead onwards) plus the next few episodes through the cached mount. Reading
a file through an rclone mount in `--vfs-cache-mode full` (or an NFS/CIFS mount
with fscache) copies it to local disk, so Plex then plays it from the cache
instead of streaming it across the WAN.

Standard library only, so it runs on any Swizzin box with python3.
"""
from __future__ import annotations

import argparse
import base64
import collections
import configparser
import hashlib
import heapq
import html
import http.client
import http.server
import io
import itertools
import json
import logging
import errno
import math
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

__version__ = "1.6.0"
__released__ = "2026-12-28"

log = logging.getLogger("plex-precache")

DEFAULTS = {
    "plex_url": "http://127.0.0.1:32400",
    "plex_token": "",
    "poll_interval": "10",
    "next_episodes": "2",
    "next_episode_head_mb": "0",
    "on_deck": "false",
    "on_deck_limit": "5",
    "on_deck_head_mb": "512",
    "workers": "2",
    "read_block_mb": "8",
    "remember_hours": "12",
    "seek_margin_mb": "64",
    "cache_dir": "/var/cache/plex-cache",
    "min_free_gb": "10",
    "partial_min_mb": "1024",
    "status_bind": "127.0.0.1",
    "status_port": "8789",
    "status_key_file": "/etc/plex-precache/status.key",
    "mount_env": "/etc/plex-precache/rclone-mount.env",
    "require_cache_mount": "true",
    "auto_update": "false",
    "stop_after_minutes": "10",
    "taper_mb_s": "5",
    "state_file": "/var/lib/plex-precache/state.json",
}

# Lower number runs first.
PRIO_PLAYING = 0
PRIO_NEXT = 1
PRIO_ON_DECK = 2
PRIO_MANUAL = 3
PRIO_FIRST = -1  # "Do first" on the status page
KIND = {PRIO_PLAYING: "playing", PRIO_NEXT: "next episode", PRIO_ON_DECK: "continue watching",
        PRIO_MANUAL: "you asked"}
# A download cancelled on the status page isn't queued again for this long.
DISMISS_S = 6 * 3600
META_KEEP = 3000  # titles remembered across restarts

MB = 1024 * 1024
# When only the start of a file fits, its last few MB are read too: MP4s can keep
# their index there, and Matroska its seek table, which players read first.
INDEX_TAIL = 16 * MB
# How often a running download checks that the disk is still above the floor.
SPACE_CHECK_S = 5

# Graph on the status page: a point a minute for 24 hours.
HISTORY_STEP = 60
HISTORY_POINTS = 24 * 60
HOVER_BUCKETS = 288  # 5-minute steps for the graphs' hover readout


def read_status_key(path: str) -> str:
    """The secret nginx sends with every request; empty when the file isn't there.

    A key file that exists but can't be read stops the service rather than
    leaving the status page open to every local user.
    """
    if not path:
        return ""
    try:
        with open(path) as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""
    except OSError as e:
        raise SystemExit(f"status key file not readable: {path}: {e}")


class Config:
    def __init__(self, path: str | None):
        cp = configparser.ConfigParser()
        cp.optionxform = str  # keep path_map keys case-sensitive
        cp.read_dict({"plex": DEFAULTS, "path_map": {}})
        self.path = path
        if path:
            if not cp.read(path):
                raise SystemExit(f"config file not readable: {path}")
        s = cp["plex"]
        self.plex_url = s.get("plex_url").rstrip("/")
        self.plex_token = os.environ.get("PLEX_TOKEN") or s.get("plex_token")
        self.poll_interval = s.getfloat("poll_interval")
        self.next_episodes = s.getint("next_episodes")
        self.next_episode_head = s.getint("next_episode_head_mb") * MB
        self.on_deck = s.getboolean("on_deck")
        self.on_deck_limit = s.getint("on_deck_limit")
        self.on_deck_head = s.getint("on_deck_head_mb") * MB
        self.workers = max(1, s.getint("workers"))
        self.read_block = max(1, s.getint("read_block_mb")) * MB
        self.remember = s.getfloat("remember_hours") * 3600
        self.seek_margin = s.getint("seek_margin_mb") * MB
        self.cache_dir = s.get("cache_dir")
        self.min_free = int(s.getfloat("min_free_gb") * 1024 * MB)
        self.partial_min = s.getint("partial_min_mb") * MB
        self.status_bind = s.get("status_bind")
        self.status_port = s.getint("status_port")
        self.status_key = read_status_key(s.get("status_key_file"))
        self.mount_env = s.get("mount_env")
        self.require_cache_mount = s.getboolean("require_cache_mount")
        self.auto_update = s.getboolean("auto_update")
        self.stop_after = s.getfloat("stop_after_minutes") * 60
        self.taper = s.getfloat("taper_mb_s") * MB
        self.state_file = s.get("state_file")
        # Longest prefix first so nested mappings win.
        self.path_map = sorted(cp["path_map"].items(), key=lambda kv: -len(kv[0]))

    def local_path(self, plex_path: str) -> str:
        for plex_prefix, local_prefix in self.path_map:
            if plex_path.startswith(plex_prefix):
                return local_prefix + plex_path[len(plex_prefix):]
        return plex_path


# --------------------------------------------------------------------------
# Plex API


class Plex:
    def __init__(self, url: str, token: str, timeout: float = 15):
        self.url = url
        self.token = token
        self.timeout = timeout

    def get(self, path: str) -> ET.Element:
        return ET.fromstring(self.get_bytes(path))

    def get_bytes(self, path: str, limit: int = 8 * MB) -> bytes:
        sep = "&" if "?" in path else "?"
        url = f"{self.url}{path}"
        if self.token:
            url += f"{sep}X-Plex-Token={urllib.parse.quote(self.token)}"
        req = urllib.request.Request(url, headers={"Accept": "application/xml"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read(limit)


def first_part(video: ET.Element) -> ET.Element | None:
    return video.find("./Media/Part")


def played_part(video: ET.Element) -> ET.Element | None:
    """The part in use: Plex marks it `selected` when an item has several versions."""
    media = video.find("./Media[@selected='1']")
    if media is None:
        media = video.find("./Media")
    if media is None:
        return None
    part = media.find("./Part[@selected='1']")
    return part if part is not None else media.find("./Part")


def source_part(session: ET.Element, item: ET.Element) -> ET.Element | None:
    """The library file behind `session`, given the item's own library entry.

    A transcoding session can describe what is sent to the player rather than
    the file, so match by id and fall back to the item's first version.
    """
    want = played_part(session)
    if want is not None and want.get("id"):
        for part in item.findall("./Media/Part"):
            if part.get("id") == want.get("id"):
                return part
    ids = {m.get("id") for m in session.findall("./Media") if m.get("id")}
    for media in item.findall("./Media"):
        if media.get("id") in ids and media.find("./Part") is not None:
            return media.find("./Part")
    return first_part(item)


def parse_sessions(root: ET.Element, lookup=None) -> tuple[list[dict], list[dict]]:
    """(sessions with the file being played, sessions skipped and why).

    `lookup(rating_key)` returns an item's library entry. It's used when the
    session itself doesn't name a file.
    """
    out, skipped = [], []
    # Films and TV are <Video>; music is <Track>. Anything else gets a reason.
    for video in root:
        player = video.find("./Player")
        title = video.get("grandparentTitle") or video.get("title") or "Untitled"
        state = player.get("state") if player is not None else None
        part, reason, level = played_part(video), None, "warn"
        if video.tag not in ("Video", "Track"):
            reason, level = f"Not a video or music ({video.tag.lower()}).", "info"
        elif part is None or not part.get("file"):
            key = video.get("ratingKey") or ""
            if video.get("live") == "1":
                reason, level = "Live TV: there's no file to cache ahead.", "info"
            elif not key.isdigit():
                reason, level = ("Not in your Plex library (a trailer or online stream, "
                                 "for example), so there's no file here to cache."), "info"
            else:
                part = None
                try:
                    root_ = lookup(key) if lookup else None
                    item = root_.find("./*[@ratingKey]") if root_ is not None else None
                    part = source_part(video, item) if item is not None else None
                    reason = "Plex didn't say which file this is."
                except (OSError, http.client.HTTPException, ET.ParseError) as e:
                    reason = f"Plex didn't say which file this is, and looking it up failed: {e}"
                if part is not None and part.get("file"):
                    reason = None
        if reason:
            skipped.append({"title": title, "state": state, "level": level, "reason": reason,
                            "type": video.get("type"),
                            "player": (player.get("title") or player.get("product") or "")
                                      if player is not None else ""})
            continue
        out.append({
            "rating_key": video.get("ratingKey"),
            "type": video.get("type"),
            "show_key": video.get("grandparentRatingKey"),
            "title": title,
            "file": part.get("file"),
            "size": int(part.get("size") or 0),
            "view_offset": int(video.get("viewOffset") or 0),
            "duration": int(video.get("duration") or part.get("duration") or 0),
            "state": state,
            "meta": meta_from_xml(video),
            "player": (player.get("title") or player.get("product") or "") if player is not None else "",
            **_delivery(video),
        })
    return out, skipped


def _num(value: str | None) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def _delivery(video: ET.Element) -> dict:
    """How Plex is serving a session: direct play or transcode, and how fast."""
    session, ts = video.find("./Session"), video.find("./TranscodeSession")
    media = video.find("./Media")
    decision = "direct play"
    if ts is not None:
        decision = ("transcode" if ts.get("videoDecision") == "transcode"
                    else "direct stream")
    return {
        "decision": decision,
        # kbps as Plex reports them; 0 when it doesn't say.
        "send_kbps": _num(session.get("bandwidth") if session is not None else None),
        "media_kbps": _num(media.get("bitrate") if media is not None else None),
        "transcode_speed": _num(ts.get("speed") if ts is not None else None),
        "throttled": ts is not None and ts.get("throttled") == "1",
    }


def plex_rate_text(s: dict, bitrate: float) -> str:
    """'Plex: transcoding at 1.4x, reading about 34 Mbps' for the stream card."""
    parts = [s.get("decision") or ""]
    read = 0.0
    if s.get("decision") == "transcode" and s.get("transcode_speed"):
        parts[0] += (f" at {s['transcode_speed']:.1f}x"
                     + (" (paused until the player needs more)" if s.get("throttled") else ""))
        read = bitrate * s["transcode_speed"]
    elif s.get("send_kbps"):
        read = s["send_kbps"] * 1000 / 8
    if read:
        parts.append(f"reading about {_mbps(read)} from the file")
    if s.get("send_kbps"):
        parts.append(f"sending {_mbps(s['send_kbps'] * 1000 / 8)} to the player")
    text = ", ".join(p for p in parts if p)
    return f"Plex: {text}." if text else ""


def next_episode_files(all_leaves: ET.Element, rating_key: str, count: int) -> list[str]:
    """Files of the `count` episodes after `rating_key` in show order."""
    videos = all_leaves.findall("./Video")
    keys = [v.get("ratingKey") for v in videos]
    if rating_key not in keys:
        return []
    files = []
    for video in videos[keys.index(rating_key) + 1:]:
        part = first_part(video)
        if part is not None and part.get("file"):
            files.append(part.get("file"))
        if len(files) >= count:
            break
    return files


def on_deck_files(root: ET.Element, limit: int) -> list[str]:
    files = []
    for video in root.findall("./Video"):
        part = first_part(video)
        if part is not None and part.get("file"):
            files.append(part.get("file"))
        if len(files) >= limit:
            break
    return files


def byte_offset(view_offset_ms: int, duration_ms: int, size: int) -> int:
    """Approximate byte position of the playhead (assumes roughly constant bitrate)."""
    if duration_ms <= 0 or size <= 0:
        return 0
    return int(size * min(1.0, max(0.0, view_offset_ms / duration_ms)))


# --------------------------------------------------------------------------
# Titles and posters for the status page

THUMB_RE = re.compile(r"^/library/metadata/\d+/(thumb|art)/\d+$")
EP_RE = re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})")
SEASON_DIR_RE = re.compile(r"^(season|series|staffel|saison)\s*\d+$|^s\d{1,2}$|^specials$", re.I)
YEAR_RE = re.compile(r"[(\[ ._-]((?:19|20)\d\d)(?:[)\] ._-]|$)")


def meta_from_xml(el: ET.Element, parent: ET.Element | None = None) -> dict:
    """What the status page shows for a Plex item: title, episode, subtitle, poster."""
    g = el.get
    pg = parent.get if parent is not None else (lambda _k, d=None: d)
    kind = g("type") or ("track" if el.tag == "Track" else "")
    thumb = ""
    if kind == "episode":
        title = g("grandparentTitle") or pg("grandparentTitle") or pg("title2") or g("title")
        season, ep = g("parentIndex") or pg("parentIndex"), g("index")
        out = {"title": title or "Untitled",
               "ep": f"S{season} E{ep}" if season and ep else "",
               "sub": g("title") or "", "group": title or "Untitled"}
        thumb = g("grandparentThumb") or pg("grandparentThumb") or g("parentThumb") or g("thumb")
    elif kind == "track":
        out = {"title": g("title") or "Untitled", "ep": "",
               "sub": " · ".join(x for x in (g("grandparentTitle"), g("parentTitle")) if x),
               "group": g("parentTitle") or g("title") or "Untitled"}
        thumb = g("parentThumb") or g("thumb")
    else:
        out = {"title": g("title") or "Untitled", "ep": "", "sub": g("year") or "",
               "group": g("title") or "Untitled"}
        thumb = g("thumb")
    out["thumb"] = thumb if thumb and THUMB_RE.match(thumb) else ""
    out["type"] = kind
    return out


def _clean(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[._]+", " ", name)).strip(" -")


def meta_from_path(path: str) -> dict:
    """Best guess from the file name when Plex hasn't told us about a file."""
    parts = path.replace("\\", "/").split("/")
    name = os.path.splitext(parts[-1])[0]
    parent = parts[-2] if len(parts) > 1 else ""
    m = EP_RE.search(name)
    if m:
        show = parts[-3] if SEASON_DIR_RE.match(parent) and len(parts) > 2 else (
            _clean(name[:m.start()]) or parent)
        after = name[m.end():]
        sub = _clean(after.split(" - ", 1)[1]) if " - " in after else ""
        return {"title": show or "Untitled", "ep": f"S{int(m.group(1))} E{int(m.group(2))}",
                "sub": sub, "group": show, "thumb": "", "type": "episode"}
    y = YEAR_RE.search(name)
    title = _clean(name[:y.start()]) if y and y.start() > 0 else _clean(name)
    return {"title": title or name, "ep": "", "sub": y.group(1) if y else "",
            "group": title or name, "thumb": "", "type": ""}


def label_for(path: str, meta: dict) -> dict:
    return meta.get(path) or meta_from_path(path)


# --------------------------------------------------------------------------
# Prefetching


class Job:
    def __init__(self, path: str, start: int, end: int | None, prio: int,
                 owner: str | None = None):
        self.path = path
        # The file being watched that this download is for (itself, or the
        # episode before it). None for downloads nobody is watching for.
        self.owner = owner
        self.created = time.time()
        self.cancelled = False
        self.pos = start
        self.end = end  # None means read to EOF
        self.prio = prio
        self.kind = KIND.get(prio, str(prio))
        self.seq = 0  # order within the same priority
        self.start = start
        self.size = _size_or_zero(path)
        self.started_at: float | None = None
        self.rate = 0.0  # smoothed read speed, bytes/s
        self.limit = 0.0  # bytes/s cap while nobody is watching; 0 = none
        # Only the start fits in the cache: `end` was cut to what fits.
        self.partial = False
        self.waiting_space = False  # paused because the disk is at its floor
        self.lock = threading.Lock()

    def jump_to(self, offset: int) -> None:
        """Move the read pointer forward, e.g. after the viewer seeks ahead."""
        with self.lock:
            if offset > self.pos:
                self.pos = offset


def read_through(job: Job, block: int, stop: threading.Event,
                 hold: threading.Event | None = None, low_disk=None) -> int:
    """Read `job.path` from `job.pos` to `job.end` and discard the data.

    The point is the side effect: the mount stores what we read in its cache.
    `low_disk`, if given, is called every few seconds; while it returns True the
    read waits, as rclone can't free space held by a file that is open.
    Returns bytes read.
    """
    total = 0
    checked = 0.0
    with open(job.path, "rb", buffering=0) as f:
        if job.partial and job.end is not None and job.size > job.end + INDEX_TAIL:
            f.seek(job.size - INDEX_TAIL)
            while not stop.is_set() and not job.cancelled:
                data = f.read(block)
                if not data:
                    break
                total += len(data)
        while not stop.is_set() and not job.cancelled:
            if hold is not None and hold.is_set():
                stop.wait(1)  # paused on the status page
                continue
            if low_disk is not None and time.monotonic() - checked >= SPACE_CHECK_S:
                checked = time.monotonic()
                low = bool(low_disk())
                if low and not job.waiting_space:
                    log.info("waiting for disk space before reading more of %s", job.path)
                job.waiting_space = low
            if job.waiting_space:
                stop.wait(1)
                continue
            with job.lock:
                pos = job.pos
                end = job.end
            if end is not None and pos >= end:
                break
            want = block if end is None else min(block, end - pos)
            t0 = time.monotonic()
            f.seek(pos)
            data = f.read(want)
            if not data:
                break
            took = time.monotonic() - t0
            if job.limit > 0 and took < len(data) / job.limit:
                # Slowed down: the viewer has gone, so leave the link for others.
                stop.wait(len(data) / job.limit - took)
                took = time.monotonic() - t0
            speed = len(data) / max(took, 1e-6)
            with job.lock:
                # A seek-ahead may have moved pos while we were reading.
                if job.pos == pos:
                    job.pos = pos + len(data)
                job.rate = speed if not job.rate else 0.8 * job.rate + 0.2 * speed
            total += len(data)
    return total


class Prefetcher:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.stop = threading.Event()
        self.cv = threading.Condition()
        self.queue: list[tuple[int, int, Job]] = []
        self.counter = itertools.count()
        self.active: dict[str, Job] = {}  # queued or running, by local path
        self.done: dict[str, float] = {}  # path -> time the whole file finished
        self.heads: dict[str, float] = {}  # path -> time just its start finished
        # path -> (offset, time) for files read from the middle to the end: only
        # the part from that offset on is cached.
        self.tails: dict[str, tuple[int, float]] = {}
        # For the status page.
        self.recent: collections.deque = collections.deque(maxlen=25)
        # One sample a minute for the last day, for the graphs.
        self.history: collections.deque = collections.deque(maxlen=HISTORY_POINTS)
        self.sessions: list[dict] = []
        self.skipped: list[dict] = []  # playing, but nothing to pre-cache, and why
        self.items: dict[str, ET.Element] = {}  # library entries looked up while playing
        self.failed: dict[str, str] = {}  # path -> why its last read failed
        self.last_poll: tuple[float, str | None] = (0.0, None)
        self.warned: set[str] = set()
        self.n_workers = 0
        self.last_poll_secs = 0.0
        self.last_seen: dict[str, float] = {}  # playing file -> last time Plex listed it
        self.blocked: dict[str, str] = {}  # mountpoint -> fstype we won't prefetch on
        self.meta: dict[str, dict] = {}  # path -> title, episode and poster from Plex
        self.dismissed: dict[str, float] = {}  # path -> when it was cancelled on the page
        self.dismissed_playing: set[str] = set()
        self.hold = threading.Event()  # set while downloads are paused from the page
        self.removals: list[str] = []  # cached files to delete once nothing is playing
        self.plex: "Plex | None" = None

    def submit(self, path: str, start: int = 0, end: int | None = None,
               prio: int = PRIO_PLAYING, owner: str | None = None) -> bool:
        """Queue a file; True if it's now queued or already being read."""
        with self.cv:
            if prio == PRIO_MANUAL:
                self.dismissed.pop(path, None)
            elif time.time() - self.dismissed.get(path, 0) < DISMISS_S:
                return False
            job = self.active.get(path)
            if job is not None:
                self._promote(job, start, end, prio, owner)
                return True
            # Caching only the start (next episode, On Deck) doesn't count
            # as done once the file is actually played.
            finished = self.done.get(path) or (self.heads.get(path) if end else None)
            if finished and time.time() - finished < self.cfg.remember:
                return False
            tail = self.tails.get(path)
            if (tail and end is None and start >= tail[0]
                    and time.time() - tail[1] < self.cfg.remember):
                return False
        if self.cfg.require_cache_mount and self.uncached_mount(path):
            return False
        # File checks happen outside the lock: on a busy network mount a stat
        # can take seconds, and holding the lock would stall polling and the
        # status page.
        if not os.path.isfile(path):
            if path not in self.warned:
                self.warned.add(path)
                log.warning("not found locally (check [path_map]): %s", path)
            return False
        partial = False
        if prio != PRIO_PLAYING:
            plan = self.plan_read(path, start, end)
            if plan is None:
                return False
            end, partial = plan
        job = Job(path, start, end, prio, owner)
        job.partial = partial
        with self.cv:
            if path in self.active:
                self._promote(self.active[path], start, end, prio, owner)
                return True
            self.active[path] = job
            job.seq = next(self.counter)
            heapq.heappush(self.queue, (prio, job.seq, job))
            self.cv.notify()
        if partial:
            log.info("queued the first %d MB of %s (all that fits in the cache; the rest "
                     "downloads as it plays)", (end - start) // MB, path)
        else:
            log.info("queued %s from %d MB (prio %d)", path, start // MB, prio)
        return True

    def pending_bytes(self) -> int:
        """What the queued and running downloads still have to read."""
        with self.cv:
            return sum(max(0, (min(j.end, j.size) if j.end else j.size) - j.pos)
                       for j in self.active.values())

    def _promote(self, job: Job, start: int, end: int | None, prio: int,
                 owner: str | None) -> None:
        """Merge a new request into a job already queued or running for the file.

        Call with self.cv held. A next-episode job that only reads the start
        becomes a full read once that episode is actually playing.
        """
        job.jump_to(start)
        with job.lock:
            if job.end is not None and (end is None or end > job.end):
                job.end = end
                if end is None:
                    job.partial = False  # now playing: read it all
            if owner:
                job.owner = owner
        if prio < job.prio:
            if job.prio != PRIO_FIRST:
                job.kind = KIND.get(prio, job.kind)
            self._reprioritise(job, min(prio, job.prio))

    def _reprioritise(self, job: Job, prio: int) -> None:
        """Call with self.cv held."""
        job.prio = prio
        if job.started_at is None:  # still waiting: move it up the queue
            job.seq = next(self.counter)
            heapq.heappush(self.queue, (prio, job.seq, job))
            self.cv.notify()

    # Buttons on the status page.

    def cancel(self, path: str) -> bool:
        """Stop a download and don't queue it again for a while."""
        with self.cv:
            job = self.active.pop(path, None)
            if job is None:
                return False
            job.cancelled = True
            self.dismissed[path] = time.time()
            if job.kind == "playing":  # until it stops playing, rather than for hours
                self.dismissed_playing.add(path)
        log.info("cancelled caching %s from the status page", path)
        return True

    def cancel_waiting(self) -> int:
        with self.cv:
            waiting = [p for p, j in self.active.items() if j.started_at is None]
        return sum(self.cancel(p) for p in waiting)

    def do_first(self, path: str) -> bool:
        """Move a waiting download to the front of the queue."""
        with self.cv:
            job = self.active.get(path)
            if job is None or job.started_at is not None:
                return False
            self._reprioritise(job, PRIO_FIRST)
        return True

    def remember(self, path: str, meta: dict) -> None:
        """Keep Plex's title and poster for a file, for the status page."""
        with self.cv:
            self.meta.pop(path, None)
            self.meta[path] = meta  # newest last, so the oldest are dropped first
            while len(self.meta) > META_KEEP:
                del self.meta[next(iter(self.meta))]

    def set_paused(self, paused: bool) -> None:
        if paused:
            self.hold.set()
        else:
            self.hold.clear()
        with self.cv:
            self.cv.notify_all()
        log.info("downloads %s from the status page", "paused" if paused else "resumed")

    def refresh_blocked(self) -> None:
        """Forget mounts that now cache (e.g. after the SSHFS switch) or changed type."""
        for mnt, old in list(self.blocked.items()):
            _m, fstype, opts = mount_info(mnt)
            if caches_to_disk(fstype, opts):
                del self.blocked[mnt]
            elif fstype != old:
                self.blocked[mnt] = fstype

    def uncached_mount(self, path: str) -> str | None:
        """The mountpoint if `path` is on a filesystem that can't cache to disk.

        Reading ahead there doesn't keep anything locally; it only competes with
        Plex for the same link, so it's skipped.
        """
        mnt, fstype, opts = mount_info(path)
        if caches_to_disk(fstype, opts):
            self.blocked.pop(mnt, None)
            return None
        if mnt not in self.blocked:
            self.blocked[mnt] = fstype
            if fstype in LOCAL_FSTYPES:
                log.info("not pre-caching under %s: it's a local disk (%s)", mnt, fstype)
                return mnt
            log.warning("not pre-caching under %s: %s can't keep a disk cache, so reading "
                        "ahead would only compete with Plex. Use the cached rclone mount "
                        "(install.sh --sftp ...), or set require_cache_mount = false.",
                        mnt, fstype)
        return mnt

    def plan_read(self, path: str, start: int, end: int | None
                  ) -> tuple[int | None, bool] | None:
        """How much of this file to read: (end, only part fits), or None to skip it.

        Only applied to speculative reads (next episodes, On Deck, Pre-cache now);
        the file that is playing is always read, as Plex will pull it into cache
        anyway. A file that doesn't fit has its start cached, if at least
        `partial_min_mb` fits, so it starts without buffering and the rest is
        read as it plays.
        """
        size = _size_or_zero(path)
        need = max(0, (size if end is None else min(end, size)) - start)
        room = cache_room(self.cfg, self)
        if room is None or need <= room:
            return end, False
        # Keep room for the end of the file (its index), in whole read blocks.
        head = (room - INDEX_TAIL) // self.cfg.read_block * self.cfg.read_block
        if self.cfg.partial_min and head >= self.cfg.partial_min:
            return start + head, True
        log.info("skipping %s: %d MB won't fit, with %d MB left in the cache",
                 path, need // MB, room // MB)
        return None

    def has_room(self, path: str, start: int, end: int | None) -> bool:
        """Whether the whole of this range fits in the cache."""
        plan = self.plan_read(path, start, end)
        return plan is not None and not plan[1]

    def low_disk(self) -> bool:
        """Whether the cache disk is below the free-space floor."""
        if not self.cfg.cache_dir or not os.path.isdir(self.cfg.cache_dir):
            return False
        try:
            return shutil.disk_usage(self.cfg.cache_dir).free < self.cfg.min_free
        except OSError:
            return False

    def ensure_workers(self) -> None:
        """Start or retire worker threads to match cfg.workers (settable live)."""
        with self.cv:
            missing = max(0, self.cfg.workers - self.n_workers)
            self.n_workers += missing
            self.cv.notify_all()  # lets surplus workers notice and exit
        for _ in range(missing):
            threading.Thread(target=self.worker, daemon=True).start()

    def worker(self) -> None:
        while not self.stop.is_set():
            with self.cv:
                while (not self.queue or self.hold.is_set()) and not self.stop.is_set():
                    if self.n_workers > self.cfg.workers:
                        self.n_workers -= 1
                        return
                    self.cv.wait(timeout=1)
                if self.stop.is_set():
                    return
                _, _, job = heapq.heappop(self.queue)
            if job.cancelled or job.started_at is not None:
                continue  # cancelled, or a duplicate entry left by _promote
            started = job.started_at = time.time()
            ok = False
            try:
                n = read_through(job, self.cfg.read_block, self.stop, self.hold,
                                 self.low_disk)
                if job.cancelled:
                    continue  # finally still runs; not marked done, so it resumes if replayed
                secs = max(time.time() - started, 0.001)
                log.info("cached %s: %d MB in %.0fs (%.1f MB/s)",
                         job.path, n // MB, secs, n / MB / secs)
                self.recent.appendleft({"path": job.path, "mb": n // MB,
                                        "secs": round(secs), "at": time.time()})
                ok = True
            except OSError as e:
                log.warning("read failed for %s: %s", job.path, e)
                with self.cv:
                    self.failed[job.path] = e.strerror or str(e)
            finally:
                with self.cv:
                    if self.active.get(job.path) is job:
                        del self.active[job.path]
                    # Failed reads are retried on the next poll.
                    if ok:
                        self.failed.pop(job.path, None)
                    if ok and not self.stop.is_set():
                        now = time.time()
                        if job.end:
                            self.heads[job.path] = now
                        elif job.start > 0:
                            # Started mid-file (the playhead): not the whole file.
                            old = self.tails.get(job.path)
                            self.tails[job.path] = (min(job.start, old[0]) if old else job.start,
                                                    now)
                        else:
                            self.done[job.path] = now

    def saw_playing(self, paths: list[str]) -> None:
        now = time.time()
        for p in paths:
            self.last_seen[p] = now

    def stop_abandoned(self) -> None:
        """Slow, then stop, downloads for streams nobody has open any more.

        A paused stream still shows in Plex, so it keeps its downloads; this only
        catches viewers who closed the player. From the first poll they're gone,
        the download is capped at taper_mb_s, falling to nothing by
        stop_after_minutes, so a viewer who switches to something else gets the
        link. It stops at stop_after_minutes.
        """
        now = time.time()
        grace = max(2 * self.cfg.poll_interval, 15)
        with self.cv:
            jobs = [j for j in self.active.values() if j.owner and not j.cancelled]
            for job in jobs:
                gone = now - self.last_seen.get(job.owner, job.created)
                if gone < grace:
                    job.limit = 0.0
                    continue
                if self.cfg.stop_after > 0 and gone >= self.cfg.stop_after:
                    job.cancelled = True
                    del self.active[job.path]
                    log.info("stopped caching %s: nothing has played it for %.0f min",
                             job.path, gone / 60)
                    self.recent.appendleft({"path": job.path, "mb": 0, "secs": 0,
                                            "at": now, "stopped": True})
                    continue
                if self.cfg.taper > 0:
                    left = (1 - gone / self.cfg.stop_after) if self.cfg.stop_after > 0 else 1
                    limit = max(self.cfg.taper * left, 256 * 1024)
                    if not job.limit:
                        log.info("slowing %s to %.1f MB/s: nobody is watching it",
                                 job.path, limit / MB)
                    job.limit = limit
            stale = now - max(self.cfg.stop_after, 3600)
            for p in [p for p, t in self.last_seen.items() if t < stale]:
                del self.last_seen[p]

    def forget_expired(self) -> None:
        cutoff = time.time() - self.cfg.remember
        with self.cv:
            for seen in (self.done, self.heads):
                for path in [p for p, t in seen.items() if t < cutoff]:
                    del seen[path]
            for path in [p for p, (_o, t) in self.tails.items() if t < cutoff]:
                del self.tails[path]

    def snapshot(self) -> dict:
        """State for the status page."""
        with self.cv:
            jobs = list(self.active.values())
        rows = []
        jobs.sort(key=lambda j: (j.started_at is None, j.prio, j.seq))
        running_rate = sum(j.rate for j in jobs if j.started_at and not j.limit)
        per_worker = running_rate / max(1, sum(1 for j in jobs if j.started_at)) or None
        place = 0
        for job in jobs:
            with job.lock:
                pos, end = job.pos, job.end
            last = min(end, job.size) if end is not None and job.size else (end or job.size)
            span = max(1, (last or 0) - job.start)
            left = max(0, (last or 0) - pos)
            rate = job.rate if job.started_at else per_worker
            if job.started_at is None:
                place += 1
            rows.append({
                "path": job.path,
                "pos": pos,
                "rate": job.rate,
                "kind": job.kind,
                "state": ("waiting for disk space" if job.waiting_space
                          else "slowed, nobody watching" if job.limit else "reading")
                         if job.started_at else "queued",
                "partial": job.partial,
                "end": end,
                "size": job.size,
                "percent": round(100 * min(1.0, max(0, pos - job.start) / span)),
                "mb_s": (round((pos - job.start) / MB / max(1, time.time() - job.started_at), 1)
                         if job.started_at else None),
                "left_bytes": left,
                "eta_s": left / rate if rate and left else None,
                "place": place if job.started_at is None else 0,
                "first": job.prio == PRIO_FIRST,
            })
        totals = {"left": sum(r["left_bytes"] for r in rows), "rate": running_rate,
                  "running": sum(1 for r in rows if r["state"] != "queued"),
                  "waiting": place, "paused": self.hold.is_set()}
        polled, err = self.last_poll
        with self.cv:
            done = dict(self.done)
            tails = {p: o for p, (o, _t) in self.tails.items()}
        with self.cv:
            meta = dict(self.meta)
            removals = list(self.removals)
        return {"jobs": rows, "queue": totals, "meta": meta, "removals": removals, "done": done, "tails": tails, "poll_secs": self.last_poll_secs, "warned": sorted(self.warned),
                "skipped": list(self.skipped), "failed": dict(self.failed),
                "blocked": dict(self.blocked), "recent": list(self.recent), "sessions": self.sessions,
                "last_poll": polled, "poll_error": err, "history": list(self.history)}

    def shutdown(self, *_args) -> None:
        self.stop.set()
        with self.cv:
            self.cv.notify_all()

    # What was cached, recent downloads and the graphs survive restarts and updates.

    def save_state(self) -> None:
        path = self.cfg.state_file
        if not path:
            return
        with self.cv:
            state = {"version": 1, "done": dict(self.done), "heads": dict(self.heads),
                     "tails": {p: [o, t] for p, (o, t) in self.tails.items()},
                     "recent": list(self.recent), "history": list(self.history),
                     "meta": dict(list(self.meta.items())[-META_KEEP:]),
                     "removals": list(self.removals)}
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, path)
        except OSError as e:
            log.warning("could not save state to %s: %s", path, e)

    def load_state(self) -> None:
        path = self.cfg.state_file
        if not path:
            return
        try:
            with open(path) as f:
                state = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("ignoring unreadable state file %s: %s", path, e)
            return
        if not isinstance(state, dict):
            return
        with self.cv:
            saved = state.get("tails")
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if (isinstance(v, list) and len(v) == 2
                            and all(isinstance(x, (int, float)) for x in v)):
                        self.tails[str(k)] = (int(v[0]), float(v[1]))
            for name in ("done", "heads"):
                saved = state.get(name)
                if isinstance(saved, dict):
                    getattr(self, name).update(
                        {str(k): float(v) for k, v in saved.items()
                         if isinstance(v, (int, float))})
            saved = state.get("meta")
            if isinstance(saved, dict):
                self.meta.update({str(k): v for k, v in saved.items() if isinstance(v, dict)
                                  and all(isinstance(v.get(f), str) for f in
                                          ("title", "ep", "sub", "group", "thumb"))})
            saved = state.get("removals")
            if isinstance(saved, list):
                self.removals = [str(x) for x in saved if isinstance(x, str)]
            for name in ("recent", "history"):
                saved = state.get(name)
                if isinstance(saved, list):
                    getattr(self, name).extend(x for x in saved if isinstance(x, dict))
        self.forget_expired()
        cutoff = time.time() - HISTORY_POINTS * HISTORY_STEP
        with self.cv:
            while self.history and self.history[0].get("t", 0) < cutoff:
                self.history.popleft()
        log.info("restored state: %d cached files, %d graph points",
                 len(self.done), len(self.history))

    def record_history(self, data: dict) -> None:
        """Add one graph point from a status_data() snapshot."""
        streams = data.get("streams") or []
        point = {
            "t": round(time.time()),
            "cache": data["cache"].get("used") if data.get("cache") else None,
            "mbps": round(sum(j.get("rate") or 0 for j in data.get("jobs", [])
                              if j.get("state") != "queued") * 8 / 1e6, 1),
            "playing": len(streams),
            "waiting": sum(1 for x in streams if x.get("level") == BAD),
        }
        with self.cv:
            self.history.append(point)


def poll_once(plex: Plex, cfg: Config, pf: Prefetcher) -> None:
    pf.refresh_blocked()
    def lookup(key: str) -> ET.Element:
        if key not in pf.items:
            pf.items[key] = plex.get(f"/library/metadata/{key}")
        return pf.items[key]

    root = plex.get("/status/sessions")
    playing = {v.get("ratingKey") for v in root}
    pf.items = {k: v for k, v in pf.items.items() if k in playing}
    sessions, skipped = parse_sessions(root, lookup)
    for x in skipped:
        if (x["title"], x["reason"]) not in {(o["title"], o["reason"]) for o in pf.skipped}:
            log.info("not pre-caching %s: %s", x["title"], x["reason"])
    pf.skipped = skipped
    paths = {cfg.local_path(s["file"]) for s in sessions}
    with pf.cv:
        pf.failed = {k: v for k, v in pf.failed.items() if k in paths}
        for p in pf.dismissed_playing - paths:
            pf.dismissed.pop(p, None)
        pf.dismissed_playing &= paths
    for s in sessions:
        s["path"] = cfg.local_path(s["file"])
        s["size"] = s["size"] or _size_or_zero(s["path"])
        s["seen_at"] = time.time()
        pf.remember(s["path"], s["meta"])
    pf.sessions = sessions
    pf.saw_playing([s["path"] for s in sessions])
    for s in sessions:
        path, size = s["path"], s["size"]
        start = max(0, byte_offset(s["view_offset"], s["duration"], size) - cfg.seek_margin)
        pf.submit(path, start=start, prio=PRIO_PLAYING, owner=path)

        if s["type"] == "episode" and s["show_key"] and cfg.next_episodes > 0:
            try:
                leaves = plex.get(f"/library/metadata/{s['show_key']}/allLeaves")
            except (OSError, http.client.HTTPException, ET.ParseError) as e:
                log.warning("could not list episodes for %s: %s", s["title"], e)
                continue
            by_file = {first_part(v).get("file"): v for v in leaves.findall("./Video")
                       if first_part(v) is not None}
            for f in next_episode_files(leaves, s["rating_key"], cfg.next_episodes):
                pf.remember(cfg.local_path(f), meta_from_xml(by_file[f], leaves))
                pf.submit(cfg.local_path(f), end=cfg.next_episode_head or None,
                          prio=PRIO_NEXT, owner=path)

    if cfg.on_deck:
        deck = plex.get("/library/onDeck")
        by_file = {first_part(v).get("file"): v for v in deck.findall("./Video")
                   if first_part(v) is not None}
        for f in on_deck_files(deck, cfg.on_deck_limit):
            pf.remember(cfg.local_path(f), meta_from_xml(by_file[f], deck))
            pf.submit(cfg.local_path(f), end=cfg.on_deck_head or None, prio=PRIO_ON_DECK)


# Filesystems where reading a file leaves a copy on local disk.
DISK_CACHING_FSTYPES = {"fuse.rclone"}
# Local disks: nothing to pre-cache, the media is already here.
LOCAL_FSTYPES = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "overlay", "tmpfs",
                 "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "fuse.mergerfs"}
# Network filesystems that do, but only when mounted with the `fsc` option.
FSCACHE_FSTYPES = {"nfs", "nfs4", "cifs", "smb3"}


def _unescape_mount(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def mount_info(path: str, mounts_text: str | None = None) -> tuple[str, str, str]:
    """(mountpoint, fstype, options) for the mount holding `path`, without touching it."""
    if mounts_text is None:
        try:
            with open("/proc/mounts") as f:
                mounts_text = f.read()
        except OSError:
            return "/", "unknown", ""
    path = os.path.abspath(path)
    best = ("/", "unknown", "")
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        mnt = _unescape_mount(parts[1])
        inside = path == mnt or path.startswith(mnt.rstrip("/") + "/")
        if inside and len(mnt) >= len(best[0]):
            best = (mnt, parts[2], parts[3])
    return best


_probes: dict = {}


def _probe(path: str, timeout: float = 3.0) -> str:
    """"ok", "dead" (the FUSE process is gone) or "slow", without hanging the caller."""
    stuck = _probes.get(path)
    if stuck and stuck.is_alive():
        return "slow"  # the last check is still waiting; don't pile up more threads
    out = ["slow"]

    def run() -> None:
        try:
            os.stat(path)
            out[0] = "ok"
        except OSError as err:
            out[0] = "dead" if err.errno in (errno.ENOTCONN, errno.EIO) else "ok"
    t = threading.Thread(target=run, daemon=True)
    _probes[path] = t
    t.start()
    t.join(timeout)
    return out[0]


def mount_service_state(unit: str = "plex-cache-mount") -> dict:
    """ActiveState and restart count from systemd; empty if systemctl can't say."""
    try:
        res = subprocess.run(["systemctl", "show", unit, "-p", "ActiveState,NRestarts,LoadState"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    info = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
    if info.get("LoadState") != "loaded":
        return {}
    return {"active": info.get("ActiveState", ""),
            "restarts": int(info["NRestarts"]) if info.get("NRestarts", "").isdigit() else 0}


def mount_health(mountpoint: str, mounts_text: str | None = None,
                 probe=_probe, service=mount_service_state) -> dict | None:
    """Is the cached mount at `mountpoint` up and answering? None when there's no mount to check."""
    if not mountpoint:
        return None
    mountpoint = os.path.abspath(mountpoint)
    mnt, fstype, _ = mount_info(mountpoint, mounts_text)
    if mnt == mountpoint and fstype != "fuse.rclone":
        return None  # SSHFS or a local disk; the blocked-mount check covers those
    svc = service()
    if mnt != mountpoint:
        state = "missing"
    else:
        state = probe(mountpoint)
    return {"mountpoint": mountpoint, "state": state, **svc}


def caches_to_disk(fstype: str, opts: str) -> bool:
    return fstype in DISK_CACHING_FSTYPES or (
        fstype in FSCACHE_FSTYPES and "fsc" in opts.split(","))


def _size_or_zero(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def run_daemon(cfg: Config) -> None:
    if not cfg.plex_token:
        log.warning("no plex_token set; Plex will reject requests unless it allows "
                    "unauthenticated local access")
    plex = Plex(cfg.plex_url, cfg.plex_token)
    pf = Prefetcher(cfg)
    pf.plex = plex
    signal.signal(signal.SIGTERM, pf.shutdown)
    signal.signal(signal.SIGINT, pf.shutdown)
    pf.load_state()
    pf.ensure_workers()
    if cfg.status_port:
        start_status_server(cfg, pf)
    log.info("watching %s every %.0fs with %d workers",
             cfg.plex_url, cfg.poll_interval, cfg.workers)
    last_sample = 0.0
    while not pf.stop.is_set():
        t0 = time.time()
        try:
            poll_once(plex, cfg, pf)
            pf.last_poll = (time.time(), None)
            pf.stop_abandoned()  # only after a good poll: if Plex is down, keep going
            if pf.removals:
                process_removals(cfg, pf)
            pf.last_poll_secs = time.time() - t0
            if pf.last_poll_secs > 10:
                log.warning("checking Plex took %.0fs; the media mount is slow to respond",
                            pf.last_poll_secs)
        except (OSError, ET.ParseError, http.client.HTTPException) as e:
            log.warning("poll failed: %s", e)
            pf.last_poll = (time.time(), str(e))
        pf.forget_expired()
        if time.time() - last_sample >= HISTORY_STEP:
            last_sample = time.time()
            try:
                pf.record_history(status_data(cfg, pf))
            except Exception as e:  # a graph point is never worth stopping for
                log.warning("could not record history: %s", e)
            pf.save_state()
        pf.stop.wait(cfg.poll_interval)
    pf.save_state()


# --------------------------------------------------------------------------
# Status page (proxied by nginx at /plexcache/ on Swizzin)


def read_env_file(path: str) -> dict:
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


_usage_cache: dict = {}


def dir_usage(path: str, max_age: float = 30) -> int | None:
    """Bytes actually stored under `path` (rclone cache files are sparse)."""
    hit = _usage_cache.get(path)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    if not os.path.isdir(path):
        return None
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_blocks * 512
            except OSError:
                pass
    _usage_cache[path] = (time.time(), total)
    return total


def status_data(cfg: Config, pf: Prefetcher) -> dict:
    data = pf.snapshot()
    disk = None
    if cfg.cache_dir and os.path.isdir(cfg.cache_dir):
        du = shutil.disk_usage(cfg.cache_dir)
        disk = {"total": du.total, "free": du.free}
    env = read_env_file(cfg.mount_env)
    data["cache"] = {
        "dir": cfg.cache_dir,
        "used": dir_usage(cfg.cache_dir) if cfg.cache_dir else None,
        "disk": disk,
        "min_free": cfg.min_free,
        "mount": {k: env.get(k) for k in ("REMOTE", "MOUNTPOINT", "CACHE_MAX_SIZE",
                                          "CACHE_MIN_FREE", "CACHE_MAX_AGE",
                                          "READ_AHEAD", "BUFFER_SIZE")},
    }
    data["mem_available"] = mem_available()
    sftp = sftp_settings(cfg)
    if sftp and not sftp["parser"][SFTP_SECTION].get("known_hosts_file"):
        data["host_unchecked"] = sftp["host"]
    data["poll_interval"] = cfg.poll_interval
    data["mount_health"] = mount_health(env.get("MOUNTPOINT") or "")
    data["streams"] = [stream_health(s, data) for s in data["sessions"]]
    data["checks"] = system_checks(data)
    levels = [x["level"] for x in data["streams"] + data["skipped"] + data["checks"]]
    data["overall"] = max(levels, key=LEVELS.index) if levels else GOOD
    return data


# --------------------------------------------------------------------------
# Health grading for the status page

GOOD, INFO, WARN, BAD = "good", "info", "warn", "bad"
LEVELS = [INFO, GOOD, WARN, BAD]  # ascending severity

# A stream is healthy when the cache is this many seconds ahead of playback...
AHEAD_GOOD_S = 120
AHEAD_WARN_S = 30
# ...and the link downloads at least this many times faster than the video plays.
SPEED_GOOD_RATIO = 1.5


def parse_size(v: str | None) -> int | None:
    """'16G' -> bytes. Accepts K/M/G/T suffixes, as rclone does."""
    if not v:
        return None
    v = v.strip().upper().rstrip("B")
    mult = {"K": 1024, "M": MB, "G": 1024 * MB, "T": 1024 ** 4}.get(v[-1:], 1)
    try:
        return int(float(v.rstrip("KMGT")) * mult)
    except ValueError:
        return None


def mem_available() -> int | None:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def _mbps(bytes_per_s: float) -> str:
    return f"{bytes_per_s * 8 / 1e6:.0f} Mbps"


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _dur(secs: float) -> str:
    secs = max(0, int(secs))
    return f"{secs // 60} min" if secs >= 120 else f"{secs}s"


def stream_health(s: dict, d: dict, now: float | None = None) -> dict:
    """How far the cache is ahead of one Plex stream, and whether it can stay ahead."""
    now = now or time.time()
    path = s.get("path") or s["file"]
    size, dur_ms = s.get("size") or 0, s.get("duration") or 0
    bitrate = size / (dur_ms / 1000) if size and dur_ms else 0  # bytes/s of video
    playhead = byte_offset(s.get("view_offset", 0), dur_ms, size)
    if s.get("state") == "playing" and bitrate:
        # Plex's offset is as old as our last poll; playback has moved on since.
        playhead = min(size, playhead + int(bitrate * (now - s.get("seen_at", now))))
    job = next((j for j in d["jobs"] if j["path"] == path), None)
    out = {"title": s.get("title") or os.path.basename(path), "state": s.get("state"),
           "bitrate": bitrate, "file": os.path.basename(path), "ahead_s": None,
           "path": path, "meta": s.get("meta") or dict(
               meta_from_path(path), **({"title": s["title"]} if s.get("title") else {})),
           "player": s.get("player") or "", "playhead_ms": playhead / bitrate * 1000
           if bitrate else s.get("view_offset", 0), "duration": dur_ms,
           "plex": plex_rate_text(s, bitrate)}

    if job is None and path in d.get("done", {}):
        level, msg = GOOD, "Fully cached: playing from local disk."
        out["ahead_s"] = (size - playhead) / bitrate if bitrate else None
    elif job is None and playhead >= d.get("tails", {}).get(path, size + 1):
        level, msg = GOOD, "Cached from here to the end: playing from local disk."
        out["ahead_s"] = (size - playhead) / bitrate if bitrate else None
    elif job is not None and job["state"] == "queued":
        level, msg = WARN, ("Waiting for a free worker; other downloads are using them. "
                            "Plex is reading from remote meanwhile.")
    elif job is not None:
        ahead = job["pos"] - playhead
        rate = job["rate"]
        ahead_s = ahead / bitrate if bitrate else None
        out["ahead_s"] = ahead_s
        ratio = rate / bitrate if bitrate else None
        speed = (f"downloading at {_mbps(rate)} for a {_mbps(bitrate)} video"
                 if bitrate else f"downloading at {_mbps(rate)}")
        if ahead < 0:
            level, msg = BAD, ("Playback has overtaken the cache, so Plex is streaming "
                               f"straight from remote ({speed}).")
        elif ratio is not None and ratio < 1:
            left = ahead / (bitrate - rate) if bitrate > rate else 0
            level, msg = BAD, (f"Link is slower than the video ({speed}). "
                               f"{_dur(ahead_s or 0)} cached ahead, which runs out in about "
                               f"{_dur(left)}; expect buffering after that.")
        elif ahead_s is not None and ahead_s < AHEAD_WARN_S:
            level, msg = WARN, f"Only {_dur(ahead_s)} cached ahead so far ({speed})."
        elif ratio is not None and ratio < SPEED_GOOD_RATIO:
            level, msg = WARN, (f"{_dur(ahead_s or 0)} cached ahead, but the link is only "
                                f"just faster than the video ({speed}).")
        elif ahead_s is not None and ahead_s < AHEAD_GOOD_S:
            level, msg = GOOD, (f"Building a head start: {_dur(ahead_s)} cached ahead, "
                                f"{speed} ({ratio:.1f}x real time).")
        else:
            level, msg = GOOD, (f"{_dur(ahead_s or 0)} cached ahead, {speed}"
                                + (f" ({ratio:.1f}x real time)." if ratio else "."))
    elif blocked_fs := next((fs for m, fs in d.get("blocked", {}).items()
                             if path == m or path.startswith(m.rstrip("/") + "/")), None):
        if blocked_fs in LOCAL_FSTYPES:
            level, msg = GOOD, "On a local disk, so it doesn't need pre-caching."
        else:
            level, msg = BAD, ("Not pre-cached: the media folder is a mount that can't cache "
                               "to disk, so this plays straight over the network (see Health).")
    elif path in d.get("warned", []):
        level, msg = BAD, (f"Can't find {path} on this box, so it can't be cached. "
                           "Check the mount and [path_map].")
    elif path in d.get("failed", {}):
        level, msg = BAD, (f"Reading the file failed ({d['failed'][path]}). "
                           "It's retried at every check.")
    else:
        level, msg = INFO, "Just started; caching begins on the next check."

    if s.get("state") == "buffering":
        level, msg = BAD, "Plex reports this stream is buffering. " + msg
    out.update(level=level, detail=msg)
    return out


def system_checks(d: dict) -> list[dict]:
    checks = []
    c, m = d["cache"], d["cache"]["mount"]

    if d.get("poll_error"):
        checks.append({"level": BAD, "title": "Plex",
                       "detail": f"Can't reach Plex: {d['poll_error']}"})
    elif not d.get("last_poll"):
        checks.append({"level": INFO, "title": "Plex", "detail": "Not checked yet."})
    elif time.time() - d["last_poll"] > 3 * d.get("poll_interval", 10) + 5:
        checks.append({"level": WARN, "title": "Plex",
                       "detail": "Last successful check was a while ago."})
    elif d.get("poll_secs", 0) > 10:
        checks.append({"level": WARN, "title": "Plex", "detail":
            f"Each check is taking {d['poll_secs']:.0f}s because the media folder is slow to "
            "respond, so new streams show up late."})
    else:
        checks.append({"level": GOOD, "title": "Plex", "detail": "Connected."})

    for mnt, fstype in d.get("blocked", {}).items():
        if fstype in LOCAL_FSTYPES:
            continue
        hint = (" Switch to the cached rclone mount with install.sh --sftp (see the README's "
                "\"Coming from SSHFS\")." if fstype == "fuse.sshfs" else
                " Mount it through the cached rclone mount instead.")
        checks.append({"level": BAD, "title": "Media mount", "detail":
            f"{mnt} is {fstype}, which can't keep a disk cache. Pre-caching is paused there "
            f"because it would only compete with Plex for the same link.{hint}"})

    mh = d.get("mount_health")
    if mh:
        at = mh["mountpoint"]
        tries = (f" The mount service has retried {mh['restarts']} times."
                 if mh.get("restarts", 0) > 1 else "")
        fix = " Restart the mount; if that doesn't help, see journalctl -u plex-cache-mount."
        if mh["state"] == "dead":
            checks.append({"level": BAD, "title": "Media mount", "action": "restart-mount", "detail":
                f"{at} is a dead mount (\"transport endpoint is not connected\"), so Plex can't "
                f"read any media. This happens when rclone stops without unmounting, such as "
                f"after the media server restarts.{tries}{fix}"})
        elif mh["state"] == "missing":
            if mh.get("active") in ("activating", "deactivating"):
                why = "The mount service is still starting or retrying."
            elif mh.get("active") == "failed":
                why = "The mount service has failed."
            elif mh.get("active") == "inactive":
                why = "The mount service is stopped."
            else:
                why = "Nothing is mounted there."
            checks.append({"level": BAD, "title": "Media mount", "action": "restart-mount", "detail":
                f"{at} isn't mounted, so Plex sees an empty folder. {why}{tries}{fix}"})
        elif mh["state"] == "slow":
            checks.append({"level": WARN, "title": "Media mount", "detail":
                f"{at} is mounted but took more than 3 seconds to answer. The media server "
                "may be unreachable or the link very busy."})
        else:
            checks.append({"level": GOOD, "title": "Media mount",
                           "detail": f"{at} is mounted and answering."})

    if d.get("host_unchecked"):
        checks.append({"level": INFO, "title": "Media server", "detail":
            f"The identity of {d['host_unchecked']} isn't being checked. To turn that on, use "
            "Test and save under Settings, Connection, and confirm its fingerprints."})

    disk = c.get("disk")
    if disk:
        free, floor = disk["free"], c["min_free"]
        if free < floor:
            checks.append({"level": BAD, "title": "Disk space", "detail":
                f"{_gb(free)} free, below the {_gb(floor)} floor. Pre-caching is "
                "paused and rclone is evicting files. Free up space or run "
                "plex-cache-resize --min-free with a lower value."})
        elif free < 2 * floor:
            checks.append({"level": WARN, "title": "Disk space", "detail":
                f"{_gb(free)} free; getting close to the {_gb(floor)} floor."})
        else:
            checks.append({"level": GOOD, "title": "Disk space",
                           "detail": f"{_gb(free)} free."})

    cap = parse_size(m.get("CACHE_MAX_SIZE"))
    if cap and c.get("used") is not None:
        pct = 100 * c["used"] / cap
        if pct >= 95:
            checks.append({"level": WARN, "title": "Cache size", "detail":
                f"Full ({_gb(c['used'])} of {m['CACHE_MAX_SIZE']}). rclone is evicting the "
                "least recently watched files, so rewatches may download again. "
                "Normal on a small disk; plex-cache-resize can make it bigger."})
        else:
            checks.append({"level": GOOD, "title": "Cache size", "detail":
                f"{_gb(c['used'])} of {m['CACHE_MAX_SIZE']} used ({pct:.0f}%)."})

    mem = d.get("mem_available")
    if mem is not None:
        per_stream = parse_size(m.get("BUFFER_SIZE")) or 0
        need = per_stream * max(1, len(d["sessions"]))
        if mem < 512 * MB or mem < need:
            checks.append({"level": BAD, "title": "Memory", "detail":
                f"Only {_gb(mem)} available. rclone's {m.get('BUFFER_SIZE')} per-stream "
                "buffers and Plex transcodes may be starved; lower BUFFER_SIZE."})
        elif mem < 1024 * MB:
            checks.append({"level": WARN, "title": "Memory",
                           "detail": f"{_gb(mem)} available; running low."})
        else:
            checks.append({"level": GOOD, "title": "Memory",
                           "detail": f"{_gb(mem)} available."})

    rates = [j["rate"] for j in d["jobs"] if j["state"] == "reading" and j["rate"]]
    rates += [r["mb"] * MB / r["secs"] for r in d["recent"][:5] if r["secs"] >= 5]
    if rates:
        best = max(rates)
        top = max((s["bitrate"] for s in d.get("streams", []) if s["bitrate"]), default=0)
        msg = f"Recent downloads from remote reached {_mbps(best)}."
        level = INFO
        if top and best < top:
            level = WARN
            msg += f" That's below the {_mbps(top)} needed to keep up with what's playing."
        checks.append({"level": level, "title": "Link speed", "detail": msg})
    return checks


def _gb(n: int | None) -> str:
    return "?" if n is None else f"{n / 1024 / MB:.1f} GB"


def _sz(n: int) -> str:
    """Like _gb, but small files in MB."""
    return f"{n / MB:.0f} MB" if n < 1000 * MB else _gb(n)


LEVEL_LABEL = {GOOD: "Good", INFO: "Info", WARN: "Borderline", BAD: "Struggling"}
VERDICT = {
    GOOD: "All good: streams are playing from cache.",
    INFO: "Nothing to report.",
    WARN: "Worth keeping an eye on.",
    BAD: "Something is likely to cause buffering.",
}


def _spark(points: list[dict], key: str, t0: float, span: float, cls: str,
           area: bool = False) -> tuple[str, float]:
    """An SVG path for one series, drawn 600 wide by 60 high; returns (svg, max)."""
    vals = [(p["t"], p.get(key)) for p in points if isinstance(p.get(key), (int, float))]
    top = max([v for _, v in vals] + [0])
    if not vals or top <= 0:
        return "", top
    def xy(t, v):
        return f"{(t - t0) / span * 600:.1f},{58 - v / top * 54:.1f}"
    # Break the line where the service wasn't running.
    segs, cur, prev = [], [], None
    for t, v in vals:
        if prev is not None and t - prev > HISTORY_STEP * 5:
            segs.append(cur); cur = []
        cur.append((t, v)); prev = t
    segs.append(cur)
    out = []
    for seg in segs:
        d = "M" + " L".join(xy(t, v) for t, v in seg)
        if area:
            out.append(f"<path class='{cls} fill' d='{d} L{xy(seg[-1][0], 0)} L{xy(seg[0][0], 0)} Z'/>")
        out.append(f"<path class='{cls}' d='{d}'/>")
    return "".join(out), top


def render_history(points: list[dict], now: float | None = None) -> str:
    """Three small graphs over the last 24 hours."""
    e = html.escape
    now = now or time.time()
    span = HISTORY_POINTS * HISTORY_STEP
    t0 = now - span
    points = [p for p in points if isinstance(p, dict) and p.get("t", 0) >= t0]
    if len(points) < 2:
        return ("<p class=muted>Graphs appear here once Plex-Cache has been running for a "
                "few minutes.</p>")
    rows = []
    cache, top = _spark(points, "cache", t0, span, "g-cache")
    rows.append(("Cache size", cache, _gb(top) + " max", "cache", "GB"))
    dl, top = _spark(points, "mbps", t0, span, "g-dl", area=True)
    rows.append(("Pre-cache download speed", dl, f"{top:.0f} Mbps max", "mbps", "Mbps"))
    playing, top = _spark(points, "playing", t0, span, "g-play", area=True)
    waits = [p for p in points if p.get("waiting")]
    marks = "".join(
        f"<rect class='g-wait' x='{(p['t'] - t0) / span * 600 - 1:.1f}' y='0' width='2' height='60'/>"
        for p in waits)
    mins = len(waits) * HISTORY_STEP // 60
    rows.append(("Streams playing, red where one was buffering", marks + playing,
                 f"buffering about {mins} min" if mins else "no buffering", "playing", "streams"))

    def values(key: str) -> str:
        """One value per HOVER_BUCKETS slot across the day, for the hover readout."""
        slots: list = [None] * HOVER_BUCKETS
        top = max([p.get(key) or 0 for p in points] + [0])
        for p in points:
            v = p.get(key)
            if isinstance(v, (int, float)):
                i = min(HOVER_BUCKETS - 1, int((p["t"] - t0) / span * HOVER_BUCKETS))
                slots[i] = v if slots[i] is None else max(slots[i], v)
        conv = (lambda v: f"{v / 1024 ** 3:.1f}") if key == "cache" else (
            lambda v: f"{v:.0f}")
        return f"{top if key != 'cache' else top / 1024 ** 3:.3f}|" + ",".join(
            "" if v is None else conv(v) for v in slots)
    body = "".join(
        f"<div class=graph data-unit='{unit}' data-v='{values(key)}' data-end='{int(now)}'>"
        f"<div class=row><span>{e(label)}</span><span class=muted>{e(note)}</span></div>"
        f"<svg viewBox='0 0 600 60' preserveAspectRatio=none role=img aria-label='{e(label)}'>{svg}</svg></div>"
        for label, svg, note, key, unit in rows)
    return body + "<div class='row muted'><span>24 hours ago</span><span>now</span></div>"


def _clock(ms: float) -> str:
    secs = max(0, int(ms / 1000))
    h, rest = divmod(secs, 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def poster_html(meta: dict, small: bool = False) -> str:
    """Plex's poster through Plex-Cache, or a coloured tile with initials."""
    e = html.escape
    cls = "poster sm" if small else "poster"
    if meta.get("thumb"):
        return (f"<img class='{cls}' src='poster?t={e(urllib.parse.quote(meta['thumb'], safe=''))}' "
                "alt='' loading=lazy>")
    title = meta.get("title") or "?"
    hue = int(hashlib.md5(title.encode()).hexdigest()[:4], 16) % 360
    letters = "".join(w[0] for w in re.findall(r"[A-Za-z0-9]+", title)[:2]).upper()
    return (f"<span class='{cls} tile' style='--h:{hue}' aria-hidden=true>"
            f"{e(letters)}</span>")


def title_html(meta: dict) -> str:
    e = html.escape
    ep = f" <span class=ep>{e(meta['ep'])}</span>" if meta.get("ep") else ""
    sub = f"<small>{e(meta['sub'])}</small>" if meta.get("sub") else ""
    return f"<span class=ttl-t>{e(meta.get('title') or 'Untitled')}{ep}{sub}</span>"


def _ago(t: float, now: float) -> str:
    secs = now - t
    if secs < 90:
        return "now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if time.localtime(t).tm_yday == time.localtime(now).tm_yday and secs < 86400:
        return "today " + time.strftime("%H:%M", time.localtime(t))
    days = int(secs // 86400)
    return "yesterday" if days <= 1 else f"{days} days ago"


GROUP_COLOURS = ["var(--info)", "#c2603a", "#2b8a6e", "#8e5ea2"]


def render_cache(d: dict, contents: dict | None, form: str) -> str:
    """The "In the cache" section: what's stored, grouped by show or film."""
    e = html.escape
    if contents is None:
        return ("<p class=muted>The cache folder isn't readable here, so its contents can't "
                "be listed.</p>")
    if not contents["files"]:
        return "<p class=muted>The cache is empty.</p>"
    now = time.time()
    meta = d.get("meta", {})
    playing = {s.get("path") for s in d.get("streams", [])}
    downloading = {j["path"] for j in d.get("jobs", [])}
    removing = set(d.get("removals", []))
    groups: dict = {}
    for f in contents["files"]:
        lab = label_for(f["path"], meta)
        g = groups.setdefault(lab.get("group") or lab["title"], {"files": [], "label": lab})
        g["files"].append((f, lab))
        if lab.get("thumb") and not g["label"].get("thumb"):
            g["label"] = lab
    for g in groups.values():
        g["stored"] = sum(f["stored"] for f, _ in g["files"])
        g["used"] = max(f["used"] for f, _ in g["files"])
    order = sorted(groups.values(), key=lambda g: -g["stored"])
    total = sum(g["stored"] for g in order)
    cap = parse_size((d.get("cache") or {}).get("mount", {}).get("CACHE_MAX_SIZE")) or total
    scale = max(cap, total) or 1
    bar, legend = [], []
    for i, g in enumerate(order[:4]):
        bar.append(f"<i style='width:{100 * g['stored'] / scale:.2f}%;background:{GROUP_COLOURS[i]}'"
                   f" title='{e(g['label']['title'])}'></i>")
        legend.append(f"<span style='--c:{GROUP_COLOURS[i]}'>{e(g['label']['title'])} "
                      f"{_sz(g['stored'])}</span>")
    rest = order[4:]
    if rest:
        r = sum(g["stored"] for g in rest)
        bar.append(f"<i style='width:{100 * r / scale:.2f}%;background:var(--muted)'></i>")
        legend.append(f"<span style='--c:var(--muted)'>{len(rest)} other{'s' * (len(rest) != 1)} "
                      f"{_sz(r)}</span>")
    if cap > total:
        legend.append(f"<span style='--c:var(--line)'>room for {_sz(cap - total)}</span>")

    def remove_btn(paths: list[str], label: str, blocked: str) -> str:
        if not form:
            return ""
        if blocked:
            return f"<button class='ib x' disabled title='{e(blocked)}'>{label}</button>"
        return (f"<form method=post action=cache/remove class=inline>{form}"
                f"<input type=hidden name=paths value='{e(chr(10).join(paths))}'>"
                f"<button class='ib x' title='Remove from the cache'>{label}</button></form>")

    def why_not(paths: list[str]) -> str:
        if playing & set(paths):
            return "Playing now"
        if all(p in removing for p in paths):
            return "Already marked for removal"
        return ""
    items = []
    for g in order:
        lab, files = g["label"], g["files"]
        paths = [f["path"] for f, _ in files]
        tags = ""
        if playing & set(paths):
            tags += "<span class='tag play'>playing</span>"
        elif downloading & set(paths):
            tags += "<span class=tag>downloading</span>"
        if removing & set(paths):
            tags += "<span class='tag warn'>removed when nothing plays</span>"
        if len(files) > 1 or lab.get("ep"):
            seasons = sorted({x.get("ep", "").split(" ")[0] for _, x in files if x.get("ep")})
            what = (f"{', '.join(seasons)} · " if seasons and len(seasons) <= 3 else "") + \
                   f"{len(files)} file{'s' * (len(files) != 1)}"
        else:
            f0 = files[0][0]
            what = lab.get("sub") or ""
            if f0["size"] and f0["stored"] < f0["size"] * 0.97:
                what = (what + " · " if what else "") + f"{100 * f0['stored'] // f0['size']}% cached"
        rows = ""
        if len(files) > 1:
            for f, x in sorted(files, key=lambda fx: fx[1].get("ep", "") + fx[0]["path"]):
                name = " · ".join(v for v in (x.get("ep"), x.get("sub")) if v) or os.path.basename(f["path"])
                full = f["size"] and f["stored"] >= f["size"] * 0.97
                play_tag = " <span class='tag play'>playing</span>" if f["path"] in playing else ""
                rows += (f"<tr><td>{e(name)}{' <span class=tag>full</span>' if full else ''}"
                         f"{play_tag}</td>"
                         f"<td>{_sz(f['stored'])}</td><td>{_ago(f['used'], now)}</td>"
                         f"<td class=actions>{remove_btn([f['path']], 'Remove', why_not([f['path']]))}</td></tr>")
            rows = f"<div class=scroll><table class=sub>{rows}</table></div>"
        head = (f"<div class=crow>{poster_html(lab, True)}<span class=grow>"
                f"<b>{e(lab['title'])}</b>{tags}<small>{e(what)}</small></span>"
                f"<span class=num>{_sz(g['stored'])}</span><span class=when>{_ago(g['used'], now)}</span>"
                f"<span class=actions>{remove_btn(paths, 'Remove' if len(files) == 1 else 'Remove all', why_not(paths))}</span></div>")
        attrs = (f"class=cgroup data-title='{e(lab['title'].lower())}' data-size={g['stored']} "
                 f"data-used={int(g['used'])}")
        if rows:
            items.append(f"<details {attrs} id='g-{hashlib.md5(lab['title'].encode()).hexdigest()[:8]}'>"
                         f"<summary>{head}</summary>{rows}</details>")
        else:
            items.append(f"<div {attrs}>{head}</div>")
    return (f"<div class=stack>{''.join(bar)}</div><div class=legend>{''.join(legend)}</div>"
            "<div class=toolbar><input id=cfilter type=search placeholder='Filter titles' "
            "aria-label='Filter titles'><span class=seg role=group aria-label='Sort'>"
            "<button type=button data-sort=size class=on>Biggest</button>"
            "<button type=button data-sort=used>Recent</button>"
            "<button type=button data-sort=title>A–Z</button></span>"
            "<span class=muted style='margin-left:auto'>Removing restarts the mount for a few "
            "seconds, so it waits until nothing is playing.</span></div>"
            f"<div id=clist>{''.join(items)}</div>")


def render_status(d: dict, settings: str = "", token: str = "",
                  contents: dict | None = None) -> str:
    e = html.escape
    c = d["cache"]
    m = c["mount"]

    def badge(level: str) -> str:
        return f"<span class='badge {level}'>{LEVEL_LABEL[level]}</span>"

    def bar(ahead_s: float | None) -> str:
        if ahead_s is None:
            return ""
        pct = max(0, min(100, 100 * ahead_s / (AHEAD_GOOD_S * 5)))
        return (f"<div class=bar title='cached ahead of playback'>"
                f"<i style='width:{pct:.0f}%'></i></div>")

    form = f"<input type=hidden name=token value='{e(token)}'>" if token else ""

    def stream_card(s: dict) -> str:
        meta = s["meta"]
        where = [s["player"], s["state"] or "unknown"]
        if s.get("duration"):
            where.append(f"{_clock(s['playhead_ms'])} of {_clock(s['duration'])}")
        if s["bitrate"]:
            where.append(_mbps(s["bitrate"]) + " video")
        return (f"<div class='card {s['level']}'><div class=scard>{poster_html(meta)}<div class=grow>"
                f"<div class=row><span class=stitle>{title_html(meta)}</span>{badge(s['level'])}</div>"
                f"<div class=muted>{e(' · '.join(x for x in where if x))}</div>"
                f"{bar(s['ahead_s'])}<p>{e(s['detail'])}</p>"
                f"{'<p class=muted>' + e(s['plex']) + '</p>' if s.get('plex') else ''}</div></div></div>")
    streams = "".join(stream_card(s) for s in d["streams"])
    streams += "".join(
        f"<div class='card {s['level']}'><div class=scard>"
        f"{poster_html({'title': s['title']})}<div class=grow><div class=row><b>{e(s['title'])}</b>"
        f"<span class='badge {s['level']}'>Not pre-cached</span></div><div class=muted>"
        f"{e(' · '.join(x for x in (s['player'], s['state'] or 'unknown') if x))}</div>"
        f"<p>{e(s['reason'])}</p></div></div></div>" for s in d.get("skipped", []))
    streams = streams or "<p class=muted>Nothing playing in Plex.</p>"
    def check_action(x: dict) -> str:
        if x.get("action") != "restart-mount":
            return ""
        return (f" <form method=post action=health/restart-mount class=inline>{form}"
                "<button>Restart mount</button></form>")
    checks = "".join(
        f"<tr><td class=k>{e(x['title'])}</td><td>{badge(x['level'])}</td>"
        f"<td>{e(x['detail'])}{check_action(x)}</td></tr>"
        for x in d["checks"])
    checks = f"<div class=scroll><table>{checks}</table></div>"
    if d["checks"] and all(x["level"] in (GOOD, INFO) for x in d["checks"]):
        names = ", ".join(x["title"].lower() for x in d["checks"])
        checks = (f"<details class=healthline id=d-health><summary><span class='badge good'>All good"
                  f"</span><span class=grow>All {len(d['checks'])} checks pass: {e(names)}</span>"
                  f"<span class=chev>Details</span></summary>{checks}</details>")
    meta = d.get("meta", {})
    q = d.get("queue") or {}

    def job_row(j: dict) -> str:
        lab = label_for(j["path"], meta)
        p = f"<input type=hidden name=path value='{e(j['path'])}'>"
        acts = ""
        if form:
            if j["state"] == "queued" and not j.get("first"):
                acts += (f"<form method=post action=job/first class=inline>{form}{p}<button class=ib "
                         "title='Download this before the others'>↑ Do first</button></form> ")
            acts += (f"<form method=post action=job/cancel class=inline>{form}{p}<button class='ib x' "
                     f"title='Cancel' aria-label='Cancel {e(lab['title'])}'>✕</button></form>")
        if j["state"] == "queued":
            place = j.get("place") or 0
            progress = f"<span class=muted>waiting · {_ordinal(place)}</span>" if place else "waiting"
            left = f"<span class=muted>~{_dur(j['eta_s'])}</span>" if j.get("eta_s") else ""
        else:
            progress = (f"<progress max=100 value={j['percent']}></progress> {j['percent']}%"
                        + (f"<br><span class=muted>{e(j['state'])}</span>" if j['state'] != "reading" else ""))
            left = ((_dur(j["eta_s"]) if j.get("eta_s") else "")
                    + (f"<br><span class=muted>{_mbps(j['rate'])}</span>" if j["rate"] else ""))
        part = ""
        if j.get("partial") and j.get("end") and j.get("size"):
            part = (f"<br><span class=muted title='Only this much fits in the cache. The rest "
                    f"downloads as it plays.'>first {_gb(j['end'])} of {_gb(j['size'])}</span>")
        return (f"<tr><td><div class=ttl>{poster_html(lab, True)}{title_html(lab)}</div></td>"
                f"<td>{e(j['kind'])}{' · first' if j.get('first') else ''}{part}</td><td>{progress}</td>"
                f"<td>{left}</td><td class=actions>{acts}</td></tr>")
    rows = "".join(job_row(j) for j in d["jobs"]) or (
        "<tr><td colspan=5 class=muted>Nothing being cached right now</td></tr>")
    summary = []
    if q.get("running"):
        summary.append(f"{q['running']} downloading")
    if q.get("waiting"):
        summary.append(f"{q['waiting']} waiting")
    if q.get("rate") and q.get("left"):
        summary.append(f"about {_dur(q['left'] / q['rate'])} for all")
    if q.get("paused"):
        summary = ["Paused"] + summary
    tools = ""
    if form and (d["jobs"] or q.get("paused")):
        tools = (f"<form method=post action=jobs/pause class=inline>{form}"
                 f"<input type=hidden name=paused value={'0' if q.get('paused') else '1'}>"
                 f"<button class=ib>{'Resume' if q.get('paused') else 'Pause all'}</button></form>")
        if q.get("waiting"):
            tools += (f" <form method=post action=jobs/cancel-waiting class=inline>{form}"
                      "<button class='ib x'>Cancel all waiting</button></form>")
    jobs_bar = (f"<div class=toolbar><span class=muted>{e(' · '.join(summary))}</span>"
                f"<span style='margin-left:auto'>{tools}</span></div>") if summary or tools else ""

    def recent_row(r: dict) -> str:
        lab = label_for(r["path"], meta)
        return (f"<tr><td><div class=ttl>{poster_html(lab, True)}{title_html(lab)}</div></td>"
                f"<td>{'<span class=muted>stopped (not watched)</span>' if r.get('stopped') else _sz(r['mb'] * MB)}</td>"
                f"<td>{_mbps(r['mb'] * MB / r['secs']) if r['secs'] else ''}</td>"
                f"<td>{time.strftime('%H:%M', time.localtime(r['at']))}</td></tr>")
    recent = "".join(recent_row(r) for r in d["recent"]) or (
        "<tr><td colspan=4 class=muted>None yet</td></tr>")
    in_cache = render_cache(d, contents, form)
    disk = c["disk"] or {}
    overall = d["overall"]
    verdict = VERDICT[overall]
    if not d["streams"] and not d.get("skipped") and overall in (GOOD, INFO):
        verdict = "Nothing playing right now, and everything looks healthy."
    elif not d["streams"] and overall in (GOOD, INFO):
        verdict = "What's playing doesn't need pre-caching, and everything looks healthy."
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Plex-Cache</title>
<link rel=icon href="{FAVICON}"><script>try{{var t=localStorage.getItem('plexcache-theme');
if(t)document.documentElement.dataset.theme=t}}catch(e){{}}</script><style>
:root{{color-scheme:light;--bg:#fff;--fg:#1c1c1c;--muted:#666;--line:#ddd;--card:#f6f6f7;--good:#1f8a4c;--warn:#b7791f;--bad:#c53030;--info:#4a6fa5;--accent:#e5a00d;--accent-fg:#1c1c1c;--btn:#ececef}}
@media (prefers-color-scheme:dark){{:root:not([data-theme=light]){{color-scheme:dark;--bg:#16181d;--fg:#e6e6e6;--muted:#9a9a9a;--line:#333;--card:#1f2228;--good:#3fb871;--warn:#e0a43a;--bad:#ef5b5b;--info:#7aa2e3;--accent:#e5a00d;--accent-fg:#1c1c1c;--btn:#2a2e36}}}}
:root[data-theme=dark]{{color-scheme:dark;--bg:#16181d;--fg:#e6e6e6;--muted:#9a9a9a;--line:#333;--card:#1f2228;--good:#3fb871;--warn:#e0a43a;--bad:#ef5b5b;--info:#7aa2e3;--accent:#e5a00d;--accent-fg:#1c1c1c;--btn:#2a2e36}}
body{{background:var(--bg);color:var(--fg);font:15px system-ui,sans-serif;margin:0 auto;
max-width:900px;padding:16px}}h1{{font-size:22px;margin:0}}h2{{font-size:16px;margin-top:28px}}
table{{width:100%;border-collapse:collapse}}td,th{{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--line);overflow-wrap:anywhere;vertical-align:top}}
.muted{{color:var(--muted);font-size:13px}}.row{{display:flex;justify-content:space-between;
gap:8px;align-items:center}}.stats{{display:flex;gap:24px;flex-wrap:wrap;margin-top:12px}}
.stats b{{display:block;font-size:20px}}.badge{{font-size:12px;font-weight:600;padding:2px 8px;
border-radius:10px;color:#fff;white-space:nowrap}}.badge.good{{background:var(--good)}}
.badge.warn{{background:var(--warn)}}.badge.bad{{background:var(--bad)}}
.badge.info{{background:var(--info)}}.card{{background:var(--card);border-left:4px solid
var(--info);border-radius:6px;padding:10px 12px;margin:8px 0}}.card p{{margin:6px 0 0}}
.card.good{{border-color:var(--good)}}.card.warn{{border-color:var(--warn)}}
.card.bad{{border-color:var(--bad)}}.verdict{{font-size:17px;font-weight:600;margin-top:12px}}
.verdict.good{{color:var(--good)}}.verdict.warn{{color:var(--warn)}}
.verdict.bad{{color:var(--bad)}}.verdict.info{{color:var(--info)}}
.bar{{height:6px;background:var(--line);border-radius:3px;margin-top:8px;overflow:hidden}}
.bar i{{display:block;height:100%;background:var(--good)}}.card.warn .bar i{{background:var(--warn)}}
.card.bad .bar i{{background:var(--bad)}}button{{font:inherit;font-size:13px;font-weight:600;padding:7px 14px;border-radius:8px;border:1px solid var(--line);background:var(--btn);color:var(--fg);cursor:pointer;transition:filter .15s,border-color .15s}}button:hover{{filter:brightness(1.08);border-color:var(--muted)}}button:active{{transform:translateY(1px)}}button:disabled{{opacity:.55;cursor:default}}button:focus-visible{{outline:2px solid var(--accent);outline-offset:2px}}button.pri{{background:var(--accent);color:var(--accent-fg);border-color:var(--accent)}}#theme{{margin-left:auto;margin-right:8px;border-radius:999px;padding:5px 12px}}
details{{margin-top:24px}}
.graph{{margin:10px 0}}.graph svg{{display:block;width:100%;height:60px;background:var(--card);
border-radius:6px;margin-top:4px}}.graph path{{fill:none;stroke-width:1.5;vector-effect:non-scaling-stroke}}
.graph path.fill{{stroke:none;opacity:.18}}.g-cache{{stroke:var(--info)}}.g-dl{{stroke:var(--good)}}
.g-dl.fill{{fill:var(--good)}}.g-play{{stroke:var(--accent)}}.g-play.fill{{fill:var(--accent)}}
.g-wait{{fill:var(--bad);opacity:.5}}
.live{{display:inline-flex;align-items:center;gap:8px;border:1px solid var(--line);
background:var(--card);color:var(--fg);border-radius:999px;padding:5px 12px 5px 10px;
cursor:pointer;font-size:13px;line-height:1.2}}.live:hover{{border-color:var(--muted)}}
.live:focus-visible{{outline:2px solid var(--info);outline-offset:2px}}
.live .dot{{width:9px;height:9px;border-radius:50%;background:var(--good);flex:none}}
.live.on .dot{{animation:pulse 2s ease-in-out infinite}}
.live.paused .dot{{background:var(--muted)}}.live.offline .dot{{background:var(--bad)}}
.live .sub{{color:var(--muted)}}.ver{{font-size:13px;font-weight:500;color:var(--muted);
border:1px solid var(--line);border-radius:6px;padding:1px 6px;vertical-align:middle}}
@keyframes pulse{{0%,100%{{box-shadow:0 0 0 0 rgba(63,184,113,.6)}}
50%{{box-shadow:0 0 0 5px rgba(63,184,113,0)}}}}
@media (prefers-reduced-motion:reduce){{.live.on .dot{{animation:none}}}}
.scroll{{overflow-x:auto}}td.k{{white-space:nowrap}}
td.k+td{{width:1%}}progress{{width:90px}}html,body{{overflow-x:hidden}}{SETTINGS_CSS}{UI_CSS}</style></head><body data-build='{e(installed_version())}'>
<div class=row><h1>Plex-Cache <span class=ver>v{__version__}</span></h1>
<button id=theme type=button title="Switch light or dark mode">Auto</button><button id=toggle class='live on' type=button aria-pressed=false
title="Pause or resume live updates"><span class=dot></span><b id=livetext>Live</b>
<span class=sub id=updated></span></button></div>
{'<nav class=tabs><a href="#status" data-tab=status>Status</a><a href="#settings" data-tab=settings>Settings</a></nav>' if settings else ''}
<div id=status-tab>
<div id=main>
<div class='verdict {overall}'>{e(verdict)}</div>
<div class=stats><div><b>{_gb(c['used'])}</b><span class=muted>cached
{('of ' + e(m['CACHE_MAX_SIZE'])) if m.get('CACHE_MAX_SIZE') else ''}</span></div>
<div><b>{_gb(disk.get('free'))}</b><span class=muted>free on cache disk</span></div>
<div><b>{_gb(d.get('mem_available'))}</b><span class=muted>RAM available</span></div>
<div><b>{len(d['sessions']) + len(d.get('skipped', []))}</b><span class=muted>playing in Plex</span></div></div>
<h2 id=status-health>Health</h2>{checks}
<h2>Streams</h2>{streams}
<h2>Last 24 hours</h2>{render_history(d.get("history") or [])}
<h2 id=status-jobs>Caching now</h2>{jobs_bar}<div class=scroll><table class=t2><tr><th>Title</th><th>Why</th>
<th>Progress</th><th>Left</th><th></th></tr>{rows}</table></div>
<h2>Recently cached</h2><div class=scroll><table class=t2><tr><th>Title</th><th>Read</th><th>Speed</th>
<th>At</th></tr>{recent}</table></div>
</div>
<h2 id=status-cache>In the cache</h2>{in_cache}
<details><summary>What's normal?</summary>
<p><b>Good</b>: the cache is at least {AHEAD_GOOD_S // 60} minutes ahead of playback and
the link downloads at least {SPEED_GOOD_RATIO}x faster than the video plays, or the file is
fully cached. A new stream starts amber for a minute while it builds a head start.</p>
<p><b>Borderline</b>: under {AHEAD_WARN_S}s cached ahead, a link only just faster than the
video, the cache full and evicting, or disk or RAM getting low. Playback usually holds, but
there's little slack.</p>
<p><b>Struggling</b>: Plex says it's buffering, playback has overtaken the cache, the link is
slower than the video's bitrate, or the disk is below its free-space floor. Fixes: pre-warm
with --warm before watching, lower the quality in Plex, or give the cache more disk.</p>
</details>
</div>
{settings}
<script>
(function () {{
  // Light, dark, or follow the system.
  var themeBtn = document.getElementById("theme"), root = document.documentElement;
  var themes = ["", "light", "dark"], names = {{"": "Auto", light: "Light", dark: "Dark"}};
  function showTheme() {{ themeBtn.textContent = (root.dataset.theme === "dark" ? "\u263E " : root.dataset.theme === "light" ? "\u2600 " : "\u25D0 ") + names[root.dataset.theme || ""]; }}
  themeBtn.onclick = function () {{
    var t = themes[(themes.indexOf(root.dataset.theme || "") + 1) % 3];
    if (t) root.dataset.theme = t; else delete root.dataset.theme;
    try {{ t ? localStorage.setItem("plexcache-theme", t) : localStorage.removeItem("plexcache-theme"); }} catch (e) {{}}
    showTheme();
  }};
  showTheme();
  // After "Update now", wait for the new build to come up, then reload.
  var build = document.body.dataset.build;
  document.querySelectorAll("form[action='update/run']").forEach(function (f) {{
    f.addEventListener("submit", function () {{
      try {{ sessionStorage.setItem("plexcache-updating", JSON.stringify({{from: build, at: Date.now()}})); }} catch (e) {{}}
    }});
  }});
  var waiting = null;
  try {{ waiting = JSON.parse(sessionStorage.getItem("plexcache-updating") || "null"); }} catch (e) {{}}
  if (waiting && waiting.from !== build) {{
    try {{ sessionStorage.removeItem("plexcache-updating"); }} catch (e) {{}}
  }} else if (waiting) {{
    var poll = setInterval(function () {{
      if (Date.now() - waiting.at > 180000) {{
        clearInterval(poll); try {{ sessionStorage.removeItem("plexcache-updating"); }} catch (e) {{}}
        return;
      }}
      fetch("api/status", {{cache: "no-store"}}).then(function (r) {{ return r.json(); }})
        .then(function (d) {{ if (d.build && d.build !== waiting.from) location.reload(); }})
        .catch(function () {{}});  // the page restarts during the update
    }}, 3000);
  }}
  var paused = false, last = Date.now(), failed = false;
  try {{ paused = localStorage.getItem("plexcache-paused") === "1"; }} catch (e) {{}}
  var btn = document.getElementById("toggle"), upd = document.getElementById("updated"),
      txt = document.getElementById("livetext");
  function label() {{
    var s = Math.round((Date.now() - last) / 1000);
    var ago = s < 2 ? "just now" : s < 120 ? s + "s ago" : Math.round(s / 60) + " min ago";
    var state = paused ? "paused" : failed ? "offline" : "on";
    btn.className = "live " + state;
    btn.setAttribute("aria-pressed", paused ? "true" : "false");
    txt.textContent = paused ? "Paused" : failed ? "Reconnecting" : "Live";
    upd.textContent = paused ? "tap to resume" : "updated " + ago;
  }}
  btn.onclick = function () {{
    paused = !paused;
    try {{ localStorage.setItem("plexcache-paused", paused ? "1" : "0"); }} catch (e) {{}}
    label(); if (!paused) refresh();
  }};
  function refresh() {{
    if (paused) return;
    fetch(location.href, {{cache: "no-store"}}).then(function (r) {{
      if (!r.ok) throw new Error(r.status); return r.text();
    }}).then(function (t) {{
      var doc = new DOMParser().parseFromString(t, "text/html");
      var next = doc.getElementById("main"), main = document.getElementById("main");
      if (next) {{
        // Keep open whatever was opened (Health details, for one).
        var opened = [].map.call(main.querySelectorAll("details[open][id]"), function (x) {{ return x.id; }});
        main.innerHTML = next.innerHTML;
        opened.forEach(function (id) {{ var x = document.getElementById(id); if (x) x.open = true; }});
      }}
      last = Date.now(); failed = false; label();
    }}).catch(function () {{ failed = true; label(); }});
  }}
  // Status and Settings tabs, and settings panels that fold away. Without
  // JavaScript everything shows on one page.
  var tabs = document.querySelectorAll(".tabs a"), statusTab = document.getElementById("status-tab"),
      settingsTab = document.getElementById("settings");
  function showTab(name) {{
    if (!settingsTab) return;
    statusTab.hidden = name !== "status"; settingsTab.hidden = name !== "settings";
    tabs.forEach(function (a) {{ a.classList.toggle("on", a.dataset.tab === name); }});
    try {{ localStorage.setItem("plexcache-tab", name); }} catch (e) {{}}
  }}
  tabs.forEach(function (a) {{
    a.addEventListener("click", function (ev) {{
      ev.preventDefault(); showTab(a.dataset.tab); window.scrollTo(0, 0);
    }});
  }});
  var hash = location.hash.slice(1), tab = "status";
  try {{ tab = localStorage.getItem("plexcache-tab") || "status"; }} catch (e) {{}}
  if (hash === "settings" || hash.indexOf("s-") === 0) tab = "settings";
  if (hash === "status" || hash.indexOf("status-") === 0) tab = "status";
  showTab(tab);
  var heading = settingsTab && settingsTab.querySelector("h2");
  if (heading && tabs.length) heading.hidden = true;  // the tab already says it
  var open = {{}};
  try {{ open = JSON.parse(localStorage.getItem("plexcache-open") || "{{}}"); }} catch (e) {{}}
  document.querySelectorAll("#settings .panel[id]").forEach(function (panel) {{
    var h = panel.querySelector("h3");
    if (!h) return;
    // Folded unless opened before, just saved, or asking for action (the SSHFS switch).
    var isOpen = open[panel.id] !== undefined ? open[panel.id]
                 : panel.classList.contains("badbox");
    if (hash === panel.id) isOpen = true;
    h.setAttribute("role", "button"); h.tabIndex = 0;
    function set(v) {{
      panel.classList.toggle("collapsed", !v); h.setAttribute("aria-expanded", v ? "true" : "false");
    }}
    function flip() {{
      var v = panel.classList.contains("collapsed"); set(v); open[panel.id] = v;
      try {{ localStorage.setItem("plexcache-open", JSON.stringify(open)); }} catch (e) {{}}
    }}
    h.addEventListener("click", flip);
    h.addEventListener("keydown", function (ev) {{
      if (ev.key === "Enter" || ev.key === " ") {{ ev.preventDefault(); flip(); }}
    }});
    set(isOpen);
  }});

  // Saving a setting reloads the page; come back to the same spot.
  document.querySelectorAll("form[method=post]").forEach(function (f) {{
    f.addEventListener("submit", function () {{
      try {{ sessionStorage.setItem("plexcache-scroll", String(window.scrollY)); }} catch (e) {{}}
    }});
  }});
  if (/[?&]saved=/.test(location.search)) {{
    var y = null;
    try {{ y = sessionStorage.getItem("plexcache-scroll");
           sessionStorage.removeItem("plexcache-scroll"); }} catch (e) {{}}
    history.replaceState(null, "", location.pathname);
    if (y !== null) {{
      var back = function () {{ window.scrollTo(0, +y); }};
      back(); window.addEventListener("load", back);  // after any jump to the #panel anchor
    }}
  }}
  var toast = document.getElementById("toast");
  if (toast) document.body.appendChild(toast);  // seen from either tab
{UI_JS}
  if (toast && toast.classList.contains("good")) setTimeout(function () {{
    toast.style.opacity = "0"; setTimeout(function () {{ toast.remove(); }}, 500);
  }}, 6000);
  setInterval(refresh, 5000); setInterval(label, 1000); label();
}})();
</script></body></html>"""


# --------------------------------------------------------------------------
# Settings editable from the status page

# (key, label, kind, min, max, help). Applied live, no restart needed.
PREFETCH_FIELDS = [
    ("next_episodes", "Upcoming episodes to pre-cache", "int", 0, 10,
     "After the episode that's playing. 0 turns it off."),
    ("next_episode_head_mb", "Only the first N MB of each", "int", 0, 100000,
     "0 caches whole episodes. A few hundred MB covers the start on a slow link."),
    ("on_deck", "Pre-cache Continue Watching", "bool", 0, 1,
     "Warm the start of what you're likely to watch next."),
    ("on_deck_limit", "Continue Watching items", "int", 0, 50, ""),
    ("on_deck_head_mb", "MB from each Continue Watching item", "int", 0, 100000, ""),
    ("partial_min_mb", "Cache the start of files too big for the cache, if at least (MB)",
     "int", 0, 1000000,
     "A film or episode that doesn't fit has as much of its start cached as there's room for, "
     "so it plays without buffering; the rest downloads as it's watched. 0 skips files that "
     "don't fit."),
    ("workers", "Downloads at once", "int", 1, 8,
     "1 on a slow link, so the playing file always comes first."),
    ("stop_after_minutes", "Stop downloading after nobody's watching for (min)", "int", 0, 240,
     "Once a stream is closed (not just paused) for this long, its download and upcoming "
     "episodes stop. 0 never stops."),
    ("taper_mb_s", "...and meanwhile slow it to (MB/s)", "int", 0, 1000,
     "Once nobody's watching, the download is capped at this and eases off to nothing by "
     "the time it stops, leaving the link free if they start something else. 0 keeps full speed."),
    ("poll_interval", "Seconds between checks of Plex", "int", 2, 300, ""),
    ("remember_hours", "Hours before re-checking a cached file", "int", 0, 720,
     "Keep at or below the expiry below."),
]
# rclone mount settings; saving restarts the mount.
MOUNT_FIELDS = [
    ("CACHE_MAX_SIZE", "Cache size", "size",
     "Total disk the cache may use, e.g. 20G. Leave blank to use the percentage."),
    ("CACHE_PERCENT", "...or % of usable disk", "percent",
     "Sizes the cache to this share of free disk after the floor below. Blank to use a fixed size."),
    ("CACHE_MIN_FREE", "Always keep free on disk", "size",
     "rclone evicts files to keep this free, and pre-caching pauses below it."),
    ("CACHE_MAX_AGE", "Drop files unwatched for", "duration", "e.g. 72h, 7d, 2w."),
    ("READ_AHEAD", "Read ahead per stream", "size", "How far rclone downloads ahead of Plex."),
    ("BUFFER_SIZE", "RAM buffer per stream", "size", "Memory per open file, e.g. 128M."),
]
# More rclone mount settings, shown under "Advanced" in the same form.
RCLONE_FIELDS = [
    ("VFS_CHUNK_SIZE", "Chunk size", "size",
     "Size of each ranged request to the server; it doubles up to 2G on long reads. "
     "Larger suits fast, high-latency links."),
    ("DIR_CACHE_TIME", "Keep folder listings for", "duration",
     "How long rclone trusts its folder listings before asking the server again. "
     "New files on the server can take this long to appear."),
    ("EXTRA_ARGS", "Extra rclone flags", "flags",
     "Any other rclone mount flags, e.g. --vfs-read-chunk-streams 4 (rclone 1.68+, "
     "parallel downloads per file) or --bwlimit 80M. If the mount won't start with "
     "them, the previous flags are put back."),
]
# What a blank advanced field means (and what the mount unit used before they existed).
RCLONE_DEFAULTS = {"VFS_CHUNK_SIZE": "64M", "DIR_CACHE_TIME": "1h"}
# Flags that would point rclone somewhere else or expose it; set elsewhere or not at all.
BLOCKED_FLAGS = ("--config", "--cache-dir", "--rc", "--daemon", "--allow-root",
                 "--log-file", "--password-command", "--user-agent", "--ask-password")
# Only mount-tuning flags are accepted. rclone has flags that run programs
# (--sftp-ssh), open listeners (--metrics-addr) or redirect the remote
# (--sftp-host), and the service user can write this setting.
ALLOWED_FLAGS = ("--bwlimit", "--bwlimit-file", "--transfers", "--checkers", "--tpslimit",
                 "--tpslimit-burst", "--timeout", "--contimeout", "--retries",
                 "--low-level-retries", "--attr-timeout", "--poll-interval", "--no-modtime",
                 "--no-checksum", "--no-seek", "--read-only", "--async-read", "--use-mmap",
                 "--max-read-ahead", "--multi-thread-streams", "--multi-thread-cutoff",
                 "--sftp-concurrency", "--sftp-chunk-size", "--sftp-idle-timeout",
                 "--sftp-set-modtime", "--sftp-disable-concurrent-reads",
                 "--sftp-disable-concurrent-writes", "--sftp-use-fstat")
FLAG_TOKEN_RE = re.compile(r"^(--?[A-Za-z0-9][A-Za-z0-9-]*(=[A-Za-z0-9._:/,+@%-]*)?"
                           r"|[A-Za-z0-9._:/,+@%-]+)$")
SIZE_RE = re.compile(r"^\d+(\.\d+)?[KMGT]$")
DURATION_RE = re.compile(r"^\d+[smhdwMy]$")


class SettingsError(ValueError):
    pass


GB = 1024 * MB


def mem_total() -> int | None:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def _size_str(n: int) -> str:
    mb = max(1, n // MB)
    return f"{mb // 1024}G" if mb % 1024 == 0 else f"{mb}M"


def _nearest_pow2_mb(n: float, lo: int, hi: int) -> int:
    """Clamp to [lo, hi] bytes and snap to the nearest power-of-two MB."""
    mb = max(lo, min(hi, n)) / MB
    return int(2 ** round(math.log2(max(mb, 1)))) * MB


def recommend_settings(cache_dir: str, mem: int | None = None, cpus: int | None = None,
                       disk: tuple[int, int] | None = None, cached: int | None = None) -> dict:
    """Settings that suit this server's disk, RAM and CPU.

    disk is (total, free) bytes for the cache disk; cached is what the cache
    already holds (it counts as usable, since rclone can reuse it).
    """
    if disk is None:
        du = shutil.disk_usage(cache_dir)
        disk = (du.total, du.free)
    if cached is None:
        cached = dir_usage(cache_dir) or 0
    mem = mem or mem_total() or 4 * GB
    cpus = cpus or os.cpu_count() or 2
    total, free = disk

    # Keep 10% of the disk free, between 5 and 20 GB, for the OS, Plex and transcodes.
    floor = round(max(5 * GB, min(20 * GB, total * 0.10)) / GB) * GB
    cache = max(5 * GB, int((free + cached - floor) * 0.60) // GB * GB)
    # About 1/64 of RAM per stream: ~128M on 8 GB, ~512M on 32 GB.
    buffer = _nearest_pow2_mb(mem / 64, 32 * MB, 512 * MB)
    # Read ahead up to 1/16 of the cache, so a few streams can't fill it.
    read_ahead = _nearest_pow2_mb(cache / 16, 256 * MB, 4 * GB)
    max_age = "72h" if cache < 50 * GB else "7d" if cache < 200 * GB else "14d"
    return {
        "mount": {
            "CACHE_PERCENT": "60",
            "CACHE_MAX_SIZE": _size_str(cache),
            "CACHE_MIN_FREE": _size_str(floor),
            "CACHE_MAX_AGE": max_age,
            "READ_AHEAD": _size_str(read_ahead),
            "BUFFER_SIZE": _size_str(buffer),
        },
        "prefetch": {
            # Each upcoming episode can be several GB; keep them within the cache.
            "next_episodes": "1" if cache < 30 * GB else "2" if cache < 80 * GB else "3",
            "workers": "1" if cpus <= 2 else "2",
            "min_free_gb": str(floor // GB),
        },
        "basis": (f"{_gb(total)} disk with {_gb(free)} free, {_gb(mem)} RAM, "
                  f"{cpus} CPU cores"),
    }


def validate_prefetch(form: dict) -> dict:
    out = {}
    for key, label, kind, lo, hi, _help in PREFETCH_FIELDS:
        if kind == "bool":
            out[key] = "true" if form.get(key) in ("on", "true", "1") else "false"
            continue
        raw = (form.get(key) or "").strip()
        if not raw.isdigit() or not lo <= int(raw) <= hi:
            raise SettingsError(f"{label} must be a whole number from {lo} to {hi}.")
        out[key] = raw
    return out


def validate_flags(raw: str) -> str:
    tokens = raw.split()
    for t in tokens:
        if not FLAG_TOKEN_RE.match(t):
            raise SettingsError(f"Extra rclone flags: can't use {t!r}. Use plain flags "
                                "like --bwlimit 80M.")
        name = t.split("=", 1)[0]
        if t.startswith("-") and (name.startswith(BLOCKED_FLAGS)
                                  or not (name.startswith("--vfs-") or name in ALLOWED_FLAGS)):
            raise SettingsError(f"Extra rclone flags: {name} can't be set here.")
    if tokens and not tokens[0].startswith("-"):
        raise SettingsError("Extra rclone flags must start with a flag such as --bwlimit.")
    return " ".join(tokens)


def validate_mount(form: dict) -> dict:
    out = {}
    for key, label, kind, _help in MOUNT_FIELDS + RCLONE_FIELDS:
        if kind == "flags":
            out[key] = validate_flags(form.get(key) or "")
            continue
        raw = (form.get(key) or "").strip() or RCLONE_DEFAULTS.get(key, "")
        raw = raw.upper() if kind == "size" else raw
        if kind == "percent":
            if raw and (not raw.isdigit() or not 1 <= int(raw) <= 100):
                raise SettingsError(f"{label} must be from 1 to 100, or blank.")
        elif kind == "size" and not SIZE_RE.match(raw):
            if key == "CACHE_MAX_SIZE" and not raw and form.get("CACHE_PERCENT", "").strip():
                pass
            else:
                raise SettingsError(f"{label} must be a size like 512M or 20G.")
        elif kind == "duration" and not DURATION_RE.match(raw):
            raise SettingsError(f"{label} must be a duration like 72h, 7d or 2w.")
        out[key] = raw
    return out


def size_from_percent(cache_dir: str, percent: int, min_free: int) -> str:
    """Same rule as plex-cache-resize: % of (free + already cached - floor)."""
    free = shutil.disk_usage(cache_dir).free
    usable = free + (dir_usage(cache_dir, max_age=0) or 0) - min_free
    return f"{max(5, int(usable * percent / 100 / 1024 / MB))}G"


def update_ini(path: str, values: dict) -> None:
    """Set keys in the [plex] section, keeping comments and layout."""
    with open(path) as f:
        lines = f.read().splitlines()
    section, seen = None, set()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*\[([^]]+)\]", line)
        if m:
            section = m.group(1)
            continue
        m = re.match(r"^\s*([A-Za-z_]+)\s*=", line)
        if section == "plex" and m and m.group(1) in values:
            lines[i] = f"{m.group(1)} = {values[m.group(1)]}"
            seen.add(m.group(1))
    missing = [k for k in values if k not in seen]
    if missing:
        at = next((i for i, l in enumerate(lines) if l.strip() == "[plex]"), None)
        new = [f"{k} = {values[k]}" for k in missing]
        if at is None:
            lines = ["[plex]"] + new + lines
        else:
            lines[at + 1:at + 1] = new
    _write_in_place(path, "\n".join(lines) + "\n")


def env_quote(value: str) -> str:
    # The file is read by systemd and sourced by bash; unquoted spaces would
    # make bash run the rest as a command. Values never contain " $ ` or \.
    return f'"{value}"' if re.search(r"\s", value) else value


def update_env(path: str, values: dict) -> None:
    """Set KEY=value lines in an env file; a blank value removes the key."""
    with open(path) as f:
        lines = f.read().splitlines()
    out, seen = [], set()
    for line in lines:
        m = re.match(r"^([A-Z_]+)=", line)
        if m and m.group(1) in values:
            seen.add(m.group(1))
            if values[m.group(1)] == "":
                continue
            line = f"{m.group(1)}={env_quote(values[m.group(1)])}"
        out.append(line)
    out += [f"{k}={env_quote(v)}" for k, v in values.items() if k not in seen and v != ""]
    _write_in_place(path, "\n".join(out) + "\n")


def _write_in_place(path: str, text: str) -> None:
    # In place rather than rename: the service user owns these files but not
    # /etc/plex-precache itself.
    with open(path, "r+") as f:
        f.write(text)
        f.truncate()
        f.flush()
        os.fsync(f.fileno())


def reload_config(cfg: Config) -> None:
    fresh = Config(cfg.path)
    cfg.__dict__.update(fresh.__dict__)


def save_config(cfg: Config, values: dict) -> None:
    """Write [plex] settings and load them; if they don't load, put the file back."""
    with open(cfg.path) as f:
        before = f.read()
    try:
        update_ini(cfg.path, values)
        reload_config(cfg)
    except (configparser.Error, ValueError, SystemExit) as err:
        _write_in_place(cfg.path, before)
        raise SettingsError(f"{cfg.path} couldn't be loaded with those settings, so nothing "
                            f"was changed: {err}")


def systemctl_restart(unit: str) -> bool:
    """Needs the sudo rule install.sh adds; never prompts for a password."""
    try:
        return subprocess.run(["sudo", "-n", "systemctl", "restart", unit],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def restart_mount_or_revert(backups: dict) -> str:
    """Restart the mount; if it won't come up, restore the files and restart again.

    backups maps each changed file to its previous contents. Returns "ok",
    "reverted" or "no-restart" (no sudo rule).
    """
    try:
        res = subprocess.run(["sudo", "-n", "systemctl", "restart", "plex-cache-mount"],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return "no-restart"
    if res.returncode == 0:
        return "ok"
    if res.stderr.lstrip().startswith("sudo"):
        return "no-restart"
    log.warning("plex-cache-mount failed to start with the new settings; putting back the old ones")
    for path, text in backups.items():
        _write_in_place(path, text)
    systemctl_restart("plex-cache-mount")
    return "reverted"


SFTP_SECTION = "plexcache-sftp"  # the remote install.sh --sftp writes
CONF_DIR = "/etc/plex-precache"
STATE_DIR = "/var/lib/plex-precache"  # the service user can create files here
HOST_RE = re.compile(r"^([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?|[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*)$")
USER_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}$")
# Safe both in rclone and when root scripts source the env file.
REMOTE_PATH_RE = re.compile(r"^/[A-Za-z0-9 ._/@%+,:~-]*$")


def sftp_settings(cfg: Config) -> dict | None:
    """The SFTP connection, when it's the one install.sh --sftp set up."""
    env = read_env_file(cfg.mount_env) if cfg.mount_env else {}
    remote, conf = env.get("REMOTE", ""), env.get("RCLONE_CONFIG", "")
    if not remote.startswith(SFTP_SECTION + ":") or not conf:
        return None
    cp = configparser.RawConfigParser()
    try:
        cp.read(conf)
    except configparser.Error:
        return None
    if not cp.has_section(SFTP_SECTION):
        return None
    sec = cp[SFTP_SECTION]
    return {"host": sec.get("host", ""), "user": sec.get("user", ""),
            "port": sec.get("port", "22"), "path": remote.split(":", 1)[1],
            "mountpoint": env.get("MOUNTPOINT", ""), "conf": conf,
            "key_file": sec.get("key_file", ""), "parser": cp}


def check_mountpoint(new: str, current: str) -> None:
    if new == current:
        return
    if not new.startswith("/") or not REMOTE_PATH_RE.match(new) or new.rstrip("/") == "":
        raise SettingsError("Mount at must be a full folder path such as /data.")
    if not os.path.isdir(new):
        raise SettingsError(f"{new} doesn't exist. Create it first: sudo mkdir {new} && "
                            f"sudo chown $(whoami): {new}")
    if os.path.ismount(new) or os.listdir(new):
        raise SettingsError(f"{new} isn't empty or already has something mounted on it.")
    if not os.access(new, os.W_OK):
        raise SettingsError(f"Plex-Cache can't mount on {new}; give its user ownership: "
                            f"sudo chown <user>: {new}")


def validate_connection(form: dict, cur: dict) -> dict:
    v = {k: (form.get(k) or "").strip() for k in ("host", "user", "port", "path", "mountpoint")}
    if not HOST_RE.match(v["host"]):
        raise SettingsError("Server must be a hostname or IP address.")
    if not USER_RE.match(v["user"]):
        raise SettingsError("User must be a plain user name.")
    if not v["port"].isdigit() or not 1 <= int(v["port"]) <= 65535:
        raise SettingsError("Port must be a number from 1 to 65535.")
    if not REMOTE_PATH_RE.match(v["path"]):
        raise SettingsError("Folder on the server must be a full path such as /home/me/data.")
    v["mountpoint"] = v["mountpoint"].rstrip("/") or "/"
    check_mountpoint(v["mountpoint"], cur["mountpoint"])
    key = (form.get("key") or "").replace("\r\n", "\n").strip()
    if key and not (key.startswith("-----BEGIN") and "PRIVATE KEY-----" in key):
        raise SettingsError("The SSH key must be a private key, starting with -----BEGIN.")
    v["key"] = key + "\n" if key else ""
    return v


def known_hosts_name(host: str, port: str) -> str:
    return host if int(port) == 22 else f"[{host}]:{int(port)}"


def known_hosts_has(path: str, host: str, port: str) -> bool:
    name = known_hosts_name(host, port)
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if len(parts) > 2 and name in parts[0].split(","):
                    return True
    except OSError:
        return False
    try:  # hashed entries
        return subprocess.run(["ssh-keygen", "-F", name, "-f", path], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class UnknownHostError(SettingsError):
    """The server's host key hasn't been confirmed; `keys` is what it presented."""

    def __init__(self, msg: str, keys: dict):
        super().__init__(msg)
        self.keys = keys  # fingerprint -> key type


def scan_host_keys(host: str, port: str) -> dict:
    """The server's current host keys, as {fingerprint: known_hosts line}."""
    try:
        out = subprocess.run(["ssh-keyscan", "-T", "10", "-p", str(int(port)), host],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired) as err:
        raise SettingsError(f"Couldn't read {host}'s host key: {err}.")
    keys = {}
    for line in out.splitlines():
        parts = line.split()
        if line.startswith("#") or len(parts) < 3:
            continue
        try:
            digest = hashlib.sha256(base64.b64decode(parts[2], validate=True)).digest()
        except ValueError:
            continue
        fp = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
        keys[fp] = f"{known_hosts_name(host, port)} {parts[1]} {parts[2]}"
    if not keys:
        raise SettingsError(f"Couldn't connect to {host} on port {port} to read its host key.")
    return keys


def confirmed_host_keys(cur: dict, v: dict, trusted: str) -> tuple[str, list[str]]:
    """(known_hosts file, lines to add to it) for a server whose identity is confirmed.

    Raises UnknownHostError unless the server is in a known_hosts file already, or
    every key it presents now is one the person confirmed (`trusted`, fingerprints
    separated by commas).
    """
    ours = os.path.join(STATE_DIR, "known_hosts")
    for path in (cur["parser"][SFTP_SECTION].get("known_hosts_file"),
                 os.path.join(CONF_DIR, "known_hosts"), ours):
        if path and known_hosts_has(path, v["host"], v["port"]):
            return path, []
    keys = scan_host_keys(v["host"], v["port"])
    if not set(keys) <= set(trusted.split(",")):
        raise UnknownHostError(
            f"{v['host']} hasn't been confirmed as your media server yet. Check its "
            "fingerprints under Connection, tick the box if they match, and try again. "
            "Nothing was changed.", {fp: line.split()[1] for fp, line in keys.items()})
    return ours, list(keys.values())


def connection_conf(cur: dict, v: dict, key_file: str, known_hosts: str) -> str:
    """rclone.conf text for the new settings."""
    cp = configparser.RawConfigParser()
    cp.read_dict({s: dict(cur["parser"][s]) for s in cur["parser"].sections()})
    sec = cp[SFTP_SECTION]
    sec["host"], sec["user"], sec["port"], sec["key_file"] = v["host"], v["user"], v["port"], key_file
    sec["known_hosts_file"] = known_hosts
    out = io.StringIO()
    cp.write(out)
    return out.getvalue()


def rclone_bin() -> str:
    return shutil.which("rclone") or "/usr/bin/rclone"


def test_connection(cur: dict, v: dict, known_hosts: str, new_hosts: list[str]
                    ) -> tuple[bool, str]:
    """List the remote folder with the new settings without touching the live ones."""
    remote = f"{SFTP_SECTION}:{v['path']}"
    with tempfile.TemporaryDirectory(prefix="plexcache-test-") as tmp:
        key_file = cur["key_file"]
        if v["key"]:
            key_file = os.path.join(tmp, "key")
            with open(os.open(key_file, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
                f.write(v["key"])
        if new_hosts:  # confirmed just now; only saved with the settings
            known_hosts = os.path.join(tmp, "known_hosts")
            with open(known_hosts, "w") as f:
                f.write("\n".join(new_hosts) + "\n")
        text = connection_conf(cur, v, key_file, known_hosts)
        conf = os.path.join(tmp, "rclone.conf")
        with open(os.open(conf, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(text)
        try:
            res = subprocess.run([rclone_bin(), "--config", conf, "lsf", "--max-depth", "1",
                                  "--contimeout", "15s", "--timeout", "30s", "--retries", "1",
                                  "--low-level-retries", "1", remote],
                                 capture_output=True, text=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as err:
            return False, f"Couldn't connect to {v['host']}: {err}."
    if res.returncode != 0:
        lines = [l for l in res.stderr.splitlines() if l.strip()]
        why = re.sub(r"^\S+ \S+ (ERROR|NOTICE|Failed)\s*:\s*", "", lines[-1] if lines else "")
        return False, f"Couldn't connect to {v['host']}: {why[:300] or 'rclone failed'}."
    n = len([l for l in res.stdout.splitlines() if l.strip()])
    return True, f"Connected to {v['host']}: {n} item(s) in {v['path']}."


def apply_connection(cfg: Config, form: dict) -> str:
    cur = sftp_settings(cfg)
    if not cur:
        raise SettingsError("The connection wasn't set up by Plex-Cache, so it can't be "
                            "changed here. Run install.sh --sftp to set it up.")
    v = validate_connection(form, cur)
    known_hosts, new_hosts = confirmed_host_keys(cur, v, form.get("trust") or "")
    ok, msg = test_connection(cur, v, known_hosts, new_hosts)
    if not ok:
        raise SettingsError(msg + (" Nothing was changed." if form.get("do") != "test" else ""))
    if form.get("do") == "test":
        return msg
    key_file = cur["key_file"]
    if v["key"] and os.path.dirname(key_file) != CONF_DIR:
        raise SettingsError("A new key can only be saved when the key lives in "
                            f"{CONF_DIR}. Re-run install.sh --sftp with --ssh-key instead.")
    backups = {}
    for path in [cur["conf"], cfg.mount_env] + ([key_file] if v["key"] else []):
        with open(path) as f:
            backups[path] = f.read()
    if new_hosts:
        with open(known_hosts, "a") as f:
            f.write("\n".join(new_hosts) + "\n")
    if v["key"]:
        _write_in_place(key_file, v["key"])
    _write_in_place(cur["conf"], connection_conf(cur, v, key_file, known_hosts))
    update_env(cfg.mount_env, {"REMOTE": f"{SFTP_SECTION}:{v['path']}",
                               "MOUNTPOINT": v["mountpoint"]})
    result = restart_mount_or_revert(backups)
    if result == "reverted":
        raise SettingsError("The connection test passed, but the mount wouldn't start with "
                            "the new settings, so the previous ones were put back. See: "
                            "journalctl -u plex-cache-mount")
    if v["mountpoint"] != cur["mountpoint"] and result == "ok":
        try:  # rclone normally unmounts the old folder itself when it stops
            subprocess.run(["fusermount", "-uz", cur["mountpoint"]], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
        msg += (f" Media is now at {v['mountpoint']}; point your Plex libraries there.")
    if result == "no-restart":
        return (msg + " Saved, but the mount couldn't be restarted from here. Run: "
                "sudo systemctl restart plex-cache-mount")
    return msg + " Saved and the mount restarted."


def apply_prefetch_settings(cfg: Config, pf: "Prefetcher", form: dict) -> str:
    values = validate_prefetch(form)
    save_config(cfg, values)
    pf.ensure_workers()
    return "Pre-cache settings saved and applied."


def apply_mount_settings(cfg: Config, form: dict) -> str:
    values = validate_mount(form)
    if values["CACHE_PERCENT"]:
        floor = parse_size(values["CACHE_MIN_FREE"]) or 0
        values["CACHE_MAX_SIZE"] = size_from_percent(cfg.cache_dir, int(values["CACHE_PERCENT"]),
                                                     floor)
    with open(cfg.mount_env) as f:
        before = f.read()
    update_env(cfg.mount_env, values)
    # The prefetcher's pre-cache floor follows the mount's.
    floor_gb = max(0, round((parse_size(values["CACHE_MIN_FREE"]) or 0) / 1024 / MB))
    try:
        save_config(cfg, {"min_free_gb": str(floor_gb)})
    except SettingsError:
        _write_in_place(cfg.mount_env, before)
        raise
    if form.get("restart") == "now":
        result = restart_mount_or_revert({cfg.mount_env: before})
        if result == "ok":
            return f"Cache settings saved (size {values['CACHE_MAX_SIZE']}) and the mount restarted."
        if result == "reverted":
            raise SettingsError("The mount wouldn't start with those settings, so the previous "
                                "ones were put back. Check the extra rclone flags.")
        return ("Cache settings saved, but the mount couldn't be restarted from here. "
                "Run: sudo systemctl restart plex-cache-mount")
    return (f"Cache settings saved (size {values['CACHE_MAX_SIZE']}). They apply the next time "
            "the mount restarts.")


def apply_recommended(cfg: Config, pf: "Prefetcher", form: dict) -> str:
    rec = recommend_settings(cfg.cache_dir)
    pre = {key: str(getattr_current(cfg, key)) for key, *_ in PREFETCH_FIELDS}
    pre.update({k: v for k, v in rec["prefetch"].items() if k in pre})
    apply_prefetch_settings(cfg, pf, pre)
    if read_env_file(cfg.mount_env):
        current = read_env_file(cfg.mount_env)
        return apply_mount_settings(cfg, {**current, **rec["mount"],
                                          "restart": form.get("restart", "")}
                                    ).replace("Cache settings", "Recommended settings")
    save_config(cfg, {"min_free_gb": rec["prefetch"]["min_free_gb"]})
    return "Recommended settings saved and applied."


def getattr_current(cfg: Config, key: str):
    """A [plex] setting's current value, in the units the config file uses."""
    return {
        "next_episodes": cfg.next_episodes, "next_episode_head_mb": cfg.next_episode_head // MB,
        "on_deck": "true" if cfg.on_deck else "", "on_deck_limit": cfg.on_deck_limit,
        "on_deck_head_mb": cfg.on_deck_head // MB, "workers": cfg.workers,
        "partial_min_mb": cfg.partial_min // MB,
        "poll_interval": int(cfg.poll_interval), "remember_hours": int(cfg.remember / 3600),
        "stop_after_minutes": int(cfg.stop_after / 60),
        "taper_mb_s": int(cfg.taper / MB),
    }[key]


UPDATE_REPO = "https://github.com/Maffewem/Plex-Cache"
INSTALL_DIR = "/opt/plex-precache"


# Browser tab icon (same picture as assets/plexcache.svg).
FAVICON = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%231f2228'/%3E%3Cpath d='M14 18l18 14-18 14z' fill='%23e5a00d'/%3E%3Crect x='36' y='18' width='14' height='6' rx='2' fill='%23e5a00d' opacity='.55'/%3E%3Crect x='36' y='29' width='14' height='6' rx='2' fill='%23e5a00d' opacity='.8'/%3E%3Crect x='36' y='40' width='14' height='6' rx='2' fill='%23e5a00d'/%3E%3C/svg%3E"


def installed_version() -> str:
    try:
        with open(os.path.join(INSTALL_DIR, "VERSION")) as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def last_update_note() -> str:
    try:
        with open(os.path.join(INSTALL_DIR, "last-update")) as f:
            return f.read().strip()
    except OSError:
        return ""


def version_label(version: str = __version__, released: str = __released__) -> str:
    """'1.1.0 (10 Oct 2026)'."""
    try:
        day = time.strftime("%-d %b %Y", time.strptime(released, "%Y-%m-%d"))
    except ValueError:
        return version
    return f"{version} ({day})"


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def latest_release() -> str | None:
    """The newest released version (highest vX.Y.Z tag); None if there are none yet."""
    try:
        res = subprocess.run(["git", "ls-remote", "--tags", "--refs", UPDATE_REPO, "v*"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        res = None
    if res is None or res.returncode != 0:
        raise SettingsError("Couldn't reach GitHub to check for updates.")
    found = re.findall(r"refs/tags/v(\d+\.\d+\.\d+)$", res.stdout, re.M)
    return max(found, key=version_tuple) if found else None


def check_for_update() -> str:
    latest = latest_release()
    if latest is None:
        return f"No releases have been published yet; you have {version_label()}."
    if version_tuple(latest) < version_tuple(__version__):
        return (f"You're on {version_label()}, which is newer than the latest release "
                f"({latest}). Nothing to update.")
    if version_tuple(latest) == version_tuple(__version__):
        return f"You're on the latest version, {version_label()}."
    return (f"Version {latest} is available; you have {version_label()}. "
            "Use Update now to install it.")


def start_update() -> str:
    try:
        ok = subprocess.run(["sudo", "-n", "systemctl", "start", "--no-block",
                             "plex-cache-update"], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        raise SettingsError("Couldn't start the update from here. Run: sudo plex-cache-update")
    return ("Updating in the background. This page will say Reconnecting for a few seconds "
            "while Plex-Cache restarts; reload it afterwards to see the new version.")


SWITCH_SCRIPT = "/usr/local/sbin/plex-cache-switch"
DISABLED_MARK = "# disabled by Plex-Cache: "


def media_mount(cfg: Config, mounts_text: str | None = None) -> dict:
    """What the media folder is mounted with, and which switch makes sense."""
    if mounts_text is None:
        try:
            with open("/proc/mounts") as f:
                mounts_text = f.read()
        except OSError:
            mounts_text = ""
    env = read_env_file(cfg.mount_env) if cfg.mount_env else {}
    where = (env.get("MOUNTPOINT") or "").rstrip("/")
    mnt, fstype, _ = mount_info(where, mounts_text) if where else ("", "", "")
    if mnt != where:
        fstype = ""  # nothing mounted there; maybe the SSHFS mount is somewhere else
        sshfs = [_unescape_mount(l.split()[1]) for l in mounts_text.splitlines()
                 if len(l.split()) > 2 and l.split()[2] == "fuse.sshfs"]
        if len(sshfs) == 1:
            where, fstype = sshfs[0], "fuse.sshfs"
    try:
        with open("/etc/fstab") as f:
            undo = any(l.startswith(DISABLED_MARK) for l in f)
    except OSError:
        undo = False
    try:
        with open(os.path.join(INSTALL_DIR, "last-switch")) as f:
            note = f.read().strip()
    except OSError:
        note = ""
    return {"where": where, "fstype": fstype, "undo": undo or fstype == "fuse.rclone",
            "note": note}


def switch_check() -> str:
    """Run the switch's read-only test (sudo rule allows exactly this)."""
    try:
        res = subprocess.run(["sudo", "-n", SWITCH_SCRIPT, "--check"], capture_output=True,
                             text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise SettingsError("The test took too long; the server may be unreachable.")
    except OSError:
        res = None
    if res is None or res.stderr.lstrip().startswith("sudo"):
        raise SettingsError("Couldn't run the test from here. Run: sudo plex-cache-switch --check")
    lines = [l for l in (res.stdout + "\n" + res.stderr).splitlines() if l.strip()]
    if res.returncode != 0:
        raise SettingsError(lines[-1] if lines else "The test failed.")
    return lines[-1] if lines else "Test passed."


def start_switch() -> str:
    try:
        ok = subprocess.run(["sudo", "-n", "systemctl", "start", "--no-block", "plex-cache-switch"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    if not ok:
        raise SettingsError("Couldn't start it from here. Run: sudo plex-cache-switch")
    return ("Switching to the cached mount. Plex pauses for a moment. Reload this page in a "
            "minute to see how it went.")


def set_auto_update(cfg: Config, form: dict) -> str:
    on = form.get("auto_update") in ("on", "true", "1")
    save_config(cfg, {"auto_update": "true" if on else "false"})
    return ("Automatic updates on: new versions install around 04:30 each night."
            if on else "Automatic updates off.")


def warm_path(cfg: Config, pf: "Prefetcher", rel: str) -> str:
    """Queue a file or folder under the mount for pre-caching."""
    root = read_env_file(cfg.mount_env).get("MOUNTPOINT") or ""
    if not root:
        raise SettingsError("Pre-caching a folder needs the cached mount set up.")
    target = os.path.realpath(os.path.join(root, rel.strip().lstrip("/")))
    if os.path.commonpath([target, os.path.realpath(root)]) != os.path.realpath(root):
        raise SettingsError("That path is outside the media folder.")
    if not os.path.exists(target):
        raise SettingsError("Nothing found at that path.")
    files = [target] if os.path.isfile(target) else list(itertools.islice(
        (os.path.join(d, n) for d, _s, ns in os.walk(target) for n in sorted(ns)), 500))
    # More than the cache holds would only push out what was just downloaded.
    return queue_files(cfg, pf, files, rel or "/")


def vfs_root(cfg: Config) -> tuple[str, str] | None:
    """(rclone's cache folder for the media, its vfsMeta twin), if there is one."""
    env = read_env_file(cfg.mount_env) if cfg.mount_env else {}
    name, _, root = (env.get("REMOTE") or "").partition(":")
    cache = env.get("CACHE_DIR") or cfg.cache_dir
    if not name or not cache:
        return None
    base = os.path.join(cache, "vfs", name)
    for sub in (root.strip("/"), ""):
        cand = os.path.normpath(os.path.join(base, sub))
        if os.path.isdir(cand):
            meta = os.path.join(cache, "vfsMeta", os.path.relpath(cand, os.path.join(cache, "vfs")))
            return cand, meta
    return None


_contents_cache: dict = {}


def cache_contents(cfg: Config, max_age: float = 30) -> dict | None:
    """Files in rclone's cache with what's actually stored of each, newest use first."""
    found = vfs_root(cfg)
    mountpoint = read_env_file(cfg.mount_env).get("MOUNTPOINT") if cfg.mount_env else None
    if not found or not mountpoint:
        return None
    root, meta_root = found
    hit = _contents_cache.get(root)
    if hit and time.time() - hit["at"] < max_age:
        return hit
    files = []
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            data = os.path.join(dirpath, name)
            try:
                st = os.lstat(data)
            except OSError:
                continue
            stored = st.st_blocks * 512
            if not stored or not stat.S_ISREG(st.st_mode):
                continue
            rel = os.path.relpath(data, root)
            meta = os.path.join(meta_root, rel)
            used = st.st_mtime
            try:
                used = max(used, os.stat(meta).st_mtime)
            except OSError:
                meta = ""
            files.append({"path": os.path.join(mountpoint, rel), "data": data, "meta": meta,
                          "stored": min(stored, st.st_size) if st.st_size else stored,
                          "size": st.st_size, "used": used})
    files.sort(key=lambda f: -f["used"])
    out = {"at": time.time(), "root": root, "files": files}
    _contents_cache.clear()
    _contents_cache[root] = out
    return out


def can_restart_mount() -> bool:
    """Whether the sudo rule for restarting the mount is in place, without using it."""
    try:
        return subprocess.run(["sudo", "-n", "-l", "systemctl", "restart", "plex-cache-mount"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def queue_removal(cfg: Config, pf: "Prefetcher", paths: list[str]) -> str:
    """Mark cached files for removal; they go as soon as nothing is playing."""
    contents = cache_contents(cfg, max_age=0) or {"files": []}
    known = {f["path"] for f in contents["files"]}
    paths = [p for p in dict.fromkeys(paths) if p in known]
    if not paths:
        raise SettingsError("Those files aren't in the cache any more.")
    if not can_restart_mount():
        raise SettingsError("Removing needs the mount to restart, and this server doesn't allow "
                            "that from the page. Re-run install.sh to add the permission.")
    for p in paths:
        pf.cancel(p)
    with pf.cv:
        for p in paths:  # watching it again later should cache it again
            pf.dismissed.pop(p, None)
        pf.removals = list(dict.fromkeys(pf.removals + paths))
    done = process_removals(cfg, pf)
    what = f"{len(paths)} file(s)"
    if done:
        return done
    return (f"{what} will be removed when nothing is playing. Removing restarts the mount for "
            "a few seconds, so it waits so as not to interrupt anyone.")


def process_removals(cfg: Config, pf: "Prefetcher") -> str | None:
    """Delete files marked for removal, then restart the mount so rclone forgets them.

    rclone has no way to drop one file from its cache while running: it keeps a
    note of what's cached in memory, and would read a deleted file back as
    zeros. Restarting makes it re-read the cache folder. So this only runs while
    nothing is playing.
    """
    with pf.cv:
        todo = list(pf.removals)
    if not todo or pf.sessions or pf.skipped:
        return None
    contents = cache_contents(cfg, max_age=0) or {"files": []}
    by_path = {f["path"]: f for f in contents["files"]}
    was_paused = pf.hold.is_set()
    pf.hold.set()
    freed, n = 0, 0
    try:
        for p in todo:
            f = by_path.get(p)
            if not f:
                continue
            for name in (f["data"], f["meta"]):
                try:
                    if name:
                        os.remove(name)
                except FileNotFoundError:
                    pass
                except OSError as e:
                    log.warning("could not remove %s from the cache: %s", name, e)
            freed += f["stored"]
            n += 1
            with pf.cv:
                pf.done.pop(p, None)
                pf.heads.pop(p, None)
                pf.tails.pop(p, None)
        restarted = systemctl_restart("plex-cache-mount")
    finally:
        if not was_paused:
            pf.hold.clear()
        with pf.cv:
            pf.removals = [p for p in pf.removals if p not in todo]
            pf.cv.notify_all()
        _contents_cache.clear()
        _usage_cache.clear()
    log.info("removed %d file(s), %s, from the cache%s", n, _gb(freed),
             "" if restarted else "; the mount didn't restart")
    if not restarted:
        return (f"Removed {n} file(s) ({_gb(freed)}), but the mount didn't restart. Restart it "
                "now (Settings, Cache) so rclone forgets them.")
    return f"Removed {n} file(s) from the cache, freeing {_gb(freed)}."


def queue_files(cfg: Config, pf: "Prefetcher", files: list[str], what: str) -> str:
    """Queue files for pre-caching, stopping before the cache would overflow.

    The first file that doesn't fit has its start cached, if enough of it fits.
    """
    queued = 0
    for i, f in enumerate(files):
        with pf.cv:
            known = f in pf.done or f in pf.active
        plan = None if known else pf.plan_read(f, 0, None)
        if not known and plan is None:
            left = len(files) - i
            if not queued:
                raise SettingsError(f"There isn't room in the cache for {os.path.basename(f)}, so "
                                    "nothing was queued.")
            return (f"Queued {queued} file(s) from {what} for pre-caching. The other {left} "
                    "won't fit in the cache alongside them.")
        if not pf.submit(f, prio=PRIO_MANUAL):
            continue
        queued += 1
        if plan and plan[1]:
            left = len(files) - i - 1
            part = (f"Only the first {_gb(plan[0])} of {os.path.basename(f)} "
                    f"({_gb(_size_or_zero(f))}) fits, so that's cached now and the rest "
                    "downloads as it plays.")
            if queued == 1 and not left:
                return part
            return (f"Queued {queued} file(s) from {what} for pre-caching. {part}"
                    + (f" The other {left} won't fit." if left else ""))
    if not queued:
        return "Nothing to queue: those files are already cached, or can't be."
    return f"Queued {queued} file(s) from {what} for pre-caching."


def _hm(ms: str | None) -> str:
    mins = int(_num(ms) / 60000)
    return f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins}m" if mins else ""


def search_library(plex: Plex, query: str) -> list[dict]:
    """Films and shows in Plex matching `query`, for "Pre-cache now"."""
    query = query.strip()[:100]
    if len(query) < 2:
        return []
    root = plex.get("/hubs/search?" + urllib.parse.urlencode({"query": query, "limit": 8}))
    out = []
    for hub in root.findall("./Hub"):
        if hub.get("type") not in ("movie", "show"):
            continue
        for el in hub:
            key = el.get("ratingKey") or ""
            if not key.isdigit():
                continue
            if el.get("type") == "show":
                seasons = int(_num(el.get("childCount")))
                info = " · ".join(x for x in (
                    "TV", el.get("year"), f"{seasons} season{'s' * (seasons != 1)}" if seasons else "",
                    f"{el.get('leafCount')} episodes" if el.get("leafCount") else "") if x)
            else:
                info = " · ".join(x for x in ("Film", el.get("year"), _hm(el.get("duration"))) if x)
            thumb = el.get("thumb") or ""
            out.append({"key": key, "type": el.get("type"), "title": el.get("title") or "Untitled",
                        "info": info, "thumb": thumb if THUMB_RE.match(thumb) else ""})
    return out[:10]


def _library_files(cfg: Config, plex: Plex, key: str) -> tuple[str, list[tuple[ET.Element, ET.Element, int]]]:
    """(title, [(item, its container, size)]) for a film or every episode of a show."""
    if not key.isdigit():
        raise SettingsError("That isn't a Plex library item.")
    root = plex.get(f"/library/metadata/{key}")
    item = root.find("./*[@ratingKey]")
    if item is None:
        raise SettingsError("Plex didn't find that item.")
    if item.get("type") == "show":
        root = plex.get(f"/library/metadata/{key}/allLeaves")
        items = root.findall("./Video")
    elif item.get("type") in ("movie", "episode"):
        items = [item]
    else:
        raise SettingsError("Only films and TV shows can be pre-cached from search.")
    out = []
    for v in items:
        part = played_part(v)
        if part is not None and part.get("file"):
            out.append((v, root, int(_num(part.get("size")))))
    return item.get("title") or "Untitled", out


def cache_room(cfg: Config, pf: "Prefetcher") -> int | None:
    """Roughly how much more the cache can take, allowing for queued downloads."""
    free = None
    if cfg.cache_dir and os.path.isdir(cfg.cache_dir):
        free = shutil.disk_usage(cfg.cache_dir).free - cfg.min_free
    cap = parse_size(read_env_file(cfg.mount_env).get("CACHE_MAX_SIZE")) if cfg.mount_env else None
    if cap:
        used = dir_usage(cfg.cache_dir) or 0 if cfg.cache_dir else 0
        free = min(free, cap - used) if free is not None else cap - used
    return None if free is None else max(0, free - pf.pending_bytes())


def _pick(items: list, choice: str) -> list:
    if choice == "next":
        unwatched = [x for x in items if not _num(x[0].get("viewCount"))]
        return unwatched[:3]
    if choice.startswith("season:"):
        return [x for x in items if x[0].get("parentIndex") == choice.split(":", 1)[1]]
    return items


def library_options(cfg: Config, pf: "Prefetcher", plex: Plex, key: str) -> dict:
    """What can be pre-cached for one search result, with sizes."""
    title, items = _library_files(cfg, plex, key)
    with pf.cv:
        done = set(pf.done)

    def summary(picked: list) -> dict:
        eps = [f"S{x[0].get('parentIndex')} E{x[0].get('index')}" for x in picked
               if x[0].get("type") == "episode"]
        return {"count": len(picked), "size": _gb(sum(x[2] for x in picked)),
                "bytes": sum(x[2] for x in picked), "label": ", ".join(eps[:4])
                + (f" and {len(eps) - 4} more" if len(eps) > 4 else "")}
    choices = []
    if len(items) > 1 or (items and items[0][0].get("type") == "episode"):
        nxt = _pick(items, "next")
        if nxt:
            choices.append({"value": "next", "name": f"Next {len(nxt)} unwatched", **summary(nxt)})
        seasons = sorted({x[0].get("parentIndex") for x in items if x[0].get("parentIndex")},
                         key=lambda n: int(_num(n)))
        for n in seasons:
            choices.append({"value": f"season:{n}", "name": "Specials" if n == "0" else f"Season {n}",
                            **summary(_pick(items, f"season:{n}"))})
        choices.append({"value": "all", "name": "Whole show", **summary(items)})
    else:
        choices.append({"value": "all", "name": "Whole film", **summary(items)})
    cached = sum(1 for x in items if cfg.local_path(played_part(x[0]).get("file")) in done)
    room = cache_room(cfg, pf)
    return {"title": title, "choices": choices, "cached": cached,
            "room": _gb(room) if room is not None else None, "room_bytes": room,
            "partial_min": cfg.partial_min}


def precache_library(cfg: Config, pf: "Prefetcher", plex: Plex, key: str, choice: str) -> str:
    if not (choice in ("next", "all") or re.fullmatch(r"season:\d{1,4}", choice)):
        raise SettingsError("Pick what to pre-cache.")
    title, items = _library_files(cfg, plex, key)
    picked = _pick(items, choice)
    if not picked:
        raise SettingsError(f"Nothing to pre-cache for {title}.")
    files = []
    for v, root, _size in picked:
        path = cfg.local_path(played_part(v).get("file"))
        pf.remember(path, meta_from_xml(v, root))
        files.append(path)
    return queue_files(cfg, pf, files, title)


_posters: "collections.OrderedDict[str, bytes]" = collections.OrderedDict()
_posters_lock = threading.Lock()


def poster(plex: Plex, thumb: str) -> bytes | None:
    """A small poster from Plex, passed through so the Plex token stays on the server."""
    if not THUMB_RE.match(thumb or ""):
        return None
    with _posters_lock:
        if thumb in _posters:
            _posters.move_to_end(thumb)
            return _posters[thumb]
    q = urllib.parse.urlencode({"width": 120, "height": 180, "minSize": 1, "upscale": 1,
                                "url": thumb})
    data = plex.get_bytes("/photo/:/transcode?" + q, limit=512 * 1024)
    if not data.startswith((b"\xff\xd8", b"\x89PNG")):
        return None
    with _posters_lock:
        _posters[thumb] = data
        while len(_posters) > 300:
            _posters.popitem(last=False)
    return data


def render_settings(cfg: Config, token: str, msg: str | None, ok: bool,
                    prefill: dict | None = None) -> str:
    e = html.escape
    env = read_env_file(cfg.mount_env) if cfg.mount_env else {}
    has_mount = bool(env)

    try:
        rec = recommend_settings(cfg.cache_dir) if cfg.cache_dir and os.path.isdir(
            cfg.cache_dir) else None
    except OSError:
        rec = None
    rec_all = {**rec["mount"], **rec["prefetch"]} if rec else {}

    def row(label: str, field: str, help_: str, key: str = "") -> str:
        hint = f"<div class=muted>{e(help_)}</div>" if help_ else ""
        if key in rec_all and key != "CACHE_PERCENT":
            hint += f"<div class=rec>Recommended for this server: {e(rec_all[key])}</div>"
        return f"<label class=field><span>{e(label)}</span>{field}{hint}</label>"

    current = {key: getattr_current(cfg, key) for key, *_ in PREFETCH_FIELDS}
    pre = ""
    for key, label, kind, lo, hi, help_ in PREFETCH_FIELDS:
        if kind == "bool":
            field = (f"<input type=checkbox name={key}"
                     f"{' checked' if current[key] else ''}>")
        else:
            field = (f"<input type=number name={key} min={lo} max={hi} required "
                     f"value='{current[key]}'>")
        pre += row(label, field, help_, key)
    mount = ""
    if has_mount:
        for key, label, kind, help_ in MOUNT_FIELDS:
            field = (f"<input name={key} value='{e(env.get(key, ''))}' "
                     f"{'inputmode=numeric ' if kind == 'percent' else ''}"
                     f"autocomplete=off spellcheck=false>")
            mount += row(label, field, help_, key)
        mount += "<h4>Advanced rclone settings</h4>"
        for key, label, kind, help_ in RCLONE_FIELDS:
            value = env.get(key) or RCLONE_DEFAULTS.get(key, "")
            field = (f"<input name={key} value='{e(value)}' "
                     f"autocomplete=off spellcheck=false>")
            mount += row(label, field, help_, key)
    # Shown where you are rather than at the top, so saving doesn't lose your place.
    banner = (f"<div id=toast class='notice toast {'good' if ok else 'bad'}' role=status>"
              f"<span>{e(msg)}</span><button type=button aria-label=Close "
              f"onclick=\"this.parentNode.remove()\">&times;</button></div>" if msg else "")
    hidden = f"<input type=hidden name=token value='{token}'>"
    mount_form = f"""
<div class=panel id=s-mount><h3>Cache</h3>
<p class=muted>{e(env.get("REMOTE") or "")}{" mounted at " + e(env["MOUNTPOINT"]) if env.get("MOUNTPOINT") else ""}{", cache in " + e(env["CACHE_DIR"]) if env.get("CACHE_DIR") else ""}.</p>
<form method=post action=settings/mount>{hidden}{mount}
<label class=check><input type=checkbox name=restart value=now checked>
Restart the mount now so changes apply (anything playing pauses for a few seconds)</label>
<button class=pri>Save cache settings</button></form>
<form method=post action=restart-mount class=inline>{hidden}
<button>Restart mount only</button></form></div>""" if has_mount else ""
    conn_form = ""
    sftp = sftp_settings(cfg) if has_mount else None
    if sftp:
        vals = {**sftp, **(prefill or {})}

        def inp(name: str, label: str, help_: str, extra: str = "") -> str:
            return row(label, f"<input name={name} value='{e(str(vals.get(name, '')))}' "
                       f"autocomplete=off spellcheck=false {extra}>", help_)
        trust = ""
        if vals.get("hostkeys"):
            fps = "".join(f"<br><code>{e(fp)}</code> {e(kind)}"
                          for fp, kind in vals["hostkeys"].items())
            trust = f"""<div class=field><span>Is this your media server?</span>
{e(str(vals.get("host", "")))} identifies itself with:{fps}
<div class=muted>To check, run this on the media server and compare:
<code>for k in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf $k; done</code></div>
<label class=check><input type=checkbox name=trust value='{e(",".join(vals["hostkeys"]))}'{" checked" if vals.get("trusted") else ""}>
They match; trust this server</label></div>"""
        conn_form = f"""
<form method=post action=settings/connection class=panel id=s-conn>{hidden}
<h3>Connection to your media server</h3>
{inp("host", "Server", "Hostname or IP address of the server holding your media.")}
{inp("user", "User", "")}
{inp("port", "SSH port", "", "inputmode=numeric")}
{inp("path", "Folder on the server", "Full path, e.g. /home/me/data.")}
{inp("mountpoint", "Mount at", "Where the media appears on this box. Your Plex libraries "
     "point here, so only change it if you'll update them too.")}
{row("New SSH private key", "<textarea name=key rows=3 placeholder='Leave blank to keep the current key' spellcheck=false></textarea>",
     "Only needed if the server's key changed. Paste it again when saving after a test.")}
{trust}
<button name=do value=test>Test connection</button>
<button class=pri name=do value=save>Test and save</button>
<p class=muted>Saving tests the connection first and changes nothing if it fails. It then
restarts the mount, so anything playing pauses for a few seconds; if the mount won't start,
the previous settings are put back.</p></form>"""
    elif has_mount and env.get("REMOTE"):
        conn_form = f"""<div class=panel id=s-conn><h3>Connection to your media server</h3>
<p>rclone remote <code>{e(env["REMOTE"])}</code>, mounted at <code>{e(env.get("MOUNTPOINT", ""))}</code>.</p>
<p class=muted>This remote was set up outside Plex-Cache, so it's changed with
<code>rclone config</code>. To manage an SFTP connection here, run
<code>sudo ./install.sh --sftp user@host:/path --ssh-key KEY</code>.</p></div>"""
    switch_form = ""
    mm = media_mount(cfg) if has_mount else None
    note_html = (f"<p class=muted>Last switch: {e(mm['note'])}</p>" if mm and mm["note"] else "")
    if mm and mm["fstype"] == "fuse.sshfs":
        switch_form = f"""
<div class='panel badbox' id=s-switch><h3>Switch {e(mm["where"])} from SSHFS to the cached mount</h3>
<p>Your media is on SSHFS, which can't keep anything on local disk, so pre-caching is paused.
The switch reads the server, folder and SSH key from the SSHFS mount, checks rclone sees the
same folders, then swaps the mounts. Plex paths don't change. Plex pauses for a moment, and if
the new mount doesn't show your files, SSHFS is put back.</p>
<form method=post action=switch/check class=inline>{hidden}<button>Test first</button></form>
<form method=post action=switch/run class=inline>{hidden}<button class=pri>Switch now</button></form>
{note_html}</div>"""
    elif mm and mm["undo"] and mm["fstype"] != "fuse.rclone":
        # Only worth a panel when something is wrong; going back to SSHFS is
        # left to the command line (sudo plex-cache-switch --back).
        switch_form = f"""
<div class='panel badbox' id=s-switch><h3>Media mount</h3>
<p>{e(mm["where"])} should be the cached rclone mount, but it isn't running, so Plex sees no
media. Check <code>journalctl -u plex-cache-mount</code>.</p>{note_html}</div>"""
    warm_form = f"""
<div class=panel id=s-warm><h3>Pre-cache now</h3>
<p class=muted>Search your Plex library for a film or show.</p>
<input id=psearch type=search placeholder="Search Plex" autocomplete=off aria-label="Search your Plex library">
<div id=presults hidden></div>
<form method=post action=precache/library id=ppick hidden>{hidden}<input type=hidden name=key>
<div id=popts></div><button class=pri>Pre-cache</button></form>
<details class=adv><summary>Or type a folder</summary>
<form method=post action=warm>{hidden}
{row("Folder or file", "<input name=path placeholder='TV/Some Show/Season 1' autocomplete=off>",
     "Path inside " + (env.get("MOUNTPOINT") or "the media folder") + ". Up to 500 files are queued.")}
<button>Pre-cache folder</button></form></details></div>""" if has_mount else ""
    rec_form = f"""
<form method=post action=settings/recommended class='panel recbox' id=s-rec>{hidden}
<h3>Recommended settings</h3>
<p class=muted>Worked out from this server: {e(rec["basis"])}. Cache
{e(rec["mount"]["CACHE_MAX_SIZE"])} (60% of usable disk), keep {e(rec["mount"]["CACHE_MIN_FREE"])}
free, {e(rec["mount"]["BUFFER_SIZE"])} RAM and {e(rec["mount"]["READ_AHEAD"])} read-ahead per
stream, drop files after {e(rec["mount"]["CACHE_MAX_AGE"])} unwatched,
{e(rec["prefetch"]["next_episodes"])} upcoming episode(s), {e(rec["prefetch"]["workers"])}
download(s) at once.</p>
{'<label class=check><input type=checkbox name=restart value=now checked> Restart the mount now (anything playing pauses for a few seconds)</label>' if has_mount else ''}
<button class=pri>Use recommended settings</button></form>""" if rec else ""
    note = last_update_note()
    update_form = f"""
<div class=panel id=s-update><h3>Updates</h3>
<p>Version <b>{e(version_label())}</b>
<span class=muted>· build {e(installed_version())}</span>
{('<br><span class=muted>Last update: ' + e(note) + '</span>') if note else ''}</p>
<form method=post action=update/check class=inline>{hidden}<button>Check for updates</button></form>
<form method=post action=update/run class=inline>{hidden}<button class=pri>Update now</button></form>
<form method=post action=update/auto>{hidden}
<label class=check><input type=checkbox name=auto_update{' checked' if cfg.auto_update else ''}
onchange="this.form.submit()"> Install updates automatically each night</label>
<noscript><button>Save</button></noscript></form>
<p class=muted>Updates keep all your settings. Over SSH: <code>sudo plex-cache-update</code>.
<a href="{UPDATE_REPO}/blob/main/CHANGELOG.md" target=_blank rel=noopener>What's new</a></p></div>"""
    return f"""<section id=settings><h2>Settings</h2>{banner}{rec_form}
<form method=post action=settings/prefetch class=panel id=s-prefetch>{hidden}<h3>Pre-caching</h3>{pre}
<button class=pri>Save pre-cache settings</button>
<span class=muted>Applies immediately.</span></form>
{switch_form}{conn_form}{mount_form}{warm_form}{update_form}</section>"""


UI_CSS = r"""
.poster{width:56px;height:84px;border-radius:4px;flex:none;object-fit:cover;background:var(--line);box-shadow:0 1px 4px rgba(0,0,0,.3)}
.poster.sm{width:28px;height:42px;border-radius:3px}
.poster.tile{display:flex;align-items:center;justify-content:center;color:#fff;font-weight:700;font-size:16px;background:linear-gradient(160deg,hsl(var(--h) 45% 42%),hsl(calc(var(--h) + 40) 45% 26%))}
.poster.sm.tile{font-size:10px}
.scard{display:flex;gap:12px}.grow{flex:1;min-width:0}
.ttl-t{font-weight:600}.ttl-t small{display:block;color:var(--muted);font-size:12px;font-weight:400}
.stitle .ttl-t small{display:inline;font-size:inherit}.stitle .ttl-t small::before{content:" · "}
.ep{color:var(--muted);font-weight:500}
.t2 td{vertical-align:middle}.ttl{display:flex;gap:10px;align-items:center}
.ib{padding:4px 9px;font-size:12px;border-radius:6px}.ib.x{color:var(--bad)}
.actions{white-space:nowrap;text-align:right}
.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0}
.toolbar input{font:inherit;font-size:13px;padding:5px 8px;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;width:160px}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:6px;overflow:hidden}
.seg button{border:0;border-radius:0;padding:5px 10px;font-size:12px;background:none;color:var(--muted)}.seg button.on{background:var(--btn);color:var(--fg)}
details.healthline{margin:0;background:var(--card);border-left:4px solid var(--good);border-radius:6px;padding:10px 12px}
details.healthline summary{display:flex;align-items:center;gap:10px;cursor:pointer;list-style:none}
details.healthline summary::-webkit-details-marker{display:none}
.chev{color:var(--muted);font-size:13px}.chev::after{content:" \25BE"}details[open] .chev::after{content:" \25B4"}
details.healthline table{margin-top:8px}
.stack{display:flex;height:14px;border-radius:7px;overflow:hidden;background:var(--line);margin:8px 0 4px}
.stack i{display:block;height:100%;border-right:2px solid var(--bg)}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.legend span::before{content:"";display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;background:var(--c)}
.cgroup{border-bottom:1px solid var(--line);margin:0}.cgroup summary{list-style:none;cursor:pointer}
.cgroup summary::-webkit-details-marker{display:none}
.crow{display:flex;gap:10px;align-items:center;padding:6px 4px}
.crow small{display:block;color:var(--muted);font-size:12px}
.crow .num{width:72px;text-align:right}.crow .when{width:110px;color:var(--muted);font-size:13px}
.crow .actions{width:96px}
details.cgroup summary small::after{content:" \25B8"}details.cgroup[open] summary small::after{content:" \25BE"}
table.sub{margin:0 0 8px 38px;width:calc(100% - 38px);font-size:14px}
.tag{font-size:11px;font-weight:600;border:1px solid var(--line);color:var(--muted);border-radius:4px;padding:0 5px;margin-left:6px;white-space:nowrap}
.tag.play{border-color:var(--good);color:var(--good)}.tag.warn{border-color:var(--warn);color:var(--warn)}
.graph{position:relative}
.graph .cross{position:absolute;bottom:0;height:60px;width:1px;background:var(--fg);opacity:.5;pointer-events:none}
.graph .tip{position:absolute;top:-4px;transform:translateX(-50%);background:var(--fg);color:var(--bg);font-size:12px;font-weight:600;padding:2px 8px;border-radius:6px;white-space:nowrap;pointer-events:none;z-index:2}
.graph .tip span{opacity:.7;font-weight:500;margin-right:6px}
.graph .dotm{position:absolute;width:8px;height:8px;border-radius:50%;transform:translate(-50%,-50%);background:var(--bg);border:2px solid var(--fg);pointer-events:none}
#psearch{width:100%;max-width:520px;box-sizing:border-box;font:inherit;padding:8px 10px;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px}
#presults{max-width:520px;border:1px solid var(--line);border-radius:8px;margin-top:6px;overflow:hidden;background:var(--bg)}
#presults .res{display:flex;gap:10px;align-items:center;width:100%;text-align:left;border:0;border-bottom:1px solid var(--line);border-radius:0;background:none;padding:8px 10px;margin:0;font-weight:400}
#presults .res:last-child{border-bottom:0}#presults .res.sel{background:var(--card)}
#presults .res small{display:block;color:var(--muted);font-size:12px}#presults p{margin:8px 10px}
.picks{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
.chip{font-size:13px;font-weight:600;border:1px solid var(--line);border-radius:999px;padding:4px 12px;cursor:pointer;background:var(--bg)}
.chip input{position:absolute;opacity:0;pointer-events:none}
.chip:has(input:checked){border-color:var(--info);color:var(--info)}
.chip:has(input:focus-visible){outline:2px solid var(--accent)}
#settings details.adv{margin-top:12px}
@media (max-width:560px){.crow .when{display:none}.poster{width:44px;height:66px}}
"""

UI_JS = r"""
  // Graphs: hover, or touch, to read the time and value.
  function graphTip(ev) {
    var svg = ev.target.closest && ev.target.closest(".graph svg");
    if (!svg) return;
    var g = svg.parentNode, raw = (g.dataset.v || "").split("|"), top = +raw[0] || 1,
        vals = (raw[1] || "").split(","), pt = ev.touches ? ev.touches[0] : ev,
        r = svg.getBoundingClientRect(), x = Math.max(0, Math.min(1, (pt.clientX - r.left) / r.width)),
        v = vals[Math.min(vals.length - 1, Math.floor(x * vals.length))];
    function el(c) { var n = g.querySelector("." + c); if (!n) { n = document.createElement("div"); n.className = c; g.appendChild(n); } n.style.left = (x * 100) + "%"; return n; }
    var t = new Date((+g.dataset.end - (1 - x) * 86400) * 1000), now = new Date();
    var when = (t.getDate() !== now.getDate() ? "Yesterday " : "") + ("0" + t.getHours()).slice(-2) + ":" + ("0" + t.getMinutes()).slice(-2);
    var unit = g.dataset.unit, text = v === "" || v === undefined ? "no data" :
        unit === "streams" ? v + (v === "1" ? " stream" : " streams") : v + " " + unit;
    el("cross");
    var tip = el("tip"); tip.textContent = ""; var s = document.createElement("span"); s.textContent = when;
    tip.appendChild(s); tip.appendChild(document.createTextNode(text));
    var dot = el("dotm");
    dot.style.display = v === "" || v === undefined ? "none" : "";
    dot.style.top = (svg.offsetTop + (58 - (+v) / top * 54) / 60 * svg.clientHeight) + "px";
  }
  document.addEventListener("mousemove", graphTip);
  document.addEventListener("touchstart", graphTip, {passive: true});
  document.addEventListener("touchmove", graphTip, {passive: true});
  document.addEventListener("mouseout", function (ev) {
    var svg = ev.target.closest && ev.target.closest(".graph svg");
    if (svg && !svg.contains(ev.relatedTarget)) svg.parentNode.querySelectorAll(".tip,.cross,.dotm").forEach(function (n) { n.remove(); });
  });
  // In the cache: filter and sort.
  var clist = document.getElementById("clist"), cfilter = document.getElementById("cfilter");
  if (clist) {
    cfilter.addEventListener("input", function () {
      var q = cfilter.value.trim().toLowerCase();
      [].forEach.call(clist.children, function (n) { n.hidden = q && n.dataset.title.indexOf(q) < 0; });
    });
    var sortBy = function (key) {
      [].slice.call(clist.children).sort(function (a, b) {
        return key === "title" ? a.dataset.title.localeCompare(b.dataset.title) : b.dataset[key] - a.dataset[key];
      }).forEach(function (n) { clist.appendChild(n); });
      document.querySelectorAll(".seg [data-sort]").forEach(function (b) { b.classList.toggle("on", b.dataset.sort === key); });
      try { localStorage.setItem("plexcache-sort", key); } catch (e) {}
    };
    document.querySelectorAll(".seg [data-sort]").forEach(function (b) {
      b.addEventListener("click", function () { sortBy(b.dataset.sort); });
    });
    try { var saved = localStorage.getItem("plexcache-sort"); if (saved && saved !== "size") sortBy(saved); } catch (e) {}
  }
  document.querySelectorAll("form[action='cache/remove']").forEach(function (f) {
    f.addEventListener("click", function (ev) { ev.stopPropagation(); });  // not the row's fold
  });
  // Pre-cache by searching Plex.
  var box = document.getElementById("psearch");
  if (box) {
    var res = document.getElementById("presults"), pick = document.getElementById("ppick"),
        opts = document.getElementById("popts"), timer = null, seq = 0;
    var tile = function (thumb, title) {
      if (thumb) { var i = document.createElement("img"); i.className = "poster sm"; i.alt = ""; i.src = "poster?t=" + encodeURIComponent(thumb); return i; }
      var t = document.createElement("span"); t.className = "poster sm tile"; t.style.setProperty("--h", (title.length * 47) % 360);
      t.textContent = title.replace(/[^A-Za-z0-9 ]/g, "").split(" ").filter(Boolean).slice(0, 2).map(function (w) { return w[0]; }).join("").toUpperCase();
      return t;
    };
    var say = function (text) { res.hidden = false; res.textContent = ""; var p = document.createElement("p"); p.className = "muted"; p.textContent = text; res.appendChild(p); };
    var choose = function (item, btn) {
      res.querySelectorAll(".res").forEach(function (b) { b.classList.toggle("sel", b === btn); });
      fetch("search/item?k=" + encodeURIComponent(item.key), {cache: "no-store"}).then(function (r) { return r.json(); }).then(function (d) {
        if (d.error) { say(d.error); return; }
        opts.textContent = "";
        var h = document.createElement("b"); h.textContent = d.title + ": what to cache"; opts.appendChild(h);
        var chips = document.createElement("div"); chips.className = "picks"; opts.appendChild(chips);
        var line = document.createElement("p"); line.className = "muted"; opts.appendChild(line);
        var go = pick.querySelector("button");
        d.choices.forEach(function (c, n) {
          var l = document.createElement("label"); l.className = "chip";
          var r = document.createElement("input"); r.type = "radio"; r.name = "choice"; r.value = c.value; r.checked = n === 0;
          l.appendChild(r); l.appendChild(document.createTextNode(c.name)); chips.appendChild(l);
          var show = function () {
            var fits = d.room_bytes === null || c.bytes <= d.room_bytes;
            line.textContent = [c.label, c.count + (c.count === 1 ? " file" : " files"), "about " + c.size,
              d.room === null ? "" : fits ? "fits (" + d.room + " free in the cache)"
                : c.count === 1 && d.partial_min && d.room_bytes >= d.partial_min ? "more than the " + d.room + " free: that much of the start is cached now, the rest as it plays"
                : "more than the " + d.room + " free in the cache"].filter(Boolean).join(" · ");
            go.textContent = c.value === "all" && c.count === 1 ? "Pre-cache it" : "Pre-cache " + c.count + (c.count === 1 ? " file" : " files");
          };
          r.addEventListener("change", show); if (n === 0) show();
        });
        if (d.cached) { var k = document.createElement("p"); k.className = "muted"; k.textContent = d.cached + " already cached."; opts.appendChild(k); }
        pick.querySelector("[name=key]").value = item.key; pick.hidden = false;
      }).catch(function () { say("Couldn't get that from Plex."); });
    };
    var search = function () {
      var q = box.value.trim(), my = ++seq;
      if (q.length < 2) { res.hidden = true; return; }
      fetch("search?q=" + encodeURIComponent(q), {cache: "no-store"}).then(function (r) { return r.json(); }).then(function (d) {
        if (my !== seq) return;
        if (d.error) { say(d.error); return; }
        if (!d.results.length) { say("Nothing in your Plex library matches."); return; }
        res.hidden = false; res.textContent = "";
        d.results.forEach(function (item) {
          var b = document.createElement("button"); b.type = "button"; b.className = "res";
          b.appendChild(tile(item.thumb, item.title));
          var t = document.createElement("span"), name = document.createElement("b"), info = document.createElement("small");
          name.textContent = item.title; info.textContent = item.info; t.appendChild(name); t.appendChild(info); b.appendChild(t);
          b.addEventListener("click", function () { choose(item, b); });
          res.appendChild(b);
        });
      }).catch(function () { if (my === seq) say("Search didn't work. Is Plex running?"); });
    };
    box.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(search, 300); });
    box.addEventListener("keydown", function (ev) { if (ev.key === "Enter") { ev.preventDefault(); clearTimeout(timer); search(); } });
  }
"""


SETTINGS_CSS = """
#settings .panel{background:var(--card);border-radius:6px;padding:12px;margin:12px 0}
.tabs{display:flex;gap:4px;margin:14px 0 0;border-bottom:1px solid var(--line)}
.tabs a{padding:8px 14px;color:var(--muted);text-decoration:none;font-weight:600;
border-bottom:2px solid transparent;margin-bottom:-1px}
.tabs a.on{color:var(--fg);border-bottom-color:var(--info)}
#settings h3[role=button]{cursor:pointer;margin:0;user-select:none}
#settings h3[role=button]::before{content:"\\25BE";display:inline-block;width:1.2em;
font-size:12px;vertical-align:1px;
transition:transform .15s}
#settings .collapsed h3[role=button]::before{transform:rotate(-90deg)}
#settings .panel:not(.collapsed) h3[role=button]{margin-bottom:8px}
#settings .panel.collapsed>:not(h3){display:none}
#settings h3{font-size:15px;margin:0 0 8px}.field{display:block;margin:10px 0}
.field span{display:block;font-weight:600;font-size:14px;margin-bottom:3px}
#settings h4{font-size:14px;margin:16px 0 4px}
.field textarea{font:12px monospace;width:100%;max-width:520px;box-sizing:border-box;
background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:4px}
.field input:not([type=checkbox]){font:inherit;padding:5px 8px;width:100%;max-width:260px;
box-sizing:border-box;background:var(--bg);color:var(--fg);border:1px solid var(--line);
border-radius:4px}.check{display:block;margin:10px 0;font-size:14px}
#settings button{margin-top:6px}.rec{color:var(--info);font-size:13px}
.recbox{border-left:4px solid var(--info)}.badbox{border-left:4px solid var(--warn)}.inline{display:inline}
.notice{padding:8px 12px;border-radius:6px;color:#fff}
.toast{position:fixed;left:50%;bottom:16px;transform:translateX(-50%);z-index:10;
width:max-content;max-width:calc(100% - 32px);box-sizing:border-box;display:flex;gap:12px;
align-items:flex-start;box-shadow:0 4px 16px rgba(0,0,0,.3);transition:opacity .4s}
.toast button{background:none;border:0;color:#fff;font-size:18px;line-height:1;
cursor:pointer;margin:0!important;padding:0}.notice.good{background:var(--good)}
.notice.bad{background:var(--bad)}"""


# Where the page lands after each form, when JavaScript can't restore the scroll position.
PANEL_FOR_ACTION = {
    "settings/prefetch": "s-prefetch", "settings/mount": "s-mount", "restart-mount": "s-mount",
    "health/restart-mount": "status-health",
    "settings/connection": "s-conn", "settings/recommended": "s-rec", "warm": "s-warm",
    "precache/library": "s-warm", "job/cancel": "status-jobs", "job/first": "status-jobs",
    "jobs/pause": "status-jobs", "jobs/cancel-waiting": "status-jobs", "cache/remove": "status-cache",
    "switch/check": "s-switch", "switch/run": "s-switch",
    "update/check": "s-update", "update/run": "s-update", "update/auto": "s-update",
}


def start_status_server(cfg: Config, pf: Prefetcher) -> http.server.ThreadingHTTPServer | None:
    token = secrets.token_urlsafe(24)  # CSRF token for the settings forms
    # What each save said, by id, so the page that asked gets its own answer.
    messages: dict = {}
    msg_lock = threading.Lock()
    # One change to the settings files at a time, from whichever tab.
    change_lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 30  # a stalled client can't hold a thread forever

        def _send(self, body: bytes, ctype: str, status: int = 200,
                  cache: str = "no-store") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            # Not to be framed by another site (clickjacking on the Update/Switch buttons).
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            """nginx adds the key after its own login; other local users don't have it."""
            key = cfg.status_key
            if not key:
                return True
            got = self.headers.get("X-Plexcache-Key", "")
            if secrets.compare_digest(got.encode(), key.encode()):
                return True
            self._send(b"Forbidden", "text/plain", 403)
            return False

        def _json(self, obj: dict) -> None:
            self._send(json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            if not self._authorized():
                return
            url = urllib.parse.urlsplit(self.path)
            route, query = url.path.rstrip("/"), urllib.parse.parse_qs(url.query)
            arg = lambda k: (query.get(k) or [""])[-1]  # noqa: E731
            if route.endswith(("/poster", "/search", "/search/item")) or route in (
                    "poster", "search", "search/item"):
                if pf.plex is None:
                    self._send(b"Plex isn't connected", "text/plain", 404)
                    return
                try:
                    if route.endswith("poster"):
                        img = poster(pf.plex, arg("t"))
                        if not img:
                            self._send(b"No poster", "text/plain", 404)
                            return
                        self._send(img, "image/png" if img.startswith(b"\x89PNG") else "image/jpeg",
                                   cache="private, max-age=86400")
                    elif route.endswith("item"):
                        self._json(library_options(cfg, pf, pf.plex, arg("k")))
                    else:
                        self._json({"results": search_library(pf.plex, arg("q"))})
                except SettingsError as err:
                    self._json({"error": str(err)})
                except (OSError, ET.ParseError, http.client.HTTPException) as err:
                    log.info("web: Plex request failed: %s", err)
                    if route.endswith("poster"):
                        self._send(b"No poster", "text/plain", 404)
                    else:
                        self._json({"error": "Couldn't reach Plex. Is it running?"})
                return
            data = status_data(cfg, pf)
            if self.path.rstrip("/").endswith("/api/status"):
                data = dict(data, build=installed_version())
                self._send(json.dumps(data).encode(), "application/json")
                return
            note = {}
            m = re.search(r"[?&]saved=([A-Za-z0-9_-]+)", self.path)
            if m:
                with msg_lock:
                    note = messages.pop(m.group(1), {})
            msg, ok, prefill = note.get("text"), note.get("ok", True), note.get("conn")
            settings = render_settings(cfg, token, msg, ok, prefill) if cfg.path else ""
            page = render_status(data, settings, token if cfg.path else "", cache_contents(cfg))
            self._send(page.encode(), "text/html; charset=utf-8")

        def do_POST(self):
            if not self._authorized():
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > 64 * 1024:
                self._send(b"Bad request", "text/plain", 400 if length < 0 else 413)
                return
            form = {k: v[-1] for k, v in urllib.parse.parse_qs(
                self.rfile.read(length).decode("utf-8", "replace")).items()}
            if not secrets.compare_digest(form.get("token", ""), token):
                self._send(b"Stale or missing form token; reload the page.", "text/plain", 403)
                return
            action = self.path.split("?")[0].rstrip("/").rsplit("/", 2)[-2:]
            note: dict = {}
            changes = (action[0] == "settings" or action[-1] in ("auto", "restart-mount")
                       or action == ["cache", "remove"])
            locked = False
            try:
                if changes:
                    locked = change_lock.acquire(timeout=5)
                    if not locked:
                        raise SettingsError("Another change is still being applied, so this one "
                                            "wasn't saved. Try again in a minute.")
                if action == ["settings", "prefetch"]:
                    text = apply_prefetch_settings(cfg, pf, form)
                elif action == ["settings", "mount"]:
                    text = apply_mount_settings(cfg, form)
                elif action == ["settings", "connection"]:
                    # Keep what was typed (not the key) so a test can be followed by a save.
                    note["conn"] = {k: form.get(k, "") for k in
                                    ("host", "user", "port", "path", "mountpoint")}
                    if form.get("trust"):  # keep the box ticked from a test to a save
                        note["conn"].update(trusted=True, hostkeys={
                            fp: "" for fp in form["trust"].split(",")})
                    text = apply_connection(cfg, form)
                    if form.get("do") != "test":
                        note.pop("conn", None)
                elif action == ["settings", "recommended"]:
                    text = apply_recommended(cfg, pf, form)
                elif action == ["switch", "check"]:
                    text = switch_check()
                elif action == ["switch", "run"]:
                    text = start_switch()
                elif action == ["update", "check"]:
                    text = check_for_update()
                elif action == ["update", "run"]:
                    text = start_update()
                elif action == ["update", "auto"]:
                    text = set_auto_update(cfg, form)
                elif action[-1] == "restart-mount":
                    text = ("Mount restarted." if systemctl_restart("plex-cache-mount") else
                            "Couldn't restart the mount from here. "
                            "Run: sudo systemctl restart plex-cache-mount")
                elif action[-1] == "warm":
                    text = warm_path(cfg, pf, form.get("path", ""))
                elif action == ["precache", "library"]:
                    if pf.plex is None:
                        raise SettingsError("Plex isn't connected.")
                    text = precache_library(cfg, pf, pf.plex, form.get("key", ""),
                                            form.get("choice", ""))
                elif action == ["job", "cancel"]:
                    text = ("Cancelled." if pf.cancel(form.get("path", ""))
                            else "That download had already finished.")
                elif action == ["job", "first"]:
                    text = ("Moved to the front of the queue." if pf.do_first(form.get("path", ""))
                            else "That download has already started or finished.")
                elif action == ["jobs", "cancel-waiting"]:
                    text = f"Cancelled {pf.cancel_waiting()} waiting download(s)."
                elif action == ["jobs", "pause"]:
                    pf.set_paused(form.get("paused") == "1")
                    text = "Downloads paused." if pf.hold.is_set() else "Downloads resumed."
                elif action == ["cache", "remove"]:
                    text = queue_removal(cfg, pf, [p for p in form.get("paths", "").split("\n") if p])
                else:
                    self._send(b"Not found", "text/plain", 404)
                    return
                note.update(text=text, ok=not text.startswith("Couldn't")
                            and "couldn't" not in text)
                log.info("web: %s", text)
            except (SettingsError, OSError) as err:
                note.update(text=str(err), ok=False)
                if isinstance(err, UnknownHostError):
                    note["conn"].update(trusted=False, hostkeys=err.keys)
            finally:
                if locked:
                    change_lock.release()
            msg_id = secrets.token_urlsafe(8)
            with msg_lock:
                messages[msg_id] = note
                while len(messages) > 20:
                    del messages[next(iter(messages))]
            # Back to the page; relative so it works behind nginx's /plexcache/ prefix.
            depth = self.path.split("?")[0].strip("/").count("/")
            anchor = PANEL_FOR_ACTION.get("/".join(action), PANEL_FOR_ACTION.get(action[-1],
                                                                                  "settings"))
            self.send_response(303)
            self.send_header("Location", "../" * depth + "./?saved=" + msg_id + "#" + anchor)
            self.end_headers()

        def log_message(self, *_args):
            pass

    try:
        srv = http.server.ThreadingHTTPServer((cfg.status_bind, cfg.status_port), Handler)
    except OSError as e:
        log.warning("status page disabled: %s", e)
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("status page on http://%s:%d/", cfg.status_bind, cfg.status_port)
    return srv


def warm(cfg: Config, paths: list[str]) -> None:
    """One-shot: cache the given files, or every file under the given directories."""
    pf = Prefetcher(cfg)
    signal.signal(signal.SIGINT, pf.shutdown)
    for p in paths:
        if os.path.isdir(p):
            for dirpath, _dirs, files in os.walk(p):
                for name in sorted(files):
                    pf.submit(os.path.join(dirpath, name))
        else:
            pf.submit(p)
    threads = [threading.Thread(target=pf.worker, daemon=True) for _ in range(cfg.workers)]
    for t in threads:
        t.start()
    while not pf.stop.is_set():
        with pf.cv:
            if not pf.active:
                break
        time.sleep(0.5)
    pf.shutdown()
    for t in threads:
        t.join(timeout=5)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", default="/etc/plex-precache/config.ini")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--warm", nargs="+", metavar="PATH",
                    help="cache these files/directories now and exit")
    ap.add_argument("--version", action="version",
                    version=f"Plex-Cache {version_label()}")
    ap.add_argument("--recommend", metavar="CACHE_DIR",
                    help="print settings suited to this server as KEY=VALUE lines and exit")
    args = ap.parse_args(argv)
    if args.recommend:
        rec = recommend_settings(args.recommend)
        for k, v in {**rec["mount"], **rec["prefetch"]}.items():
            print(f"{k}={v}")
        return
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    # The default config path is optional; an explicit -c must exist.
    explicit = args.config != ap.get_default("config")
    cfg = Config(args.config if explicit or os.path.exists(args.config) else None)
    if args.warm:
        warm(cfg, args.warm)
    else:
        run_daemon(cfg)


if __name__ == "__main__":
    main(sys.argv[1:])
