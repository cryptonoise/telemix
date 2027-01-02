# -*- coding: utf-8 -*-
"""Telemix: «здоровье» потоков — срок жизни токенов, стабильность по истории, зависшие потоки и заглушки."""
import base64
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import os
import threading

from .base import log, pmap
from .playlist import RELAX_RX, VOD_RX
from .stream import hdrs_from_opts, hls_parse, open_url, read_limited

# ------------------------------- сроки токенов ------------------------------
JWT_RX = re.compile(r"eyJ[A-Za-z0-9_-]+\.(eyJ[A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+")
EXP_NAMES = ("exp", "expires", "expire", "expiry", "validto", "valid_to", "e")
VOLATILE = EXP_NAMES + ("token", "drmreq", "sign", "signature", "hash", "md5", "auth", "wmsauthsign", "st", "sid", "session")
EXPIRED, EXPIRING, FRESH = 2, 1, 0
# iptv2022 и подобные: /x/<подпись>,<время окончания>/streaming/… — после срока вместо эфира заглушка
PATH_EXP_RX = re.compile(r"/[A-Za-z0-9_-]{16,},(\d{10})(?=/)")
# http://сервер/iptv/КЛЮЧ/номер/index.m3u8 — платные подписки с чужими ключами: вместо эфира чёрный экран
SHARED_KEY_RX = re.compile(r"^https?://(?:[^/]+/iptv/[A-Z0-9]{12,32}/\d+/index\.m3u8"
                           r"|(?:[^/]*\.)?cdntv\.online/[^/]+/[a-z0-9]{8,32}/\d+\.m3u8"
                           r"|(?:[^/]*\.)?tvdosug\.net/~)")
# Надписи на заглушках платных сервисов (читаются с кадра, если есть tesseract). Любой строки достаточно.
# Слово — это начало слова (окончания любые), «а|б» — варианты. Знаки препинания, регистр,
# переносы строк и «ё» не важны. Чтобы добавить надпись, допишите строку.
STUB_PHRASES = (
    "недостаточн средств",
    "средств недостаточн",
    "нет активн подписк|подписок",
    "подписк|подписок неактивн|неоплачен|законч|истек|отключ|приостанов",
    "подписк|подписок не активн|оплачен",
    "пополни баланс|счет",
    "оплати подписк|подписок|услуг|доступ",
    "купи подписк|подписок",
    "нет прав для|на просмотр",
    "доступ запрещ|закрыт|заблокирован|ограничен|приостановлен",
    "аккаунт|ключ|плейлист заблокирован|недейств|устарел",
    "аккаунт|ключ|плейлист не действ",
    "срок действ|подписк|подписок истек",
    "no active subscription",
    "subscription expired",
    "subscription has expired",
    "insufficient funds",
)
STUB_TEXT_RX = re.compile(r"\b(?:%s)" % "|".join(
    " ".join(r"(?:%s)\w*" % word for word in phrase.split()) for phrase in STUB_PHRASES))


def is_stub_text(text):
    words = re.sub(r"[\W_]+", " ", text.lower().replace("ё", "е"))
    return bool(STUB_TEXT_RX.search(words))


RADIO_RX = re.compile(r"радио|radio|(?<![a-zа-я])(?:fm|фм)(?![a-zа-я])", re.I)


def token_expiry(url):
    """Время окончания токена из ссылки (unix) или 0, если его там нет."""
    stamps = []
    for m in JWT_RX.finditer(url):
        try:
            raw = m.group(1) + "=" * (-len(m.group(1)) % 4)
            stamps.append(int(json.loads(base64.urlsafe_b64decode(raw))["exp"]))
        except (ValueError, KeyError, TypeError):
            pass
    for k, v in parse_qsl(urlsplit(url).query):
        if k.lower() in EXP_NAMES and re.match(r"\d{10}$", v) and 1500000000 < int(v) < 2500000000:
            stamps.append(int(v))
    for v in PATH_EXP_RX.findall(urlsplit(url).path):
        if 1500000000 < int(v) < 2500000000:
            stamps.append(int(v))
    return min(stamps) if stamps else 0


