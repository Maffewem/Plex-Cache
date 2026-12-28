import http.client
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import plex_precache as pp  # noqa: E402

# Tests read local temp files, which are not a caching mount.
pp.DEFAULTS["require_cache_mount"] = "false"

SESSIONS = """<MediaContainer size="2">
  <Video ratingKey="102" type="episode" grandparentRatingKey="100" grandparentTitle="Show"
         title="Ep 2" viewOffset="600000" duration="2400000">
    <Media bitrate="13333"><Part file="/data/tv/Show/S01E02.mkv" size="4000000000"/></Media>
    <Player state="playing"/>
    <Session id="abc" bandwidth="14000" location="lan"/>
  </Video>
  <Video ratingKey="7" type="movie" title="Film" viewOffset="0" duration="6000000">
    <Media><Part file="/data/movies/Film.mkv" size="20000000000"/></Media>
    <TranscodeSession speed="1.5" videoDecision="transcode" throttled="0"/>
  </Video>
</MediaContainer>"""

LEAVES = """<MediaContainer>
  <Video ratingKey="101"><Media><Part file="/data/tv/Show/S01E01.mkv"/></Media></Video>
  <Video ratingKey="102"><Media><Part file="/data/tv/Show/S01E02.mkv"/></Media></Video>
  <Video ratingKey="103"><Media><Part file="/data/tv/Show/S01E03.mkv"/></Media></Video>
  <Video ratingKey="104"><Media><Part file="/data/tv/Show/S01E04.mkv"/></Media></Video>
  <Video ratingKey="105"><Media><Part file="/data/tv/Show/S01E05.mkv"/></Media></Video>
</MediaContainer>"""


class ParseTests(unittest.TestCase):
    def test_sessions(self):
        s, _ = pp.parse_sessions(ET.fromstring(SESSIONS))
        self.assertEqual(len(s), 2)
        self.assertEqual(s[0]["file"], "/data/tv/Show/S01E02.mkv")
        self.assertEqual(s[0]["show_key"], "100")
        self.assertEqual(s[0]["state"], "playing")
        self.assertEqual(s[1]["type"], "movie")
        self.assertIsNone(s[1]["state"])

    def test_plex_delivery_rate(self):
        (direct, trans), _ = pp.parse_sessions(ET.fromstring(SESSIONS))
        self.assertEqual((direct["decision"], direct["send_kbps"]), ("direct play", 14000))
        self.assertEqual(pp.plex_rate_text(direct, 1_666_000),
                         "Plex: direct play, reading about 14 Mbps from the file, "
                         "sending 14 Mbps to the player.")
        self.assertEqual((trans["decision"], trans["transcode_speed"]), ("transcode", 1.5))
        # A 1.5x transcode of a 2 MB/s (16 Mbps) file reads 24 Mbps.
        self.assertEqual(pp.plex_rate_text(trans, 2_000_000),
                         "Plex: transcode at 1.5x, reading about 24 Mbps from the file.")

    def test_next_episodes(self):
        files = pp.next_episode_files(ET.fromstring(LEAVES), "102", 2)
        self.assertEqual(files, ["/data/tv/Show/S01E03.mkv", "/data/tv/Show/S01E04.mkv"])
        self.assertEqual(pp.next_episode_files(ET.fromstring(LEAVES), "105", 2), [])
        self.assertEqual(pp.next_episode_files(ET.fromstring(LEAVES), "999", 2), [])

    def test_byte_offset(self):
        self.assertEqual(pp.byte_offset(600000, 2400000, 4000), 1000)
        self.assertEqual(pp.byte_offset(0, 0, 4000), 0)
        self.assertEqual(pp.byte_offset(9999999, 100, 4000), 4000)


class ConfigTests(unittest.TestCase):
    def test_path_map_longest_prefix(self):
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as f:
            f.write("[plex]\nplex_token = abc\n[path_map]\n/data = /mnt/a\n/data/TV = /mnt/tv\n")
        try:
            cfg = pp.Config(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(cfg.plex_token, "abc")
        self.assertEqual(cfg.local_path("/data/TV/x.mkv"), "/mnt/tv/x.mkv")
        self.assertEqual(cfg.local_path("/data/movies/y.mkv"), "/mnt/a/movies/y.mkv")
        self.assertEqual(cfg.local_path("/other/z.mkv"), "/other/z.mkv")


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "f.bin")
        with open(self.path, "wb") as f:
            f.write(os.urandom(10_000))

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_from_offset_to_end(self):
        job = pp.Job(self.path, 2_500, None, 0)
        self.assertEqual(pp.read_through(job, 1_000, threading.Event()), 7_500)

    def test_read_head_only(self):
        job = pp.Job(self.path, 0, 3_000, 0)
        self.assertEqual(pp.read_through(job, 1_024, threading.Event()), 3_000)

    def test_partial_read_also_reads_the_index_at_the_end(self):
        job = pp.Job(self.path, 0, 3_000, 0)
        job.partial = True
        with mock.patch.object(pp, "INDEX_TAIL", 1_000):
            self.assertEqual(pp.read_through(job, 512, threading.Event()), 4_000)

    def test_read_waits_while_the_disk_is_at_its_floor(self):
        job = pp.Job(self.path, 0, None, 0)
        answers = iter([True, True, False])
        with mock.patch.object(pp, "SPACE_CHECK_S", 0):
            n = pp.read_through(job, 5_000, threading.Event(),
                                low_disk=lambda: next(answers, False))
        self.assertEqual(n, 10_000)
        self.assertFalse(job.waiting_space)

    def test_warm_directory_and_dedup(self):
        cfg = pp.Config(None)
        pf = pp.Prefetcher(cfg)
        pf.submit(self.path)
        pf.submit(self.path, start=5_000)  # same file: moves pointer, no second job
        self.assertEqual(len(pf.queue), 1)
        self.assertEqual(pf.queue[0][2].pos, 5_000)
        pp.warm(cfg, [self.tmp.name])  # completes without hanging
        pf.submit(os.path.join(self.tmp.name, "missing.mkv"))
        self.assertEqual(len(pf.queue), 1)

    def test_speculative_reads_respect_min_free(self):
        cfg = pp.Config(None)
        cfg.cache_dir = self.tmp.name
        free = pp.shutil.disk_usage(self.tmp.name).free
        cfg.min_free = free  # any read would dip below the floor
        pf = pp.Prefetcher(cfg)
        pf.submit(self.path, prio=pp.PRIO_NEXT)
        self.assertEqual(len(pf.queue), 0)
        pf.submit(self.path, prio=pp.PRIO_PLAYING)  # playing file is never skipped
        self.assertEqual(len(pf.queue), 1)
        cfg.min_free = 0
        self.assertTrue(pf.has_room(self.path, 0, None))


