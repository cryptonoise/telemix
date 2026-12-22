#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
telemix.py — Telemix: сам собирает плейлист RU-каналов с программой передач.

Что делает:
  1. скачивает плейлисты из источников (config/sources.txt и агрегатор m3u.su);
  2. группирует потоки по каналам, убирает дубли, раскладывает по категориям;
  3. проверяет каждый поток (манифест -> сегмент -> реальные видеоданные);
  4. собирает программу передач (EPG) из нескольких XMLTV-источников;
  5. безопасно публикует результат (проверка, атомарная замена).

Команды для людей: telemix update | status | time
Только стандартная библиотека Python 3.8+.
"""

VERSION = "0.10"

import argparse
import configparser
import fcntl
import getpass
import gzip
import io
import json
import logging
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta, timezone
from html import unescape as html_unescape
from xml.sax.saxutils import escape as xml_escape
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from logging.handlers import RotatingFileHandler
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlparse, urlsplit, urlunsplit
from urllib.request import HTTPSHandler, Request, build_opener, urlopen

# ----------------------------------------------------------------------------
# Пути
# ----------------------------------------------------------------------------
HOME = os.environ.get("TELEMIX_HOME", "/opt/telemix")
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_DIR = os.path.join(HOME, "config")
DEFAULT_CONF_DIR = os.path.join(REPO_DIR, "config")
DATA_DIR = os.path.join(HOME, "data")
LOG_DIR = os.path.join(HOME, "logs")
VERSIONS_DIR = os.path.join(DATA_DIR, "versions")
REPORTS_DIR = os.path.join(DATA_DIR, "reports")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
HISTORY_FILE = os.path.join(DATA_DIR, "history.jsonl")
LOCK_FILE = os.path.join(DATA_DIR, "telemix.lock")
PROGRESS_FILE = os.path.join(DATA_DIR, "progress.txt")   # что сейчас делает идущее обновление
LOG_FILE = os.path.join(LOG_DIR, "telemix.log")

PL_MAIN = "playlist.m3u"
PL_FULL = "playlist_full.m3u"
EPG_FILE = "epg.xml.gz"

log = logging.getLogger("telemix")

# ----------------------------------------------------------------------------
# Настройки по умолчанию (переопределяются в config/telemix.conf)
# ----------------------------------------------------------------------------
DEFAULTS = {
    "domain": "",
    "scheme": "http",
    "update_time": "03:00",
    "publish_dir": "/var/www/telemix",
    "workers": "40",
    "per_host_limit": "4",
    "timeout": "8",
    "check_budget": "14",
    "max_run_minutes": "180",
    "sample_bytes": "393216",
    "min_bytes": "16384",
    "min_speed_kbps": "400",
    "max_streams_per_channel": "3",
    "max_candidates_per_channel": "12",
    "wave1_candidates": "5",
    "max_channels": "5000",
    "max_check_channels": "8000",
    "ru_filter": "yes",
    "mom_category": "yes",
    "mom_category_name": "!Для мамы ❤",
    "min_channels_ratio": "0.7",
    "min_channels_abs": "10",
    "keep_versions": "10",
    "use_ffprobe": "auto",
    "ffprobe_max": "300",
    "user_agent": "VLC/3.0.20 LibVLC/3.0.20",
    "epg_enabled": "yes",
    "epg_days": "7",
    "epg_max_mb": "400",
    "github_token": "",
    "finder_pages": "2",
    "finder_max_repos": "500",
    "finder_max_epg": "25",
    "finder_queries": "iptv ru, iptv russia, russian iptv, ru tv m3u, плейлист, телеканалы",
    "m3usu_min_online": "50",
    "m3usu_max_channels": "1200",
    "m3usu_skip": r"веб-?камер|webcam|камер|zarub|со всего мира|азербайджан|казахстан|узбекистан|молдов|украин|"
                  r"литв|латв|эстон|груз|армен|белорус|мультик|я\.музык|сборники|\bvod\b",
}


class Cfg:
    """Обёртка над config/telemix.conf с значениями по умолчанию."""

    def __init__(self):
        self.path = conf_path("telemix.conf")
        self.p = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",), strict=False)
        try:
            self.p.read(self.path, encoding="utf-8")
        except configparser.Error as e:
            print("Ошибка в %s: %s" % (self.path, e), file=sys.stderr)

    def s(self, k):
        return self.p.get("telemix", k, fallback=DEFAULTS[k]).strip()

    def i(self, k):
        try:
            return int(float(self.s(k)))
        except ValueError:
            return int(float(DEFAULTS[k]))

    def f(self, k):
        try:
            return float(self.s(k))
        except ValueError:
            return float(DEFAULTS[k])

    def b(self, k):
        return self.s(k).lower() in ("1", "yes", "true", "on", "да")

    @property
    def pub(self):
        return os.environ.get("TELEMIX_WWW") or self.s("publish_dir")

    @property
    def base_url(self):
        d = self.s("domain")
        return "%s://%s" % (self.s("scheme") or "http", d) if d else ""


def conf_path(name):
    """Файл из config/ пользователя, а если его нет — из репозитория."""
    p = os.path.join(CONF_DIR, name)
    return p if os.path.exists(p) else os.path.join(DEFAULT_CONF_DIR, name)


def set_conf_key(key, value):
    """Меняет/добавляет ключ в config/telemix.conf, сохраняя комментарии."""
    path = os.path.join(CONF_DIR, "telemix.conf")
    os.makedirs(CONF_DIR, exist_ok=True)
    if not os.path.exists(path):
        src = os.path.join(DEFAULT_CONF_DIR, "telemix.conf")
        if os.path.exists(src):
            shutil.copy(src, path)
        else:
            open(path, "w").write("[telemix]\n")
    lines = open(path, encoding="utf-8").read().split("\n")
    rx = re.compile(r"^\s*%s\s*=" % re.escape(key))
    done = False
    for n, l in enumerate(lines):
        if rx.match(l):
            lines[n] = "%s = %s" % (key, value)
            done = True
            break
    if not done:
        idx = next((n for n, l in enumerate(lines) if l.strip() == "[telemix]"), None)
        if idx is None:
            lines.insert(0, "[telemix]")
            idx = 0
        lines.insert(idx + 1, "%s = %s" % (key, value))
    atomic_write(path, "\n".join(lines))


# ----------------------------------------------------------------------------
# Утилиты
# ----------------------------------------------------------------------------
def setup_logging(console=True):
    """Файл логов — всегда; в консоль построчно — только когда нет терминала (systemd/cron)."""
    log.setLevel(logging.INFO)
    log.handlers = []
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    if console and not sys.stdout.isatty():
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(fmt)
        log.addHandler(h)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        fh = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError:
        pass


class UI:
    """Оформление вывода: этапы с цветными разделителями, пункты, брайль-анимация."""
    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    NUMS = "①②③④⑤⑥⑦⑧⑨"

    def __init__(self):
        self.started = None   # когда началось идущее обновление
        self.tty = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
        on = self.tty
        self.H, self.G, self.Y, self.R, self.D, self.B, self.N = (
            ("\033[1;36m", "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m") if on
            else ("",) * 7)

    def out(self, text=""):
        if self.tty:
            sys.stdout.write(text + "\n")
            sys.stdout.flush()

    def banner(self, title):
        log.info("=== %s ===", title)
        self.out("\n%s%s%s\n%s  %s%s\n%s%s%s" % (self.H, "━" * 58, self.N, self.H, title, self.N, self.H, "━" * 58,
                                                 self.N))

    def stage(self, n, title):
        log.info("--- %d. %s", n, title)
        self.stage_name = "%d/4 %s" % (n, title)
        write_progress(self.stage_name)
        self.out("\n%s%s %d. %s %s%s" % (self.H, "━━", n, title, "━" * max(4, 52 - len(title)), self.N))

    def item(self, text, kind="ok"):
        log.info("%s %s", {"ok": "+", "warn": "!", "err": "x", "info": "-"}[kind], text)
        sym = {"ok": self.G + "✔", "warn": self.Y + "!", "err": self.R + "✘", "info": self.D + "•"}[kind]
        self.out("  %s%s %s" % (sym, self.N, text))

    def spin(self, text):
        return Spin(self, text)


class Spin:
    def __init__(self, ui, text):
        self.ui, self.text, self.final = ui, text, None
        self._stop = threading.Event()
        self._th = None

    def set(self, text):
        self.text = text
        write_progress("%s — %s" % (getattr(self.ui, "stage_name", ""), text))

    def done_text(self, text):
        self.final = text

    def _run(self):
        i, t0 = 0, time.time()
        while not self._stop.is_set():
            spin_line(self.ui, i, self.text, time.time() - t0, self.ui.started)
            sys.stdout.flush()
            i += 1
            self._stop.wait(0.1)

    def __enter__(self):
        log.info("... %s", self.text)
        if self.ui.tty:
            sys.stdout.write("\033[?25l")
            self._th = threading.Thread(target=self._run, daemon=True)
            self._th.start()
        return self

    def __exit__(self, et, ev, tb):
        self._stop.set()
        if self._th:
            self._th.join()
            sys.stdout.write("\r\033[2K\033[?25h")
            sys.stdout.flush()
        if et is None:
            self.ui.item(self.final or self.text, "ok")
        else:
            self.ui.item("%s — ошибка" % self.text, "err")
        return False


ui = UI()


def spin_line(ui_, i, text, elapsed, started=None):
    """Одна строка анимации; обрезается по ширине окна, чтобы не переносилась."""
    tail = " (%s%s)" % (human_dur(elapsed), " · всего %s" % human_dur(time.time() - started) if started else "")
    width = max(20, shutil.get_terminal_size().columns - len(tail) - 5)
    if len(text) > width:
        text = text[:width - 1] + "…"
    sys.stdout.write("\r\033[2K  %s%s%s %s%s%s%s" % (ui_.H, UI.FRAMES[i % len(UI.FRAMES)], ui_.N, text, ui_.D, tail, ui_.N))


def write_progress(text):
    if not getattr(ui, "track", True):
        return
    try:
        atomic_write(PROGRESS_FILE, "%d\n%s" % (ui.started or time.time(), text))
    except OSError:
        pass


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def atomic_write(path, data, mode=0o644):
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False))


def human_dur(sec):
    sec = int(sec)
    return "%dм %02dс" % (sec // 60, sec % 60) if sec >= 60 else "%dс" % sec


class Busy(Exception):
    pass


class Lock:
    """Не даёт запускать два обновления одновременно."""

    def __enter__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.fd)
            raise Busy()
        return self

    def __exit__(self, *a):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


UNVERIFIED = ssl.create_default_context()
UNVERIFIED.check_hostname = False
UNVERIFIED.verify_mode = ssl.CERT_NONE
OPENER = build_opener(HTTPSHandler(context=UNVERIFIED))


def http_get(url, timeout=60, max_bytes=50 * 1024 * 1024, ua=None):
    """Скачивает небольшой файл (плейлист). Сначала с проверкой сертификата."""
    req = Request(url, headers={"User-Agent": ua or DEFAULTS["user_agent"], "Accept-Encoding": "identity"})
    try:
        r = urlopen(req, timeout=timeout)
    except ssl.SSLError:
        r = OPENER.open(req, timeout=timeout)
    except Exception as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            r = OPENER.open(req, timeout=timeout)
        else:
            raise
    with r:
        return r.read(max_bytes)


# ----------------------------------------------------------------------------
# Парсинг M3U и нормализация имён
# ----------------------------------------------------------------------------
ATTR_RE = re.compile(r'([\w\-\.]+)="([^"]*)"')


DRM_URL_RX = re.compile(r"[/?&._-]drm|widevine|clearkey|playready|fairplay", re.I)
DRM_TEXT_RX = re.compile(r"(?<![a-zа-я])drm(?![a-z])", re.I)


def is_drm(url, name="", group=""):
    return bool(DRM_URL_RX.search(url) or DRM_TEXT_RX.search(name + " " + group))


def parse_m3u(text):
    """Возвращает (заголовок-атрибуты, список записей)."""
    header, entries = {}, []
    cur, opts = None, []
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            header = dict(ATTR_RE.findall(line))
        elif line.startswith("#EXTINF"):
            m = re.match(r"#EXTINF:\s*-?\d+(?:\.\d+)?\s*(.*)", line)
            rest = m.group(1) if m else ""
            attrs = dict(ATTR_RE.findall(rest))
            bare = ATTR_RE.sub("", rest)
            name = bare.split(",", 1)[1].strip() if "," in bare else bare.strip()
            cur = {
                "name": name or attrs.get("tvg-name", ""),
                "tvg_name": attrs.get("tvg-name", ""),
                "tvg_id": attrs.get("tvg-id", ""),
                "logo": attrs.get("tvg-logo", ""),
                "group": attrs.get("group-title", ""),
                "lang": attrs.get("tvg-language", ""),
                "country": attrs.get("tvg-country", ""),
            }
            opts = []
        elif line.startswith("#EXTGRP:"):
            if cur is not None and not cur["group"]:
                cur["group"] = line.split(":", 1)[1].strip()
        elif line.startswith("#KODIPROP") and "license" in line.lower():
            if cur is not None:
                cur["drm"] = True
        elif line.startswith("#EXTVLCOPT:"):
            opts.append(line)
        elif line.startswith("#"):
            continue
        elif cur is not None:
            url, _, pipe = line.partition("|")
            url = url.strip()
            o = list(opts)
            for kv in pipe.split("&") if pipe else []:  # формат Kodi: url|User-Agent=...&Referer=...
                k, _, v = kv.partition("=")
                if k.lower() == "user-agent":
                    o.append("#EXTVLCOPT:http-user-agent=" + v)
                elif k.lower() in ("referer", "referrer"):
                    o.append("#EXTVLCOPT:http-referrer=" + v)
            if re.match(r"https?://", url, re.I) and not re.match(r"https?://(127\.0\.0\.1|localhost)", url, re.I):
                e = dict(cur)
                e["url"], e["opts"] = url, o
                entries.append(e)
            cur, opts = None, []
    return header, entries


QUALITY_RE = re.compile(
    r"(?<![\w])(?:hd|fhd|uhd|sd|hq|4k|8k|1080[pi]?|720p?|576p?|480p?|360p?|240p?|orig|original|drm)(?![\w])", re.I)
BRACKET_RE = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
SHIFT_RE = re.compile(r"\+\s?(\d{1,2})(?!\d)")


def clean_name(name):
    """Красивое имя: без [Geo-blocked], (1080p), HD и т.п., но с часовым сдвигом (+2)."""
    s = name.strip()
    shift = SHIFT_RE.search(s)
    s = BRACKET_RE.sub(" ", s)
    s = QUALITY_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -–—_|.")
    if not s:
        s = name.strip()
    if shift and "+" not in s:
        s += " +" + shift.group(1)
    return s


def norm_key(name):
    """Ключ для сопоставления: регистр, ё, скобки, HD и пунктуация не важны."""
    s = name.lower().replace("ё", "е")
    shift = SHIFT_RE.search(s)
    s = BRACKET_RE.sub(" ", s)
    s = QUALITY_RE.sub(" ", s)
    s = re.sub(r"[^a-zа-я0-9]+", "", s)
    if not s:
        s = re.sub(r"[^a-zа-я0-9]+", "", name.lower().replace("ё", "е"))
    return s + ("+" + shift.group(1) if shift else "")


LOOSE_STRIP = ("телеканал", "канал", "тв", "tv")


def loose_key(k):
    """Мягкий ключ: «первыйканал» == «первый». Остаток не короче 4 символов."""
    changed = True
    while changed:
        changed = False
        for t in LOOSE_STRIP:
            if k.startswith(t) and len(k) > len(t) + 3:
                k, changed = k[len(t):], True
            if k.endswith(t) and len(k) > len(t) + 3:
                k, changed = k[:-len(t)], True
    return k


def name_height_hint(name):
    n = name.lower()
    if re.search(r"4k|uhd|2160", n):
        return 2160
    if re.search(r"fhd|1080", n):
        return 1080
    if re.search(r"(?<![\w])hd(?![\w])|720", n):
        return 720
    if re.search(r"(?<![\w])sd(?![\w])|576|480", n):
        return 480
    return 0


TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r",
                     "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def translit(s):
    out = "".join(TRANSLIT.get(c, c) for c in s.lower())
    out = re.sub(r"[^a-z0-9+]+", "", out).replace("+", "plus")
    return out or "ch"


# ----------------------------------------------------------------------------
# Конфиги: источники, каналы, правила
# ----------------------------------------------------------------------------
def read_list_file(name):
    """Строки файла без комментариев (# в начале строки или ' #')."""
    res = []
    try:
        for l in open(conf_path(name), encoding="utf-8"):
            l = l.strip()
            if not l or l.startswith("#"):
                continue
            l = l.split(" #")[0].strip()
            if l:
                res.append(l)
    except OSError:
        pass
    return res


def load_canon():
    """config/channels.conf -> (список каналов, словарь ключ->канал)."""
    cp = configparser.ConfigParser(interpolation=None, delimiters=("=",), inline_comment_prefixes=("#",))
    cp.optionxform = str
    try:
        cp.read(conf_path("channels.conf"), encoding="utf-8")
    except configparser.Error as e:
        log.warning("channels.conf: %s", e)
    canon, cmap = [], {}
    for order, sec in enumerate(cp.sections()):
        c = {
            "name": sec,
            "key": norm_key(sec),
            "group": cp.get(sec, "group", fallback="").strip(),
            "aliases": [a.strip() for a in cp.get(sec, "aliases", fallback="").split(",") if a.strip()],
            "priority": cp.get(sec, "priority", fallback="no").strip().lower() in ("yes", "true", "1"),
            "mom": int((cp.get(sec, "mom", fallback="0") or "0").strip() or 0),
            "order": order,
        }
        canon.append(c)
        for k in [c["key"]] + [norm_key(a) for a in c["aliases"]]:
            if k in cmap and cmap[k] is not c:
                log.warning("channels.conf: псевдоним '%s' повторяется (%s / %s)", k, cmap[k]["name"], sec)
                continue
            cmap[k] = c
    mama = read_list_file("mama.conf")
    if mama:  # отдельный файл со списком «Для мамы» главнее пометок mom в channels.conf
        for c in canon:
            c["mom"] = 0
        for i, name in enumerate(mama, 1):
            k = norm_key(name)
            c = cmap.get(k)
            if not c:
                c = {"name": name, "key": k, "group": "", "aliases": [], "priority": False, "mom": 0,
                     "order": len(canon)}
                canon.append(c)
                cmap[k] = c
            c["mom"] = i
    return canon, cmap


def load_categories():
    """config/categories.conf -> (точные названия {ключ: категория}, регулярки [(rx, категория)])."""
    exact, rx = {}, []
    group = None
    for l in read_list_file("categories.conf"):
        m = re.match(r"\[(.+)\]$", l)
        if m:
            group = m.group(1).strip()
        elif group and l.startswith("~"):
            try:
                rx.append((re.compile(l[1:].strip() if l[1:2] != " " else l[1:], re.I), group))
            except re.error as e:
                log.warning("categories.conf: ошибка регулярки (%s): %s", e, l)
        elif group:
            exact.setdefault(norm_key(l), group)
    return exact, rx


# Служебные строки плейлистов-источников (реклама, «обновление от…», ссылки на Telegram) — не каналы.
JUNK_RX = re.compile(r"^T\.ME/|Поддержи плейлист|^Обновление \d|vitrina|витрина|^channel ?4(?!\d)", re.I)


def load_rules():
    rules = {"rename": [], "group": [], "exclude": []}
    try:
        lines = open(conf_path("rules.conf"), encoding="utf-8").read().splitlines()
    except OSError:
        return rules
    for l in lines:
        l = l.strip()
        if not l or l.startswith("#"):
            continue
        m = re.match(r"(rename|group|exclude)\s*=\s*(.*)$", l)
        if not m:
            log.warning("rules.conf: непонятная строка: %s", l)
            continue
        kind, rest = m.groups()
        try:
            if kind == "exclude":
                rules["exclude"].append(re.compile(rest.strip(), re.I))
            else:
                pat, _, val = rest.partition("=>")
                rules[kind].append((re.compile(pat.strip(), re.I), val.strip()))
        except re.error as e:
            log.warning("rules.conf: ошибка регулярки (%s): %s", e, l)
    rules["exclude"].append(JUNK_RX)
    return rules


GROUP_ORDER = [
    "Федеральные", "Новости", "Кино", "Сериалы и мелодрамы", "Детективы", "Юмор", "Развлекательные", "Музыкальные",
    "Познавательные", "Документальные", "Наука и техника", "Кулинария и дом", "Путешествия", "Охота и рыбалка",
    "Релакс и природа 4K", "Авто и мото", "Бизнес и финансы", "Здоровье", "Спортивные", "Игры и киберспорт", "Детские", "Культура",
    "Ретро и ностальгия", "Религия", "Региональные", "Международные", "Телемагазины", "Радио", "Разное",
    "Эротика 18+"]

REGIONS = (r"гтрк|регион|област|калининград|петербург|питер|тюмен|урал|сибир|казан|татарстан|башкор|чуваш|самар|"
           r"саратов|воронеж|краснодар|кубан|ростов|нижегород|новосибирск|екатеринбург|челябинск|омск|красноярск|"
           r"иркутск|хабаровск|владивосток|ярослав|тульск|рязан|курск|белгород|липецк|тамбов|пенз|оренбург|ульянов|"
           r"волгоград|астрахан|дагестан|чечн|ингуш|осети|кавказ|крым|севастопол|сахалин|камчат|мурманск|"
           r"архангельск|вологод|карели|псков|смолен|брянск|калуг|тверск|владимирск|костром|иванов|удмурт|мордов|"
           r"пермь|пермск|курган|томск|кемеров|алтай|бурят|якут|ямал|ханты|"
           r"каскад|запад[ .]?тв|светлогорск|зеленоградск|балтийск|черняховск|гусев|янтарн|пионерск")

# Порядок важен: первое совпадение выигрывает (по названию канала).
HEURISTICS = [
    ("Радио", r"радио|(?<![\w])radio(?![\w])|(?<![\w])fm(?![\w])|европа плюс|europa plus|маяк"),
    ("Эротика 18+", r"эрот|erotic|playboy|русская ночь|ночной клуб|(?<![\w])18\+|(?<![\w])ню(?![\w])|sexy|красные губки"),
    ("Телемагазины", r"магазин|shop|шоп|телемаг|ювелир"),
    ("Религия", r"религ|православ|ортодокс|спас(?![\w])|мусульман|ислам|коран|христиан|церк|шалом|союз(?![\w])"),
    ("Детективы", r"детектив|crime|криминал|следств|расследован|шерлок|ментовск|(?<![\w])csi(?![\w])"),
    ("Детские", r"детск|(?<![\w])дети(?![\w])|мульт|kids|карусель|cartoon|nick|disney|baby|малыш|tiji|союзмульт|"
               r"рики|гулли|тлум|няня|boomerang|аниме|anime|бибигон"),
    ("Игры и киберспорт", r"киберспорт|e-?sport|(?<![\w])game|gaming|игров|twitch|(?<![\w])dota|cs ?go"),
    ("Спортивные", r"матч|спорт|sport|футбол|хоккей|бокс|боец|(?<![\w])ufc(?![\w])|кхл|khl|рестл|wrestl|формул|"
                   r"баскет|теннис|гольф|extreme|экстрим|единоборств|олимп"),
    ("Новости", r"новост|news|(?<![\w])рбк(?![\w])|rbc|россия ?24|москва ?24|вести|euronews|евроньюс|раша тудей|"
                r"(?<![\w])rt(?![\w])|дождь|царьград|известия|lifenews|ictv|информац"),
    ("Бизнес и финансы", r"бизнес|business|финанс|биржа|экономик|forbes|bloomberg|деньги|инвест|трейд|cnbc"),
    ("Музыкальные", r"музык|music|муз[ -]?тв|(?<![\w])mtv|vh1|ру ?тв|ru\.?tv|bridge|шансон|клип|(?<![\w])hit(?![\w])|"
                    r"хит(?![\w])|mezzo|stingray|(?<![\w])rap(?![\w])|дискотек|караоке|(?<![\w])pop(?![\w])|"
                    r"(?<![\w])rock"),
    ("Юмор", r"юмор|комеди|comedy|камеди|смешн|(?<![\w])квн(?![\w])|stand ?up"),
    ("Охота и рыбалка", r"охот|рыбалк|рыболов|fishing|hunting|(?<![\w])fish"),
    ("Авто и мото", r"авто|(?<![\w])auto|motor|мото|драйв|(?<![\w])drive|top ?gear|гараж|тачк|(?<![\w])car(?![\w])"),
    ("Путешествия", r"путешеств|travel|туризм|(?<![\w])trip|вокруг света|(?<![\w])tour(?![\w])|сафари"),
    ("Наука и техника", r"наука|science|(?<![\w])sci(?![\w])|техно|(?<![\w])tech|nasa|космос|space|научн|изобретен|робот"),
    ("Документальные", r"документал|documentary|(?<![\w])doc(?![\w])|history|истори|nat ?geo|national geographic|"
                       r"animal|животн|природ|nature|(?<![\w])wild|дикий|viasat|bbc earth|discovery|ocean|океан|архив"),
    ("Кулинария и дом", r"кухн|кулинар|food|рецепт|(?<![\w])cook|гурме|шеф-?повар|(?<![\w])дач|усадьб|садов|интерьер|ремонт|"
                        r"мой дом|garden|ресторан|вкусн|(?<![\w])еда(?![\w])"),
    ("Здоровье", r"здоров|health|медицин|doctor|(?<![\w])врач|красот|beauty|фитнес|fitness|йога|yoga|диет|wellness|"
                 r"relax|релакс|психолог"),
    ("Сериалы и мелодрамы", r"сериал|мелодрам|сваты|romance|любов|дорам|drama|мыльн|телероман"),
    ("Кино", r"кино|movie|film|фильм|cinema|hollywood|tv ?1000|(?<![\w])amc(?![\w])|мосфильм|bollywood|индийск|"
             r"иллюзион|комедий"),
    ("Ретро и ностальгия", r"ретро|retro|ностальг|nostalg|советск|ссср|ussr|назад в|90-?х|80-?х|70-?х"),
    ("Культура", r"культур|россия к(?![\w])|театр|classic|классик|opera|опера|искусств|(?<![\w])arts?(?![\w])|балет|"
                 r"филармон|музей"),
    ("Познавательные", r"познават|образован|educat|школ|универс|лекци|знани|урок|эрудит"),
    ("Развлекательные", r"развлек|entertain|шоу|(?<![\w])show|реалити|reality|(?<![\w])fun(?![\w])|party|вечеринк|"
                        r"lifestyle|игры разума"),
    ("Региональные", REGIONS),
    ("Международные", r"международ|international|белорус|беларус|belarus|казах|kazakh|узбек|uzbek|армен|armen|"
                      r"азербайдж|azerb|груз|georgia|молдов|moldov|украин|ukrain|латв|литв|эстон|кыргыз|таджик|"
                      r"туркмен|прибалт|baltic"),
]
HEURISTICS = [(g, re.compile(rx, re.I)) for g, rx in HEURISTICS]

# Соответствие group-title из источников нашим категориям.
SRC_GROUP_MAP = [
    (r"новост|news|информац", "Новости"), (r"детск|kids|children", "Детские"), (r"музык|music|клип", "Музыкальные"),
    (r"спорт|sport", "Спортивные"), (r"кино|movie|film", "Кино"), (r"сериал|мелодрам", "Сериалы и мелодрамы"),
    (r"детектив|crime", "Детективы"), (r"юмор|comedy", "Юмор"), (r"развлек|entertain|шоу|reality", "Развлекательные"),
    (r"радио|radio", "Радио"), (r"познават|образоват|education", "Познавательные"),
    (r"документ|document", "Документальные"), (r"наука|science|техник", "Наука и техника"),
    (r"культур|culture", "Культура"), (r"регион|region|местн", "Региональные"),
    # «Федеральные» по группе чужого плейлиста не назначаем: туда попадают только каналы из наших списков
    (r"магазин|shop", "Телемагазины"),
    (r"религ|relig", "Религия"), (r"кулинар|food|cook", "Кулинария и дом"), (r"путешеств|travel", "Путешествия"),
    (r"охот|рыбал|hunt|fish", "Охота и рыбалка"), (r"авто|auto|motor", "Авто и мото"),
    (r"бизнес|business|finance", "Бизнес и финансы"), (r"здоров|health", "Здоровье"),
    (r"ретро|retro|ностальг", "Ретро и ностальгия"), (r"игр|game|киберспорт", "Игры и киберспорт"),
    (r"международ|international|зарубеж|foreign", "Международные"),
    (r"эрот|erotic|18\+|adult|взросл", "Эротика 18+"),
]
SRC_GROUP_MAP = [(re.compile(rx, re.I), g) for rx, g in SRC_GROUP_MAP]


_CATS = None
VOD_RX = re.compile(r"rtbcdn\.ru/hls-vod/", re.I)
REGION_URL_RX = re.compile(r"/region/|rt-[a-z]+-[a-z]+-htlive|CH_R\d\d_|vgtrk/(?!0/)", re.I)


def categorize(ch, rules):
    global _CATS
    name = ch["name"]
    for rx, g in rules["group"]:
        if rx.search(name):
            return g
    if _CATS is None:
        _CATS = load_categories()
    g = _CATS[0].get(norm_key(name))
    if g:
        return g
    for rx, g in _CATS[1]:
        if rx.search(name):
            return g
    if ch.get("canon") and ch["canon"]["group"]:
        return ch["canon"]["group"]
    if any(VOD_RX.search(s.get("url", "")) for s in ch["streams"]):
        return "Релакс и природа 4K"   # зацикленные видео в 4K (пейзажи, животные), а не телеканалы
    if any(s.get("kind") == "audio" for s in ch["streams"]):
        return "Радио"
    if ZONE_RX.search(name):
        return "Региональные"
    for g, rx in HEURISTICS:
        if rx.search(name):
            return g
    for sg in sorted(ch.get("src_groups", [])):
        for rx, g in SRC_GROUP_MAP:
            if rx.search(sg):
                return g
    if any(REGION_URL_RX.search(s.get("url", "")) for s in ch["streams"]):
        return "Региональные"
    return "Разное"


# ----------------------------------------------------------------------------
# Проверка потоков
# ----------------------------------------------------------------------------
class Fail(Exception):
    pass


def err_str(e):
    s = type(e).__name__
    if isinstance(e, Fail):
        return str(e)
    if hasattr(e, "code") and isinstance(getattr(e, "code"), int):
        return "HTTP %d" % e.code
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(e, ssl.SSLError):
        return "ssl"
    reason = getattr(e, "reason", None)
    if reason is not None:
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return "timeout"
        if isinstance(reason, socket.gaierror):
            return "dns"
        if isinstance(reason, ConnectionRefusedError):
            return "refused"
        return ("conn: %s" % reason)[:60]
    if isinstance(e, ConnectionResetError):
        return "reset"
    return ("%s %s" % (s, e))[:60]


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


def check_stream(url, opts, cfg, sample, deadline_all, sems, sems_lock):
    r = {"ok": False, "err": "", "kind": "", "lat": 0, "speed": 0, "res": "", "h": 0, "bw": 0,
         "ts": int(time.time())}
    if time.time() > deadline_all:
        r["err"], r["skipped"] = "пропущено (лимит времени)", True
        return r
    host = urlparse(url).hostname or ""
    with sems_lock:
        sem = sems.setdefault(host, threading.Semaphore(cfg.i("per_host_limit")))
    with sem:
        try:
            _check(url, opts, cfg, sample, r)
        except Exception as e:
            r["ok"], r["err"] = False, err_str(e)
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
    results, sems, sems_lock = {}, {}, threading.Lock()
    deadline_all = time.time() + cfg.i("max_run_minutes") * 60
    total, done, step = len(order), 0, max(1, len(order) // 10)
    started = last_shown = time.time()
    log.info("%s: %d потоков, %d параллельно", label, total, cfg.i("workers"))
    with ThreadPoolExecutor(max_workers=cfg.i("workers")) as ex:
        futs = {ex.submit(check_stream, u, o, cfg, sample, deadline_all, sems, sems_lock): u for u, o in order}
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


# ----------------------------------------------------------------------------
# Сбор источников и построение каналов
# ----------------------------------------------------------------------------
def safe_url(u):
    """Ссылку вида github.com/…/blob/… превращает в raw и кодирует нелатинские имена файлов."""
    u = re.sub(r"^https?://github\.com/([^/]+)/([^/]+)/(?:blob|raw)/", r"https://raw.githubusercontent.com/\1/\2/", u)
    p = urlsplit(u)
    safe = "/:?&=%+@~,;!$'()*-._[]"
    return urlunsplit((p.scheme, p.netloc, quote(p.path, safe=safe), quote(p.query, safe=safe), ""))


def parse_playlist(text):
    """M3U или простой список «Название,ссылка» (так часто выкладывают .txt)."""
    if "#EXTINF" in text or "#EXTM3U" in text[:200]:
        return parse_m3u(text)
    entries, group = [], ""
    for line in text.splitlines():
        line = line.strip()
        if line.endswith(",#genre#"):
            group = line[:-8]
            continue
        m = re.match(r"^([^,#<{]{1,80}),\s*(https?://[^\s#$]+)", line)
        if m:
            entries.append({"name": m.group(1).strip(), "tvg_name": "", "tvg_id": "", "logo": "", "group": group,
                            "lang": "", "country": "", "url": m.group(2), "opts": []})
    return {}, entries


def short_url(u):
    p = urlparse(u)
    tail = p.path.strip("/").split("/")
    return "%s/%s" % (p.netloc, "/".join(tail[-2:])) if tail != [""] else p.netloc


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
    """Строки sources.txt -> список ссылок на плейлисты. Строка 'm3u.su' разворачивается в живые плейлисты агрегатора."""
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
            data = http_get(u, 60, ua=cfg.s("user_agent"))
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            header, entries = parse_playlist(data.decode("utf-8", "replace"))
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


# ----------------------------------------------------------------------------
# Фильтры: только каналы с русской озвучкой, только московское время, без порно
# ----------------------------------------------------------------------------
FOREIGN_CYR = set("әғқңөұүһіїєґӣҳҷӯў")  # буквы казахского, украинского, таджикского и др.; в русском их нет
_FW_LAT = ["tajik", "uzbek", "kazakh", "kyrgyz", "turkmen", "azerb", "armen", "georgia", "moldov", "ukrain",
           "belarus", "latvia", "lithuan", "eston", "arab", "afric", "turk", "iran", "persian", "hindi", "india",
           "china", "chinese", "korea", "japan", "spanish", "español", "latino", "france", "french", "german",
           "deutsch", "italia", "portug", "polish", "polsk", "czech", "serb", "croat", "greek", "hebrew", "israel",
           "vietnam", "thai", "indones", "malay", "filipin", "pakistan", "bangla", "nepal", "afghan", "kurd",
           "albania", "bulgar", "romania", "hungar", "swed", "norw", "finn", "danish", "dutch", "belg", "swiss",
           "austria", "brazil", "mexic", "argentin", "colomb", "american", "canad", "austral", "british",
           "england", "mongol"]
_FW_CYR = ["таджик", "узбек", "казах", "киргиз", "кыргыз", "туркмен", "азербайдж", "армян", "армени", "грузи",
           "молдав", "молдов", "украин", "белорус", "беларус", "латв", "литов", "эстон", "араб", "африк", "турец",
           "турци", "иран", "персид", "индий", "китай", "корей", "япон", "испан", "француз", "франци", "немец",
           "герман", "итальян", "италия", "португал", "польск", "чешск", "сербск", "хорват", "греческ", "иврит",
           "израил", "вьетнам", "тайск", "индонез", "малайз", "пакистан", "бангла", "непал", "афганск", "курдск",
           "албан", "болгар", "румын", "венгер", "шведск", "норвеж", "финск", "датск", "голландск", "нидерланд",
           "бельги", "швейцар", "австрий", "бразил", "мексик", "аргентин", "американск", "канадск", "австралий",
           "британск", "английск", "монгол", "македон", "индия", "индии", "корея", "франц", "итал", "польш",
           "чехи", "серби", "греци", "турц", "латино", "испани"]
FOREIGN_RX = re.compile("|".join("(?<![\\w])" + w for w in _FW_LAT + _FW_CYR), re.I)   # для метаданных плейлиста
# В названии канала по-русски проверяем только ближнее зарубежье: «Индийское кино» — обычный RU-канал с дубляжом.
_NEAR = ["таджик", "узбек", "казах", "киргиз", "кыргыз", "туркмен", "азербайдж", "армян", "армени", "грузи", "молдав",
         "молдов", "украин", "белорус", "беларус", "латв", "литов", "эстон"]
FOREIGN_NAME_RX = re.compile("|".join("(?<![\\w])" + w for w in _FW_LAT + _NEAR), re.I)
FOREIGN_CODES = {"ua", "kz", "tj", "uz", "kg", "az", "am", "ge", "md", "by", "lv", "lt", "ee", "tr", "de", "fr", "it",
                 "es", "pl", "cz", "bg", "rs", "hr", "gr", "il", "cn", "kr", "jp", "in", "ir", "pk", "us", "uk", "gb",
                 "ca", "au", "br", "mx", "ar", "tm", "mn", "af", "eg", "sa", "ae"}
CODE_IN_NAME_RX = re.compile(r"[\(\[]\s*(%s)\s*[\)\]]" % "|".join(sorted(FOREIGN_CODES)), re.I)
RU_EVID_RX = re.compile(r"(?<![\w])(?:rus|russia|russian|россия|российск\w*|русск\w*|рф|ru)(?![\w])", re.I)
BRAND_RX = re.compile(
    r"discovery|national geographic|nat ?geo|animal planet|(?<![\w])history|viasat|(?<![\w])tlc(?![\w])|"
    r"travel ?channel|eurosport|euronews|disney|nickelodeon|nick jr|cartoon network|boomerang|baby ?tv|"
    r"(?<![\w])mtv|(?<![\w])vh1|mezzo|bbc earth|fox life|(?<![\w])sony|(?<![\w])axn|(?<![\w])amc(?![\w])|"
    r"hallmark|paramount|comedy central|duck ?tv|food network|da vinci|nasa tv|outdoor channel|extreme sports|"
    r"дискавери|нэшнл джиографик|анимал плэнет|хистори", re.I)
# Копия со сдвигом — только если в названии есть цифра сдвига: «Россия +1», «Россия -3», «МСК+2».
# «ТВ-3», «Россия-1», «Россия - 1» — это названия, а «Урал» и «Калининград» — региональные каналы.
TIMESHIFT_RX = re.compile(r"\+\s?(?:1[0-2]|[0-9])(?!\d)|(?<![\w])[−–-](?:1[0-2]|[1-9])(?![\w])|(?<![\w])(?:msk|мск|utc|gmt)\s?[+\-−]\s?\d|[−-]\s?\d{1,2}\s?ч(?![\w])", re.I)
ZONE_RX = re.compile(r"дальний восток|(?<![\w])дв(?![\w])|сибирь|(?<![\w])урал(?![\w])|зауралье|владивосток|"
                     r"хабаровск|якутск|камчатк|магадан|сахалин|иркутск|новосибирск|омск|красноярск|екатеринбург|"
                     r"челябинск|калининград|(?<![\w])siberia|(?<![\w])ural|far east|vladivostok", re.I)
ADULT_GROUP_RX = re.compile(r"xxx|adult|porn|порно|взросл|18\s*\+|эрот|erotic|🔞", re.I)
SOFT_EROTIC_RX = re.compile(r"playboy|русская ночь|ночной клуб|эротик|erotic|(?<![\w])ню(?![\w])|красные губки", re.I)


NAME_RU_RX = re.compile(r"[\(\[]\s*(?:rus|russia|russian|ru|россия|рф|русский)\s*[\)\]]|(?<![\w])(?:russia|russian)(?![\w])", re.I)


UA_I_RX = re.compile(r"[а-яё]i|i[а-яё]", re.I)   # «ДнiпроTV»: латинская i внутри русского слова — это украинское
FOREIGN_CITY_RX = re.compile(r"(?<![\w])(?:ош(?![\w])|бишкек|жалал|ыссык|нарын(?![\w])|талас(?![\w])|душанбе|худжанд|ташкент|"
                             r"самарканд|астана|алматы|шымкент|киев|київ|дніпро|днiпро|днипро|львів|львов|одесс|харьков|запорож|"
                             r"минск|гомел|кишин[её]в|тбилиси|ереван|баку(?![\w]))", re.I)


def ru_verdict(e, trusted, canon_hit):
    """Есть ли у канала русская озвучка? 'ok' — да, 'maybe' — похоже на мировой бренд (надо проверить дорожку), 'no' — нет."""
    name = e["name"]
    if canon_hit:
        return "ok"
    if any(c in FOREIGN_CYR for c in name.lower()) or UA_I_RX.search(name) or FOREIGN_CITY_RX.search(name):
        return "no"
    if re.search(r"saima", e.get("group", ""), re.I):
        return "no"
    tid = e.get("tvg_id", "")
    m = re.search(r"\.([a-z]{2})(?:@|$)", tid)
    if m and m.group(1) in FOREIGN_CODES:
        return "no"
    meta = " ".join([e.get("group", ""), e.get("lang", ""), e.get("country", "")])
    codes = {t.lower() for t in re.split(r"[;,|\s]+", e.get("country", "")) if t}
    if codes and "ru" not in codes and codes & FOREIGN_CODES:
        return "no"
    if FOREIGN_RX.search(meta) or FOREIGN_NAME_RX.search(name) or CODE_IN_NAME_RX.search(name):
        return "no"
    if RU_EVID_RX.search(meta) or re.search(r"\.ru(?:@|$)", tid) or NAME_RU_RX.search(name):
        return "ok"
    if re.search(r"[а-яё]", name, re.I):
        return "ok"
    if trusted:
        return "ok"
    if BRAND_RX.search(name):
        return "maybe"
    return "no"


def probe_audio_langs(url, opts, cfg):
    h = hdrs_from_opts(opts, cfg)
    cmd = ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream_tags=language", "-of",
           "csv=p=0", "-user_agent", h["User-Agent"], "-rw_timeout", "8000000"]
    if "Referer" in h:
        cmd += ["-referer", h["Referer"]]
    cmd.append(url)
    try:
        out = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=16).stdout
        return [x.strip().lower() for x in out.split() if x.strip()]
    except Exception:
        return []