def token_state(url, now=None, horizon=26 * 3600):
    """EXPIRED — уже просрочен, EXPIRING — умрёт до следующего обновления, FRESH — всё в порядке."""
    exp = token_expiry(url)
    if not exp:
        return FRESH
    now = now or time.time()
    return EXPIRED if exp <= now else EXPIRING if exp <= now + horizon else FRESH


# ------------------------------- стабильность -------------------------------
HISTORY_LEN = 14      # помним последние 14 проверок (две недели ежедневных обновлений)


def stream_id(url):
    """Ссылка без меняющихся токенов — чтобы история копилась и при ежедневной смене подписи."""
    p = urlsplit(JWT_RX.sub("T", url))
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() not in VOLATILE]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))


def remember(state, outcomes):
    """outcomes: {url: True/False}. Дописывает по одной отметке на поток за обновление."""
    hist = state.setdefault("history_ok", {})
    now = int(time.time())
    merged = {}
    for url, ok in outcomes.items():
        sid = stream_id(url)
        merged[sid] = merged.get(sid, False) or ok
    for sid, ok in merged.items():
        rec = hist.setdefault(sid, {"h": "", "seen": now})
        rec["h"] = (rec["h"] + ("1" if ok else "0"))[-HISTORY_LEN:]
        rec["seen"] = now
    for sid in [s for s, r in hist.items() if now - r["seen"] > 30 * 86400]:
        del hist[sid]


def stability(state, url):
    """(уровень 0..2, ненадёжен?). Пока проверок меньше трёх — поток считается средним."""
    h = state.get("history_ok", {}).get(stream_id(url), {}).get("h", "")
    if len(h) < 3:
        return 1, False
    ratio = h.count("1") / len(h)
    return (2 if ratio >= 0.9 else 1 if ratio >= 0.6 else 0), (len(h) >= 4 and ratio < 0.5)


def annotate(chans, state, horizon=26 * 3600, drm_skip=False):
    for k in list(chans):
        ch = chans[k]
        if drm_skip:        # DRM, объявленный только в манифесте, плеер без ключей тоже не откроет
            ch["streams"] = [s for s in ch["streams"] if not s.get("drm")]
            if not ch["streams"]:
                del chans[k]
                continue
        for s in ch["streams"]:
            s["token"] = token_state(s["url"], horizon=horizon)
            s["slow"] = bool(s.get("bw") and s.get("speed") and s["speed"] * 1000 < s["bw"])
            s["stab"], s["flaky"] = stability(state, s["url"])


# ------------------------------- зависшие и заглушки ------------------------
def _get(url, hdrs, limit, timeout):
    resp = open_url(url, hdrs, timeout)
    try:
        return read_limited(resp, limit, time.time() + timeout * 2, soft=True), resp.geturl()
    finally:
        resp.close()


def snapshot(url, opts, cfg):
    """Состояние HLS-плейлиста: номер, последние сегменты, длительность. None — не HLS или не ответил."""
    hdrs = hdrs_from_opts(opts, cfg)
    try:
        cur = url
        for _ in range(4):
            body, cur = _get(cur, hdrs, 1 << 20, cfg.i("timeout"))
            text = body.decode("utf-8", "replace")
            if not text.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
                return None
            kind, data = hls_parse(text, cur)
            if kind == "master":
                if not data:
                    return None
                cur = max(data, key=lambda v: (v["h"], v["bw"]))["url"]
                continue
            segs, enc = data
            if not segs:
                return None
            seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
            tgt = re.search(r"#EXT-X-TARGETDURATION:(\d+)", text)
            key = re.search(r'#EXT-X-KEY:METHOD=AES-128,[^\n]*?URI="([^"]+)"', text)
            init = re.search(r'#EXT-X-MAP:[^\n]*?URI="([^"]+)"', text)
            return {"init": urljoin(cur, init.group(1)) if init else "", "key": urljoin(cur, key.group(1)) if key else "", "seq": seq.group(1) if seq else "", "segs": segs[-3:], "target": int(tgt.group(1)) if tgt else 0,
                    "end": "#EXT-X-ENDLIST" in text, "enc": enc, "url": cur,
                    "total": sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))}
    except Exception as e:
        log.info("здоровье %s: %s", url[:80], e)
    return None