class StatusTests(unittest.TestCase):
    def test_status_page_renders_and_escapes(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = pp.Config(None)
            cfg.cache_dir = d
            cfg.mount_env = os.path.join(d, "env")
            with open(cfg.mount_env, "w") as f:
                f.write("CACHE_MAX_SIZE=16G\n# comment\nREMOTE=box:media\n")
            path = os.path.join(d, "<i>ep.mkv")
            with open(path, "wb") as f:
                f.write(b"x" * 1000)
            pf = pp.Prefetcher(cfg)
            pf.submit(path, start=500, prio=pp.PRIO_NEXT)
            pf.sessions = [{"title": "Show & Co", "state": "playing", "file": path}]
            data = pp.status_data(cfg, pf)
            self.assertEqual(data["cache"]["mount"]["CACHE_MAX_SIZE"], "16G")
            self.assertEqual(data["jobs"][0]["kind"], "next episode")
            self.assertEqual(data["jobs"][0]["state"], "queued")
            page = pp.render_status(data)
            self.assertIn("&lt;i&gt;ep", page)
            self.assertNotIn("<i>ep", page)
            self.assertIn("Show &amp; Co", page)
            self.assertIn("of 16G", page)
            self.assertIn("<link rel=icon href=\"data:image/svg+xml,", page)
            self.assertIn("id=theme", page)
            self.assertIn("data-build=", page)


def _stream(**kw):
    s = {"title": "Ep", "file": "/m/e.mkv", "path": "/m/e.mkv", "state": "playing",
         "size": 3600 * 1_000_000, "duration": 3600 * 1000,  # 1 MB/s video
         "view_offset": 600 * 1000, "seen_at": 1000.0}
    s.update(kw)
    return s


def _data(jobs=(), done=None, warned=()):
    return {"jobs": list(jobs), "done": done or {}, "warned": list(warned)}


def _job(pos, rate, state="reading"):
    return {"path": "/m/e.mkv", "pos": pos, "rate": rate, "state": state}


class HealthTests(unittest.TestCase):
    def health(self, s, d):
        return pp.stream_health(s, d, now=1000.0)

    def test_fully_cached_is_good(self):
        h = self.health(_stream(), _data(done={"/m/e.mkv": 1}))
        self.assertEqual(h["level"], pp.GOOD)
        self.assertAlmostEqual(h["ahead_s"], 3000)

    def test_well_ahead_and_fast_is_good(self):
        h = self.health(_stream(), _data([_job(1200 * 1_000_000, 3_000_000)]))
        self.assertEqual(h["level"], pp.GOOD)
        self.assertIn("10 min cached ahead", h["detail"])

    def test_slow_link_is_bad_with_time_left(self):
        h = self.health(_stream(), _data([_job(900 * 1_000_000, 500_000)]))
        self.assertEqual(h["level"], pp.BAD)
        self.assertIn("runs out in about 10 min", h["detail"])

    def test_overtaken_is_bad(self):
        h = self.health(_stream(), _data([_job(100 * 1_000_000, 3_000_000)]))
        self.assertEqual(h["level"], pp.BAD)

    def test_marginal_link_and_short_lead_are_warn(self):
        self.assertEqual(self.health(_stream(), _data([_job(900 * 1_000_000, 1_200_000)]))["level"],
                         pp.WARN)
        self.assertEqual(self.health(_stream(), _data([_job(610 * 1_000_000, 3_000_000)]))["level"],
                         pp.WARN)
        self.assertEqual(self.health(_stream(), _data([_job(0, 0, "queued")]))["level"], pp.WARN)

    def test_buffering_and_missing_file_are_bad(self):
        h = self.health(_stream(state="buffering"), _data(done={"/m/e.mkv": 1}))
        self.assertEqual(h["level"], pp.BAD)
        self.assertEqual(self.health(_stream(), _data(warned=["/m/e.mkv"]))["level"], pp.BAD)

    def test_system_checks(self):
        gb = 1024 ** 3
        d = {"poll_error": None, "last_poll": pp.time.time(), "poll_interval": 10,
             "sessions": [{}], "jobs": [], "recent": [],
             "streams": [{"bitrate": 2_500_000}],
             "mem_available": 300 * 1024 ** 2,
             "cache": {"disk": {"free": 5 * gb}, "min_free": 10 * gb, "used": 16 * gb,
                       "mount": {"CACHE_MAX_SIZE": "16G", "BUFFER_SIZE": "128M"}}}
        d["recent"] = [{"mb": 600, "secs": 600, "path": "x", "at": 0}]  # 1 MB/s
        levels = {c["title"]: c["level"] for c in pp.system_checks(d)}
        self.assertEqual(levels, {"Plex": pp.GOOD, "Disk space": pp.BAD,
                                  "Cache size": pp.WARN, "Memory": pp.BAD,
                                  "Link speed": pp.WARN})

    def test_parse_size(self):
        self.assertEqual(pp.parse_size("16G"), 16 * 1024 ** 3)
        self.assertEqual(pp.parse_size("128M"), 128 * 1024 ** 2)
        self.assertIsNone(pp.parse_size("lots"))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ini = os.path.join(self.tmp.name, "config.ini")
        self.env = os.path.join(self.tmp.name, "env")
        with open(self.ini, "w") as f:
            f.write("[plex]\n# keep me\nnext_episodes = 1\n[path_map]\n/a = /b\n")
        with open(self.env, "w") as f:
            f.write("# comment\nCACHE_MAX_SIZE=16G\nCACHE_PERCENT=60\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_update_ini_keeps_comments_and_sections(self):
        pp.update_ini(self.ini, {"next_episodes": "3", "workers": "2"})
        text = open(self.ini).read()
        self.assertIn("# keep me", text)
        self.assertIn("next_episodes = 3", text)
        cfg = pp.Config(self.ini)
        self.assertEqual((cfg.next_episodes, cfg.workers), (3, 2))
        self.assertEqual(cfg.local_path("/a/x"), "/b/x")

    def test_update_env_sets_and_removes(self):
        pp.update_env(self.env, {"CACHE_MAX_SIZE": "20G", "CACHE_PERCENT": "", "READ_AHEAD": "1G"})
        self.assertEqual(open(self.env).read(),
                         "# comment\nCACHE_MAX_SIZE=20G\nREAD_AHEAD=1G\n")

    def test_validation_rejects_bad_and_injected_values(self):
        good = {"next_episodes": "2", "next_episode_head_mb": "0", "on_deck_limit": "5",
                "on_deck_head_mb": "512", "workers": "2", "poll_interval": "10",
                "remember_hours": "12", "stop_after_minutes": "10", "taper_mb_s": "5",
                "partial_min_mb": "1024"}
        self.assertEqual(pp.validate_prefetch(good)["on_deck"], "false")
        with self.assertRaises(pp.SettingsError):
            pp.validate_prefetch(dict(good, workers="0"))
        mount = {"CACHE_MAX_SIZE": "20g", "CACHE_PERCENT": "", "CACHE_MIN_FREE": "10G",
                 "CACHE_MAX_AGE": "72h", "READ_AHEAD": "1G", "BUFFER_SIZE": "128M"}
        self.assertEqual(pp.validate_mount(mount)["CACHE_MAX_SIZE"], "20G")
        for bad in ({"CACHE_MAX_SIZE": "20G\nEVIL=1"}, {"CACHE_MAX_AGE": "3 days"},
                    {"CACHE_PERCENT": "150"}, {"CACHE_MAX_SIZE": ""}):
            with self.assertRaises(pp.SettingsError):
                pp.validate_mount(dict(mount, **bad))
        self.assertEqual(pp.validate_mount(dict(mount, CACHE_MAX_SIZE="", CACHE_PERCENT="50"))
                         ["CACHE_PERCENT"], "50")

    def test_worker_count_changes_live(self):
        cfg = pp.Config(None)
        cfg.workers = 3
        pf = pp.Prefetcher(cfg)
        pf.ensure_workers()
        self.assertEqual(pf.n_workers, 3)
        cfg.workers = 1
        pf.ensure_workers()
        for _ in range(40):
            if pf.n_workers == 1:
                break
            pp.time.sleep(0.05)
        self.assertEqual(pf.n_workers, 1)
        pf.shutdown()

    def test_warm_path_stays_inside_mount(self):
        media = os.path.join(self.tmp.name, "media", "Show")
        os.makedirs(media)
        open(os.path.join(media, "e1.mkv"), "wb").close()
        with open(self.env, "a") as f:
            f.write(f"MOUNTPOINT={os.path.dirname(media)}\n")
        cfg = pp.Config(None)
        cfg.mount_env, cfg.cache_dir = self.env, ""
        pf = pp.Prefetcher(cfg)
        self.assertIn("Queued 1", pp.warm_path(cfg, pf, "Show"))
        for bad in ("../", "/../../etc", "Show/../../.."):
            with self.assertRaises(pp.SettingsError):
                pp.warm_path(cfg, pf, bad)


MOUNTS = """/dev/sda1 / ext4 rw,relatime 0 0
user@1.2.3.4:/home/user/data /data fuse.sshfs rw,nosuid,user_id=0 0 0
box:media /mnt/remote fuse.rclone rw,nosuid,user_id=1000 0 0
srv:/x /mnt/my\\040nfs nfs4 rw,fsc,vers=4.2 0 0
srv:/y /mnt/nfsplain nfs4 rw,vers=4.2 0 0
"""


class MountTests(unittest.TestCase):
    def test_mount_detection(self):
        self.assertEqual(pp.mount_info("/data/Movies/x.mkv", MOUNTS)[:2], ("/data", "fuse.sshfs"))
        self.assertEqual(pp.mount_info("/database/x", MOUNTS)[:2], ("/", "ext4"))
        self.assertEqual(pp.mount_info("/mnt/my nfs/a.mkv", MOUNTS)[:2], ("/mnt/my nfs", "nfs4"))
        cached = {p: pp.caches_to_disk(*pp.mount_info(p, MOUNTS)[1:])
                  for p in ("/data/a", "/mnt/remote/a", "/mnt/my nfs/a", "/mnt/nfsplain/a", "/x")}
        self.assertEqual(cached, {"/data/a": False, "/mnt/remote/a": True, "/mnt/my nfs/a": True,
                                  "/mnt/nfsplain/a": False, "/x": False})

    def test_uncached_mount_blocks_prefetch_and_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.mkv")
            open(path, "wb").close()
            cfg = pp.Config(None)
            cfg.require_cache_mount = True
            pf = pp.Prefetcher(cfg)
            pf.submit(path)  # a temp dir is never an rclone mount
            self.assertEqual(len(pf.queue), 0)
            self.assertEqual(len(pf.blocked), 1)
        s = {"file": "/data/a.mkv", "path": "/data/a.mkv", "state": "playing"}
        d2 = {"jobs": [], "done": {}, "warned": [], "blocked": {"/data": "fuse.sshfs"}}
        h = pp.stream_health(s, d2)
        self.assertEqual(h["level"], pp.BAD)
        self.assertIn("can't cache", h["detail"])
        self.assertEqual(pp.stream_health(s, dict(d2, blocked={"/": "ext4"}))["level"], pp.GOOD)
        d2.update(poll_error=None, last_poll=0, sessions=[], recent=[], streams=[],
                  cache={"mount": {}})
        titles = [c["title"] for c in pp.system_checks(d2)]
        self.assertIn("Media mount", titles)


class StopAbandonedTests(unittest.TestCase):
    def test_closed_stream_stops_its_downloads_but_paused_keeps_them(self):
        with tempfile.TemporaryDirectory() as d:
            files = {}
            for name in ("ep1", "ep2", "film", "manual"):
                files[name] = os.path.join(d, name)
                with open(files[name], "wb") as f:
                    f.write(b"x" * 100)
            cfg = pp.Config(None)
            cfg.stop_after = 600
            pf = pp.Prefetcher(cfg)
            pf.submit(files["ep1"], owner=files["ep1"])
            pf.submit(files["ep2"], prio=pp.PRIO_NEXT, owner=files["ep1"])
            pf.submit(files["film"], owner=files["film"])
            pf.submit(files["manual"], prio=pp.PRIO_MANUAL)
            now = pp.time.time()
            pf.last_seen = {files["ep1"]: now - 700, files["film"]: now - 60}
            pf.stop_abandoned()
            self.assertEqual(sorted(os.path.basename(p) for p in pf.active),
                             ["film", "manual"])
            self.assertTrue(all(j.cancelled for _, _, j in pf.queue
                                if j.owner == files["ep1"]))
            # A cancelled read stops at once and isn't remembered as cached.
            job = pp.Job(files["ep1"], 0, None, 0)
            job.cancelled = True
            self.assertEqual(pp.read_through(job, 10, threading.Event()), 0)
            self.assertNotIn(files["ep1"], pf.done)
            cfg.stop_after = 0  # 0 = never stop
            pf.last_seen[files["film"]] = now - 99999
            pf.stop_abandoned()
            self.assertIn(files["film"], pf.active)

    def test_played_episode_reads_whole_file_after_head(self):
        with tempfile.TemporaryDirectory() as d:
            ep = os.path.join(d, "ep2")
            with open(ep, "wb") as f:
                f.write(b"x" * 100)
            pf = pp.Prefetcher(pp.Config(None))
            # Queued as the next episode (start only), then it starts playing.
            pf.submit(ep, end=10, prio=pp.PRIO_NEXT, owner="ep1")
            pf.submit(ep, start=0, owner=ep)
            job = pf.active[ep]
            self.assertIsNone(job.end)
            self.assertEqual((job.prio, job.owner), (pp.PRIO_PLAYING, ep))
            # Start already cached and remembered: playing it still reads it all.
            del pf.active[ep]
            pf.queue.clear()
            pf.heads[ep] = pp.time.time()
            pf.submit(ep, end=10, prio=pp.PRIO_NEXT)
            self.assertNotIn(ep, pf.active)
            pf.submit(ep, owner=ep)
            self.assertIsNone(pf.active[ep].end)

    def test_music_sessions_are_picked_up(self):
        root = pp.ET.fromstring(
            '<MediaContainer><Track ratingKey="7" type="track" title="Song" '
            'grandparentTitle="Band" duration="200000" viewOffset="1000">'
            '<Media><Part file="/m/Band/song.flac" size="30000000"/></Media>'
            '<Player state="playing"/></Track></MediaContainer>')
        s, _ = pp.parse_sessions(root)
        self.assertEqual([(x["file"], x["type"], x["title"]) for x in s],
                         [("/m/Band/song.flac", "track", "Band")])

    def test_unwatched_downloads_taper_off(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "film")
            with open(path, "wb") as f:
                f.write(b"x" * 4 * pp.MB)
            cfg = pp.Config(None)
            cfg.stop_after, cfg.taper, cfg.poll_interval = 600, 10 * pp.MB, 10
            pf = pp.Prefetcher(cfg)
            pf.submit(path, owner=path)
            job = pf.active[path]
            now = pp.time.time()
            pf.last_seen = {path: now}  # still on screen (or paused): full speed
            pf.stop_abandoned()
            self.assertEqual(job.limit, 0)
            pf.last_seen = {path: now - 60}  # closed a minute ago: 90% of 10 MB/s
            pf.stop_abandoned()
            self.assertAlmostEqual(job.limit / pp.MB, 9.0, places=1)
            pf.last_seen = {path: now - 540}  # nearly at the stop: 1 MB/s
            pf.stop_abandoned()
            self.assertAlmostEqual(job.limit / pp.MB, 1.0, places=1)
            pf.last_seen = {path: now}  # back on screen: full speed again
            pf.stop_abandoned()
            self.assertEqual(job.limit, 0)
            # The cap really slows reads: 4 MB at 8 MB/s takes about half a second.
            job.limit = 8 * pp.MB
            t0 = pp.time.monotonic()
            self.assertEqual(pp.read_through(job, pp.MB, threading.Event()), 4 * pp.MB)
            self.assertGreater(pp.time.monotonic() - t0, 0.4)


class RecommendTests(unittest.TestCase):
    def test_small_box(self):
        gb = 1024 ** 3
        rec = pp.recommend_settings("/", mem=int(7.75 * gb), cpus=4,
                                    disk=(int(67.66 * gb), int(38.12 * gb)), cached=0)
        self.assertEqual(rec["mount"], {"CACHE_PERCENT": "60", "CACHE_MAX_SIZE": "18G",
                                        "CACHE_MIN_FREE": "7G", "CACHE_MAX_AGE": "72h",
                                        "READ_AHEAD": "1G", "BUFFER_SIZE": "128M"})
        self.assertEqual(rec["prefetch"], {"next_episodes": "1", "workers": "2",
                                           "min_free_gb": "7"})

    def test_big_and_tiny_boxes_stay_in_bounds(self):
        gb = 1024 ** 3
        big = pp.recommend_settings("/", mem=64 * gb, cpus=16, disk=(4000 * gb, 3000 * gb),
                                    cached=0)["mount"]
        self.assertEqual((big["CACHE_MIN_FREE"], big["BUFFER_SIZE"], big["READ_AHEAD"],
                          big["CACHE_MAX_AGE"]), ("20G", "512M", "4G", "14d"))
        tiny = pp.recommend_settings("/", mem=1 * gb, cpus=1, disk=(10 * gb, 3 * gb),
                                     cached=0)
        self.assertEqual(tiny["mount"]["CACHE_MAX_SIZE"], "5G")
        self.assertEqual(tiny["mount"]["BUFFER_SIZE"], "32M")
        self.assertEqual(tiny["prefetch"]["workers"], "1")

    def test_settings_page_has_recommendations_and_updates(self):
        with tempfile.TemporaryDirectory() as d:
            ini = os.path.join(d, "config.ini")
            with open(ini, "w") as f:
                f.write("[plex]\nworkers = 2\n")
            cfg = pp.Config(ini)
            cfg.cache_dir, cfg.mount_env = d, os.path.join(d, "missing.env")
            page = pp.render_settings(cfg, "tok", None, True)
            self.assertIn("Use recommended settings", page)
            self.assertIn("Recommended for this server", page)
            self.assertIn("action=update/run", page)
            self.assertIn("Automatic updates on", pp.set_auto_update(cfg, {"auto_update": "on"}))
            self.assertTrue(pp.Config(ini).auto_update)


class RcloneSettingsTests(unittest.TestCase):
    """The connection and advanced rclone settings on the status page."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.mnt = os.path.join(d, "data")
        os.mkdir(self.mnt)
        self.key = os.path.join(d, "ssh_key")
        with open(self.key, "w") as f:
            f.write("old key\n")
        self.conf = os.path.join(d, "rclone.conf")
        with open(self.conf, "w") as f:
            f.write(f"[plexcache-sftp]\ntype = sftp\nhost = old.example\nuser = me\n"
                    f"port = 22\nkey_file = {self.key}\nshell_type = unix\n")
        self.env = os.path.join(d, "env")
        with open(self.env, "w") as f:
            f.write(f"REMOTE=plexcache-sftp:/home/me/data\nMOUNTPOINT={self.mnt}\n"
                    f"RCLONE_CONFIG={self.conf}\nEXTRA_ARGS=\"--vfs-read-chunk-streams 4\"\n")
        self.ini = os.path.join(d, "config.ini")
        with open(self.ini, "w") as f:
            f.write("[plex]\nworkers = 2\n")
        self.cfg = pp.Config(self.ini)
        self.cfg.mount_env, self.cfg.cache_dir = self.env, d
        # A stand-in rclone that records its config and fails for host "bad.example".
        bindir = os.path.join(d, "bin")
        os.mkdir(bindir)
        self.seen = os.path.join(d, "seen.conf")
        with open(os.path.join(bindir, "rclone"), "w") as f:
            f.write(f"#!/bin/sh\nconf=$2\ncp \"$conf\" {self.seen}\n"
                    "grep -q 'bad.example' \"$conf\" && { echo '2026/10/10 10:00:00 ERROR : "
                    "dial tcp: lookup bad.example: no such host' >&2; exit 1; }\n"
                    "printf 'Movies/\\nTV/\\n'\n")
        os.chmod(os.path.join(bindir, "rclone"), 0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = bindir + os.pathsep + self.old_path
        self.hosts = os.path.join(d, "known_hosts")
        with open(self.hosts, "w") as f:
            f.write("[new.example]:2222,[bad.example]:2222 ssh-ed25519 AAAA\n")
        self.state = os.path.join(d, "state")
        os.mkdir(self.state)
        for name, value in (("CONF_DIR", d), ("STATE_DIR", self.state)):
            patch = mock.patch.object(pp, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.restarts = []
        self.real_restart = pp.restart_mount_or_revert
        pp.restart_mount_or_revert = lambda backups: self.restarts.append(backups) or "ok"

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        pp.restart_mount_or_revert = self.real_restart
        self.tmp.cleanup()

    def form(self, **kw):
        return {"host": "new.example", "user": "me", "port": "2222", "path": "/srv/media",
                "mountpoint": self.mnt, "key": "", "do": "save", **kw}

    def test_page_shows_connection_and_advanced_fields(self):
        page = pp.render_settings(self.cfg, "tok", None, True)
        self.assertIn("action=settings/connection", page)
        self.assertIn("value='old.example'", page)
        self.assertIn("value='--vfs-read-chunk-streams 4'", page)

    def test_test_only_changes_nothing(self):
        before = open(self.conf).read(), open(self.env).read()
        msg = pp.apply_connection(self.cfg, self.form(do="test"))
        self.assertIn("2 item(s) in /srv/media", msg)
        self.assertIn("host = new.example", open(self.seen).read())
        self.assertEqual((open(self.conf).read(), open(self.env).read()), before)
        self.assertEqual(self.restarts, [])

    def test_failed_test_refuses_to_save(self):
        before = open(self.conf).read()
        with self.assertRaisesRegex(pp.SettingsError, "no such host.*Nothing was changed"):
            pp.apply_connection(self.cfg, self.form(host="bad.example"))
        self.assertEqual(open(self.conf).read(), before)

    def test_save_writes_conf_env_and_key_then_restarts(self):
        key = "-----BEGIN OPENSSH PRIVATE KEY-----\r\nabc\r\n-----END OPENSSH PRIVATE KEY-----"
        msg = pp.apply_connection(self.cfg, self.form(key=key))
        self.assertIn("Saved and the mount restarted", msg)
        conf = open(self.conf).read()
        self.assertIn("host = new.example", conf)
        self.assertIn("port = 2222", conf)
        self.assertIn(f"key_file = {self.key}", conf)
        self.assertIn("REMOTE=plexcache-sftp:/srv/media", open(self.env).read())
        self.assertEqual(open(self.key).read(), key.replace("\r\n", "\n") + "\n")
        # The restart got the old files to put back if the mount won't start.
        self.assertEqual(self.restarts[0][self.key], "old key\n")
        self.assertIn("old.example", self.restarts[0][self.conf])

    def test_unknown_server_must_be_confirmed(self):
        os.remove(self.hosts)
        keys = {"SHA256:aaa": "[new.example]:2222 ssh-ed25519 QUFB",
                "SHA256:bbb": "[new.example]:2222 ssh-rsa QkJC"}
        before = open(self.conf).read()
        with mock.patch.object(pp, "scan_host_keys", return_value=keys):
            for trust in ("", "SHA256:aaa", "SHA256:zzz"):  # every key must be confirmed
                with self.assertRaises(pp.UnknownHostError) as caught:
                    pp.apply_connection(self.cfg, self.form(trust=trust))
                self.assertEqual(caught.exception.keys,
                                 {"SHA256:aaa": "ssh-ed25519", "SHA256:bbb": "ssh-rsa"})
            self.assertFalse(os.path.exists(self.seen))  # rclone never ran
            self.assertEqual(open(self.conf).read(), before)
            trust = "SHA256:aaa,SHA256:bbb"
            pp.apply_connection(self.cfg, self.form(trust=trust, do="test"))
            ours = os.path.join(self.state, "known_hosts")
            self.assertFalse(os.path.exists(ours))
            self.assertIn("known_hosts_file = ", open(self.seen).read())
            pp.apply_connection(self.cfg, self.form(trust=trust))
        self.assertEqual(open(ours).read().splitlines(), list(keys.values()))
        self.assertIn(f"known_hosts_file = {ours}", open(self.conf).read())
        pp.apply_connection(self.cfg, self.form())  # known from now on

    def test_known_hosts_match_includes_the_port(self):
        self.assertTrue(pp.known_hosts_has(self.hosts, "new.example", "2222"))
        self.assertFalse(pp.known_hosts_has(self.hosts, "new.example", "22"))

    def test_page_asks_to_confirm_fingerprints(self):
        page = pp.render_settings(self.cfg, "t", "x", False,
                                  {"host": "h", "hostkeys": {"SHA256:<a>": "ssh-rsa"}})
        self.assertIn("name=trust value='SHA256:&lt;a&gt;'>", page)
        self.assertNotIn("name=trust", pp.render_settings(self.cfg, "t", None, True))

    def test_settings_that_do_not_load_are_put_back(self):
        before = open(self.ini).read()
        with self.assertRaisesRegex(pp.SettingsError, "nothing was changed"):
            pp.save_config(self.cfg, {"workers": "lots"})
        self.assertEqual(open(self.ini).read(), before)
        self.assertEqual(self.cfg.workers, 2)

    def test_warm_stops_when_the_cache_would_be_full(self):
        for i in range(4):
            with open(os.path.join(self.mnt, f"e{i}.mkv"), "wb") as f:
                f.truncate(400 * pp.MB)
        pp.update_env(self.env, {"CACHE_MAX_SIZE": "1G"})
        self.cfg.min_free = 0
        pf = pp.Prefetcher(self.cfg)
        self.assertRegex(pp.warm_path(self.cfg, pf, ""), "Queued 2 file.*other 2 won't fit")
        self.assertEqual(len(pf.active), 2)
        with self.assertRaisesRegex(pp.SettingsError, "isn't room"):
            pp.warm_path(self.cfg, pf, "e3.mkv")

    def test_free_space_check_counts_queued_downloads(self):
        paths = []
        for i in range(2):
            paths.append(os.path.join(self.mnt, f"e{i}.mkv"))
            with open(paths[-1], "wb") as f:
                f.truncate(400 * pp.MB)
        pf = pp.Prefetcher(self.cfg)
        self.cfg.min_free = 10 * pp.MB
        usage = mock.Mock(free=600 * pp.MB)
        with mock.patch.object(pp.shutil, "disk_usage", return_value=usage):
            self.assertTrue(pf.submit(paths[0], prio=pp.PRIO_NEXT))
            self.assertFalse(pf.submit(paths[1], prio=pp.PRIO_NEXT))

    def test_caches_the_start_of_a_file_too_big_for_the_cache(self):
        path = os.path.join(self.mnt, "film.mkv")
        with open(path, "wb") as f:
            f.truncate(4000 * pp.MB)
        self.cfg.min_free = 10 * pp.MB
        self.cfg.partial_min = 1024 * pp.MB
        pf = pp.Prefetcher(self.cfg)
        usage = mock.Mock(free=2510 * pp.MB)  # 2500 MB above the floor
        with mock.patch.object(pp.shutil, "disk_usage", return_value=usage):
            self.assertEqual(pf.plan_read(path, 0, None), (2480 * pp.MB, True))
            self.assertFalse(pf.has_room(path, 0, None))
            msg = pp.queue_files(self.cfg, pf, [path], "Film")
        self.assertIn("Only the first 2.4 GB of film.mkv (3.9 GB) fits", msg)
        job = pf.active[path]
        self.assertEqual((job.end, job.partial), (2480 * pp.MB, True))
        row = pf.snapshot()["jobs"][0]
        self.assertIn("first 2.4 GB of 3.9 GB", pp.render_status({**pp.status_data(self.cfg, pf),
                                                                   "jobs": [row]}))
        # Once it plays, the whole file is read.
        pf.submit(path, start=0, prio=pp.PRIO_PLAYING, owner=path)
        self.assertEqual((job.end, job.partial), (None, False))

    def test_too_little_room_for_a_useful_start_skips_the_file(self):
        path = os.path.join(self.mnt, "film.mkv")
        with open(path, "wb") as f:
            f.truncate(4000 * pp.MB)
        self.cfg.min_free = 10 * pp.MB
        pf = pp.Prefetcher(self.cfg)
        usage = mock.Mock(free=510 * pp.MB)
        with mock.patch.object(pp.shutil, "disk_usage", return_value=usage):
            self.assertIsNone(pf.plan_read(path, 0, None))  # under the 1 GB minimum
            self.cfg.partial_min = 0  # turned off
            usage.free = 2510 * pp.MB
            self.assertIsNone(pf.plan_read(path, 0, None))
            self.assertFalse(pf.submit(path, prio=pp.PRIO_ON_DECK))

    def test_rejects_unsafe_values(self):
        for bad in ({"host": "a.example; rm -rf /"}, {"user": "me me"}, {"port": "0"},
                    {"path": "relative"}, {"path": "/x/$(id)"}, {"path": "/x\nEVIL=1"},
                    {"mountpoint": "/does/not/exist"}, {"key": "not a key"}):
            with self.assertRaises(pp.SettingsError, msg=str(bad)):
                pp.validate_connection(self.form(**bad), pp.sftp_settings(self.cfg))
        with open(os.path.join(self.mnt, "file"), "w"):
            pass
        other = os.path.join(self.tmp.name, "other")
        os.mkdir(other)
        pp.validate_connection(self.form(mountpoint=other), pp.sftp_settings(self.cfg))
        with self.assertRaisesRegex(pp.SettingsError, "isn't empty"):
            pp.check_mountpoint(self.mnt, other)

    def test_unmanaged_remote_is_read_only(self):
        pp.update_env(self.env, {"REMOTE": "gdrive:media"})
        self.assertIsNone(pp.sftp_settings(self.cfg))
        self.assertIn("set up outside Plex-Cache", pp.render_settings(self.cfg, "t", None, True))
        with self.assertRaises(pp.SettingsError):
            pp.apply_connection(self.cfg, self.form())

    def test_extra_flags(self):
        self.assertEqual(pp.validate_flags("  --bwlimit 80M   --vfs-read-chunk-streams=4 "),
                         "--bwlimit 80M --vfs-read-chunk-streams=4")
        self.assertEqual(pp.validate_flags(""), "")
        # Flags that run programs, open ports or redirect the remote.
        for bad in ("--rc", "--rc-addr :5572", "--config /tmp/x", "--bwlimit $(id)",
                    "80M --bwlimit", "--x;reboot", "--x\nEVIL=1", "--sftp-ssh /tmp/evil",
                    "--sftp-server-command=/bin/sh", "--metrics-addr 0.0.0.0:9000",
                    "--sftp-host evil.example", "--bwlimit 1M --sftp-ssh x"):
            with self.assertRaises(pp.SettingsError, msg=bad):
                pp.validate_flags(bad)

    def test_env_values_with_spaces_are_quoted_for_bash(self):
        pp.update_env(self.env, {"EXTRA_ARGS": "--bwlimit 80M", "DIR_CACHE_TIME": "1h"})
        text = open(self.env).read()
        self.assertIn('EXTRA_ARGS="--bwlimit 80M"', text)
        self.assertEqual(pp.read_env_file(self.env)["EXTRA_ARGS"], "--bwlimit 80M")
        out = subprocess.run(["bash", "-ec", f'. "{self.env}"; echo "$EXTRA_ARGS"'],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "--bwlimit 80M")

    def test_mount_form_keeps_advanced_values_and_defaults_blanks(self):
        mount = {"CACHE_MAX_SIZE": "20G", "CACHE_PERCENT": "", "CACHE_MIN_FREE": "10G",
                 "CACHE_MAX_AGE": "72h", "READ_AHEAD": "1G", "BUFFER_SIZE": "128M"}
        out = pp.validate_mount(mount)
        self.assertEqual((out["VFS_CHUNK_SIZE"], out["DIR_CACHE_TIME"], out["EXTRA_ARGS"]),
                         ("64M", "1h", ""))


    def test_media_mount_offers_the_right_switch(self):
        env = {"MOUNTPOINT": self.mnt}
        pp.update_env(self.env, env)
        sshfs = f"u@h:/data {self.mnt} fuse.sshfs rw 0 0\n"
        rclone = f"plexcache-sftp: {self.mnt} fuse.rclone rw 0 0\n"
        self.assertEqual(pp.media_mount(self.cfg, sshfs)["fstype"], "fuse.sshfs")
        self.assertTrue(pp.media_mount(self.cfg, rclone)["undo"])
        # The settings point elsewhere, but there's exactly one SSHFS mount.
        other = "u@h:/data /media/x fuse.sshfs rw 0 0\n"
        self.assertEqual(pp.media_mount(self.cfg, other)["where"], "/media/x")
        with mock.patch.object(pp, "media_mount", lambda cfg: {
                "where": self.mnt, "fstype": "fuse.sshfs", "undo": False,
                "note": "2026-10-10 11:00 Test passed"}):
            page = pp.render_settings(self.cfg, "t", None, True)
        self.assertIn("action=switch/run", page)
        self.assertIn("Last switch: 2026-10-10 11:00 Test passed", page)
        # On the cached mount there's nothing to do here; going back is CLI-only.
        with mock.patch.object(pp, "media_mount", lambda cfg: {
                "where": self.mnt, "fstype": "fuse.rclone", "undo": True, "note": ""}):
            page = pp.render_settings(self.cfg, "t", None, True)
        self.assertNotIn("id=s-switch", page)
        self.assertNotIn("switch/back", page)
        with mock.patch.object(pp, "media_mount", lambda cfg: {
                "where": self.mnt, "fstype": "", "undo": True, "note": ""}):
            self.assertIn("isn't running", pp.render_settings(self.cfg, "t", None, True))

    def test_failed_restart_puts_old_files_back(self):
        with open(self.env) as f:
            old = f.read()
        pp.update_env(self.env, {"EXTRA_ARGS": "--nonsense"})
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            rc = 1 if len(calls) == 1 else 0
            return subprocess.CompletedProcess(cmd, rc, "", "Job failed. See journalctl")
        with mock.patch.object(pp.subprocess, "run", fake_run):
            self.assertEqual(self.real_restart({self.env: old}), "reverted")
        self.assertEqual(open(self.env).read(), old)
        self.assertEqual(len(calls), 2)

        def no_sudo(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 1, "", "sudo: a password is required")
        pp.update_env(self.env, {"EXTRA_ARGS": "--nonsense"})
        with mock.patch.object(pp.subprocess, "run", no_sudo):
            self.assertEqual(self.real_restart({self.env: old}), "no-restart")
        self.assertIn("--nonsense", open(self.env).read())


class StateTests(unittest.TestCase):
    def test_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = pp.Config(None)
            cfg.state_file = os.path.join(d, "sub", "state.json")
            pf = pp.Prefetcher(cfg)
            now = pp.time.time()
            pf.done["/m/a.mkv"] = now
            pf.done["/m/old.mkv"] = now - cfg.remember - 10
            pf.heads["/m/b.mkv"] = now
            pf.recent.append({"path": "/m/a.mkv", "mb": 5, "secs": 1, "at": now})
            pf.history.append({"t": now - 90000, "cache": 1})  # older than a day
            pf.record_history({"cache": {"used": 2 * pp.MB}, "streams": [{"level": pp.BAD}],
                               "jobs": [{"rate": pp.MB, "state": "reading"}]})
            pf.save_state()
            pf2 = pp.Prefetcher(cfg)
            pf2.load_state()
            self.assertEqual(set(pf2.done), {"/m/a.mkv"})
            self.assertIn("/m/b.mkv", pf2.heads)
            self.assertEqual(len(pf2.recent), 1)
            self.assertEqual([(p["playing"], p["waiting"]) for p in pf2.history], [(1, 1)])
            # A broken file is ignored rather than stopping the service.
            with open(cfg.state_file, "w") as f:
                f.write("{not json")
            pp.Prefetcher(cfg).load_state()

    def test_history_graphs(self):
        now = 1_000_000.0
        self.assertIn("once Plex-Cache has been running", pp.render_history([], now))
        pts = [{"t": now - 600 + i * 60, "cache": i * pp.MB, "mbps": i, "playing": 1,
                "waiting": 1 if i == 3 else 0} for i in range(10)]
        html_ = pp.render_history(pts, now)
        self.assertEqual(html_.count("<svg"), 3)
        self.assertIn("class='g-wait'", html_)
        self.assertIn("buffering about 1 min", html_)


class PartialReadTests(unittest.TestCase):
    def test_reading_from_mid_file_is_not_fully_cached(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "film.mkv")
            with open(path, "wb") as f:
                f.write(b"\0" * 4000)
            cfg = pp.Config(None)
            cfg.read_block = 1000
            pf = pp.Prefetcher(cfg)
            pf.submit(path, start=3000)
            pf.stop.clear()
            job = pf.queue[0][2]
            pf.queue.clear()
            pp.read_through(job, 1000, pf.stop)
            with pf.cv:
                pf.tails[path] = (job.start, pp.time.time())
                del pf.active[path]
            self.assertNotIn(path, pf.done)
            pf.submit(path, start=3000)  # same spot again: nothing to do
            self.assertEqual(len(pf.queue), 0)
            pf.submit(path, start=0)  # watched again from the start: read it
            self.assertEqual(len(pf.queue), 1)

    def test_worker_records_tail_then_done(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "film.mkv")
            with open(path, "wb") as f:
                f.write(b"\0" * 4000)
            cfg = pp.Config(None)
            cfg.read_block = 1000
            pf = pp.Prefetcher(cfg)
            for start in (3000, 0):
                pf.submit(path, start=start)
                pf.ensure_workers()
                for _ in range(100):
                    with pf.cv:
                        if path not in pf.active:
                            break
                    pp.time.sleep(0.05)
                pf.n_workers = 0
                if start:
                    self.assertEqual(pf.tails[path][0], 3000)
                    self.assertNotIn(path, pf.done)
            self.assertIn(path, pf.done)
            pf.shutdown()

    def test_tail_card_only_when_playhead_is_inside_it(self):
        s = {"file": "/m/a.mkv", "path": "/m/a.mkv", "size": 1000, "duration": 1000,
             "view_offset": 800, "state": "paused"}
        d = {"jobs": [], "done": {}, "warned": [], "tails": {"/m/a.mkv": 700}}
        self.assertIn("Cached from here", pp.stream_health(s, d)["detail"])
        d["tails"]["/m/a.mkv"] = 900
        self.assertNotIn("Cached", pp.stream_health(s, d)["detail"])

    def test_tails_survive_restart(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = pp.Config(None)
            cfg.state_file = os.path.join(d, "state.json")
            pf = pp.Prefetcher(cfg)
            pf.tails["/m/a.mkv"] = (5, pp.time.time())
            pf.save_state()
            pf2 = pp.Prefetcher(cfg)
            pf2.load_state()
            self.assertEqual(pf2.tails["/m/a.mkv"][0], 5)


class BlockedMountTests(unittest.TestCase):
    def test_blocked_flag_clears_when_mount_starts_caching(self):
        pf = pp.Prefetcher(pp.Config(None))
        pf.blocked["/data"] = "fuse.sshfs"
        with mock.patch.object(pp, "mount_info", return_value=("/data", "fuse.rclone", "rw")):
            pf.refresh_blocked()
        self.assertEqual(pf.blocked, {})
        pf.blocked["/data"] = "fuse.sshfs"
        with mock.patch.object(pp, "mount_info", return_value=("/data", "nfs4", "rw")):
            pf.refresh_blocked()
        self.assertEqual(pf.blocked, {"/data": "nfs4"})

    def test_poll_survives_a_cut_off_reply(self):
        class Boom:
            def get(self, _path):
                raise http.client.IncompleteRead(b"")
        cfg = pp.Config(None)
        cfg.poll_interval = 0.01
        pf = pp.Prefetcher(cfg)
        threading.Timer(0.3, pf.shutdown).start()
        with mock.patch.object(pp, "Plex", return_value=Boom()), \
                mock.patch.object(pp.Prefetcher, "load_state"), \
                mock.patch.object(pp, "Prefetcher", return_value=pf):
            cfg.status_port = 0
            cfg.state_file = ""
            pp.run_daemon(cfg)  # returns instead of raising
        self.assertIn("IncompleteRead", pf.last_poll[1] or "")


class WebServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        ini = os.path.join(self.tmp.name, "config.ini")
        with open(ini, "w") as f:
            f.write("[plex]\nworkers = 2\n")
        self.cfg = pp.Config(ini)
        self.cfg.status_bind, self.cfg.status_port = "127.0.0.1", 0
        self.cfg.mount_env = ""
        self.cfg.state_file = ""
        self.cfg.cache_dir = self.tmp.name
        self.cfg.status_key = "s3cret"
        self.srv = pp.start_status_server(self.cfg, pp.Prefetcher(self.cfg))
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def request(self, method="GET", path="/", headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def test_key_required_when_configured(self):
        self.assertEqual(self.request()[0].status, 403)
        self.assertEqual(self.request(method="POST", path="/warm", body="token=x")[0].status, 403)
        self.assertEqual(self.request(headers={"X-Plexcache-Key": "wrong"})[0].status, 403)
        resp, _ = self.request(headers={"X-Plexcache-Key": "s3cret"})
        self.assertEqual(resp.status, 200)
        self.cfg.status_key = ""  # no key file: open, as before
        self.assertEqual(self.request()[0].status, 200)

    def test_missing_key_file_is_open_and_unreadable_one_stops_the_service(self):
        self.assertEqual(pp.read_status_key(os.path.join(self.tmp.name, "none")), "")
        self.assertEqual(pp.read_status_key(""), "")
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            with self.assertRaises(SystemExit):
                pp.read_status_key("/etc/plex-precache/status.key")

    def test_cannot_be_framed(self):
        resp, _ = self.request(headers={"X-Plexcache-Key": "s3cret"})
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", resp.getheader("Content-Security-Policy"))
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")

    def test_bad_content_length(self):
        for bad, status in (("-1", 400), ("abc", 400), ("999999", 413)):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            s.sendall((f"POST /warm HTTP/1.1\r\nHost: x\r\nX-Plexcache-Key: s3cret\r\n"
                       f"Content-Length: {bad}\r\n\r\n").encode())
            self.assertIn(f" {status} ".encode(), s.recv(200).split(b"\r\n")[0] + b" ", bad)
            s.close()

    def test_each_save_message_goes_to_its_own_page(self):
        hdr = {"X-Plexcache-Key": "s3cret"}
        page = self.request(headers=hdr)[1].decode()
        token = re.search(r"name=token value='([^']+)'", page).group(1)
        resp, _ = self.request("POST", "/settings/prefetch", hdr,
                               f"token={token}&workers=99")
        self.assertEqual(resp.status, 303)
        first = resp.getheader("Location")
        resp, _ = self.request("POST", "/settings/prefetch", hdr, f"token={token}&workers=99")
        second = resp.getheader("Location")
        self.assertNotEqual(first, second)
        # A refresh from another tab (no id) doesn't take the message away.
        self.assertNotIn("id=toast", self.request(headers=hdr)[1].decode())
        shown = self.request(path="/" + second.lstrip("./"), headers=hdr)[1].decode()
        self.assertIn("id=toast", shown)
        self.assertIn("class='notice toast bad'", shown)
        again = self.request(path="/" + second.lstrip("./"), headers=hdr)[1].decode()
        self.assertNotIn("id=toast", again)


class ShellScriptTests(unittest.TestCase):
    """The root scripts must treat the service user's env file as text, not code."""
    ROOT = os.path.join(os.path.dirname(__file__), "..")

    def run_resize(self, env_text, *args):
        with tempfile.TemporaryDirectory() as d:
            env = os.path.join(d, "env")
            cache = os.path.join(d, "cache")
            os.mkdir(cache)
            with open(env, "w") as f:
                f.write(env_text.replace("@CACHE@", cache))
            out = subprocess.run(["bash", os.path.join(self.ROOT, "plex-cache-resize"), *args],
                                 env=dict(os.environ, PLEX_CACHE_ENV=env),
                                 capture_output=True, text=True)
            return out, d

    def test_resize_does_not_run_env_values(self):
        marker = tempfile.mktemp()
        out, _ = self.run_resize(
            f"CACHE_DIR=@CACHE@\nCACHE_MAX_SIZE=20G\nCACHE_MIN_FREE=10G\n"
            f"CACHE_MAX_AGE=$(touch {marker})\n", "--show")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(os.path.exists(marker))
        self.assertIn("Cache max size: 20G", out.stdout)

    def test_resize_refuses_system_folders_and_non_sizes(self):
        out, _ = self.run_resize("CACHE_DIR=/etc\nCACHE_MAX_SIZE=20G\n", "--show")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("isn't a usable folder", out.stderr)
        marker = tempfile.mktemp()
        out, _ = self.run_resize(
            f"CACHE_DIR=@CACHE@\nCACHE_MIN_FREE=a[$(touch {marker})]\n", "--show")
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse(os.path.exists(marker))

    def test_scripts_never_source_the_env_file(self):
        for name in ("install.sh", "plex-cache-resize", "plex-cache-switch"):
            with open(os.path.join(self.ROOT, name)) as f:
                text = f.read()
            self.assertIsNone(re.search(r'^\s*(\.|source)\s+\S*(rclone-mount\.env|ENV_FILE)',
                                        text, re.M), name)

    def test_to_gb_handles_decimals(self):
        with open(os.path.join(self.ROOT, "plex-cache-resize")) as f:
            text = f.read()
        fn = re.search(r"^to_gb\(\) \{.*?^\}", text, re.M | re.S).group(0)
        out = subprocess.run(["bash", "-c", fn + '\nfor v in 25G 512M 1T 10.5G; do to_gb $v; done'],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.split(), ["25", "0", "1024", "10"])


class SkippedTests(unittest.TestCase):
    ITEM = """<MediaContainer><Video ratingKey="7" title="Film">
      <Media id="1"><Part id="11" file="/m/Film 1080p.mkv" size="100"/></Media>
      <Media id="2"><Part id="22" file="/m/Film 4K.mkv" size="400"/></Media></Video></MediaContainer>"""

    class FakePlex:
        def __init__(self, sessions, item=None):
            self.sessions, self.item, self.calls = sessions, item, []

        def get(self, path):
            self.calls.append(path)
            if path == "/status/sessions":
                return ET.fromstring(self.sessions)
            if self.item is None:
                raise OSError("HTTP Error 404: Not Found")
            return ET.fromstring(self.item)

    def test_transcode_without_file_is_looked_up(self):
        plex = self.FakePlex(
            """<MediaContainer><Video ratingKey="7" type="movie" title="Film" duration="1000">
            <Media id="2" selected="1"><Part id="22" decision="transcode"/></Media>
            <Player state="playing"/><TranscodeSession videoDecision="transcode"/>
            </Video></MediaContainer>""", self.ITEM)
        cfg = pp.Config(None)
        pf = pp.Prefetcher(cfg)
        pp.poll_once(plex, cfg, pf)
        pp.poll_once(plex, cfg, pf)
        self.assertEqual([(s["file"], s["size"]) for s in pf.sessions], [("/m/Film 4K.mkv", 400)])
        self.assertEqual(pf.skipped, [])
        self.assertEqual(plex.calls.count("/library/metadata/7"), 1)  # looked up once

    def test_selected_version_is_used(self):
        item = self.ITEM.replace('<Media id="2">', '<Media id="2" selected="1">')
        s, _ = pp.parse_sessions(ET.fromstring(item))
        self.assertEqual(s[0]["file"], "/m/Film 4K.mkv")

    def test_skipped_items_say_why_on_the_page(self):
        plex = self.FakePlex("""<MediaContainer>
            <Video ratingKey="9" live="1" title="News"><Media><Part/></Media></Video>
            <Video ratingKey="abc" title="Trailer"/>
            <Video ratingKey="8" title="&lt;b&gt;Gone"><Player state="playing" title="TV"/></Video>
            <Photo ratingKey="5" title="Pic"/></MediaContainer>""")
        cfg = pp.Config(None)
        pf = pp.Prefetcher(cfg)
        pp.poll_once(plex, cfg, pf)
        self.assertEqual([(x["title"], x["level"]) for x in pf.skipped],
                         [("News", "info"), ("Trailer", "info"), ("<b>Gone", "warn"), ("Pic", "info")])
        page = pp.render_status(pp.status_data(cfg, pf))
        for text in ("Live TV", "Not in your Plex library", "404", "&lt;b&gt;Gone", "Not pre-cached"):
            self.assertIn(text, page)
        self.assertNotIn("<b>Gone", page)

    def test_failed_read_is_reported(self):
        d = {"jobs": [], "failed": {"/m/a.mkv": "Input/output error"}}
        out = pp.stream_health({"file": "/m/a.mkv", "state": "playing"}, d)
        self.assertEqual(out["level"], pp.BAD)
        self.assertIn("Input/output error", out["detail"])


class ReleaseTests(unittest.TestCase):
    """Updates come from vX.Y.Z tags only."""

    def check(self, tags, code=0):
        out = "".join(f"abc\trefs/tags/{t}\n" for t in tags)
        with mock.patch.object(pp.subprocess, "run",
                               return_value=mock.Mock(returncode=code, stdout=out)):
            return pp.check_for_update()

    def test_check_uses_the_highest_tag(self):
        self.assertIn("No releases", self.check([]))
        self.assertIn("Version 99.10.0 is available", self.check(["v99.9.0", "v99.10.0", "vNext"]))
        self.assertIn("latest version", self.check([f"v{pp.__version__}"]))
        self.assertIn("newer than", self.check(["v0.1.0", "v99.0.0-beta"]))
        with self.assertRaises(pp.SettingsError):
            self.check([], code=128)

    def test_updater_script_check(self):
        script = os.path.join(os.path.dirname(__file__), "..", "plex-cache-update")
        with tempfile.TemporaryDirectory() as d:
            def git(*args):
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                                "-C", d, *args], check=True, capture_output=True)

            def check():
                return subprocess.run(["bash", script, "--check"], capture_output=True, text=True,
                                      env=dict(os.environ, PLEX_CACHE_REPO=d)).stdout
            git("init", "-q")
            git("commit", "-q", "--allow-empty", "-m", "x")
            self.assertIn("No releases", check())
            git("tag", "v99.9.0")
            git("tag", "v99.10.0")
            self.assertIn("Update available: 99.10.0", check())


