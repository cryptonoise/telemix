# -*- coding: utf-8 -*-
"""Telemix: программа передач."""
import gzip
import os
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
import zlib
from collections import defaultdict
from urllib.request import Request
from xml.sax.saxutils import escape as xml_escape

from . import srcconf
from .base import Fail, OPENER, VERSION, err_str, log, short_url
from .playlist import loose_key, norm_key, read_list_file, translit


# ----------------------------------------------------------------------------
# EPG
# ----------------------------------------------------------------------------
def download_epg(url, cfg, dest):
    req = Request(url, headers={"User-Agent": cfg.s("user_agent"), "Accept-Encoding": "identity"})
    limit = cfg.i("epg_max_mb") * 1024 * 1024
    size = 0
    with OPENER.open(req, timeout=60) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(262144)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise Fail("EPG больше лимита")
            f.write(chunk)
    return size


def build_epg(cfg, chans, extra_urls, out_path, spin=None):
    """Склеивает EPG из нескольких XMLTV-источников для найденных каналов."""
    urls = srcconf.read()["epg"] + read_list_file("epg_sources_found.txt")
    for u in extra_urls[:8]:  # ссылки url-tvg из самих плейлистов — не больше 8
        if u not in urls:
            urls.append(u)
    stats = {"sources": [], "channels": 0, "programmes": 0}
    if not urls:
        return None, stats
    by_name, by_id, by_loose = defaultdict(list), defaultdict(list), defaultdict(list)
    used_ids = set()
    for key, ch in chans.items():
        base = translit(key)
        eid, n = base, 2
        while eid in used_ids:
            eid, n = "%s%d" % (base, n), n + 1
        used_ids.add(eid)
        ch["eid"] = eid
        for mk in ch["match_keys"]:
            by_name[mk].append(key)
            by_loose[loose_key(mk)].append(key)
        for t in ch["src_tvg"]:
            by_id[t].append(key)
    got = {}  # ключ канала -> индекс источника, давшего программу
    t_from = time.strftime("%Y%m%d%H%M%S", time.localtime(time.time() - 86400))
    t_to = time.strftime("%Y%m%d%H%M%S", time.localtime(time.time() + cfg.i("epg_days") * 86400))
    spool = tempfile.TemporaryFile()
    for si, url in enumerate(urls):
        if spin:
            spin.set("Скачиваю и сопоставляю программу", si + 1, len(urls))
        st = {"url": url, "ok": False, "channels": 0, "programmes": 0, "err": ""}
        stats["sources"].append(st)
        tmp = tempfile.NamedTemporaryFile(delete=False, prefix="epg-")
        tmp.close()
        try:
            download_epg(url, cfg, tmp.name)
            with open(tmp.name, "rb") as fh:
                magic = fh.read(2)
            f = gzip.open(tmp.name, "rb") if magic == b"\x1f\x8b" else open(tmp.name, "rb")
            idmap = {}
            root = None
            try:
                for ev, el in ET.iterparse(f, events=("start", "end")):
                    if root is None:
                        root = el
                    if ev != "end":
                        continue
                    if el.tag == "channel":
                        cid = el.get("id") or ""
                        target = None
                        for k in by_id.get(cid, []):
                            target = k
                            break
                        if target is None:
                            for dn in el.findall("display-name"):
                                nk = norm_key(dn.text or "")
                                ks = by_name.get(nk) or by_loose.get(loose_key(nk), [])
                                if ks:
                                    target = ks[0]
                                    break
                        if target is not None and got.get(target, si) == si:
                            idmap[cid] = target
                        root.clear()
                    elif el.tag == "programme":
                        key = idmap.get(el.get("channel") or "")
                        if key and got.get(key, si) == si:
                            start = (el.get("start") or "")[:14]
                            if t_from <= start <= t_to:
                                el.set("channel", chans[key]["eid"])
                                spool.write(ET.tostring(el, encoding="utf-8") + b"\n")
                                got[key] = si
                                st["programmes"] += 1
                        root.clear()
            except (ET.ParseError, EOFError, zlib.error, OSError) as e:
                st["err"] = "файл оборван: %s" % type(e).__name__  # то, что успели прочитать, сохраняем
            finally:
                f.close()
            st["channels"] = len([1 for k, v in got.items() if v == si])
            st["ok"] = st["programmes"] > 0
            if not st["ok"] and not st["err"]:
                st["err"] = "нет подходящих программ"
        except Exception as e:
            st["err"] = err_str(e)
        finally:
            os.unlink(tmp.name)
        log.info("EPG %s: %s", short_url(url), ("каналов %d, передач %d" % (st["channels"], st["programmes"]))
                 if st["ok"] else "ошибка: " + st["err"])
    stats["channels"], stats["programmes"] = len(got), sum(s["programmes"] for s in stats["sources"])
    if not got:
        spool.close()
        return None, stats
    with gzip.open(out_path, "wb") as gz:
        gz.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="telemix.py %s">\n' % VERSION.encode())
        for key in sorted(got):
            ch = chans[key]
            gz.write(('<channel id="%s"><display-name>%s</display-name></channel>\n' % (
                ch["eid"], xml_escape(ch["name"]))).encode("utf-8"))
        spool.seek(0)
        shutil.copyfileobj(spool, gz)
        gz.write(b"</tv>\n")
    spool.close()
    for key in got:
        chans[key]["tvg_id"] = chans[key]["eid"]
    return out_path, stats
