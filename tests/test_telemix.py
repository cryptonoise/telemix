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
from tmx.base import Cfg  # noqa: E402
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


class Filters(unittest.TestCase):
    def test_bad_names(self):
        for name in ("Канал UA", "Перший український", "Написать разработчику", "Обновить плейлист", "Масон ТВ",
                     "★★★ ---", "Какое-то кино (2026)", "Kinomix Юрич"):
            self.assertTrue(playlist.bad_name(name), name)
        for name in ("Kinomix Юрич 2", "360", "2x2", "Кухня ТВ"):
            self.assertFalse(playlist.bad_name(name), name)

    def test_resolution_in_name_is_duplicate(self):
        self.assertEqual(playlist.norm_key("Домашний 720x576"), playlist.norm_key("Домашний"))

    def test_translit_duplicates(self):
        canon, cmap = playlist.load_canon()
        latin = channels.translit_canon(cmap)
        for name in ("СПАС", "35. СПАС", "SPAS", "Spas HD"):
            found = channels.find_canon(playlist.norm_key(name), cmap, latin)
            self.assertEqual(found and found["name"], "Спас", name)
        self.assertEqual(playlist.translit_key("домашний"), playlist.translit_key("domashniy"))

    def test_translit_merge_unknown_channel(self):
        from collections import Counter

        def ch(name, url):
            return {"canon": None, "names": Counter({name: 1}), "cands": [{"url": url}], "src_groups": set(),
                    "src_tvg": set(), "logo": ""}

        chans = {"spasrf": ch("Zebra", "u1"), "zebra": ch("Zebra", "u2"), "зебра": ch("Зебра", "u3")}
        self.assertEqual(channels.merge_translit(chans), 1)
        self.assertEqual(chans["зебра"]["names"].most_common(1)[0][0], "Зебра")
        self.assertEqual(len(chans["зебра"]["cands"]), 2)

    def test_films(self):
        vod = "https://river.rtbcdn.ru/hls-vod/x.m3u8"
        self.assertTrue(playlist.is_film("Брат", vod))
        self.assertTrue(playlist.is_film("Кино", "http://a/film.mp4"))
        self.assertFalse(playlist.is_film("Греция 4K природа", vod))

    def test_categories(self):
        rules = playlist.load_rules()
        for name, group in (("Аппетитный", "Кулинария и дом"), ("Мама", "Детские"), ("Рик и Морти", "Детские"),
                            ("Ksrlson TV Губка Боб", "Детские"), ("VF Юмор 18+", "Юмор")):
            ch = {"name": name, "canon": None, "src_groups": [], "streams": [], "names": {name: 1}}
            self.assertEqual(playlist.categorize(ch, rules), group, name)


class Scanner(unittest.TestCase):
    """Поиск источников без сети: поддельные GitHub и скачивание."""

    def test_scan_and_full_list(self):
        from tmx import finder
        m3u = "#EXTM3U url-tvg=\"http://e/g.xml.gz\"\n#EXTINF:-1,Первый канал\nhttp://s/1\n#EXTINF:-1,Мёртвый\nhttp://s/dead\n"
        old_get, old_check = finder.http_get, finder.check_all
        finder.http_get = lambda url, *a, **k: m3u.encode()
        finder.check_all = lambda items, *a, **k: {u: {"ok": "dead" not in u} for u, _ in items}

        class Spin:
            def set(self, text):
                pass
        try:
            repos = {"a/b": {"pushed": "2026-01-01", "branch": "main", "files": ["x.m3u"], "hits": 1, "ru": True}}
            scanned = {}
            found, epg, stats = finder.scan_repos(Cfg(), None, repos, {}, set(), 5, Spin(), scanned)
            self.assertEqual(len(found), 1)
            self.assertIn("http://e/g.xml.gz", epg)
            self.assertEqual(finder.scan_repos(Cfg(), None, repos, {}, set(), 5, Spin(), scanned)[2]["repos"], 0)
        finally:
            finder.http_get, finder.check_all = old_get, old_check