def verify_languages(cfg, chans, results):
    """Мировые бренды из «смешанных» источников берём только если в потоке есть русская звуковая дорожка."""
    todo = [c for ch in chans.values() for c in ch["cands"] if c.get("need_lang") and results.get(c["url"], {}).get("ok")]
    if not todo:
        return 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        langs = list(ex.map(lambda c: probe_audio_langs(c["url"], c["opts"], cfg), todo))
    bad = 0
    for c, l in zip(todo, langs):
        if not any(x in ("rus", "ru", "russian") for x in l):
            results[c["url"]]["ok"], results[c["url"]]["err"] = False, "нет русской озвучки"
            bad += 1
    return bad


def merge_loose(chans):
    """Склеивает дубли вроде «Дождь» и «ТВ Дождь» (после снятия слов «канал»/«тв»)."""
    groups = defaultdict(list)
    for k in chans:
        lk = loose_key(k)
        if len(lk) >= 4:
            groups[lk].append(k)
    merged = 0
    for keys in groups.values():
        if len(keys) < 2:
            continue
        keys.sort(key=lambda k: (chans[k]["canon"] is None, -len(chans[k]["cands"])))
        main = chans[keys[0]]
        for k in keys[1:]:
            ch = chans[k]
            if ch["canon"] and main["canon"] and ch["canon"] is not main["canon"]:
                continue
            have = set(c["url"] for c in main["cands"])
            main["cands"] += [c for c in ch["cands"] if c["url"] not in have]
            main["names"].update(ch["names"])
            main["src_groups"] |= ch["src_groups"]
            main["src_tvg"] |= ch["src_tvg"]
            main["logo"] = main["logo"] or ch["logo"]
            del chans[k]
            merged += 1
    return merged