PLAYER_UA = "ExoPlayerLib/2.19.1 (Linux;Android 13)"   # так представляется большинство плееров на Android
HEAD = 768 * 1024      # начала куска хватает на первый (опорный) кадр
FULL = 8 * 1024 * 1024  # весь кусок — прежде чем признать, что картинки в нём нет


def almost_still(a, b):
    """Два кадра с разницей во времени: фон тот же (90% точек не изменились) — стоп-кадр или анимированная заглушка.
    У живого эфира за 20-30 секунд меняется гораздо больше."""
    if not a or len(a) != len(b):
        return False
    return sum(1 for x, y in zip(a, b) if abs(x - y) <= 6) >= 0.9 * len(a)


FRAME = 32 * 18


def _ffmpeg_frames(args, ffmpeg_sem, count, timeout):
    """Кадры 32x18 в оттенках серого, по два на секунду видео."""
    out = b""
    try:
        with (ffmpeg_sem or threading.BoundedSemaphore(1)):
            out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-threads", "1"] + args +
                                 ["-an", "-vf", "fps=2,scale=32:18,format=gray", "-frames:v", str(count),
                                  "-f", "rawvideo", "pipe:1"],
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired as e:
        out = e.stdout or b""
    except (OSError, subprocess.SubprocessError):
        pass
    return [out[i:i + FRAME] for i in range(0, len(out) - FRAME + 1, FRAME)]


def video_frames(data, ffmpeg_sem=None, count=10):
    """Несколько кадров из скачанного куска видео ([] — декодировать не получилось)."""
    if not shutil.which("ffmpeg"):
        return []
    with tempfile.NamedTemporaryFile(prefix="telemix-seg-") as f:   # не через канал: ffmpeg читает не всё
        f.write(data)
        f.flush()
        return _ffmpeg_frames(["-i", f.name], ffmpeg_sem, count, 30)


def url_frames(url, hdrs, ffmpeg_sem=None, count=10):
    """Кадры прямо по ссылке: шифрованный HLS (AES-128) ffmpeg расшифровывает сам."""
    if not shutil.which("ffmpeg"):
        return []
    args = ["-rw_timeout", "8000000", "-user_agent", hdrs["User-Agent"]]
    extra = "".join("%s: %s\r\n" % (k, hdrs[k]) for k in ("Referer", "Origin") if k in hdrs)
    if extra:
        args += ["-headers", extra]
    return _ffmpeg_frames(args + ["-allowed_extensions", "ALL", "-t", "6", "-i", url], ffmpeg_sem, count, 30)


def first_frame(data, ffmpeg_sem=None):
    """Первый кадр куска видео (b'' — не получилось)."""
    frames = video_frames(data, ffmpeg_sem, 1)
    return frames[0] if frames else b""


def is_blank(frame):
    """Чёрный или одноцветный кадр (в том числе с мелким значком в углу)."""
    if not frame:
        return False
    mid = sorted(frame)[len(frame) // 2]
    return is_black(frame) or sum(1 for x in frame if abs(x - mid) <= 6) >= 0.97 * len(frame)


def black_screen(before, now, relax=False):
    """Пустой экран по кадрам двух снимков. Один-единственный кадр ничего не доказывает:
    это может быть затемнение между передачами."""
    frames = list(before) + list(now)
    if not now or len(frames) < 2 or (not before and len(now) < 3):
        return False
    if all(is_blank(f) for f in frames):
        return True
    # чёрный фон с логотипом или надписью: светлого меньше 10% и картинка не движется
    return (not relax and len(frames) >= 3
            and all(sum(1 for x in f if x > 32) < 0.10 * len(f) and almost_still(frames[0], f) for f in frames))


def screen_text(data, ffmpeg_sem=None):
    """Надписи на первом кадре куска (b"" и отсутствие tesseract дают пустую строку)."""
    if not (shutil.which("ffmpeg") and shutil.which("tesseract")):
        return ""
    try:
        with tempfile.NamedTemporaryFile(prefix="telemix-seg-") as f:
            f.write(data)
            f.flush()
            with (ffmpeg_sem or threading.BoundedSemaphore(1)):
                png = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", f.name, "-an",
                                      "-frames:v", "1", "-vf", "scale=960:-2,format=gray", "-f", "image2pipe",
                                      "-c:v", "png", "pipe:1"],
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=20).stdout
                if not png:
                    return ""
                out = subprocess.run(["tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm", "11"], input=png,
                                     capture_output=True, timeout=30, env=dict(os.environ, OMP_THREAD_LIMIT="1")).stdout
        return " ".join(out.decode("utf-8", "replace").split())
    except (OSError, subprocess.SubprocessError):
        return ""


