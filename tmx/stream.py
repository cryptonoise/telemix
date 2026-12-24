# -*- coding: utf-8 -*-
"""Telemix: проверка потоков."""
import re
import subprocess
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from urllib.parse import urljoin
from urllib.parse import urlparse
from urllib.request import Request

from .base import Fail, OPENER, err_str, human_dur, log


def hdrs_from_opts(opts, cfg):
    h = {"User-Agent": cfg.s("user_agent"), "Accept": "*/*", "Accept-Encoding": "identity", "Connection": "close"}
    for o in opts:
        m = re.match(r"#EXTVLCOPT:http-user-agent=(.*)", o, re.I)
        if m:
            h["User-Agent"] = m.group(1).strip()
        m = re.match(r"#EXTVLCOPT:http-refer+er=(.*)", o, re.I)
        if m:
            h["Referer"] = m.group(1).strip()
        m = re.match(r"#EXTVLCOPT:http-origin=(.*)", o, re.I)
        if m:
            h["Origin"] = m.group(1).strip()
    return h


def open_url(url, hdrs, timeout):
    return OPENER.open(Request(url, headers=hdrs), timeout=timeout)


def read_limited(resp, limit, deadline, soft=False):
    """Читает до limit байт. По истечении дедлайна: soft=True — вернуть что есть, иначе ошибка 'slow'."""
    buf = bytearray()
    while len(buf) < limit:
        if time.time() > deadline:
            if soft and buf:
                break
            raise Fail("slow")
        # read1: не ждёт заполнения буфера, иначе «капающий» поток держал бы проверку почти бесконечно
        chunk = (getattr(resp, "read1", None) or resp.read)(min(16384, limit - len(buf)))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def sniff(d, encrypted=False):
    """Похоже ли на медиаданные? Возвращает 'video', 'audio' или None."""
    if not d:
        return None
    if encrypted:
        return "video"
    head = d[:512].lower()
    if head.startswith(b"<") or b"<html" in head or b"<!doctype" in head:
        return None
    for off in range(min(188, len(d))):  # MPEG-TS: синхробайт 0x47 каждые 188 байт
        if d[off] == 0x47 and len(d) > off + 376 and d[off + 188] == 0x47 and d[off + 376] == 0x47:
            return "video"
    if any(x in d[:64] for x in (b"ftyp", b"styp", b"moof", b"moov")):
        return "video"
    if d[:3] == b"FLV" or d[:4] == b"\x1a\x45\xdf\xa3":
        return "video"
    if d[:3] == b"ID3" or d[:4] in (b"OggS", b"fLaC") or (d[0] == 0xFF and len(d) > 1 and (d[1] & 0xE0) == 0xE0):
        return "audio"
    return None


def hls_parse(text, base):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        variants = []
        for n, l in enumerate(lines):
            if not l.startswith("#EXT-X-STREAM-INF"):
                continue
            attrs = dict(re.findall(r'([A-Z0-9\-]+)=("[^"]*"|[^,]*)', l))
            uri = next((x for x in lines[n + 1:] if not x.startswith("#")), None)
            if not uri:
                continue
            try:
                bw = int(attrs.get("BANDWIDTH") or attrs.get("AVERAGE-BANDWIDTH") or 0)
            except ValueError:
                bw = 0
            w = hgt = 0
            m = re.match(r"(\d+)x(\d+)", attrs.get("RESOLUTION", ""))
            if m:
                w, hgt = int(m.group(1)), int(m.group(2))
            variants.append({"bw": bw, "w": w, "h": hgt, "url": urljoin(base, uri)})
        return "master", variants
    segs = [urljoin(base, l) for l in lines if not l.startswith("#")]
    enc = any(l.startswith("#EXT-X-KEY") and "METHOD=NONE" not in l.upper() for l in lines)
    return "media", (segs, enc)


def _check(url, opts, cfg, sample, r):
    hdrs = hdrs_from_opts(opts, cfg)
    timeout = cfg.i("timeout")
    t0 = time.time()
    deadline = t0 + cfg.i("check_budget")
    resp = open_url(url, hdrs, timeout)
    r["lat"] = int((time.time() - t0) * 1000)
    final = resp.geturl()
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    head = read_limited(resp, 4096, deadline)
    min_bytes = cfg.i("min_bytes")
    direct = False

    if head.lstrip(b"\xef\xbb\xbf")[:7] == b"#EXTM3U":
        r["kind"] = "hls"
        text = (head + read_limited(resp, 1 << 20, deadline)).decode("utf-8", "replace")
        resp.close()
        cur, depth, enc = final, 0, False
        while True:
            kind, data = hls_parse(text, cur)
            if kind == "master":
                if not data or depth >= 3:
                    raise Fail("пустой master")
                data.sort(key=lambda v: (v["h"], v["bw"]), reverse=True)
                got = None
                for v in (data[0], data[-1]) if len(data) > 1 else (data[0],):
                    try:
                        rr = open_url(v["url"], hdrs, timeout)
                        text = read_limited(rr, 1 << 20, deadline).decode("utf-8", "replace")
                        cur = rr.geturl()
                        rr.close()
                        got = v
                        break
                    except Exception:
                        continue
                if not got:
                    raise Fail("вариант недоступен")
                if got["h"]:
                    r["res"], r["h"] = "%dx%d" % (got["w"], got["h"]), got["h"]
                r["bw"] = got["bw"]
                depth += 1
                continue
            segs, enc = data
            if re.search(r'#EXT-X-(?:SESSION-)?KEY:[^\n]*(?:SAMPLE-AES|widevine|streamingkeydelivery|edef8ba9|playready)',
                         text, re.I):
                r["drm"] = True
            if not segs:
                raise Fail("нет сегментов")
            seg = segs[-2] if len(segs) >= 2 else segs[0]
            if urlparse(seg).path.lower().endswith(".m3u8"):
                rr = open_url(seg, hdrs, timeout)
                text = read_limited(rr, 1 << 20, deadline).decode("utf-8", "replace")
                cur = rr.geturl()
                rr.close()
                depth += 1
                if depth >= 4:
                    raise Fail("вложенность m3u8")
                continue
            break
        t1 = time.time()
        rr = open_url(seg, hdrs, timeout)
        body = read_limited(rr, sample, deadline)
        rr.close()
        elapsed = max(time.time() - t1, 0.001)
    else:
        if ctype.startswith("text/") or head[:1] == b"<":
            raise Fail("html вместо видео")
        t1 = t0
        # Прямой (не HLS) поток идёт в реальном времени, поэтому читаем немного и скорость не браковкой не считаем.
        body = head + read_limited(resp, max(65536 - len(head), 0), deadline, soft=True)
        resp.close()
        elapsed = max(time.time() - t1, 0.001)
        enc = False
        direct = True
        r["kind"] = "http"

    media = sniff(body, enc)
    if media is None and ctype.startswith("audio/") and len(body) >= min_bytes:
        media = "audio"
    if media is None:
        raise Fail("не видеоданные")
    if len(body) < min_bytes:
        raise Fail("мало данных")
    r["speed"] = int(len(body) * 8 / 1000 / elapsed)
    if not direct and media != "audio" and r["speed"] < cfg.i("min_speed_kbps"):
        raise Fail("медленно %dкбит/с" % r["speed"])
    if media == "audio":
        r["kind"] = "audio"
    r["ok"] = True