class SourcesConf(unittest.TestCase):
    def test_m3usu_is_one_link(self):
        from tmx import srcconf
        for u in ("m3u.su", "https://m3u.su", "https://m3u.su/", "http://M3U.su"):
            self.assertEqual(srcconf.url_key(u), "m3u.su", u)
        text = "[m3u.su]\nhttps://m3u.su\n\n[extra]\nhttp://a/1.m3u\n\n# программа\n[epg]\nhttp://e/1.gz\n"
        out, new = srcconf.add_links(text, "extra", ["m3u.su", "http://a/1.m3u", "http://a/2.m3u", "http://a/2.m3u"])
        self.assertEqual(new, ["http://a/2.m3u"])
        self.assertEqual(srcconf.parse(out)["extra"], ["http://a/1.m3u", "http://a/2.m3u"])
        self.assertEqual(out.count("//m3u.su\n"), 1)

    def test_repo_file(self):
        from tmx import srcconf
        data = srcconf.read(os.path.join(ROOT, "config", "sources.conf"))
        self.assertTrue(data["trusted"] and data["extra"] and data["epg"] and data["m3u.su"])
        keys = [srcconf.url_key(u) for s in srcconf.SECTIONS for u in data[s]]
        self.assertEqual(len(keys), len(set(keys)), "повторы в sources.conf")
        self.assertTrue(data["options"]["playlist_max_links"].isdigit())


class Parsing(unittest.TestCase):
    def test_name_survives_commas_in_attributes(self):
        cases = {
            '#EXTINF:-1 tvg-logo="data:image/svg+xml,<svg xmlns="http://w3.org/2000/svg"><text >TV</text></svg>" ,RT Док': "RT Док",
            "#EXTINF:-1 http-user-agent=Mozilla/5.0 (KHTML, like Gecko) Chrome/130 Safari/537.36' ,FILMBOX": "FILMBOX",
            '#EXTINF:-1 group-title="Кино",Фильмы, сериалы': "Фильмы, сериалы",
        }
        for line, name in cases.items():
            e = playlist.parse_m3u("#EXTM3U\n%s\nhttp://a/1.m3u8" % line)[1][0]
            self.assertEqual(e["name"], name)
            self.assertNotIn("<", e["logo"])

    def test_junk_and_duplicates(self):
        for name in ("Кинопремьера 1369", "Кинопремьера — tinyurl 2170", "<svg ><text >TV</text></svg>", "Канал 107 Б", "42. Неизвестный поток", "Белград 12", "Russian r",
                     "Великие Луки - Перекресток", "Сафина TJ"):
            self.assertTrue(playlist.bad_name(name), name)
        for name in ("Кинопремьера", "5 канал", "24 Канал", "Канал 12 Омск", "Хабаровск ТВ", "4.1.17 НТВ"):
            self.assertFalse(playlist.bad_name(name), name)
        self.assertEqual(playlist.norm_key("4.1.17 НТВ"), playlist.norm_key("НТВ"))
        self.assertEqual(playlist.norm_key("минимакс-боевик"), playlist.norm_key("MM Боевик"))
        self.assertTrue(playlist.is_film("Матрица", "http://a/hls/film/x.m3u8"))

    def test_media_magic(self):
        self.assertTrue(health.looks_media((b"\x47" + bytes(187)) * 4))
        self.assertFalse(health.looks_media(b"<html><body>403 Forbidden</body></html>" * 30))


class Guard(unittest.TestCase):
    """Публикацию отменяет только почти пустой или битый плейлист, а не разница с прошлым разом."""

    def test_only_absolute_minimum(self):
        from tmx import publish

        def text(n):
            return "#EXTM3U\n" + "".join("#EXTINF:-1,К%d\nhttp://a/%d.m3u8\n" % (i, i) for i in range(n))

        self.assertEqual(publish.validate_new(Cfg(), text(20), 20), [])
        self.assertTrue(publish.validate_new(Cfg(), text(5), 5))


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

    def test_almost_still(self):
        frame = bytes(range(256)) + bytes(320)
        self.assertTrue(health.almost_still(frame, frame))
        self.assertTrue(health.almost_still(frame, b"\xff" * 20 + frame[20:]))     # мелкая анимация
        self.assertFalse(health.almost_still(frame, bytes(255 - x for x in frame)))
        self.assertFalse(health.almost_still(b"", b""))

    def test_dead_host_is_skipped(self):
        from tmx import stream
        old = stream._check

        def fail(*a):
            raise TimeoutError()
        stream._check = fail
        try:
            res = stream.check_all([("http://dead.test/%d" % i, []) for i in range(30)], Cfg(), 1000)
        finally:
            stream._check = old
        self.assertGreater(sum(r["err"] == "сервер не отвечает" for r in res.values()), 15)