def looks_media(data):
    """Похоже ли начало куска на то, что умеет играть плеер: MPEG-TS, fMP4, AAC/MP3, MPEG-PS."""
    if any(data[i] == data[i + 188] == data[i + 376] == 0x47 for i in range(min(940, max(0, len(data) - 376)))):
        return True
    return (data[4:8] in (b"ftyp", b"styp", b"moof", b"sidx", b"emsg", b"prft", b"free") or data[:3] == b"ID3"
            or data[:4] == b"\x00\x00\x01\xba" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0))


def is_black(frame):
    """Кадр практически чёрный: светлее тёмно-серого меньше 2% точек."""
    return bool(frame) and sum(1 for x in frame if x > 32) < 0.02 * len(frame)


def audio_only(data):
    """В куске есть звук, но нет видео — на экране будет чёрный экран."""
    if not shutil.which("ffprobe"):
        return False
    try:
        with tempfile.NamedTemporaryFile(prefix="telemix-seg-") as f:
            f.write(data)
            f.flush()
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", f.name],
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=20).stdout
        return b"audio" in out and b"video" not in out
    except (OSError, subprocess.SubprocessError):
        return False


def segment_probe(snap, opts, cfg, look, ffmpeg_sem=None, ocr=True, limit=HEAD):
    """(отпечаток начала свежего куска, кадры из него — только если look).
    Отпечаток BROKEN — куски не скачиваются или в них не видео, NOVIDEO — только звук, TEXT — надпись заглушки."""
    data = None
    for seg in list(reversed(snap["segs"]))[:2]:     # свежий кусок, при неудаче — предыдущий
        try:
            data, _ = _get(seg, hdrs_from_opts(opts, cfg), limit if look and not snap["enc"] else 65536, cfg.i("timeout"))
        except Exception as e:
            log.info("кусок не скачался %s: %s", seg[:80], e)
            continue
        if len(data) >= 752:
            break
    if data is None or len(data) < 752:      # плейлист отвечает, а видео не отдаётся
        return "BROKEN", []
    if snap["enc"] and snap.get("key"):
        try:
            key, _ = _get(snap["key"], hdrs_from_opts(opts, cfg), 64, cfg.i("timeout"))
        except Exception:
            key = b""
        if len(key) != 16:       # без ключа плеер будет крутить колесо бесконечно
            return "BROKEN", []
    elif not snap["enc"] and not looks_media(data):
        return "BROKEN", []     # вместо видео — страница с ошибкой или мусор
    if snap["enc"]:      # картинку шифрованного потока смотрим по ссылке: ffmpeg сам берёт ключ
        frames = url_frames(snap["url"], hdrs_from_opts(opts, cfg), ffmpeg_sem) if look else []
        return hashlib.md5(data[:65536]).hexdigest(), frames
    if len(data) < 16384:
        return "", []
    init = b""
    if look and snap.get("init"):        # fMP4 без заголовка не декодируется
        try:
            init, _ = _get(snap["init"], hdrs_from_opts(opts, cfg), 1 << 20, cfg.i("timeout"))
        except Exception:
            pass
    frames = video_frames(init + data, ffmpeg_sem) if look else []
    if look and not frames and shutil.which("ffmpeg"):
        if audio_only(init + data):
            return "NOVIDEO", []
        if data[:1] == b"G" or init:
            for seg in list(reversed(snap["segs"]))[:2]:
                try:
                    full, _ = _get(seg, hdrs_from_opts(opts, cfg), FULL, cfg.i("timeout"))
                except Exception:
                    continue
                frames = video_frames(init + full, ffmpeg_sem)
                if frames:
                    data = full
                    break
            if not frames:        # ни одного читаемого кадра: шифрованный или пустой поток
                return "NOVIDEO", []
    if look and ocr and frames and is_stub_text(screen_text(init + data, ffmpeg_sem)):
        return "TEXT", []
    return hashlib.md5(data[:65536]).hexdigest(), frames