CITY_RX = re.compile(r"(?<![\w])(?:калининград|kaliningrad|санкт-петербург|петербург|спб|самара|саратов|казань|уфа|пермь|"
                     r"тюмень|омск|томск|новосибирск|екатеринбург|челябинск|красноярск|иркутск|хабаровск|владивосток|"
                     r"краснодар|ростов-на-дону|ростов|воронеж|ярославль|нижний новгород|волгоград|астрахань|сочи|"
                     r"ставрополь|тверь|тула|рязань|курск|липецк|тамбов|пенза|псков|мурманск|архангельск|вологда|киров|"
                     r"ижевск|чебоксары|брянск|смоленск|калуга|кострома|иваново|курган|барнаул|кемерово|сургут|якутск)"
                     r"(?![\w])", re.I)
GENERIC_BASES = {"вести", "новости", "россия", "москва", "гтрк", "канал", "news", "спорт", "кино", "первый", "регион",
                 "губерния", "город", "область"}


def regional_base(name):
    """«Каскад», «Каскад Калининград», «Каскад 24», «Каскад ТВ» -> («каскад», «Каскад»)."""
    text = CITY_RX.sub(" ", clean_name(name))
    text = re.sub(r"[\s\-–]+(?:24|тв|tv)$", "", re.sub(r"\s+", " ", text).strip(" -–|."), flags=re.I)
    return norm_key(text) if text else "", text


