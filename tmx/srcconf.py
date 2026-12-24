# -*- coding: utf-8 -*-
"""Telemix: единый файл источников config/sources.conf — секции [options], [m3u.su], [trusted], [extra], [epg]."""
import os
import re

from .base import CONF_DIR, DEFAULT_CONF_DIR, atomic_write, conf_path, safe_url

SECTIONS = ("m3u.su", "trusted", "extra", "epg")
M3USU_URL = "https://m3u.su"


def url_key(url):
    """Одинаковые ссылки в разной записи дают один ключ (m3u.su, https://m3u.su/, github.com/…/blob/… и т. п.)."""
    if re.match(r"^(https?://)?m3u\.su/?$", url.split()[0], re.I):
        return "m3u.su"
    p = safe_url(url.split()[0])
    return re.sub(r"^https?://", "", p).rstrip("/")


def parse(text):
    out, cur = {s: [] for s in SECTIONS}, None
    out["options"] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^\[([\w.]+)\]$", line)
        if m:
            cur = m.group(1).lower()
            continue
        line = line.split(" #")[0].strip()
        if cur == "options":
            k, sep, v = line.partition("=")
            if sep:
                out["options"][k.strip()] = v.strip()
        elif cur in SECTIONS:
            out[cur].append(line.split()[0])
    return out


def read(path=None):
    try:
        with open(path or conf_path("sources.conf"), encoding="utf-8") as f:
            return parse(f.read())
    except OSError:
        return parse("")


def playlist_lines(data=None):
    """Строки для загрузчика: сначала агрегатор, затем основные (trusted) и дополнительные плейлисты."""
    data = data or read()
    lines = ["m3u.su"] if data["m3u.su"] else []
    lines += [u + "  trusted" for u in data["trusted"]]
    lines += data["extra"]
    seen, out = set(), []
    for l in lines:
        if url_key(l) not in seen:
            seen.add(url_key(l))
            out.append(l)
    return out


def add_links(text, section, urls):
    """Дописывает ссылки в конец секции, сохраняя комментарии и порядок. Уже имеющиеся (в любой секции) не повторяет."""
    data = parse(text)
    have = {url_key(u) for s in SECTIONS for u in data[s]}
    new = []
    for u in urls:
        if url_key(u) not in have:
            have.add(url_key(u))
            new.append(u)
    if not new:
        return text, []
    lines = text.rstrip("\n").split("\n")
    heads = [i for i, l in enumerate(lines) if re.match(r"^\[[\w.]+\]$", l.strip())]
    start = next((i for i in heads if lines[i].strip().lower() == "[%s]" % section), None)
    if start is None:
        lines += ["", "[%s]" % section]
        end = len(lines)
    else:
        end = next((i for i in heads if i > start), len(lines))
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1
    lines[end:end] = new
    return "\n".join(lines) + "\n", new


def migrate():
    """Переезд со старых sources.txt и epg_sources.txt: ваши ссылки переносятся в sources.conf."""
    target = os.path.join(CONF_DIR, "sources.conf")
    old = [os.path.join(CONF_DIR, n) for n in ("sources.txt", "epg_sources.txt")]
    if os.path.exists(target) or not any(os.path.exists(p) for p in old):
        return 0
    with open(os.path.join(DEFAULT_CONF_DIR, "sources.conf"), encoding="utf-8") as f:
        text = f.read()
    moved = 0
    for path, section in zip(old, ("extra", "epg")):
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            urls = [l.split()[0] for l in f if l.strip().startswith("http")]
        text, new = add_links(text, section, urls)
        moved += len(new)
    atomic_write(target, text)
    for path in old:
        if os.path.exists(path):
            os.replace(path, path + ".bak")
    return moved
