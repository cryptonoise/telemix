# -*- coding: utf-8 -*-
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("TELEMIX_HOME", tempfile.mkdtemp(prefix="telemix-test-"))
sys.path.insert(0, ROOT)

from tmx import channels, health, playlist  # noqa: E402
from tests import mockserver  # noqa: E402


def entry(name, group="", url="http://x/1", **kw):
    e = {"name": name, "group": group, "url": url, "tvg_id": "", "tvg_name": "", "logo": "", "lang": "",
         "country": "", "opts": []}
    e.update(kw)
    return e


class Names(unittest.TestCase):
    def test_hd_and_drm_words_are_ignored(self):
        self.assertEqual(playlist.norm_key("Первый канал HD"), playlist.norm_key("Первый канал [DRM]"))

    def test_foreign_channels_rejected(self):
        for name in ("Ош ТВ", "ДнiпроTV", "Қазақстан"):
            self.assertEqual(channels.ru_verdict(entry(name), True, False), "no", name)
        self.assertEqual(channels.ru_verdict(entry("Индийское кино"), False, False), "ok")

    def test_timeshift(self):
        self.assertTrue(channels.TIMESHIFT_RX.search("Первый канал (−1)"))
        for name in ("ТВ-3", "Россия-1", "Урал ТВ"):
            self.assertFalse(channels.TIMESHIFT_RX.search(name), name)

    def test_vitrina_is_junk(self):
        for name in ("NTV Vitrina", "Channel 4", "Витрина ТВ"):
            self.assertTrue(playlist.JUNK_RX.search(name), name)

    def test_drm_mark(self):
        self.assertTrue(playlist.is_drm("http://a/x.m3u8?drmreq=1"))
        self.assertFalse(playlist.is_drm("http://a/x.m3u8?token=9drmQ"))


class Health(unittest.TestCase):
    def jwt(self, exp):
        body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
        return "http://a/x.m3u8?drmreq=eyJh.%s.sig" % body

    def test_token_expiry(self):
        now = int(time.time())
        for exp, state in ((now - 10, health.EXPIRED), (now + 3600, health.EXPIRING), (now + 10 ** 6, health.FRESH)):
            self.assertEqual(health.token_state(self.jwt(exp), now), state)
            self.assertEqual(health.token_state("http://a/x.m3u8?expires=%d" % exp, now), state)
        self.assertEqual(health.token_state("http://a/x.m3u8?id=5"), health.FRESH)

    def test_stability_survives_token_rotation(self):
        state = {}
        for i, ok in enumerate([True, False, False, False]):
            health.remember(state, {"http://a/x.m3u8?token=%d" % i: ok, "http://a/y.m3u8": True})
        self.assertEqual(health.stability(state, "http://a/x.m3u8?token=99"), (0, True))
        self.assertEqual(health.stability(state, "http://a/y.m3u8"), (2, False))
        self.assertEqual(health.stability(state, "http://a/new.m3u8"), (1, False))

    def test_sort_order(self):
        def s(n, **kw):
            d = {"n": n, "h": 1080, "score": 50}
            d.update(kw)
            return d

        streams = [s("expired", token=2), s("static", suspect=True), s("drm", drm=True), s("flaky", flaky=True),
                   s("sd-stable", h=576, stab=2), s("hd-weak", stab=0), s("hd-stable", stab=2)]
        channels.sort_streams(streams)
        self.assertEqual([x["n"] for x in streams],
                         ["hd-stable", "hd-weak", "sd-stable", "flaky", "drm", "static", "expired"])

    def test_static_frames(self):
        frame = bytes(range(256)) + bytes(320)
        self.assertTrue(health.frames_static(frame * 10))
        self.assertFalse(health.frames_static((frame + bytes(576)) * 5))
        self.assertFalse(health.frames_static(frame * 3))


@unittest.skipUnless(shutil.which("ffmpeg"), "нужен ffmpeg")
class StaticPicture(unittest.TestCase):
    """Настоящее видео: стоп-кадр и движущаяся картинка."""

    def frames(self, source):
        ts = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source, "-t", "6", "-c:v", "mpeg2video",
                             "-f", "mpegts", "pipe:1"], capture_output=True, check=True, timeout=60).stdout
        return subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "fps=2,scale=32:18,format=gray",
                               "-frames:v", "12", "-f", "rawvideo", "pipe:1"], input=ts, capture_output=True,
                              check=True, timeout=60).stdout

    def test_detects_still_image(self):
        self.assertTrue(health.frames_static(self.frames("color=c=blue:s=320x180:r=25")))
        self.assertFalse(health.frames_static(self.frames("testsrc2=s=320x180:r=25")))


class Update(unittest.TestCase):
    """Полный прогон «telemix update» на тестовом сервере."""

    def test_end_to_end(self):
        srv, base = mockserver.start()
        if shutil.which("ffmpeg"):   # большое настоящее видео: ffmpeg берёт лишь начало и закрывается раньше
            srv.video = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25", "-t",
                                        "20", "-c:v", "mpeg2video", "-b:v", "800k", "-f", "mpegts", "pipe:1"],
                                       capture_output=True, check=True, timeout=120).stdout
        home = tempfile.mkdtemp(prefix="telemix-e2e-")
        www = os.path.join(home, "www")
        try:
            shutil.copytree(os.path.join(ROOT, "config"), os.path.join(home, "config"))
            with open(os.path.join(home, "config", "telemix.conf"), "a", encoding="utf-8") as f:
                f.write("\nmin_channels_abs = 2\ncheck_budget = 6\ndeep_wait = 6\nuse_ffprobe = no\nepg_enabled = no\n")
            with open(os.path.join(home, "config", "sources.txt"), "w") as f:
                f.write(base + "/list.m3u  trusted\n")
            env = dict(os.environ, TELEMIX_HOME=home, TELEMIX_WWW=www)
            run = subprocess.run([sys.executable, os.path.join(ROOT, "telemix.py"), "update"], env=env,
                                 capture_output=True, text=True, timeout=240)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            with open(os.path.join(www, "playlist_full.m3u"), encoding="utf-8") as f:
                text = f.read()
            for good in ("live/pk", "live/r1b", "live/kar", "live/p5", "live/ren"):
                self.assertIn(good, text)
            for bad in ("frozen/r1", "frozen/ntv", "stub/a", "stub/b", "stub/c", "short/m"):
                self.assertNotIn(bad, text)
        finally:
            srv.shutdown()
            srv.server_close()
            shutil.rmtree(home, ignore_errors=True)


class ParallelCounterTest(unittest.TestCase):
    def test_pmap_keeps_order_and_counts(self):
        from tmx.base import pmap

        class FakeSpin:
            def __init__(self):
                self.last = None

            def set(self, text, done=None, total=None):
                self.last = (text, done, total)

        sp = FakeSpin()
        res = pmap(lambda x: (time.sleep(0.01 * (5 - x)), x * x)[1], range(5), 4, sp, "Проверка")
        self.assertEqual(res, [0, 1, 4, 9, 16])
        self.assertEqual(sp.last, ("Проверка", 5, 5))
        self.assertEqual(pmap(lambda x: x, [], 4, sp, "x"), [])


if __name__ == "__main__":
    unittest.main()
