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
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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


def annotate(chans, state):
    for ch in chans.values():
        for s in ch["streams"]:
            s["token"] = token_state(s["url"])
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
            return {"seq": seq.group(1) if seq else "", "segs": segs[-3:], "target": int(tgt.group(1)) if tgt else 0,
                    "end": "#EXT-X-ENDLIST" in text, "enc": enc, "url": cur,
                    "total": sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))}
    except Exception as e:
        log.info("здоровье %s: %s", url[:80], e)
    return None


def frames_static(raw, size=32 * 18, need=8):
    """raw — подряд идущие серые кадры. True, если картинка не меняется."""
    n = len(raw) // size
    if n < need:
        return False
    first = raw[:size]
    return all(sum(abs(a - b) for a, b in zip(first, raw[i * size:(i + 1) * size])) / size < 1.5 for i in range(1, n))


def segment_probe(snap, opts, cfg, look, ffmpeg_sem=None):
    """(отпечаток начала свежего сегмента, картинка неподвижна?)."""
    try:
        limit = cfg.i("deep_static_mb") * 1024 * 1024 if look else 65536
        data, _ = _get(snap["segs"][-1], hdrs_from_opts(opts, cfg), max(limit, 65536), cfg.i("timeout"))
    except Exception:
        return "", False
    if len(data) < 16384:
        return "", False
    digest = hashlib.md5(data[:65536]).hexdigest()
    static = False
    if look and not snap["enc"] and shutil.which("ffmpeg"):
        try:
            with tempfile.NamedTemporaryFile(prefix="telemix-seg-") as f:   # не через канал: ffmpeg читает не всё
                f.write(data)
                f.flush()
                with (ffmpeg_sem or threading.BoundedSemaphore(1 << 20)):   # ffmpeg грузит процессор — не больше N сразу
                    out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", f.name, "-an",
                                          "-vf", "fps=2,scale=32:18,format=gray", "-frames:v", "12", "-f", "rawvideo",
                                          "pipe:1"], stdin=subprocess.DEVNULL, capture_output=True, timeout=20).stdout
            static = frames_static(out)
        except (OSError, subprocess.SubprocessError):
            pass
    return digest, static


def deep_check(cfg, chans, spin=None):
    """Убирает зависшие потоки и заглушки, подозрительные (стоп-кадр) опускает вниз.
    Возвращает (счётчики, множество плохих ссылок)."""
    stats, bad = {"frozen": 0, "stub": 0, "static": 0}, {}
    todo = [(ch, i, s) for ch in chans.values() for i, s in enumerate(ch["streams"])
            if s.get("kind") == "hls" and not VOD_RX.search(s["url"])]
    if not cfg.b("deep_check") or not todo:
        return stats, set()
    n, wait, workers = len(todo), cfg.f("deep_wait"), cfg.i("deep_workers")
    ffmpeg_n = cfg.i("deep_ffmpeg") or min(8, max(2, (os.cpu_count() or 2) * 2))
    sem = threading.BoundedSemaphore(ffmpeg_n)
    stamp = [0.0] * n
    ids = list(range(n))

    def snap_first(i):
        r = snapshot(todo[i][2]["url"], todo[i][2].get("opts", []), cfg)
        stamp[i] = time.time()
        return r

    def snap_second(i):   # у каждого потока между снимками выдерживаем полные deep_wait секунд
        left = wait - (time.time() - stamp[i])
        if left > 0:
            time.sleep(left)
        return snapshot(todo[i][2]["url"], todo[i][2].get("opts", []), cfg)

    first = pmap(snap_first, ids, workers, spin, "Проверка 1/3: первый снимок плейлистов")
    second = pmap(snap_second, ids, workers, spin,
                  "Проверка 2/3: повторный снимок (через %d с)" % wait)
    probes = pmap(lambda i: segment_probe(second[i], todo[i][2].get("opts", []), cfg, todo[i][1] == 0, sem)
                  if second[i] else ("", False), ids, workers, spin,
                  "Проверка 3/3: ищу заглушки и стоп-кадры")
    same = defaultdict(set)
    for (ch, _, _), (digest, _) in zip(todo, probes):
        if digest:
            same[digest].add(ch["key"])
    for (ch, _, s), a, b, (digest, static) in zip(todo, first, second, probes):
        if not b:
            continue
        if b["end"] and not RELAX_RX.search(ch.get("name", "")):
            bad[s["url"]] = "stub"          # у эфира нет конца: это фильм или заглушка
        elif digest and len(same[digest]) >= 3:
            bad[s["url"]] = "stub"          # одно и то же видео на трёх и более разных каналах
        elif a and not b["end"] and 0 < b["target"] * 2.5 <= cfg.f("deep_wait") and (a["seq"], a["segs"]) == (b["seq"], b["segs"]):
            bad[s["url"]] = "frozen"
        elif static:
            s["suspect"] = True
            stats["static"] += 1
    if len(bad) > max(10, len(todo) * 0.4):   # слишком много «плохих» — вероятнее сбой сети, чем потоков
        log.warning("глубокая проверка: подозрительно много плохих потоков (%d из %d), результат не применяю",
                    len(bad), len(todo))
        return stats, set()
    for k in list(chans):
        ch = chans[k]
        for s in ch["streams"]:
            if s["url"] in bad:
                stats[bad[s["url"]]] += 1
        ch["streams"] = [s for s in ch["streams"] if s["url"] not in bad]
        if not ch["streams"]:
            del chans[k]
    return stats, set(bad)
