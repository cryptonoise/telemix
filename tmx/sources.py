# -*- coding: utf-8 -*-
"""Telemix: скачивание источников и агрегатор m3u.su."""
import gzip
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from html import unescape as html_unescape

from .base import Fail, err_str, http_get, log, safe_url, short_url
from .playlist import parse_playlist


M3USU = "https://m3u.su"


def parse_m3usu_page(page):
    """Из HTML главной страницы m3u.su достаёт карточки плейлистов: код, название, online %, 18+, ТВ-программа."""
    marks, seen = [], set()
    for m in re.finditer(r"""href=["'](?:https?://m3u\.su)?/([A-Za-z0-9_\-]+)/details["']""", page):
        if m.group(1) not in seen:
            seen.add(m.group(1))
            marks.append((m.start(), m.group(1)))
    res = {}
    for i, (pos, code) in enumerate(marks):
        end = min(marks[i + 1][0] if i + 1 < len(marks) else pos + 3000, pos + 3000)
        chunk = page[pos:end]
        text = re.sub(r"\s+", " ", html_unescape(re.sub(r"<[^>]+>", " ", chunk)))
        hm = re.search(r"<h[1-6][^>]*>(.*?)</h[1-6]>", chunk, re.S | re.I)
        name = html_unescape(re.sub(r"<[^>]+>", "", hm.group(1))).strip() if hm else code
        online = re.search(r"(\d{1,3})\s*%", text)
        cnt = re.search(r"(\d[\d ]*)\s*канал", text)
        res[code] = {"name": name, "text": text, "online": int(online.group(1)) if online else None,
                     "offline": bool(re.search(r"offline", text, re.I)) and not online,
                     "adult": bool(re.search(r"18\s*\+", text)), "epg": "ТВ-программа" in text,
                     "channels": int(cnt.group(1).replace(" ", "")) if cnt else None}
    return res


def crawl_m3usu(cfg, opts):
    """Обходит страницы m3u.su, отбирает живые плейлисты. Возвращает (список ссылок, сводка)."""
    items = {}
    for n in range(1, 16):
        url = M3USU + ("/" if n == 1 else "/page/%d" % n)
        try:
            page = http_get(url, 30, ua=cfg.s("user_agent")).decode("utf-8", "replace")
        except Exception:
            if n == 1:
                raise
            break
        found = parse_m3usu_page(page)
        new = [c for c in found if c not in items]
        if not new:
            break
        items.update({c: found[c] for c in new})
    if not items:
        raise Fail("не удалось разобрать страницу m3u.su (изменилась вёрстка?)")
    min_online = int(opts.get("min_online", cfg.i("m3usu_min_online")))
    max_ch = int(opts.get("max_channels", cfg.i("m3usu_max_channels")))
    try:
        skip = re.compile(cfg.s("m3usu_skip"), re.I)
    except re.error:
        skip = None
    picked, skipped = [], Counter()
    for code, it in items.items():
        low = (it["name"] + " " + it["text"]).lower()
        if it["adult"]:
            skipped["18+"] += 1
        elif it["offline"] or (it["online"] is not None and it["online"] < min_online):
            skipped["недоступны"] += 1
        elif it["channels"] and it["channels"] > max_ch:
            skipped["слишком большие"] += 1
        elif skip and skip.search(low):
            skipped["не RU / камеры / сборники"] += 1
        else:
            trusted = bool(re.search(r"росси|russia|русск|(?<![\w])рф(?![\w])|(?<![\w])ru(?![\w])", low))
            picked.append({"url": "%s/%s" % (M3USU, code), "trusted": trusted})
    return picked, {"total": len(items), "picked": len(picked), "skipped": dict(skipped)}


def expand_sources(cfg, lines):
    """Строки источников -> список ссылок на плейлисты. Строка 'm3u.su' разворачивается в живые плейлисты агрегатора."""
    urls, notes = [], []
    for l in lines:
        if re.match(r"^(?:https?://)?m3u\.su/?(?:\s|$)", l, re.I):
            opts = dict(t.split("=", 1) for t in l.split()[1:] if "=" in t)
            try:
                got, info = crawl_m3usu(cfg, opts)
                urls += got
                notes.append("m3u.su: найдено %d плейлистов, взято %d" % (info["total"], info["picked"]))
            except Exception as e:
                notes.append("m3u.su: пропущен (%s)" % err_str(e))
        else:
            tok = l.split()
            urls.append({"url": safe_url(tok[0]), "trusted": "trusted" in [t.lower() for t in tok[1:]]})
    seen, out = set(), []
    for u in urls:
        if u["url"] not in seen:
            seen.add(u["url"])
            out.append(u)
    return out, notes


def fetch_sources(cfg, specs):
    def one(spec):
        u = spec["url"]
        try:
            data = http_get(u, 60, max_bytes=cfg.i("playlist_max_mb") * 1024 * 1024, ua=cfg.s("user_agent"))
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            header, entries = parse_playlist(data.decode("utf-8", "replace"))
            if len(entries) > cfg.i("playlist_max_links"):
                return {"url": u, "ok": False, "entries": [], "epg": [], "trusted": False,
                        "err": "ссылок %d, больше %d — пропущен" % (len(entries), cfg.i("playlist_max_links"))}
            if not entries:
                return {"url": u, "ok": False, "err": "нет каналов (не M3U?)", "entries": [], "epg": [], "trusted": False}
            epg = [x.strip() for k in ("url-tvg", "x-tvg-url") for x in header.get(k, "").split(",") if x.strip()]
            return {"url": u, "ok": True, "err": "", "entries": entries, "epg": epg, "trusted": spec["trusted"]}
        except Exception as e:
            return {"url": u, "ok": False, "err": err_str(e), "entries": [], "epg": [], "trusted": False}

    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(one, specs))
    for r in res:
        log.info("источник %s: %s", short_url(r["url"]),
                 ("%d записей" % len(r["entries"])) if r["ok"] else "ОШИБКА " + r["err"])
    return res