DEAD_HOST = 6     # столько сетевых отказов подряд без единого ответа — остальные ссылки сервера не ждём


def check_stream(url, opts, cfg, sample, deadline_all, sems, sems_lock, hosts=None):
    r = {"ok": False, "err": "", "kind": "", "lat": 0, "speed": 0, "res": "", "h": 0, "bw": 0,
         "ts": int(time.time())}
    if time.time() > deadline_all:
        r["err"], r["skipped"] = "пропущено (лимит времени)", True
        return r
    host = urlparse(url).hostname or ""
    with sems_lock:
        sem = sems.setdefault(host, threading.Semaphore(cfg.i("per_host_limit")))
    hosts = {} if hosts is None else hosts
    with sem:
        with sems_lock:
            good, dead = hosts.setdefault(host, [0, 0])
        if not good and dead >= DEAD_HOST:
            r["err"] = "сервер не отвечает"
            return r
        try:
            _check(url, opts, cfg, sample, r)
        except Exception as e:
            r["ok"], r["err"] = False, err_str(e)
        with sems_lock:
            if r["ok"] or r["err"].startswith("HTTP"):
                hosts[host][0] += 1
            elif r["err"].startswith(("timeout", "dns", "refused", "reset", "conn")):
                hosts[host][1] += 1
    return r


def check_all(items, cfg, sample, label="проверка", spin=None):
    """items: список (url, opts). Возвращает {url: результат}."""
    if not items:
        return {}
    by_host = defaultdict(list)
    for it in items:
        by_host[urlparse(it[0]).hostname or ""].append(it)
    order, queues = [], list(by_host.values())
    while queues:  # round-robin по хостам, чтобы потоки не стояли в очереди одного сервера
        for q in list(queues):
            order.append(q.pop(0))
            if not q:
                queues.remove(q)
    results, sems, sems_lock, hosts = {}, {}, threading.Lock(), {}
    deadline_all = time.time() + cfg.i("max_run_minutes") * 60
    total, done, step = len(order), 0, max(1, len(order) // 10)
    started = last_shown = time.time()
    log.info("%s: %d потоков, %d параллельно", label, total, cfg.i("workers"))
    with ThreadPoolExecutor(max_workers=cfg.i("workers")) as ex:
        futs = {ex.submit(check_stream, u, o, cfg, sample, deadline_all, sems, sems_lock, hosts): u for u, o in order}
        for f in as_completed(futs):
            results[futs[f]] = f.result()
            done += 1
            if done % step == 0 or done == total:
                ok = sum(1 for x in results.values() if x["ok"])
                log.info("  %d/%d проверено, рабочих: %d", done, total, ok)
            if spin and (time.time() - last_shown >= 1 or done == total):
                last_shown = time.time()
                left = (last_shown - started) / done * (total - done)
                eta = ", осталось ≈ %s" % human_dur(left) if done >= 50 and left >= 1 else ""
                spin.set("%s: %d из %d, рабочих %d%s" % (
                    label, done, total, sum(1 for x in results.values() if x["ok"]), eta))
    return results


def stream_score(res, name_h, url):
    h = res.get("h") or name_h or 0
    s = min(h, 1080) / 1080 * 50 + min(res.get("speed", 0), 8000) / 8000 * 35
    s -= min(res.get("lat", 0), 3000) / 3000 * 10
    if res.get("kind") == "hls":
        s += 3
    if url.startswith("https"):
        s += 2
    return round(s, 2)


def ffprobe_resolution(url, opts, cfg):
    h = hdrs_from_opts(opts, cfg)
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
           "-of", "csv=p=0:s=x", "-user_agent", h["User-Agent"], "-rw_timeout", "8000000"]
    if "Referer" in h:
        cmd += ["-referer", h["Referer"]]
    cmd.append(url)
    try:
        out = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=14).stdout.strip().split("\n")[0]
        m = re.match(r"(\d+)x(\d+)", out)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return None