@unittest.skipUnless(shutil.which("ffmpeg"), "нужен ffmpeg")
class StaticPicture(unittest.TestCase):
    """Настоящее видео: стоп-кадр и движущаяся картинка."""

    def frame(self, *inputs, seek=0):
        cmd = ["ffmpeg", "-v", "error"]
        for i in inputs[0]:
            cmd += ["-f", "lavfi", "-i", i]
        cmd += inputs[1] + ["-ss", str(seek), "-t", "2", "-c:v", "mpeg2video", "-f", "mpegts", "pipe:1"]
        ts = subprocess.run(cmd, capture_output=True, check=True, timeout=60).stdout
        return health.first_frame(ts)

    def test_expired_path_token(self):
        url = "https://mhd116.iptv2022.com/x/DI0MjJXuXxGssm4IDcnJxg,1792695254/streaming/bryansk_24/324/1/index.m3u8"
        self.assertEqual(health.token_state(url, now=1798600000), health.EXPIRED)
        self.assertEqual(health.token_state(url, now=1790000000), health.FRESH)

    def test_shared_key_links(self):
        for url in ("http://048e35fd.amazzin.pw/iptv/9FVBWENB9GGB326YAVUDTBMB/9106/index.m3u8",
                    "http://31hmi9qv.megogo.xyz/iptv/ZWG634UNE7NE8C/908/index.m3u8"):
            self.assertTrue(health.SHARED_KEY_RX.match(url), url)
        self.assertFalse(health.SHARED_KEY_RX.match("http://185.121.1.163:8083/Mosfilm/index.m3u8"))

    def test_undecodable_video_is_bad(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("нужен ffmpeg")
        srv, base = mockserver.start()
        old = mockserver.video
        mockserver.video = mockserver.segment       # правильные пакеты TS, но кадров в них нет
        try:
            snap = {"segs": [base + "/live/x/1.ts"], "enc": False, "key": ""}
            self.assertEqual(health.segment_probe(snap, [], Cfg(), True)[0], "NOVIDEO")
        finally:
            mockserver.video = old
            srv.shutdown()
            srv.server_close()

    def test_stub_text(self):
        for phrase in health.STUB_PHRASES:
            text = " ".join(w.split("|")[0] for w in phrase.split())
            self.assertTrue(health.is_stub_text(text), phrase)
        for text in ("Нет прав для\nПросмотра!\nКупите подписку.", "НЕТ ПРАВ, ДЛЯ... ПРОСМОТРА", "Купить подписку?",
                     "Нет активных подписок", "Вашей подписки - истёк срок. Подписка: истекла!", "Пополните, баланс",
                     "Доступ - ЗАПРЕЩЁН", "Ваш аккаунт заблокирован", "Subscription has expired."):
            self.assertTrue(health.is_stub_text(text), text)
        for text in ("Подписывайтесь на наш канал", "Права человека: просмотр передачи", "Скупить подписи"):
            self.assertFalse(health.is_stub_text(text), text)
        for url in ("http://cdntv.online/low/mwjiaxhzte/1095.m3u8",
                    "http://rr2.tvdosug.net/~201af66d572197816b137775813348e2276/1662/hlsx/pl.m3u8"):
            self.assertTrue(health.SHARED_KEY_RX.match(url), url)

    def test_black_frame(self):
        self.assertTrue(health.is_black(bytes([0]) * 576))
        self.assertFalse(health.is_black(bytes([120]) * 576))

    def test_missing_segment_is_broken(self):
        srv, base = mockserver.start()
        try:
            snap = {"segs": [base + "/nope/1", base + "/nope/2"], "enc": False, "key": ""}
            self.assertEqual(health.segment_probe(snap, [], Cfg(), True)[0], "BROKEN")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_animated_stub_and_live(self):
        stub = (["color=c=blue:s=320x180:r=25", "color=c=white:s=30x30:r=25"],
                ["-filter_complex", "overlay=x='mod(t*47,280)':y=70"])
        self.assertTrue(health.almost_still(self.frame(*stub, seek=0), self.frame(*stub, seek=21)))
        live = (["nullsrc=s=320x180:r=25,geq=lum='random(1)*255':cb=128:cr=128"], [])
        a = self.frame(*live, seek=0)
        b = self.frame(["color=c=white:s=320x180:r=25"], [])
        self.assertTrue(a and b)
        self.assertFalse(health.almost_still(a, b))


class BlackScreen(unittest.TestCase):
    def test_logo_on_black(self):
        logo = bytes([200]) * 40 + bytes([0]) * 536          # значок на 7% кадра
        self.assertFalse(health.is_black(logo))
        self.assertTrue(health.black_screen([logo], [logo, logo]))
        self.assertTrue(health.black_screen([], [logo, logo, logo]))

    def test_solid_colour_and_single_frame(self):
        green, black = bytes([150]) * 576, bytes(576)
        self.assertTrue(health.black_screen([], [green] * 3))
        self.assertFalse(health.black_screen([], [black]))   # одно затемнение — не приговор

    def test_moving_dark_scene_survives(self):
        a = bytes([200]) * 40 + bytes([0]) * 536
        b = bytes([0]) * 300 + bytes([25]) * 236 + bytes([200]) * 40
        self.assertFalse(health.black_screen([a], [b, a]))

    def test_published_link_is_verified(self):
        """Ссылка, поднявшаяся наверх после проверки, тоже смотрится — и прямые потоки тоже."""
        streams = [{"url": "http://a/1", "kind": "http", "opts": []}, {"url": "http://a/2", "kind": "http", "opts": []}]
        chans = {"x": {"name": "Канал", "key": "x", "src_groups": [], "streams": streams}}
        frame = bytes(range(256)) * 2 + bytes(64)
        old = health.direct_probe
        health.direct_probe = lambda url, *a, **k: ("NOVIDEO", []) if url.endswith("1") else ("ok", [frame])

        class C:
            def b(self, k): return True
            def i(self, k): return 2
            def f(self, k): return 0
        try:
            stats, bad = health.deep_check(C(), chans)
        finally:
            health.direct_probe = old
        self.assertEqual(bad, {"http://a/1"})
        self.assertEqual(chans["x"]["streams"][0]["url"], "http://a/2")


class Update(unittest.TestCase):
    """Полный прогон «telemix playlist-update» на тестовом сервере."""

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
            with open(os.path.join(home, "config", "sources.conf"), "w") as f:
                f.write("[trusted]\n" + base + "/list.m3u\n")
            env = dict(os.environ, TELEMIX_HOME=home, TELEMIX_WWW=www)
            run = subprocess.run([sys.executable, os.path.join(ROOT, "telemix.py"), "playlist-update"], env=env,
                                 capture_output=True, text=True, timeout=240)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            with open(os.path.join(www, "playlist_full.m3u"), encoding="utf-8") as f:
                text = f.read()
            for good in ("live/pk", "live/r1b", "live/kar", "live/p5", "live/ren"):
                self.assertIn(good, text)
            for bad in ("frozen/r1", "frozen/ntv", "stub/a", "stub/b", "stub/c", "short/m"):
                self.assertNotIn(bad, text)

            # ночь вторая: источник потерял каналы, но их потоки живы — они остаются
            def checked():
                with open(os.path.join(home, "data", "state.json"), encoding="utf-8") as f:
                    return json.load(f)["summary"]["checked"]

            first = checked()
            with open(os.path.join(home, "config", "sources.conf"), "w") as f:
                f.write("[trusted]\n" + base + "/list2.m3u\n")
            with open(os.path.join(home, "config", "telemix.conf"), "a", encoding="utf-8") as f:
                f.write("\nfinder_daily = no\n")
            skip = subprocess.run([sys.executable, os.path.join(ROOT, "telemix.py"), "playlist-update", "--nightly"], env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual((skip.returncode, checked()), (0, first), "в тот же день ночной запуск пропускается")
            with open(os.path.join(home, "config", "telemix.conf"), "a", encoding="utf-8") as f:
                f.write("\nupdate_days = 0\n")
            run = subprocess.run([sys.executable, os.path.join(ROOT, "telemix.py"), "playlist-update", "--nightly"], env=env,
                                 capture_output=True, text=True, timeout=240)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            with open(os.path.join(www, "playlist_full.m3u"), encoding="utf-8") as f:
                text = f.read()
            for good in ("live/pk", "live/r1b", "live/kar", "live/p5", "live/ren"):
                self.assertIn(good, text)
            self.assertLess(checked(), first)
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