def merge_regional(chans, canon_map):
    """Склеивает дубли региональных каналов. Известные каналы (channels.conf) не трогает: «Россия 24» ≠ «Россия»."""
    region = re.compile(REGIONS, re.I)
    groups = defaultdict(list)
    for k, ch in chans.items():
        if ch["canon"] or not ch["names"]:
            continue
        base, text = regional_base(ch["names"].most_common(1)[0][0])
        if len(base) >= 4 and base not in GENERIC_BASES and base not in canon_map:
            groups[base].append((k, text))
    merged = 0
    for base, members in groups.items():
        if len(members) < 2:
            continue
        hay = " ".join(n for k, _ in members for n in list(chans[k]["names"]) + list(chans[k]["src_groups"]))
        if not region.search(hay):   # без признаков региональности похожие названия не объединяем
            continue
        members.sort(key=lambda m: (m[0] != base, -len(chans[m[0]]["cands"])))
        main = chans[members[0][0]]
        display = members[0][1]
        for k, _ in members[1:]:
            ch = chans.pop(k)
            have = set(c["url"] for c in main["cands"])
            main["cands"] += [c for c in ch["cands"] if c["url"] not in have]
            main["names"].update(ch["names"])
            main["src_groups"] |= ch["src_groups"]
            main["src_tvg"] |= ch["src_tvg"]   # программа найдётся по любому из вариантов
            main["logo"] = main["logo"] or ch["logo"]
            merged += 1
        main["names"][display] += 10 ** 6      # показываем короткое название
    return merged


def trim_channels(cfg, chans):
    """Если каналов слишком много — оставляем самые важные и надёжные (до max_check_channels)."""
    limit = cfg.i("max_check_channels")
    if len(chans) <= limit:
        return 0

    def rank(ch):
        c = ch["canon"]
        return (0 if c and c["priority"] else 1 if c else 2, -sum(1 for x in ch["cands"] if x.get("trusted")),
                -len(set(x["src"] for x in ch["cands"])), ch["key"])

    keep = sorted(chans.values(), key=rank)[:limit]
    dropped = len(chans) - len(keep)
    keys = set(c["key"] for c in keep)
    for k in [k for k in chans if k not in keys]:
        del chans[k]
    return dropped


def build_channels(cfg, src_results, canon_map, rules, prev, can_probe=False):
    chans, seen = {}, set()
    stats = Counter()
    per_src = [{"entries": 0, "unique": 0} for _ in src_results]
    ru_filter = cfg.b("ru_filter")
    for si, sr in enumerate(src_results):
        trusted = bool(sr.get("trusted"))
        for e in sr["entries"]:
            per_src[si]["entries"] += 1
            name = e["name"].strip()
            if not name:
                continue
            if any(rx.search(name) or rx.search(e["group"]) for rx in rules["exclude"]):
                stats["excluded"] += 1
                continue
            for rx, new in rules["rename"]:
                if rx.search(name):
                    name = new
                    break
            if ADULT_GROUP_RX.search(e["group"]) and not SOFT_EROTIC_RX.search(name):
                stats["adult"] += 1      # в «взрослых» группах оставляем только мягкую эротику
                continue
            k = norm_key(name)
            ce = canon_map.get(k) or (canon_map.get(norm_key(e["tvg_name"])) if e["tvg_name"] else None)
            if TIMESHIFT_RX.search(name):
                stats["timeshift"] += 1  # копии со сдвигом времени
                continue
            need_lang = False
            if ru_filter:
                v = ru_verdict(e, trusted, ce is not None)
                if v == "no" or (v == "maybe" and not can_probe):
                    stats["foreign"] += 1
                    continue
                need_lang = v == "maybe"
            if e["url"] in seen:
                stats["dups"] += 1
                continue
            seen.add(e["url"])
            key = ce["key"] if ce else k
            ch = chans.get(key)
            if ch is None:
                ch = chans[key] = {"key": key, "names": Counter(), "src_groups": set(), "logo": "", "src_tvg": set(),
                                   "cands": [], "canon": ce}
            ch["names"][clean_name(name)] += 1
            if e["group"]:
                ch["src_groups"].add(e["group"])
            ch["logo"] = ch["logo"] or e["logo"]
            if e["tvg_id"]:
                ch["src_tvg"].add(e["tvg_id"])
            ch["cands"].append({"url": e["url"], "opts": e["opts"], "src": si, "hint": name_height_hint(name),
                                "trusted": trusted, "need_lang": need_lang,
                                "drm": bool(e.get("drm")) or is_drm(e["url"], e["name"], e["group"])})
            per_src[si]["unique"] += 1
    stats["merged"] = merge_loose(chans) + merge_regional(chans, canon_map)
    cap = cfg.i("max_candidates_per_channel")
    for key, ch in chans.items():
        # сначала надёжные источники, потом HD, потом порядок источников (sort устойчивый)
        ch["cands"].sort(key=lambda c: (c["drm"], 0 if c["trusted"] else 1, -c["hint"], c["src"]))
        ch["cands"] = ch["cands"][:cap]
        have = set(c["url"] for c in ch["cands"])
        old = prev.get("channels", {}).get(key)
        if old:  # прошлые рабочие потоки проверяем первыми, даже если источник их временно потерял
            prior = [{"url": s["url"], "opts": s.get("opts", []), "src": s.get("src", -1), "hint": s.get("hint", 0),
                      "trusted": True, "need_lang": False, "drm": bool(s.get("drm")) or is_drm(s["url"])}
                     for s in old.get("streams", []) + old.get("retry", []) if s["url"] not in have]
            ch["cands"] = sorted(prior + ch["cands"], key=lambda c: c["drm"])   # прошлые DRM не лезут вперёд
    stats["trimmed"] = trim_channels(cfg, chans)
    return chans, stats, per_src


def quality_tier(h):
    return 3 if h >= 1000 else 2 if h >= 700 else 1 if h >= 400 else 0


def sort_streams(streams):
    """HD всегда выше SD; внутри одного качества — по общей оценке (скорость, задержка)."""
    streams.sort(key=lambda s: (not s.get("drm"), quality_tier(s.get("h") or s.get("hint") or 0), s["score"]),
                 reverse=True)


def finalize_channels(cfg, chans, results, rules, prev_urls):
    """Выбирает лучшие потоки, считает итоговые поля канала."""
    n_max = cfg.i("max_streams_per_channel")
    out = {}
    for key, ch in chans.items():
        good, retry = [], []
        for c in ch["cands"]:
            r = results.get(c["url"])
            if not r:
                continue
            if r["ok"]:
                good.append({"url": c["url"], "opts": c["opts"], "src": c["src"], "res": r["res"], "h": r["h"],
                             "speed": r["speed"], "lat": r["lat"], "kind": r["kind"], "bw": r["bw"],
                             "score": stream_score(r, c["hint"], c["url"]), "ts": r["ts"], "hint": c["hint"],
                             "drm": c["drm"] or bool(r.get("drm"))})
            elif prev_urls.get(c["url"], {}).get("ok_ts") and prev_urls[c["url"]].get("fail", 0) <= 3:
                retry.append({"url": c["url"], "opts": c["opts"], "src": c["src"]})  # недавно работал — перепроверим
        if not good:
            continue
        sort_streams(good)
        name = ch["canon"]["name"] if ch["canon"] else ch["names"].most_common(1)[0][0]
        out[key] = {"key": key, "name": name, "streams": good[:n_max], "retry": retry[:5], "logo": ch["logo"],
                    "src_tvg": sorted(ch["src_tvg"]), "src_groups": sorted(ch["src_groups"]),
                    "canon": ch["canon"], "match_keys": sorted(set(
                        [key] + [norm_key(a) for a in (ch["canon"]["aliases"] if ch["canon"] else [])] +
                        [norm_key(n) for n in ch["names"]])),
                    "tvg_id": "", "group": ""}
    return out