def direct_probe(url, opts, cfg, ffmpeg_sem=None, limit=2 << 20):
    """То же для прямых (не HLS) потоков: MPEG-TS и подобных."""
    try:
        data, _ = _get(url, hdrs_from_opts(opts, cfg), limit, cfg.i("timeout"))
    except Exception as e:
        log.info("прямой поток не ответил %s: %s", url[:80], e)
        return "DEAD", []
    if len(data) < 752 or not looks_media(data) and data.lstrip()[:1] == b"<":
        return "BROKEN", []
    frames = video_frames(data, ffmpeg_sem)
    if not frames:
        return ("NOVIDEO" if shutil.which("ffmpeg") and audio_only(data) else ""), []
    if is_stub_text(screen_text(data, ffmpeg_sem)):
        return "TEXT", []
    return hashlib.md5(data[:65536]).hexdigest(), frames


def _radio(ch):
    return bool(RADIO_RX.search(" ".join([ch.get("name", "")] + list(ch.get("src_groups", [])))))


def deep_check(cfg, chans, spin=None, order=None):
    """Убирает зависшие потоки и заглушки, подозрительные (стоп-кадр) опускает вниз.
    Возвращает (счётчики, множество плохих ссылок)."""
    stats, bad = {"frozen": 0, "stub": 0, "static": 0, "dead": 0, "broken": 0, "black": 0}, {}
    if order:                     # первой должна стоять та ссылка, что пойдёт в плейлист
        for ch in chans.values():
            order(ch["streams"])
    todo = [(ch, i, s) for ch in chans.values() for i, s in enumerate(ch["streams"])
            if s.get("kind") == "hls" and not VOD_RX.search(s["url"])]
    if not cfg.b("deep_check") or not chans:
        return stats, set()
    n, wait, workers = len(todo), cfg.f("deep_wait"), cfg.i("deep_workers")
    ffmpeg_n = cfg.i("deep_ffmpeg") or min(8, max(2, (os.cpu_count() or 2) * 2))
    sem = threading.BoundedSemaphore(ffmpeg_n)
    stamp = [0.0] * n
    limit = max(1, cfg.i("deep_static_mb")) << 20
    ids = list(range(n))

    early = [[]] * n   # кадры из первого снимка

    def snap_first(i):
        opts = todo[i][2].get("opts", [])
        r = snapshot(todo[i][2]["url"], opts, cfg)
        stamp[i] = time.time()
        if r and todo[i][1] == 0:
            early[i] = segment_probe(r, opts, cfg, True, sem, ocr=False)[1]
        return r

    def snap_second(i):   # полные deep_wait секунд между снимками; представляемся уже как плеер
        left = wait - (time.time() - stamp[i])
        if left > 0:
            time.sleep(left)
        opts = todo[i][2].get("opts", [])
        if not any("user-agent" in o.lower() for o in opts):
            opts = opts + ["#EXTVLCOPT:http-user-agent=" + PLAYER_UA]
        # не ответил — ещё одна попытка, прежде чем считать поток мёртвым
        return snapshot(todo[i][2]["url"], opts, cfg) or snapshot(todo[i][2]["url"], opts, cfg)

    first = pmap(snap_first, ids, workers, spin, "Проверка 1/3: первый снимок плейлистов")
    second = pmap(snap_second, ids, workers, spin,
                  "Проверка 2/3: повторный снимок (через %d с)" % wait)
    probes = pmap(lambda i: segment_probe(second[i], todo[i][2].get("opts", []), cfg, todo[i][1] == 0, sem, limit=limit)
                  if second[i] else ("", []), ids, workers, spin,
                  "Проверка 3/3: сравниваю кадры, ищу заглушки")
    same = defaultdict(set)
    for (ch, _, _), (digest, _) in zip(todo, probes):
        if digest and digest not in ("BROKEN", "NOVIDEO", "TEXT"):
            same[digest].add(ch["key"])
    for (ch, _, s), a, b, (digest, frames), before in zip(todo, first, second, probes, early):
        if not b:           # «плееру» не отвечает дважды: в Televizo был бы чёрный экран
            bad[s["url"]] = "dead"
            continue
        if digest == "BROKEN":
            bad[s["url"]] = "broken"
        elif digest == "TEXT":
            bad[s["url"]] = "stub"          # на экране «недостаточно средств», «нет подписки» и т. п.
        elif (digest == "NOVIDEO" or black_screen(before, frames, bool(RELAX_RX.search(ch.get("name", "")))))\
                and not _radio(ch):
            bad[s["url"]] = "black"         # только звук или чёрная картинка в обоих снимках
        elif b["end"] and not RELAX_RX.search(ch.get("name", "")):
            bad[s["url"]] = "stub"          # у эфира нет конца: это фильм или заглушка
        elif digest and len(same[digest]) >= 3:
            bad[s["url"]] = "stub"          # одно и то же видео на трёх и более разных каналах
        elif a and not b["end"] and 0 < b["target"] * 2 <= cfg.f("deep_wait") and (a["seq"], a["segs"]) == (b["seq"], b["segs"]):
            bad[s["url"]] = "frozen"
        elif a and a["segs"][-1] != b["segs"][-1] and before and frames and almost_still(before[0], frames[0]):
            s["suspect"] = True
            stats["static"] += 1
    # Порядок ссылок после проверки меняется. Картинку должна пройти именно та, что окажется первой.
    # Сюда же попадают прямые (не HLS) потоки.
    looked = set(s["url"] for _, i, s in todo if i == 0)

    def top(ch):
        live = [s for s in ch["streams"] if s["url"] not in bad]
        if order:
            order(live)
        return live[0] if live else None

    def unchecked(s, ch):
        return (s and s["url"] not in looked and s.get("kind") in ("hls", "http")
                and not VOD_RX.search(s["url"]) and not _radio(ch))

    def verify(ch):
        s = top(ch)
        while unchecked(s, ch):
            looked.add(s["url"])
            url, opts = s["url"], s.get("opts", [])
            relax = bool(RELAX_RX.search(ch.get("name", "")))
            if s["kind"] == "hls":
                snap = snapshot(url, opts, cfg)
                if not snap:
                    bad[url] = "dead"
                    s = top(ch)
                    continue
                digest, frames = segment_probe(snap, opts, cfg, True, sem, limit=limit)
            else:
                digest, frames = direct_probe(url, opts, cfg, sem, limit)
            if digest == "DEAD":
                bad[url] = "dead"
            elif digest == "BROKEN":
                bad[url] = "broken"
            elif digest == "TEXT":
                bad[url] = "stub"
            elif digest == "NOVIDEO" or black_screen([], frames, relax):
                bad[url] = "black"
            elif not frames or all(is_blank(f) for f in frames):
                s["suspect"] = True      # картинку увидеть не удалось — уступает проверенным
            s = top(ch)

    pending = [ch for ch in chans.values() if unchecked(top(ch), ch)]
    pmap(lambda i: verify(pending[i]), list(range(len(pending))), workers, spin,
         "Проверяю картинку у ссылок, идущих в плейлист")
    # Слишком много молчащих — вероятнее сбой сети: такие не трогаем. То, что увидели своими глазами
    # (заглушка, чёрный экран), убираем всегда.
    network = [u for u, why in bad.items() if why in ("dead", "broken")]
    if len(network) > max(10, len(looked | set(x["url"] for _, _, x in todo)) * 0.4):
        log.warning("глубокая проверка: подозрительно много неотвечающих потоков (%d из %d), их не удаляю",
                    len(network), len(looked))
        for u in network:
            del bad[u]
    for k in list(chans):
        ch = chans[k]
        for s in ch["streams"]:
            if s["url"] in bad:
                stats[bad[s["url"]]] += 1
        ch["streams"] = [s for s in ch["streams"] if s["url"] not in bad]
        if not ch["streams"]:
            del chans[k]
    return stats, set(bad)