class TitleTests(unittest.TestCase):
    def test_names_from_files(self):
        m = pp.meta_from_path("/SB/TV/The Expanse/Season 2/The.Expanse.S02E03.1080p.mkv")
        self.assertEqual((m["title"], m["ep"]), ("The Expanse", "S2 E3"))
        m = pp.meta_from_path("/SB/TV/Severance/Severance - S01E01 - Good News About Hell.mkv")
        self.assertEqual((m["title"], m["ep"], m["sub"]), ("Severance", "S1 E1", "Good News About Hell"))
        m = pp.meta_from_path("/SB/Movies/Se7en.1995.1080p.BluRay.mkv")
        self.assertEqual((m["title"], m["sub"]), ("Se7en", "1995"))

    def test_names_from_plex(self):
        v = ET.fromstring('<Video type="episode" title="Static" grandparentTitle="The Expanse" '
                          'parentIndex="2" index="3" grandparentThumb="/library/metadata/9/thumb/12"/>')
        m = pp.meta_from_xml(v)
        self.assertEqual((m["title"], m["ep"], m["sub"], m["thumb"]),
                         ("The Expanse", "S2 E3", "Static", "/library/metadata/9/thumb/12"))
        # Only Plex's own artwork paths are passed through.
        v = ET.fromstring('<Video type="movie" title="X" thumb="http://evil/x.jpg"/>')
        self.assertEqual(pp.meta_from_xml(v)["thumb"], "")

    def test_poster_rejects_other_paths(self):
        plex = mock.Mock()
        self.assertIsNone(pp.poster(plex, "/library/sections/1/all"))
        self.assertIsNone(pp.poster(plex, "/library/metadata/1/thumb/2?x=1"))
        plex.get_bytes.assert_not_called()
        plex.get_bytes.return_value = b"\xff\xd8 jpeg"
        self.assertEqual(pp.poster(plex, "/library/metadata/1/thumb/2"), b"\xff\xd8 jpeg")


class QueueControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = pp.Config(None)
        self.cfg.require_cache_mount = False
        self.cfg.cache_dir = ""
        self.pf = pp.Prefetcher(self.cfg)
        self.paths = []
        for n in "abc":
            p = os.path.join(self.tmp.name, n + ".mkv")
            with open(p, "wb") as f:
                f.write(b"x" * 1000)
            self.paths.append(p)
            self.pf.submit(p, prio=pp.PRIO_MANUAL)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cancel_stops_requeueing(self):
        self.assertTrue(self.pf.cancel(self.paths[0]))
        self.assertNotIn(self.paths[0], self.pf.active)
        self.assertFalse(self.pf.submit(self.paths[0], prio=pp.PRIO_NEXT))
        self.assertTrue(self.pf.submit(self.paths[0], prio=pp.PRIO_MANUAL))  # asked again

    def test_do_first_and_positions(self):
        self.assertTrue(self.pf.do_first(self.paths[2]))
        rows = self.pf.snapshot()["jobs"]
        self.assertEqual(rows[0]["path"], self.paths[2])
        self.assertEqual([r["place"] for r in rows], [1, 2, 3])
        self.assertEqual(rows[1]["kind"], "you asked")
        self.assertEqual(self.pf.cancel_waiting(), 3)

    def test_pause_holds_workers(self):
        self.pf.set_paused(True)
        self.pf.ensure_workers()
        time.sleep(0.3)
        self.assertEqual(len(self.pf.active), 3)
        self.pf.set_paused(False)
        deadline = time.time() + 5
        while self.pf.active and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.pf.active, {})
        self.pf.shutdown()

    def test_status_page_buttons(self):
        data = pp.status_data(self.cfg, self.pf)
        page = pp.render_status(data, "x", token="tok")
        self.assertIn("action=job/first", page)
        self.assertIn("action=jobs/cancel-waiting", page)
        self.assertNotIn("action=job/first", pp.render_status(data))  # read-only page


class CacheContentsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.media = os.path.join(d, "SB")
        cache = os.path.join(d, "cache")
        self.vfs = os.path.join(cache, "vfs", "box", "data")
        self.meta = os.path.join(cache, "vfsMeta", "box", "data")
        for rel, n in (("TV/Show/Season 1/Show - S01E01.mkv", 8192), ("Film (2020).mkv", 4096)):
            for base, data in ((self.vfs, b"x" * n), (self.meta, b"{}")):
                p = os.path.join(base, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as f:
                    f.write(data)
        env = os.path.join(d, "env")
        with open(env, "w") as f:
            f.write(f"REMOTE=box:/data\nMOUNTPOINT={self.media}\nCACHE_DIR={cache}\n")
        self.cfg = pp.Config(None)
        self.cfg.mount_env = env
        self.cfg.cache_dir = cache
        self.pf = pp.Prefetcher(self.cfg)
        pp._contents_cache.clear()

    def tearDown(self):
        self.tmp.cleanup()

    def test_lists_and_groups(self):
        c = pp.cache_contents(self.cfg)
        paths = sorted(f["path"] for f in c["files"])
        self.assertEqual(paths, [os.path.join(self.media, "Film (2020).mkv"),
                                 os.path.join(self.media, "TV/Show/Season 1/Show - S01E01.mkv")])
        page = pp.render_status(pp.status_data(self.cfg, self.pf), "x", "tok", c)
        self.assertIn("data-title='show'", page)
        self.assertIn("action=cache/remove", page)

    def test_remove_waits_for_nothing_playing(self):
        film = os.path.join(self.media, "Film (2020).mkv")
        self.pf.sessions = [{"path": "/elsewhere"}]
        with mock.patch.object(pp, "can_restart_mount", return_value=True), \
                mock.patch.object(pp, "systemctl_restart", return_value=True) as restart:
            msg = pp.queue_removal(self.cfg, self.pf, [film])
            self.assertIn("when nothing is playing", msg)
            restart.assert_not_called()
            self.assertTrue(os.path.exists(os.path.join(self.vfs, "Film (2020).mkv")))
            self.pf.sessions = []
            self.assertIn("Removed 1 file", pp.process_removals(self.cfg, self.pf))
            restart.assert_called_once_with("plex-cache-mount")
        self.assertFalse(os.path.exists(os.path.join(self.vfs, "Film (2020).mkv")))
        self.assertFalse(os.path.exists(os.path.join(self.meta, "Film (2020).mkv")))
        self.assertEqual(self.pf.removals, [])
        self.assertFalse(self.pf.hold.is_set())

    def test_remove_refuses_unknown_paths_and_no_restart(self):
        with self.assertRaises(pp.SettingsError):
            pp.queue_removal(self.cfg, self.pf, ["/etc/passwd"])
        film = os.path.join(self.media, "Film (2020).mkv")
        with mock.patch.object(pp, "can_restart_mount", return_value=False):
            with self.assertRaises(pp.SettingsError):
                pp.queue_removal(self.cfg, self.pf, [film])
        self.assertTrue(os.path.exists(os.path.join(self.vfs, "Film (2020).mkv")))


class LibrarySearchTests(unittest.TestCase):
    class FakePlex:
        def get(self, path):
            if path.startswith("/hubs/search"):
                return ET.fromstring(
                    '<MediaContainer><Hub type="show"><Directory ratingKey="5" type="show" '
                    'title="Show" childCount="1" leafCount="4"/></Hub><Hub type="episode">'
                    '<Video ratingKey="9" type="episode"/></Hub></MediaContainer>')
            if path == "/library/metadata/5":
                return ET.fromstring('<MediaContainer><Directory ratingKey="5" type="show" '
                                     'title="Show"/></MediaContainer>')
            if path == "/library/metadata/5/allLeaves":
                WATCHED = ' viewCount="1"'
                eps = "".join(f'<Video type="episode" title="E{i}" grandparentTitle="Show" '
                              f'parentIndex="1" index="{i}"{WATCHED if i == 1 else ""}>'
                              f'<Media><Part file="/m/Show/S01E0{i}.mkv" size="100"/></Media></Video>'
                              for i in range(1, 5))
                return ET.fromstring(f"<MediaContainer>{eps}</MediaContainer>")
            raise OSError("404")

    def test_search_and_options(self):
        cfg = pp.Config(None)
        cfg.cache_dir = ""
        pf = pp.Prefetcher(cfg)
        res = pp.search_library(self.FakePlex(), "sho")
        self.assertEqual([(r["key"], r["type"]) for r in res], [("5", "show")])
        opts = pp.library_options(cfg, pf, self.FakePlex(), "5")
        self.assertEqual([(c["value"], c["count"]) for c in opts["choices"]],
                         [("next", 3), ("season:1", 4), ("all", 4)])
        self.assertEqual(opts["choices"][0]["label"], "S1 E2, S1 E3, S1 E4")
        with self.assertRaises(pp.SettingsError):
            pp.precache_library(cfg, pf, self.FakePlex(), "5", "rm -rf")
        with self.assertRaises(pp.SettingsError):
            pp.library_options(cfg, pf, self.FakePlex(), "../5")
        with mock.patch.object(pp, "queue_files", return_value="ok") as q:
            pp.precache_library(cfg, pf, self.FakePlex(), "5", "next")
        self.assertEqual(q.call_args[0][2], ["/m/Show/S01E02.mkv", "/m/Show/S01E03.mkv",
                                             "/m/Show/S01E04.mkv"])
        self.assertEqual(pf.meta["/m/Show/S01E02.mkv"]["ep"], "S1 E2")


class GraphHoverTests(unittest.TestCase):
    def test_values_for_hover(self):
        now = 1_000_000
        pts = [{"t": now - 60 * i, "cache": 2 * 1024 ** 3, "mbps": 10, "playing": 1}
               for i in range(5)]
        out = pp.render_history(pts, now=now)
        self.assertIn("data-unit='GB'", out)
        self.assertIn("2.0", re.search(r"data-v='([^']*)'", out).group(1))


class MountHealthTests(unittest.TestCase):
    MOUNTS = "plexcache-sftp:/data /SB fuse.rclone rw,nosuid 0 0\n/dev/sda1 / ext4 rw 0 0\n"

    def check(self, mounts, probe="ok", svc=None):
        mh = pp.mount_health("/SB", mounts, probe=lambda p: probe,
                             service=lambda: svc or {"active": "active", "restarts": 0})
        data = {"cache": {"mount": {}, "disk": None, "used": None, "min_free": 0},
                "mount_health": mh, "jobs": [], "recent": [], "sessions": []}
        return [x for x in pp.system_checks(data) if x["title"] == "Media mount"]

    def test_up(self):
        self.assertEqual(self.check(self.MOUNTS)[0]["level"], pp.GOOD)

    def test_dead_mount_is_bad_with_restart_button(self):
        x = self.check(self.MOUNTS, "dead", {"active": "activating", "restarts": 1124})[0]
        self.assertEqual(x["level"], pp.BAD)
        self.assertIn("dead mount", x["detail"])
        self.assertIn("retried 1124 times", x["detail"])
        with tempfile.TemporaryDirectory() as d:
            cfg = pp.Config(None)
            cfg.cache_dir = d
            cfg.mount_env = os.path.join(d, "env")
            with open(cfg.mount_env, "w") as f:
                f.write("MOUNTPOINT=/SB\n")
            with mock.patch.object(pp, "mount_health", return_value={
                    "mountpoint": "/SB", "state": "dead", "active": "activating", "restarts": 9}):
                page = pp.render_status(pp.status_data(cfg, pp.Prefetcher(cfg)), token="t")
        self.assertIn("action=health/restart-mount", page)

    def test_not_mounted_says_service_failed(self):
        x = self.check("/dev/sda1 / ext4 rw 0 0\n", svc={"active": "failed", "restarts": 3})[0]
        self.assertEqual(x["level"], pp.BAD)
        self.assertIn("isn't mounted", x["detail"])
        self.assertIn("has failed", x["detail"])

    def test_sshfs_left_to_blocked_check(self):
        self.assertEqual(self.check("h:/d /SB fuse.sshfs rw 0 0\n"), [])

    def test_unit_clears_only_leftover_rclone_mounts(self):
        path = os.path.join(os.path.dirname(__file__), "..", "systemd", "plex-cache-mount.service")
        with open(path) as f:
            pre = re.search(r"^ExecStartPre=\+(.*)$", f.read(), re.M).group(1)
        self.assertIn("grep -qx fuse.rclone", pre)
        self.assertTrue(pre.rstrip().endswith("exit 0'"))


QUOTE = re.compile(r"""[a-zA-Z]*('''|\"\"\"|'|")""")


class OldPythonTests(unittest.TestCase):
    """The service runs the system python3 (3.10 on Swizzin's Ubuntu 22.04), so the code
    must parse there. Python 3.12+ accepts f-strings that older ones reject."""
    ROOT = os.path.join(os.path.dirname(__file__), "..")
    FILES = ("plex_precache.py", "tests/test_plex_precache.py", "swizzin/plexcache_profile.py")

    def test_fstrings_parse_before_312(self):
        import tokenize
        if not hasattr(tokenize, "FSTRING_START"):
            self.skipTest("this Python's own parser already enforces the old rules")
        problems = []
        for name in self.FILES:
            with open(os.path.join(self.ROOT, name)) as f:
                toks = list(tokenize.generate_tokens(f.readline))
            stack = []  # [quote, brace depth] for each open f-string
            for t in toks:
                in_expr = bool(stack) and stack[-1][1] > 0
                if in_expr and t.type in (tokenize.STRING, tokenize.FSTRING_START):
                    q = QUOTE.match(t.string).group(1)
                    if "\\" in t.string or any(q == x[0] for x in stack):
                        problems.append(f"{name}:{t.start[0]}")
                elif in_expr and t.type == tokenize.COMMENT:
                    problems.append(f"{name}:{t.start[0]}")
                if t.type == tokenize.FSTRING_START:
                    stack.append([QUOTE.match(t.string).group(1), 0])
                elif t.type == tokenize.FSTRING_END:
                    stack.pop()
                elif stack and t.type == tokenize.OP and t.string == "{":
                    stack[-1][1] += 1
                elif stack and t.type == tokenize.OP and t.string == "}":
                    stack[-1][1] -= 1
        self.assertEqual(problems, [], "f-string expressions that Python < 3.12 can't parse")

    def test_compiles_on_older_pythons_found(self):
        import shutil
        found = [p for p in (shutil.which(f"python3.{v}") for v in range(8, 12)) if p]
        if not found:
            self.skipTest("no Python older than 3.12 installed")
        for py in found:
            for name in self.FILES:
                out = subprocess.run([py, "-c", "import sys; compile(open(sys.argv[1]).read(), "
                                      "sys.argv[1], 'exec')", os.path.join(self.ROOT, name)],
                                     capture_output=True, text=True)
                self.assertEqual(out.returncode, 0, f"{py} {name}: {out.stderr}")


class VersionTests(unittest.TestCase):
    def test_changelog_matches_version(self):
        path = os.path.join(os.path.dirname(__file__), "..", "CHANGELOG.md")
        with open(path) as f:
            top = re.search(r"^## (\S+)", f.read(), re.M).group(1)
        self.assertEqual(top, pp.__version__)


if __name__ == "__main__":
    unittest.main()