def limit_channels(cfg, chans):
    """Итоговый размер плейлиста: канонические важные выше, потом по качеству лучшего потока."""
    limit = cfg.i("max_channels")
    if len(chans) <= limit:
        return 0

    def rank(ch):
        c = ch.get("canon")
        best = ch["streams"][0]
        return (0 if c and c["priority"] else 1 if c else 2, -quality_tier(best.get("h") or best.get("hint") or 0),
                -best["score"], ch["key"])

    keep = set(c["key"] for c in sorted(chans.values(), key=rank)[:limit])
    n = len(chans) - len(keep)
    for k in [k for k in chans if k not in keep]:
        del chans[k]
    return n


def apply_ffprobe(cfg, chans):
    want = (cfg.s("use_ffprobe") or "auto").lower()
    if want in ("no", "false", "0") or not shutil.which("ffprobe"):
        return
    todo = [(ch, s) for ch in chans.values() for s in ch["streams"] if not s["h"]]
    todo = todo[:cfg.i("ffprobe_max")]
    if not todo:
        return
    log.info("ffprobe: определяю разрешение у %d потоков", len(todo))
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(lambda t: ffprobe_resolution(t[1]["url"], t[1]["opts"], cfg), todo))
    for (ch, s), wh in zip(todo, res):
        if wh:
            s["res"], s["h"] = "%dx%d" % wh, wh[1]
            s["score"] = stream_score(s, 0, s["url"])
    for ch in chans.values():
        sort_streams(ch["streams"])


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


def build_epg(cfg, chans, extra_urls, out_path):
    """Склеивает EPG из нескольких XMLTV-источников для найденных каналов."""
    urls = read_list_file("epg_sources.txt")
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


# ----------------------------------------------------------------------------
# Вывод плейлистов и отчётов
# ----------------------------------------------------------------------------
def esc(s):
    return (s or "").replace('"', "'").replace("\n", " ")


def sort_channels(chans):
    def gk(g):
        return GROUP_ORDER.index(g) if g in GROUP_ORDER else len(GROUP_ORDER)

    return sorted(chans.values(), key=lambda c: (gk(c["group"]), c["group"],
                                                 c["canon"]["order"] if c.get("canon") else 10 ** 6,
                                                 c["name"].lower()))


def mom_channels(cfg, chans):
    if not cfg.b("mom_category"):
        return []
    return sorted([c for c in chans.values() if c.get("canon") and c["canon"].get("mom")],
                  key=lambda c: c["canon"]["mom"])


def render_playlist(cfg, chans, full, has_epg):
    head = "#EXTM3U"
    if has_epg and cfg.base_url:
        head += ' url-tvg="%s/%s" x-tvg-url="%s/%s"' % (cfg.base_url, EPG_FILE, cfg.base_url, EPG_FILE)
    lines = [head]

    def emit(ch, group):
        for s_ in (ch["streams"] if full else ch["streams"][:1]):
            attrs = ""
            if ch.get("tvg_id"):
                attrs += ' tvg-id="%s"' % esc(ch["tvg_id"])
            attrs += ' tvg-name="%s"' % esc(ch["name"])
            if ch.get("logo"):
                attrs += ' tvg-logo="%s"' % esc(ch["logo"])
            attrs += ' group-title="%s"' % esc(group)
            lines.append("#EXTINF:-1%s,%s" % (attrs, ch["name"]))
            lines.extend(s_.get("opts", []))
            lines.append(s_["url"])

    for ch in mom_channels(cfg, chans):   # «Для мамы» — первой; эти каналы есть и в своих категориях
        emit(ch, cfg.s("mom_category_name"))
    for ch in sort_channels(chans):
        emit(ch, ch["group"])
    return "\n".join(lines) + "\n"


def table(rows, headers):
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(headers[i]), *(len(r[i]) for r in rows)) if rows else len(headers[i]) for i in range(len(headers))]
    fmt = "  ".join("%%-%ds" % x for x in w)
    return "\n".join([fmt % tuple(headers), fmt % tuple("-" * x for x in w)] + [fmt % tuple(r) for r in rows])


def write_reports(chans, results, src_results, per_src, canon, summary):
    os.makedirs(REPORTS_DIR, exist_ok=True)

    def w(name, text):
        atomic_write(os.path.join(REPORTS_DIR, name), text)

    w("sources.tsv", "\n".join(
        "%s\t%s\t%d\t%d\t%s" % (s["url"], "ok" if s["ok"] else "ERR", per_src[i]["entries"], per_src[i]["unique"],
                                s["err"]) for i, s in enumerate(src_results)) + "\n")
    w("channels.tsv", "\n".join("%s\t%s\t%d" % (c["name"], c["group"], len(c["streams"]))
                                for c in sort_channels(chans)) + "\n")
    ok = ["%s\t%s\t%dp\t%dkbps\t%dms" % (u, r["kind"], r["h"], r["speed"], r["lat"])
          for u, r in results.items() if r["ok"]]
    bad = ["%s\t%s" % (u, r["err"]) for u, r in results.items() if not r["ok"]]
    w("streams_ok.tsv", "\n".join(ok) + "\n")
    w("streams_bad.tsv", "\n".join(bad) + "\n")
    w("missing_priority.txt", "\n".join(summary["missing_priority"]) + "\n")
    w("no_epg.txt", "\n".join(sorted(c["name"] for c in chans.values() if not c.get("tvg_id"))) + "\n")
    w("new_lost.txt", "NEW:\n" + "\n".join(summary["new"]) + "\n\nLOST:\n" + "\n".join(summary["lost"]) + "\n")


def compute_missing(canon, chans):
    have = set(chans)
    return [c["name"] for c in canon if c["priority"] and c["key"] not in have]


def valid_time(text):
    m = re.match(r"^\s*([01]?\d|2[0-3])[:.]?([0-5]\d)\s*$", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def next_run(cfg):
    hh, mm = valid_time(cfg.s("update_time")) or (3, 0)
    now = datetime.now()
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return nxt if nxt > now else nxt + timedelta(days=1)


def human_delta(td):
    mins = int(td.total_seconds() // 60)
    return "%d ч %02d мин" % (mins // 60, mins % 60) if mins >= 60 else "%d мин" % mins


def status_text(cfg, state):
    """Текст состояния. Строки '## ...' — заголовки (в консоли цветные, на странице /status — рамки)."""
    last = state.get("summary") or {}
    ok = state.get("last_ok") or {}
    nxt = next_run(cfg)
    lines = ["## Telemix %s" % VERSION]
    if not last:
        lines += ["Обновлений ещё не было. Первое пройдёт по расписанию или командой: telemix update", "",
                  "## Расписание", "Следующее обновление: %s (через %s)" % (nxt.strftime("%Y-%m-%d %H:%M"),
                                                                       human_delta(nxt - datetime.now())),
                  "Изменить время: telemix time"]
        return "\n".join(lines) + "\n"
    good = last.get("status") == "ok"
    lines += ["Состояние: %s" % ("всё хорошо" if good else "ВНИМАНИЕ — %s: %s" % (last.get("status"),
                                                                                  last.get("message") or "-")), "",
              "## Обновления",
              "Последнее: %s — %s, заняло %s" % (last["ts"], "успешно" if good else last.get("status"),
                                                 human_dur(last.get("duration", 0))),
              "Следующее: %s (через %s)" % (nxt.strftime("%Y-%m-%d %H:%M"), human_delta(nxt - datetime.now())),
              "Изменить время: telemix time (сейчас каждый день в %s, время сервера)" % cfg.s("update_time")]
    if ok:
        lines += ["", "## Плейлист",
                  "Версия: %s (от %s)" % (state.get("published", "-"), ok["ts"]),
                  "Каналов: %d, потоков в полном плейлисте: %d" % (ok["channels"], ok["streams_full"]),
                  "Проверено потоков: %d — рабочих %d, нерабочих %d" % (ok["checked"], ok["ok_checked"],
                                                                       ok["bad_checked"]),
                  "Дублей ссылок убрано: %d" % ok.get("dups", 0)]
        f = ok.get("filters") or {}
        if f:
            lines.append("Отсеяно: без русской озвучки %d, сдвиг времени %d, взрослое %d, по правилам %d; "
                         "склеено дублей каналов %d; сверх лимита %d" % (
                             f.get("foreign", 0), f.get("timeshift", 0), f.get("adult", 0), f.get("excluded", 0),
                             f.get("merged", 0), f.get("trimmed", 0) + f.get("limited", 0)))
        miss = ok.get("missing_priority", [])
        lines.append("Важные каналы без рабочих потоков (%d): %s" % (len(miss), ", ".join(miss) or "нет"))
        if ok.get("new"):
            lines.append("Новые каналы: " + ", ".join(ok["new"][:30]))
        if ok.get("lost"):
            lines.append("Пропали: " + ", ".join(ok["lost"][:30]))
        lines += ["", "## Источники плейлистов"]
        for s_ in ok["sources"]:
            lines.append("%s %-44s записей %d, рабочих %d, нерабочих %d%s" % (
                "✔" if s_["ok"] else "✘", short_url(s_["url"])[:44], s_["entries"], s_["good"], s_["bad"],
                ("  [%s]" % s_["err"]) if s_["err"] else ""))
        e = ok.get("epg") or {}
        lines += ["", "## Программа передач",
                  ("Есть у %d каналов из %d, передач: %d" % (e.get("channels", 0), ok["channels"],
                                                          e.get("programmes", 0))) if e.get("channels")
                  else "Данных нет"]
        for s_ in e.get("sources", []):
            lines.append("%s %-44s %s" % ("✔" if s_["ok"] else "✘", short_url(s_["url"])[:44],
                                          ("каналов %d, передач %d" % (s_["channels"], s_["programmes"]))
                                          if s_["ok"] else s_["err"]))
        cats = Counter(c["group"] for c in state.get("channels", {}).values())
        lines += ["", "## Категории"]
        if cfg.b("mom_category"):
            saved = restore_state_channels(state.get("channels", {}), load_canon()[0])
            lines.append("%s — %d" % (cfg.s("mom_category_name"), len(mom_channels(cfg, saved))))
        lines += ["%s — %d" % (g, cats[g]) for g in sorted(
            cats, key=lambda x: GROUP_ORDER.index(x) if x in GROUP_ORDER else 99)]
    return "\n".join(lines) + "\n"


def statistics_text(state):
    rows = []
    for c in sorted(state.get("channels", {}).values(), key=lambda c: (c["group"], c["name"].lower())):
        best = c["streams"][0] if c["streams"] else {}
        rows.append([c["name"], c["group"], len(c["streams"]), best.get("res") or ("~%dp" % best.get("hint", 0)
                     if best.get("hint") else "?"), "%d" % best.get("speed", 0), "да" if c.get("tvg_id") else "нет"])
    return table(rows, ["Канал", "Категория", "Потоков", "Разрешение", "кбит/с", "EPG"]) + "\n"


def history_text(limit=100):
    rows = []
    try:
        lines = open(HISTORY_FILE, encoding="utf-8").read().splitlines()[-limit:]
    except OSError:
        lines = []
    for l in reversed(lines):
        try:
            h = json.loads(l)
        except ValueError:
            continue
        rows.append([h["ts"], h["kind"], h["status"], h.get("channels", "-"), h.get("streams_full", "-"),
                     human_dur(h.get("duration", 0)), (h.get("message") or "")[:90]])
    return table(rows, ["Время", "Операция", "Статус", "Каналов", "Потоков", "Длит.", "Сообщение"]) + "\n"


def refresh_public_texts(cfg, state):
    pub = cfg.pub
    atomic_write(os.path.join(pub, "status"), re.sub(r"(?m)^## (.*)$", r"── \1 ──", status_text(cfg, state)))
    atomic_write(os.path.join(pub, "statistics"), statistics_text(state))
    atomic_write(os.path.join(pub, "history"), history_text())
    atomic_write(os.path.join(pub, "status.json"), json.dumps(
        {"version": VERSION, "summary": state.get("summary"), "last_ok": state.get("last_ok"),
         "published": state.get("published")}, ensure_ascii=False, indent=1))


def add_history(summary):
    keep = {k: summary.get(k) for k in ("ts", "kind", "status", "channels", "streams_full", "duration", "message")}
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(keep, ensure_ascii=False) + "\n")


# ----------------------------------------------------------------------------
# Публикация, версии, откат
# ----------------------------------------------------------------------------
def list_versions():
    try:
        return sorted(d for d in os.listdir(VERSIONS_DIR) if os.path.isdir(os.path.join(VERSIONS_DIR, d)))
    except OSError:
        return []


def deploy_version(cfg, ver):
    vdir = os.path.join(VERSIONS_DIR, ver)
    os.makedirs(cfg.pub, exist_ok=True)
    for name in (EPG_FILE, PL_FULL, PL_MAIN):  # основной плейлист — последним
        src = os.path.join(vdir, name)
        if os.path.exists(src):
            atomic_write(os.path.join(cfg.pub, name), open(src, "rb").read())


def save_version(cfg, main, full, epg_path, state, summary):
    ver = time.strftime("%Y%m%d-%H%M%S")
    vdir = os.path.join(VERSIONS_DIR, ver)
    os.makedirs(vdir, exist_ok=True)
    atomic_write(os.path.join(vdir, PL_MAIN), main)
    atomic_write(os.path.join(vdir, PL_FULL), full)
    if epg_path and os.path.exists(epg_path):
        shutil.copy(epg_path, os.path.join(vdir, EPG_FILE))
    elif os.path.exists(os.path.join(cfg.pub, EPG_FILE)):
        shutil.copy(os.path.join(cfg.pub, EPG_FILE), os.path.join(vdir, EPG_FILE))
    with gzip.open(os.path.join(vdir, "state.json.gz"), "wb") as f:
        f.write(json.dumps(state, ensure_ascii=False).encode("utf-8"))
    atomic_write(os.path.join(vdir, "meta.json"), json.dumps(summary, ensure_ascii=False))
    vs = list_versions()
    for old in vs[:-cfg.i("keep_versions")]:
        shutil.rmtree(os.path.join(VERSIONS_DIR, old), ignore_errors=True)
    return ver


def validate_new(cfg, main_text, count, prev_count, entries=None):
    problems = []
    parsed = parse_m3u(main_text)[1]
    if len(parsed) != (entries if entries is not None else count):
        problems.append("плейлист не проходит разбор (%d из %d записей)" % (len(parsed), entries or count))
    if count < cfg.i("min_channels_abs"):
        problems.append("слишком мало каналов: %d (минимум %d)" % (count, cfg.i("min_channels_abs")))
    if prev_count >= 20 and count < prev_count * cfg.f("min_channels_ratio"):
        problems.append("каналов стало %d вместо %d — резкое сокращение" % (count, prev_count))
    return problems


def make_summary(kind, t0):
    return {"ts": now_str(), "kind": kind, "status": "ok", "message": "", "duration": 0, "channels": 0,
            "streams_main": 0, "streams_full": 0, "checked": 0, "ok_checked": 0, "bad_checked": 0, "dups": 0,
            "sources": [], "new": [], "lost": [], "missing_priority": [], "epg": {}}


def strip_state_for_save(chans):
    """Каналы -> JSON-вид (без служебных объектов)."""
    out = {}
    for k, c in chans.items():
        d = {x: c[x] for x in ("key", "name", "group", "streams", "retry", "logo", "src_tvg", "tvg_id", "match_keys",
                                "src_groups")}
        d["canon_name"] = c["canon"]["name"] if c.get("canon") else ""
        out[k] = d
    return out


def restore_state_channels(saved, canon):
    cmap = {c["name"]: c for c in canon}
    out = {}
    for k, c in saved.items():
        c = dict(c)
        c["canon"] = cmap.get(c.get("canon_name", ""))
        c["eid"] = c.get("tvg_id") or translit(k)
        out[k] = c
    return out


def update_url_stats(state, results):
    us = state.setdefault("urls", {})
    now = int(time.time())
    for u, r in results.items():
        if r.get("skipped"):
            continue
        e = us.setdefault(u, {"fail": 0, "ok_ts": 0})
        if r["ok"]:
            e["ok_ts"], e["fail"] = now, 0
        else:
            e["fail"] = e.get("fail", 0) + 1
        e["seen"] = now
    for u in [u for u, e in us.items() if now - e.get("seen", now) > 14 * 86400]:
        del us[u]


def publish_flow(cfg, state, chans, canon, rules, summary, results, src_results, per_src, epg_path, epg_stats,
                 t0, kind):
    """Общая часть: категории, плейлисты, проверка, публикация."""
    for ch in chans.values():
        ch["group"] = categorize(ch, rules)
    prev_count = len(state.get("channels", {}))
    has_epg = bool(epg_path) or os.path.exists(os.path.join(cfg.pub, EPG_FILE))
    main = render_playlist(cfg, chans, False, has_epg)
    full = render_playlist(cfg, chans, True, has_epg)
    summary.update({"channels": len(chans), "streams_main": len(chans),
                    "streams_full": sum(len(c["streams"]) for c in chans.values()),
                    "missing_priority": compute_missing(canon, chans), "epg": epg_stats or {}})
    old_keys, new_keys = set(state.get("channels", {})), set(chans)
    summary["new"] = sorted(chans[k]["name"] for k in new_keys - old_keys) if old_keys else []
    summary["lost"] = sorted(state["channels"][k]["name"] for k in old_keys - new_keys)
    problems = validate_new(cfg, main, len(chans), prev_count, len(chans) + len(mom_channels(cfg, chans)))
    if problems:
        summary["status"] = "rejected"
        summary["message"] = "Публикация отменена, прежний плейлист сохранён: " + "; ".join(problems)
        log.error(summary["message"])
    else:
        new_state = dict(state)
        new_state["channels"] = strip_state_for_save(chans)
        new_state["epg_ok"] = bool(epg_path)
        summary["duration"] = time.time() - t0
        summary["message"] = summary["message"] or "Плейлист опубликован"
        ver = save_version(cfg, main, full, epg_path, new_state, summary)
        deploy_version(cfg, ver)
        new_state["published"] = ver
        new_state["last_ok"] = dict(summary)
        state.clear()
        state.update(new_state)
        log.info("Опубликовано: версия %s, каналов %d, потоков %d", ver, summary["channels"],
                 summary["streams_full"])
    summary["duration"] = time.time() - t0
    state["summary"] = summary
    if results is not None and src_results is not None:
        write_reports(chans, results, src_results, per_src, canon, summary)
    save_json(STATE_FILE, state)
    add_history(summary)
    refresh_public_texts(cfg, state)
    return summary["status"] == "ok"


# ----------------------------------------------------------------------------
# Команды
# ----------------------------------------------------------------------------
def cmd_update(cfg, args):
    t0 = time.time()
    state = load_json(STATE_FILE, {})
    summary = make_summary("update", t0)
    canon, cmap = load_canon()
    rules = load_rules()
    ui.started = t0
    write_progress("Начинаю обновление")
    ui.banner("Telemix %s — обновление" % VERSION)
    try:
        ui.stage(1, "Источники плейлистов")
        lines = read_list_file("sources.txt")
        if not lines:
            raise RuntimeError("в config/sources.txt нет источников")
        with ui.spin("Ищу плейлисты (в том числе на m3u.su)") as sp:
            specs, notes = expand_sources(cfg, lines)
            sp.done_text("Список источников собран: %d" % len(specs))
        for n in notes:
            ui.item(n, "info" if "пропущен" not in n else "warn")
        with ui.spin("Скачиваю плейлисты") as sp:
            src_results = fetch_sources(cfg, specs)
            sp.done_text("Скачано плейлистов: %d из %d" % (sum(1 for r in src_results if r["ok"]), len(src_results)))
        for r in src_results:
            if r["ok"]:
                ui.item("%s — %d записей" % (short_url(r["url"]), len(r["entries"])), "ok")
            else:
                ui.item("%s — %s" % (short_url(r["url"]), r["err"]), "warn")
        if not any(r["ok"] for r in src_results):
            raise RuntimeError("ни один источник не доступен — прежний плейлист сохранён")
        can_probe = bool(shutil.which("ffprobe")) and cfg.s("use_ffprobe").lower() not in ("no", "false", "0")
        chans, stats, per_src = build_channels(cfg, src_results, cmap, rules, state, can_probe)
        w1 = cfg.i("wave1_candidates")
        n_urls = len({c["url"] for ch in chans.values() for c in ch["cands"]})
        ui.item("Подходящих каналов: %d, ссылок: %d" % (len(chans), n_urls), "info")
        ui.item("Отсеяно: без русской озвучки %d, сдвиг времени %d, взрослое %d, по правилам %d; "
                "склеено дублей каналов %d%s" % (stats["foreign"], stats["timeshift"], stats["adult"],
                                                 stats["excluded"], stats["merged"],
                                                 ("; сверх лимита %d" % stats["trimmed"]) if stats["trimmed"] else ""),
                "info")

        ui.stage(2, "Проверка потоков")
        results = {}
        with ui.spin("Проверяю потоки") as sp:
            wave1 = {}
            for ch in chans.values():
                for c in ch["cands"][:w1]:
                    wave1[c["url"]] = c["opts"]
            results.update(check_all(list(wave1.items()), cfg, cfg.i("sample_bytes"), "Проверяю потоки", sp))
            want, wave2 = min(2, cfg.i("max_streams_per_channel")), {}
            for ch in chans.values():
                if sum(1 for c in ch["cands"][:w1] if results.get(c["url"], {}).get("ok")) < want:
                    for c in ch["cands"][w1:]:
                        wave2[c["url"]] = c["opts"]
            if wave2:
                results.update(check_all(list(wave2.items()), cfg, cfg.i("sample_bytes"), "Ищу запасные потоки", sp))
            lang_bad = verify_languages(cfg, chans, results)
            ok_n = sum(1 for r in results.values() if r["ok"])
            sp.done_text("Проверено %d потоков — рабочих %d" % (len(results), ok_n))
        if lang_bad:
            ui.item("Без русской озвучки отброшено потоков: %d" % lang_bad, "info")
        update_url_stats(state, results)
        for si in range(len(src_results)):
            per_src[si]["good"] = per_src[si]["bad"] = 0
        for ch in chans.values():
            for c in ch["cands"]:
                r = results.get(c["url"])
                if r and 0 <= c["src"] < len(per_src) and not r.get("skipped"):
                    per_src[c["src"]]["good" if r["ok"] else "bad"] += 1
        chans = finalize_channels(cfg, chans, results, rules, state.get("urls", {}))
        if can_probe:
            with ui.spin("Уточняю качество потоков") as sp:
                sp.set("Уточняю качество потоков")
                apply_ffprobe(cfg, chans)
        stats["limited"] = limit_channels(cfg, chans)
        ui.item("Каналов с рабочими потоками: %d (потоков: %d)" % (
            len(chans), sum(len(c["streams"]) for c in chans.values())), "ok")
        summary["sources"] = [{"url": s_["url"], "ok": s_["ok"], "err": s_["err"], "entries": per_src[i]["entries"],
                               "unique": per_src[i]["unique"], "good": per_src[i]["good"], "bad": per_src[i]["bad"]}
                              for i, s_ in enumerate(src_results)]
        summary.update({"checked": len(results), "ok_checked": ok_n, "dups": stats["dups"], "filters": dict(stats)})
        summary["bad_checked"] = summary["checked"] - summary["ok_checked"]

        ui.stage(3, "Программа передач")
        epg_path, epg_stats = None, {}
        if cfg.b("epg_enabled") and not args.no_epg:
            extra = sorted(set(u for s_ in src_results for u in s_["epg"]))
            tmp_epg = os.path.join(DATA_DIR, "epg.new.xml.gz")
            with ui.spin("Скачиваю и сопоставляю программу") as sp:
                try:
                    epg_path, epg_stats = build_epg(cfg, chans, extra, tmp_epg)
                except Exception as e:
                    log.error("EPG: %s", e)
                    epg_stats = {"error": str(e), "sources": []}
                sp.done_text("Программа найдена для %d каналов из %d" % (epg_stats.get("channels", 0), len(chans)))
            for s_ in epg_stats.get("sources", []):
                if s_["ok"]:
                    ui.item("%s — каналов %d, передач %d" % (short_url(s_["url"]), s_["channels"], s_["programmes"]))
                else:
                    ui.item("%s — %s" % (short_url(s_["url"]), s_["err"]), "warn")
            if not epg_path:  # EPG не собрался — оставляем прежний и прежние tvg-id
                prev = state.get("channels", {})
                for k, ch in chans.items():
                    ch["tvg_id"] = prev.get(k, {}).get("tvg_id", "") if state.get("epg_ok") else ""
                ui.item("Новая программа не собралась — остаётся прежняя", "warn")
        else:
            ui.item("Программа передач отключена в настройках", "info")

        ui.stage(4, "Публикация")
        ok = publish_flow(cfg, state, chans, canon, rules, summary, results, src_results, per_src, epg_path,
                          epg_stats, t0, "update")
        if epg_path and os.path.exists(epg_path):
            os.unlink(epg_path)
        if ok:
            ui.item("Плейлист опубликован: каналов %d, потоков %d" % (summary["channels"], summary["streams_full"]))
            n_mom = len(mom_channels(cfg, chans))
            if n_mom:
                ui.item("Категория «%s»: %d каналов" % (cfg.s("mom_category_name"), n_mom))
            miss = summary.get("missing_priority", [])
            if miss:
                ui.item("Важные каналы без рабочих потоков: %s" % ", ".join(miss), "warn")
            ui.out("\n  %sГотово за %s.%s\n" % (ui.G, human_dur(time.time() - t0), ui.N))
        else:
            ui.item(summary["message"], "err")
        return 0 if ok else 2
    except Busy:
        raise
    except Exception as e:
        log.error("ошибка обновления: %s", e, exc_info=not isinstance(e, RuntimeError))
        ui.item("Ошибка: %s" % e, "err")
        summary["status"], summary["message"] = "error", str(e)
        summary["duration"] = time.time() - t0
        state["summary"] = summary
        save_json(STATE_FILE, state)
        add_history(summary)
        try:
            refresh_public_texts(cfg, state)
        except OSError:
            pass
        return 1


def update_running():
    try:
        with Lock():
            return False
    except Busy:
        return True


def follow_update():
    """Обновление уже запущено другим процессом: показываем его ход и ждём результата."""
    ui.out("\n  Обновление уже идёт (запущено раньше). Показываю ход, дождитесь окончания.")
    ui.out("  %sCtrl+C закроет только этот показ, само обновление продолжится.%s" % (ui.D, ui.N))
    if not ui.tty:
        print("Обновление уже идёт, жду окончания…", flush=True)
    i, t0, last = 0, time.time(), None
    if ui.tty:
        sys.stdout.write("\033[?25l")
    try:
        while update_running():
            for _ in range(10):
                try:
                    with open(PROGRESS_FILE, encoding="utf-8") as f:
                        head, _, text = f.read().partition("\n")
                    started, text = int(head), text.strip() or "Идёт обновление"
                except (OSError, ValueError):
                    started, text = None, "Идёт обновление"
                if ui.tty:
                    spin_line(ui, i, text, time.time() - (started or t0))
                    sys.stdout.flush()
                elif text != last:
                    print(text, flush=True)
                last, i = text, i + 1
                time.sleep(0.1)
    finally:
        if ui.tty:
            sys.stdout.write("\r\033[2K\033[?25h")
            sys.stdout.flush()
    summary = load_json(STATE_FILE, {}).get("summary", {})
    ok = summary.get("status") == "ok"
    msg = "Обновление закончено: каналов %d" % summary.get("channels", 0) if ok else (
        summary.get("message") or "Обновление завершилось без результата. Запустите: telemix update")
    ui.item(msg, "ok" if ok else "err")
    return 0 if ok else 2


# ----------------------------------------------------------------------------
# Поиск новых источников на GitHub (запускается вручную из меню установщика)
# Цель: найти свежие плейлисты, где работают каналы из категории «Для мамы».
# ----------------------------------------------------------------------------
class RateLimited(Exception):
    pass


class GitHub:
    def __init__(self, token):
        self.token = token

    def get(self, path, params=None):
        url = "https://api.github.com" + path + ("?" + urlencode(params) if params else "")
        hdrs = {"User-Agent": "telemix", "Accept": "application/vnd.github+json"}
        if self.token:
            hdrs["Authorization"] = "Bearer " + self.token
        for attempt in (1, 2, 3):
            try:
                with urlopen(Request(url, headers=hdrs), timeout=30) as r:
                    return json.loads(r.read().decode("utf-8", "replace"))
            except HTTPError as e:
                if e.code not in (403, 429):
                    raise
                retry = e.headers.get("Retry-After")
                left = e.headers.get("X-RateLimit-Remaining")
                reset = int(e.headers.get("X-RateLimit-Reset") or 0)
                wait = int(retry) if retry else (max(reset - time.time(), 0) + 2 if left == "0" else 30)
                if attempt < 3 and wait <= 75:
                    time.sleep(wait)
                    continue
                raise RateLimited("лимит запросов GitHub (ждать ещё %d мин)" % (wait // 60 + 1))


def token_file():
    return os.path.join(CONF_DIR, "github_token")


def get_token(cfg):
    t = os.environ.get("GITHUB_TOKEN", "").strip()
    if not t:
        try:
            t = open(token_file(), encoding="utf-8").read().strip()
        except OSError:
            t = ""
    return t or cfg.s("github_token")


def finder_files(tree):
    """Из дерева репозитория берёт похожие на плейлисты файлы: сначала «русские» и лежащие ближе к корню."""
    files = [x for x in tree if x.get("type") == "blob" and x["path"].lower().endswith((".m3u", ".m3u8", ".txt"))
             and 200 < (x.get("size") or 0) < 8 * 1024 * 1024
             and not re.search(r"(^|/)(node_modules|\.git|readme|requirements|license|log)", x["path"], re.I)]
    hint = re.compile(r"ru|rus|росс|russia|iptv|tv|тв|kino|кино|play|list", re.I)
    files.sort(key=lambda x: (x["path"].count("/"), 0 if hint.search(x["path"]) else 1, x["path"].lower().endswith(".txt")))
    return [x["path"] for x in files[:12]]


def raw_url(repo, branch, path):
    return "https://raw.githubusercontent.com/%s/%s/%s" % (repo, quote(branch), quote(path))


RU_REPO_RX = re.compile(r"(?<![a-z])(?:ru|rus)(?![a-z])|russia|росс|рус|телеканал|плейлист|калининград", re.I)


def search_candidates(gh, cfg, targets, since, sp):
    """Репозитории, обновлявшиеся после since: поиск по запросам и (с токеном) по названиям каналов внутри файлов."""
    repos, notes = {}, []

    def add(full, pushed, branch, desc=""):
        return repos.setdefault(full, {"pushed": pushed, "branch": branch, "files": [], "hits": 0,
                                       "ru": bool(RU_REPO_RX.search(full + " " + (desc or "")))})

    try:
        for q in [q.strip() for q in cfg.s("finder_queries").split(",") if q.strip()]:
            for page in range(1, cfg.i("finder_pages") + 1):
                sp.set("Ищу репозитории: «%s» (найдено %d)" % (q, len(repos)))
                items = gh.get("/search/repositories", {"q": "%s pushed:>=%s" % (q, since), "sort": "updated",
                                                        "order": "desc", "per_page": 50, "page": page}).get("items", [])
                for it in items:
                    if it.get("size") and not it.get("archived"):
                        add(it["full_name"], it["pushed_at"], it["default_branch"], it.get("description"))
                if len(items) < 50:
                    break
        if gh.token:  # поиск по содержимому файлов доступен только с токеном
            # берём только «говорящие» названия: «Мир» или «Звезда» дали бы тысячи случайных совпадений
            names = [c["name"].split(".")[0] for c in targets if len(c["name"]) >= 8]
            names = [n for n in names if n != "Первый канал"]
            old = set()
            for name in names:
                for ext in ("m3u", "m3u8"):
                    sp.set("Ищу «%s» внутри файлов .%s (репозиториев %d)" % (name, ext, len(repos)))
                    res = gh.get("/search/code", {"q": '"%s" extension:%s' % (name, ext), "per_page": 40,
                                                  "sort": "indexed"})
                    for it in res.get("items", []):
                        full, path = it["repository"]["full_name"], it["path"]
                        if full in old or re.search(r"radio|радио", full + "/" + path, re.I):
                            continue
                        info = repos.get(full)
                        if info is None:
                            meta = gh.get("/repos/" + full)
                            if meta.get("pushed_at", "") < since:
                                old.add(full)
                                continue
                            info = add(full, meta["pushed_at"], meta["default_branch"], meta.get("description"))
                        if path not in info["files"]:
                            info["files"].append(path)
                            info["hits"] += 1
    except RateLimited as e:
        notes.append(str(e))
    except Exception as e:
        notes.append("поиск GitHub: %s" % err_str(e))
    return repos, notes


def epg_key(url):
    p = urlsplit(url)
    return (p.netloc.lower() + p.path).rstrip("/")


def epg_coverage(cfg, url, by_name, by_id):
    """Скачивает XMLTV и возвращает каналы, для которых там есть ещё не закончившиеся передачи."""
    fd, tmp = tempfile.mkstemp(prefix="epg-find-")
    os.close(fd)
    got, idmap, root = set(), {}, None
    now = time.strftime("%Y%m%d%H%M%S")
    try:
        download_epg(url, cfg, tmp)
        with open(tmp, "rb") as f:
            magic = f.read(2)
        with (gzip.open(tmp, "rb") if magic == b"\x1f\x8b" else open(tmp, "rb")) as f:
            try:
                for ev, el in ET.iterparse(f, events=("start", "end")):
                    if root is None:
                        root = el
                    if ev != "end" or el.tag not in ("channel", "programme"):
                        continue
                    if el.tag == "channel":
                        cid = el.get("id") or ""
                        keys = set(by_id.get(cid, ()))
                        for dn in el.findall("display-name"):
                            nk = norm_key(dn.text or "")
                            keys.update(by_name.get(nk) or by_name.get(loose_key(nk)) or ())
                        if keys:
                            idmap[cid] = keys
                    elif (el.get("stop") or el.get("start") or "")[:14] >= now:
                        got |= idmap.get(el.get("channel") or "", set())
                    root.clear()
            except (ET.ParseError, EOFError, zlib.error):
                pass
    finally:
        os.unlink(tmp)
    return got


def find_epg(cfg, gh, candidates, targets):
    """Проверяет найденные ссылки на программу передач и выводит те, что закрывают каналы без программы."""
    state = load_json(STATE_FILE, {})
    by_name, by_id = defaultdict(set), defaultdict(set)
    names, lack = {}, set()
    for k, c in state.get("channels", {}).items():
        names[k] = c["name"]
        for mk in c.get("match_keys", [k]):
            by_name[mk].add(k)
            by_name[loose_key(mk)].add(k)
        for tid in c.get("src_tvg", []):
            by_id[tid].add(k)
        if not c.get("tvg_id"):
            lack.add(k)
    for c in targets:
        names.setdefault(c["key"], c["name"])
        for mk in [c["key"]] + [norm_key(a) for a in c["aliases"]]:
            by_name[mk].add(c["key"])
        if not state.get("channels"):
            lack.add(c["key"])
    ui.banner("Telemix — поиск программы передач")
    if not lack:
        print("\n  У всех каналов программа уже есть — искать нечего.\n")
        return 0
    print("\n  Каналов без программы: %d\n" % len(lack))
    known = set(epg_key(safe_url(u)) for u in read_list_file("epg_sources.txt"))
    results, notes, tried = [], [], 0
    try:
        with ui.spin("Ищу ссылки на программу передач") as sp:
            if gh.token:
                try:
                    for ext in ("m3u", "m3u8"):
                        items = gh.get("/search/code", {"q": '"url-tvg" extension:%s' % ext, "per_page": 30,
                                                        "sort": "indexed"}).get("items", [])
                        for n, it in enumerate(items, 1):
                            sp.set("Читаю заголовки плейлистов .%s: %d из %d" % (ext, n, len(items)))
                            try:
                                head = http_get(safe_url(it["html_url"]), 20, max_bytes=4096).decode("utf-8", "replace")
                            except Exception:
                                continue
                            attrs = parse_m3u(head)[0]
                            for a in ("url-tvg", "x-tvg-url"):
                                for u in attrs.get(a, "").split(","):
                                    candidates.setdefault(u.strip(), None)
                except RateLimited as e:
                    notes.append(str(e))
            todo, seen = [], set(known)
            for u in candidates:
                if re.match(r"https?://", u) and epg_key(safe_url(u)) not in seen:
                    seen.add(epg_key(safe_url(u)))
                    todo.append(safe_url(u))
            todo = todo[:cfg.i("finder_max_epg")]
            sp.done_text("Новых ссылок на программу: %d" % len(todo))
        with ui.spin("Проверяю программы передач") as sp:
            covered = set()
            for u in todo:
                if covered >= lack:
                    break
                tried += 1
                sp.set("Программа %d из %d: %s · закрыто каналов %d из %d" % (tried, len(todo), short_url(u)[:30],
                                                                            len(covered), len(lack)))
                try:
                    got = epg_coverage(cfg, u, by_name, by_id)
                except Exception as e:
                    log.info("EPG %s: %s", u, err_str(e))
                    continue
                if got & lack:
                    results.append({"url": u, "gain": got & lack, "total": len(got)})
                    covered |= got & lack
            sp.done_text("Проверено программ: %d, полезных: %d" % (tried, len(results)))
    except KeyboardInterrupt:
        sys.stdout.write("\033[?25h\n")
        print("  Поиск остановлен — показываю то, что успел найти.")
    for n in dict.fromkeys(notes):
        ui.item(n, "warn")
    ordered, have = [], set()
    while results:
        best = max(results, key=lambda r: (len(r["gain"] - have), r["total"]))
        results.remove(best)
        if best["gain"] - have:
            ordered.append(best)
            have |= best["gain"]
    if not ordered:
        print("\n  Новых программ для каналов без неё не нашлось.\n")
        return 0
    print("\n%s▸ Программа найдётся ещё для %d каналов%s" % (ui.H, len(have), ui.N))
    for i, r in enumerate(ordered, 1):
        sample = sorted(names[k] for k in r["gain"])
        print("  %d. +%d: %s%s" % (i, len(sample), ", ".join(sample[:6]), "…" if len(sample) > 6 else ""))
    block = "\n".join(r["url"] for r in ordered)
    print("\n%s▸ Добавьте в %s%s\n%s\n%s\n%s" % (ui.H, os.path.join(CONF_DIR, "epg_sources.txt"), ui.N, "─" * 58,
                                            block, "─" * 58))
    try:
        atomic_write(os.path.join(DATA_DIR, "finder_epg_last.txt"), block + "\n")
    except OSError:
        pass
    return 0


def cmd_find_sources(cfg):
    canon, cmap = load_canon()
    targets = sorted([c for c in canon if c.get("mom")], key=lambda c: c["mom"])
    if not targets:
        print("В config/channels.conf нет каналов с пометкой mom — искать нечего.")
        return 1
    ui.track = False
    ui.banner("Telemix — поиск новых источников")
    print("\n  Ищу свежие плейлисты на GitHub с каналами из категории «Для мамы»: %d шт." % len(targets))
    print("  Сначала обновлённые за неделю, потом за месяц. Остановить и увидеть найденное: Ctrl+C.\n")
    token = get_token(cfg)
    if not token and sys.stdin.isatty():
        print("  Без токена GitHub позволяет проверить лишь около 50 репозиториев в час и не ищет внутри файлов.")
        print("  Токен без каких-либо прав создаётся на github.com → Settings → Developer settings → Tokens.")
        token = getpass.getpass("  Вставьте токен (не отображается; Enter — искать без него): ").strip()
        if token:
            os.makedirs(CONF_DIR, exist_ok=True)
            atomic_write(token_file(), token + "\n", mode=0o600)
            print("  Токен сохранён в %s (читать может только root).\n" % token_file())
    gh = GitHub(token)
    known = set(safe_url(l.split()[0]) for l in read_list_file("sources.txt") if l.startswith("http"))
    now = datetime.now(timezone.utc)
    since_week = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    since_month = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    found, covered, cache, notes = [], {}, {}, []
    seen_repos, files_done = 0, 0
    epg_cands, stopped = {}, False
    want = set(c["key"] for c in targets)

    def missing():
        return [c for c in targets if c["key"] not in covered]

    try:
        with ui.spin("Ищу репозитории, обновлённые за последний месяц") as sp:
            repos, more = search_candidates(gh, cfg, targets, since_month, sp)
            notes += more
            sp.done_text("Найдено репозиториев за месяц: %d" % len(repos))
        for label, part in (("за неделю", {k: v for k, v in repos.items() if v["pushed"] >= since_week}),
                            ("за месяц", {k: v for k, v in repos.items() if v["pushed"] < since_week})):
            if not missing() or seen_repos >= cfg.i("finder_max_repos"):
                break
            # сначала с совпадениями внутри файлов, затем RU-репозитории; внутри группы — свежие выше
            order = sorted(part.items(), key=lambda kv: kv[1]["pushed"], reverse=True)
            order.sort(key=lambda kv: (0 if kv[1]["hits"] else 1 if kv[1]["ru"] else 2))
            with ui.spin("Проверяю плейлисты, обновлённые %s" % label) as sp:
                for full, info in order:
                    if not missing() or seen_repos >= cfg.i("finder_max_repos"):
                        break
                    seen_repos += 1
                    status = "Репозиторий %d: %s · каналов найдено %d из %d" % (seen_repos, full[:34], len(covered),
                                                                           len(targets))
                    sp.set(status)
                    paths = info["files"]
                    if not paths:
                        try:
                            tree = gh.get("/repos/%s/git/trees/%s" % (full, quote(info["branch"], safe="")),
                                          {"recursive": 1})
                            paths = finder_files(tree.get("tree", []))
                            for x in tree.get("tree", []):
                                if x.get("type") == "blob" and re.search(
                                        r"(epg|xmltv|guide)[^/]*\.xml(\.gz)?$", x["path"], re.I):
                                    epg_cands.setdefault(raw_url(full, info["branch"], x["path"]), None)
                        except RateLimited as e:
                            notes.append(str(e))
                            break
                        except Exception:
                            continue
                    for path in paths[:12]:
                        url = raw_url(full, info["branch"], path)
                        if url in known:
                            continue
                        known.add(url)
                        try:
                            data = http_get(url, 30, max_bytes=8 * 1024 * 1024, ua=cfg.s("user_agent"))
                        except Exception:
                            continue
                        files_done += 1
                        hits, per_ch = {}, Counter()
                        header, entries = parse_playlist(data.decode("utf-8", "replace"))
                        for a in ("url-tvg", "x-tvg-url"):
                            for u in header.get(a, "").split(","):
                                epg_cands.setdefault(u.strip(), None)
                        for e in entries:
                            c = cmap.get(norm_key(e["name"]))
                            if c and c["key"] in want and not TIMESHIFT_RX.search(e["name"]) and per_ch[c["key"]] < 3:
                                per_ch[c["key"]] += 1
                                hits[e["url"]] = (c, e["opts"])
                        if not hits:
                            continue
                        new = [(u, o) for u, (c, o) in hits.items() if u not in cache]
                        for u, r in check_all(new, cfg, cfg.i("sample_bytes"), "finder").items():
                            cache[u] = r["ok"]
                        good = set(c["key"] for u, (c, _) in hits.items() if cache.get(u))
                        if good:
                            found.append({"url": url, "keys": good, "pushed": info["pushed"][:10]})
                            for k in good:
                                covered[k] = covered.get(k, 0) + 1
                sp.done_text("Проверено репозиториев: %d, плейлистов: %d" % (seen_repos, files_done))
            if any("лимит" in n for n in notes):
                break
    except KeyboardInterrupt:
        sys.stdout.write("\033[?25h\n")
        print("  Поиск остановлен — показываю то, что успел найти.")
        stopped = True
    code = finder_report(targets, found, covered, notes, gh.token)
    if not stopped:  # Ctrl+C — остановить всё; иначе следом ищем программу передач
        code = find_epg(cfg, gh, epg_cands, targets) or code
    return code


def finder_report(targets, found, covered, notes, token):
    for n in dict.fromkeys(notes):
        ui.item(n, "warn")
    print("\n%s▸ Каналы «Для мамы»%s" % (ui.H, ui.N))
    for c in targets:
        if c["key"] in covered:
            print("  %s✔%s %s — рабочих источников: %d" % (ui.G, ui.N, c["name"], covered[c["key"]]))
        else:
            print("  %s✘%s %s — не найден" % (ui.R, ui.N, c["name"]))
    if not found:
        print("\n  Новых рабочих источников не нашлось.%s\n" % ("" if token else " С токеном GitHub поиск глубже."))
        return 0
    # сначала те, что дают больше всего ещё не закрытых каналов
    left, ordered, have = list(found), [], set()
    while left and len(ordered) < 20:
        best = max(left, key=lambda f: (len(f["keys"] - have), len(f["keys"]), f["pushed"]))
        left.remove(best)
        ordered.append(best)
        have |= best["keys"]
    names = {c["key"]: c["name"] for c in targets}
    total, got, need = set(covered), set(), 0
    for need, f in enumerate(ordered, 1):
        got |= f["keys"]
        if got >= total:
            break
    ui.item("Чтобы закрыть все найденные каналы, достаточно первых %d ссылок; остальные — запас" % need, "info")
    print("\n%s▸ Где что найдено%s" % (ui.H, ui.N))
    for i, f in enumerate(ordered, 1):
        print("  %d. обновлён %s: %s" % (i, f["pushed"], ", ".join(names[k] for k in names if k in f["keys"])))
    block = "\n".join(f["url"] for f in ordered)
    print("\n%s▸ Добавьте в %s%s\n%s\n%s\n%s" % (ui.H, os.path.join(CONF_DIR, "sources.txt"), ui.N, "─" * 58, block,
                                            "─" * 58))
    out = os.path.join(DATA_DIR, "finder_last.txt")
    try:
        atomic_write(out, block + "\n")
        print("  Этот список сохранён и в %s\n" % out)
    except OSError:
        pass
    return 0


# ----------------------------------------------------------------------------
# Расписание: один раз в сутки (systemd timer или cron)
# ----------------------------------------------------------------------------
def apply_timers(cfg):
    hh, mm = valid_time(cfg.s("update_time")) or (3, 0)
    has_systemd = os.path.isdir("/run/systemd/system") and shutil.which("systemctl")
    if not has_systemd:
        atomic_write("/etc/cron.d/telemix", "# Создано Telemix — меняется командой: telemix time\n"
                     "%d %d * * * root /usr/local/bin/telemix update >> %s 2>&1\n" % (mm, hh, LOG_FILE))
        return "cron: каждый день в %02d:%02d" % (hh, mm)
    atomic_write("/etc/systemd/system/telemix-update.service", (
        "[Unit]\nDescription=Telemix: ежедневное обновление\nAfter=network-online.target\n"
        "Wants=network-online.target\n\n[Service]\nType=oneshot\nExecStart=/usr/local/bin/telemix update\n"
        "Nice=10\nTimeoutStartSec=8h\n"))
    atomic_write("/etc/systemd/system/telemix-update.timer", (
        "[Unit]\nDescription=Telemix: обновление каждый день в %02d:%02d\n\n[Timer]\n"
        "OnCalendar=*-*-* %02d:%02d:00\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n") % (hh, mm, hh, mm))
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "enable", "telemix-update.timer"], check=False, capture_output=True)
    subprocess.run(["systemctl", "restart", "telemix-update.timer"], check=False, capture_output=True)
    return "каждый день в %02d:%02d" % (hh, mm)


def cmd_time(cfg, args):
    cur = cfg.s("update_time")
    val = args.value
    if not val:
        if not sys.stdin.isatty():
            print("Сейчас обновление идёт каждый день в %s (время сервера). Пример: telemix time 04:30" % cur)
            return 0
        ui.banner("Telemix — время обновления")
        print("\n  Сейчас обновление идёт каждый день в %s (время сервера: %s)." % (
            cur, time.strftime("%H:%M %Z")))
        val = input("  Новое время ЧЧ:ММ (Enter — оставить %s): " % cur).strip() or cur
    t = valid_time(val)
    if not t:
        print("Не похоже на время. Пример: 03:00 или 4:30")
        return 1
    new = "%02d:%02d" % t
    if os.geteuid() != 0:
        print("Нужны права root: sudo telemix time %s" % new)
        return 1
    set_conf_key("update_time", new)
    res = apply_timers(Cfg())
    ui.item("Готово: обновление %s (время сервера)" % res)
    return 0


def cmd_status(cfg, args):
    state = load_json(STATE_FILE, {})
    ui.banner("Telemix — состояние")
    for l in status_text(cfg, state).splitlines():
        if l.startswith("## "):
            ui.out("\n%s▸ %s%s" % (ui.H, l[3:], ui.N))
        elif l.startswith("✔"):
            ui.out("  %s✔%s%s" % (ui.G, ui.N, l[1:]))
        elif l.startswith("✘"):
            ui.out("  %s✘%s%s" % (ui.R, ui.N, l[1:]))
        else:
            ui.out("  " + l if l else "")
    if cfg.base_url:
        ui.out("\n  Ссылка для плеера: %s%s%s\n" % (ui.B, cfg.base_url, ui.N))
    if not ui.tty:
        print(status_text(cfg, state))
    return 0


# ----------------------------------------------------------------------------
# CLI: для людей только update / status / time. Служебные команды начинаются с «_».
# ----------------------------------------------------------------------------
def hidden_command(argv):
    """Служебные команды для установщика (в справке не показываются)."""
    cfg = Cfg()
    cmd = argv[0]
    if cmd == "_version":
        print("telemix %s" % VERSION)
    elif cmd == "_get" and len(argv) == 2:
        print(cfg.s(argv[1]) if argv[1] in DEFAULTS else "")
    elif cmd == "_set" and len(argv) == 3 and argv[1] in DEFAULTS:
        set_conf_key(argv[1], argv[2])
    elif cmd == "_migrate":
        # прежние значения по умолчанию в вашем telemix.conf -> новые; изменённые вручную не трогаем
        for key, old in (("max_run_minutes", "120"), ("max_channels", "1000"), ("max_check_channels", "1800")):
            if cfg.s(key) == old:
                set_conf_key(key, DEFAULTS[key])
                print("%s: %s -> %s" % (key, old, DEFAULTS[key]))
    elif cmd == "_last":
        ok = load_json(STATE_FILE, {}).get("last_ok")
        if ok:
            print("%s, каналов %d, заняло %s" % (ok["ts"][:16], ok["channels"], human_dur(ok.get("duration", 0))))
    elif cmd == "_find-sources":
        setup_logging(console=False)
        return cmd_find_sources(cfg)
    elif cmd == "_apply-timers":
        print(apply_timers(cfg))
    else:
        return 1
    return 0


def main():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    if len(sys.argv) > 1 and sys.argv[1].startswith("_"):
        return hidden_command(sys.argv[1:])
    ap = argparse.ArgumentParser(prog="telemix", description="Telemix v%s" % VERSION)
    sub = ap.add_subparsers(dest="cmd", metavar="команда")
    p = sub.add_parser("update", help="обновить каналы и программу передач прямо сейчас")
    p.add_argument("--no-epg", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("status", help="состояние, когда было последнее обновление и когда будет следующее")
    p = sub.add_parser("time", help="изменить время ежедневного обновления (по умолчанию 03:00)")
    p.add_argument("value", nargs="?", help="например 04:30")
    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 0
    cfg = Cfg()
    if args.cmd == "status":
        return cmd_status(cfg, args)
    if args.cmd == "time":
        return cmd_time(cfg, args)
    setup_logging()
    try:
        with Lock():
            return cmd_update(cfg, args)
    except Busy:
        try:
            return follow_update()
        except KeyboardInterrupt:
            print("\n  Показ закрыт, обновление продолжается. Посмотреть снова: telemix update")
            return 130
    except KeyboardInterrupt:
        sys.stdout.write("\r\033[2K\033[?25h\n  Обновление прервано, прежний плейлист не изменён.\n")
        sys.stdout.flush()
        os._exit(130)   # не ждём, пока доработают потоки проверки


if __name__ == "__main__":
    sys.exit(main())
