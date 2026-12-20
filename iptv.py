#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
iptv.py — автономный IPTV-агрегатор российских каналов.

Что делает:
  1. скачивает плейлисты из источников (config/sources.txt);
  2. группирует потоки по каналам, убирает дубли, раскладывает по категориям;
  3. проверяет каждый поток (HLS-манифест -> сегмент -> реальные видеоданные);
  4. собирает программу передач (EPG) из нескольких XMLTV-источников;
  5. безопасно публикует результат (проверка, атомарная замена, откат).

Только стандартная библиотека Python 3.8+. Команды: iptv --help
"""

VERSION = "0.3"

import argparse
import configparser
import fcntl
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
from xml.sax.saxutils import escape as xml_escape
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from logging.handlers import RotatingFileHandler
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPSHandler, Request, build_opener, urlopen

# ----------------------------------------------------------------------------
# Пути
# ----------------------------------------------------------------------------
HOME = os.environ.get("IPTV_HOME", "/opt/iptv")
REPO_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_DIR = os.path.join(HOME, "config")
DEFAULT_CONF_DIR = os.path.join(REPO_DIR, "config")
DATA_DIR = os.path.join(HOME, "data")
LOG_DIR = os.path.join(HOME, "logs")
VERSIONS_DIR = os.path.join(DATA_DIR, "versions")
REPORTS_DIR = os.path.join(DATA_DIR, "reports")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
HISTORY_FILE = os.path.join(DATA_DIR, "history.jsonl")
LOCK_FILE = os.path.join(DATA_DIR, "iptv.lock")
LOG_FILE = os.path.join(LOG_DIR, "iptv.log")

PL_MAIN = "playlist.m3u"
PL_FULL = "playlist_full.m3u"
EPG_FILE = "epg.xml.gz"

log = logging.getLogger("iptv")

# ----------------------------------------------------------------------------
# Настройки по умолчанию (переопределяются в config/iptv.conf)
# ----------------------------------------------------------------------------
DEFAULTS = {
    "domain": "",
    "scheme": "http",
    "update_hours": "24",
    "recheck_hours": "4",
    "publish_dir": "/var/www/iptv",
    "workers": "30",
    "per_host_limit": "4",
    "timeout": "8",
    "check_budget": "14",
    "max_run_minutes": "90",
    "sample_bytes": "393216",
    "recheck_sample_bytes": "65536",
    "min_bytes": "16384",
    "min_speed_kbps": "400",
    "max_streams_per_channel": "5",
    "max_candidates_per_channel": "12",
    "min_channels_ratio": "0.7",
    "min_channels_abs": "10",
    "keep_versions": "10",
    "use_ffprobe": "auto",
    "ffprobe_max": "300",
    "user_agent": "VLC/3.0.20 LibVLC/3.0.20",
    "epg_enabled": "yes",
    "epg_days": "7",
    "epg_max_mb": "400",
}


class Cfg:
    """Обёртка над config/iptv.conf с значениями по умолчанию."""

    def __init__(self):
        self.path = conf_path("iptv.conf")
        self.p = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
        try:
            self.p.read(self.path, encoding="utf-8")
        except configparser.Error as e:
            print("Ошибка в %s: %s" % (self.path, e), file=sys.stderr)

    def s(self, k):
        return self.p.get("iptv", k, fallback=DEFAULTS[k]).strip()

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
        return os.environ.get("IPTV_WWW") or self.s("publish_dir")

    @property
    def base_url(self):
        d = self.s("domain")
        return "%s://%s" % (self.s("scheme") or "http", d) if d else ""


def conf_path(name):
    """Файл из config/ пользователя, а если его нет — из репозитория."""
    p = os.path.join(CONF_DIR, name)
    return p if os.path.exists(p) else os.path.join(DEFAULT_CONF_DIR, name)


def set_conf_key(key, value):
    """Меняет/добавляет ключ в config/iptv.conf, сохраняя комментарии."""
    path = os.path.join(CONF_DIR, "iptv.conf")
    os.makedirs(CONF_DIR, exist_ok=True)
    if not os.path.exists(path):
        src = os.path.join(DEFAULT_CONF_DIR, "iptv.conf")
        if os.path.exists(src):
            shutil.copy(src, path)
        else:
            open(path, "w").write("[iptv]\n")
    lines = open(path, encoding="utf-8").read().split("\n")
    rx = re.compile(r"^\s*%s\s*=" % re.escape(key))
    done = False
    for n, l in enumerate(lines):
        if rx.match(l):
            lines[n] = "%s = %s" % (key, value)
            done = True
            break
    if not done:
        idx = next((n for n, l in enumerate(lines) if l.strip() == "[iptv]"), None)
        if idx is None:
            lines.insert(0, "[iptv]")
            idx = 0
        lines.insert(idx + 1, "%s = %s" % (key, value))
    atomic_write(path, "\n".join(lines))


# ----------------------------------------------------------------------------
# Утилиты
# ----------------------------------------------------------------------------
def setup_logging(verbose=True):
    log.setLevel(logging.INFO)
    log.handlers = []
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    if verbose:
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
            }
            opts = []
        elif line.startswith("#EXTGRP:"):
            if cur is not None and not cur["group"]:
                cur["group"] = line.split(":", 1)[1].strip()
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
            if re.match(r"https?://", url, re.I):
                e = dict(cur)
                e["url"], e["opts"] = url, o
                entries.append(e)
            cur, opts = None, []
    return header, entries


QUALITY_RE = re.compile(
    r"(?<![\w])(?:hd|fhd|uhd|sd|hq|4k|8k|1080[pi]?|720p?|576p?|480p?|360p?|240p?|orig|original)(?![\w])", re.I)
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
            "order": order,
        }
        canon.append(c)
        for k in [c["key"]] + [norm_key(a) for a in c["aliases"]]:
            if k in cmap and cmap[k] is not c:
                log.warning("channels.conf: псевдоним '%s' повторяется (%s / %s)", k, cmap[k]["name"], sec)
                continue
            cmap[k] = c
    return canon, cmap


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
    return rules


GROUP_ORDER = ["Федеральные", "Новости", "Кино", "Сериалы и мелодрамы", "Детективы", "Юмор", "Музыкальные",
               "Познавательные", "Спортивные", "Детские", "Культура", "Региональные", "Телемагазины", "Радио",
               "Разное"]

# Порядок важен: первое совпадение выигрывает.
HEURISTICS = [
    ("Радио", r"радио|(?<![\w])radio(?![\w])|(?<![\w])fm(?![\w])|европа плюс|europa plus|маяк"),
    ("Телемагазины", r"магазин|shop|шоп|телемаг|ювелир"),
    ("Детективы", r"детектив|crime|криминал|следств|расследован|шерлок|ментовск|(?<![\w])csi(?![\w])"),
    ("Детские", r"детск|(?<![\w])дети(?![\w])|мульт|kids|карусель|cartoon|nick|disney|baby|малыш|tiji|союзмульт|"
                r"рики|гулли|тлум|няня|boomerang|аниме"),
    ("Спортивные", r"матч|спорт|sport|футбол|хоккей|бокс|боец|(?<![\w])ufc(?![\w])|кхл|khl|рестл|wrestl|формул|"
                   r"motor|баскет|теннис|гольф|extreme|экстрим"),
    ("Новости", r"новост|news|(?<![\w])рбк(?![\w])|rbc|россия ?24|москва ?24|вести|euronews|евроньюс|раша тудей|"
                r"(?<![\w])rt(?![\w])|дождь|царьград|известия|life"),
    ("Музыкальные", r"музык|music|муз[ -]?тв|(?<![\w])mtv|vh1|ру ?тв|ru\.?tv|bridge|ретро|шансон|клип|(?<![\w])hit|"
                    r"mezzo|stingray|(?<![\w])rap(?![\w])|дискотек|караоке"),
    ("Юмор", r"юмор|комеди|comedy|камеди|смешн|(?<![\w])квн(?![\w])|stand ?up"),
    ("Сериалы и мелодрамы", r"сериал|мелодрам|сваты|romance|любов|дорам|drama|мыльн|телероман"),
    ("Кино", r"кино|movie|film|фильм|cinema|hollywood|tv ?1000|(?<![\w])amc(?![\w])|мосфильм|bollywood|индийск|"
             r"иллюзион"),
    ("Культура", r"культур|россия к(?![\w])|театр|classic|классик|opera|опера|искусств|(?<![\w])arts?(?![\w])|балет|"
                 r"филармон|музей"),
    ("Познавательные", r"познават|discovery|history|nat ?geo|national geographic|animal|наука|science|viasat|"
                       r"документал|техно|кухн|food|travel|путешеств|охот|рыбалк|моя планета|bbc earth|ocean|"
                       r"вокруг света|здоров|дача|усадьб|educat|образован|космос|nasa|(?<![\w])doc(?![\w])"),
    ("Региональные", r"гтрк|регион|област|калининград|петербург|питер|тюмен|урал|сибир|казан|татарстан|башкор|чуваш|"
                     r"самар|саратов|воронеж|краснодар|кубан|ростов|нижегород|новосибирск|екатеринбург|челябинск|"
                     r"омск|красноярск|иркутск|хабаровск|владивосток|ярослав|тульск|рязан|курск|белгород|липецк|"
                     r"тамбов|пенз|оренбург|ульянов|волгоград|астрахан|дагестан|чечн|ингуш|осети|кавказ|крым|"
                     r"севастопол|сахалин|камчат|мурманск|архангельск|вологод|карели|псков|смолен|брянск|калуг|"
                     r"тверск|владимирск|костром|иванов|удмурт|мордов|пермь|пермск|курган|томск|кемеров|алтай|"
                     r"бурят|якут|ямал|ханты"),
]
HEURISTICS = [(g, re.compile(rx, re.I)) for g, rx in HEURISTICS]

# Соответствие group-title из источников нашим категориям.
SRC_GROUP_MAP = [
    (r"новост|news", "Новости"), (r"детск|kids|children|мульт", "Детские"), (r"музык|music", "Музыкальные"),
    (r"спорт|sport", "Спортивные"), (r"кино|movie|film", "Кино"), (r"сериал|мелодрам", "Сериалы и мелодрамы"),
    (r"детектив", "Детективы"), (r"юмор|comedy|развлек", "Юмор"), (r"радио|radio", "Радио"),
    (r"познават|document|education|science|образоват", "Познавательные"), (r"культур|culture", "Культура"),
    (r"регион|region|местн", "Региональные"), (r"федерал|общие|general|эфирн", "Федеральные"),
    (r"магазин|shop", "Телемагазины"),
]
SRC_GROUP_MAP = [(re.compile(rx, re.I), g) for rx, g in SRC_GROUP_MAP]


def categorize(ch, rules):
    name = ch["name"]
    for rx, g in rules["group"]:
        if rx.search(name):
            return g
    if ch.get("canon") and ch["canon"]["group"]:
        return ch["canon"]["group"]
    if any(s.get("kind") == "audio" for s in ch["streams"]):
        return "Радио"
    for g, rx in HEURISTICS:
        if rx.search(name):
            return g
    for sg in sorted(ch.get("src_groups", [])):
        for rx, g in SRC_GROUP_MAP:
            if rx.search(sg):
                return g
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


def check_all(items, cfg, sample, label="проверка"):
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
    log.info("%s: %d потоков, %d параллельно", label, total, cfg.i("workers"))
    with ThreadPoolExecutor(max_workers=cfg.i("workers")) as ex:
        futs = {ex.submit(check_stream, u, o, cfg, sample, deadline_all, sems, sems_lock): u for u, o in order}
        for f in as_completed(futs):
            results[futs[f]] = f.result()
            done += 1
            if done % step == 0 or done == total:
                ok = sum(1 for x in results.values() if x["ok"])
                log.info("  %d/%d проверено, рабочих: %d", done, total, ok)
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
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=14).stdout.strip().split("\n")[0]
        m = re.match(r"(\d+)x(\d+)", out)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return None


# ----------------------------------------------------------------------------
# Сбор источников и построение каналов
# ----------------------------------------------------------------------------
def short_url(u):
    p = urlparse(u)
    tail = p.path.strip("/").split("/")
    return "%s/%s" % (p.netloc, "/".join(tail[-2:])) if tail != [""] else p.netloc


def fetch_sources(cfg, urls):
    def one(u):
        try:
            data = http_get(u, 60, ua=cfg.s("user_agent"))
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            header, entries = parse_m3u(data.decode("utf-8", "replace"))
            if not entries:
                return {"url": u, "ok": False, "err": "нет каналов (не M3U?)", "entries": [], "epg": []}
            epg = [x.strip() for k in ("url-tvg", "x-tvg-url") for x in header.get(k, "").split(",") if x.strip()]
            return {"url": u, "ok": True, "err": "", "entries": entries, "epg": epg}
        except Exception as e:
            return {"url": u, "ok": False, "err": err_str(e), "entries": [], "epg": []}

    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(one, urls))
    for r in res:
        log.info("источник %s: %s", short_url(r["url"]),
                 ("%d записей" % len(r["entries"])) if r["ok"] else "ОШИБКА " + r["err"])
    return res


def build_channels(cfg, src_results, canon_map, rules, prev):
    chans, seen, stats = {}, set(), {"dups": 0, "excluded": 0}
    per_src = [{"entries": 0, "unique": 0} for _ in src_results]
    for si, sr in enumerate(src_results):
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
            if e["url"] in seen:
                stats["dups"] += 1
                continue
            seen.add(e["url"])
            k = norm_key(name)
            ce = canon_map.get(k) or (canon_map.get(norm_key(e["tvg_name"])) if e["tvg_name"] else None)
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
            ch["cands"].append({"url": e["url"], "opts": e["opts"], "src": si, "hint": name_height_hint(name)})
            per_src[si]["unique"] += 1
    cap = cfg.i("max_candidates_per_channel")
    for key, ch in chans.items():
        ch["cands"] = ch["cands"][:cap]
        have = set(c["url"] for c in ch["cands"])
        old = prev.get("channels", {}).get(key)
        if old:  # прошлые рабочие потоки сохраняем, даже если источник их временно потерял
            for s in old.get("streams", []) + old.get("retry", []):
                if s["url"] not in have:
                    ch["cands"].append({"url": s["url"], "opts": s.get("opts", []), "src": s.get("src", -1),
                                        "hint": 0})
                    have.add(s["url"])
    return chans, stats, per_src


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
                             "score": stream_score(r, c["hint"], c["url"]), "ts": r["ts"], "hint": c["hint"]})
            elif prev_urls.get(c["url"], {}).get("ok_ts") and prev_urls[c["url"]].get("fail", 0) <= 3:
                retry.append({"url": c["url"], "opts": c["opts"], "src": c["src"]})  # недавно работал — перепроверим
        if not good:
            continue
        good.sort(key=lambda s: s["score"], reverse=True)
        name = ch["canon"]["name"] if ch["canon"] else ch["names"].most_common(1)[0][0]
        out[key] = {"key": key, "name": name, "streams": good[:n_max], "retry": retry[:5], "logo": ch["logo"],
                    "src_tvg": sorted(ch["src_tvg"]), "src_groups": sorted(ch["src_groups"]),
                    "canon": ch["canon"], "match_keys": sorted(set(
                        [key] + [norm_key(a) for a in (ch["canon"]["aliases"] if ch["canon"] else [])] +
                        [norm_key(n) for n in ch["names"]])),
                    "tvg_id": "", "group": ""}
    return out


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
        ch["streams"].sort(key=lambda s: s["score"], reverse=True)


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
    for u in extra_urls:
        if u not in urls:
            urls.append(u)
    stats = {"sources": [], "channels": 0, "programmes": 0}
    if not urls:
        return None, stats
    by_name, by_id = defaultdict(list), defaultdict(list)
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
                                ks = by_name.get(norm_key(dn.text or ""), [])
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
            except ET.ParseError as e:
                st["err"] = "XML оборван: %s" % e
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
        gz.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="iptv.py %s">\n' % VERSION.encode())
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


def render_playlist(cfg, chans, full, has_epg):
    head = "#EXTM3U"
    if has_epg and cfg.base_url:
        head += ' url-tvg="%s/%s" x-tvg-url="%s/%s"' % (cfg.base_url, EPG_FILE, cfg.base_url, EPG_FILE)
    lines = [head]
    for ch in sort_channels(chans):
        for s in (ch["streams"] if full else ch["streams"][:1]):
            attrs = ""
            if ch.get("tvg_id"):
                attrs += ' tvg-id="%s"' % esc(ch["tvg_id"])
            attrs += ' tvg-name="%s"' % esc(ch["name"])
            if ch.get("logo"):
                attrs += ' tvg-logo="%s"' % esc(ch["logo"])
            attrs += ' group-title="%s"' % esc(ch["group"])
            lines.append("#EXTINF:-1%s,%s" % (attrs, ch["name"]))
            lines.extend(s.get("opts", []))
            lines.append(s["url"])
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


def status_text(cfg, state):
    last = state.get("summary") or {}
    ok = state.get("last_ok") or {}
    lines = ["IPTV-агрегатор v%s" % VERSION, ""]
    if not last:
        lines.append("Обновлений ещё не было. Запустите: iptv update")
        return "\n".join(lines) + "\n"
    health = "OK" if last.get("status") == "ok" else "ВНИМАНИЕ: последняя операция — %s" % last.get("status")
    lines += ["Состояние: " + health,
              "Последняя операция: %s %s (%s), %s" % (last["ts"], last["kind"], last["status"],
                                                      human_dur(last.get("duration", 0))),
              "Сообщение: " + (last.get("message") or "-"), ""]
    if ok:
        lines += ["Опубликованная версия: %s (от %s)" % (state.get("published", "-"), ok["ts"]),
                  "Каналов: %d, потоков в полном плейлисте: %d" % (ok["channels"], ok["streams_full"]),
                  "Проверено потоков: %d, рабочих: %d, нерабочих: %d" % (ok["checked"], ok["ok_checked"],
                                                                      ok["bad_checked"]),
                  "Найдено дублей ссылок: %d" % ok.get("dups", 0), ""]
        e = ok.get("epg") or {}
        lines.append("Программа передач: %s" % (
            "каналов %d из %d, передач %d" % (e.get("channels", 0), ok["channels"], e.get("programmes", 0))
            if e.get("channels") else "нет данных"))
        lines += ["", "Источники:"]
        for s in ok["sources"]:
            lines.append("  %-45s %s  записей %d, уникальных %d, рабочих %d, нерабочих %d%s" % (
                short_url(s["url"])[:45], "ok " if s["ok"] else "ERR", s["entries"], s["unique"], s["good"],
                s["bad"], ("  [%s]" % s["err"]) if s["err"] else ""))
        miss = ok.get("missing_priority", [])
        lines += ["", "Приоритетные каналы не найдены (%d): %s" % (len(miss), ", ".join(miss) or "—")]
        if ok.get("new"):
            lines.append("Новые каналы: " + ", ".join(ok["new"][:30]))
        if ok.get("lost"):
            lines.append("Пропавшие каналы: " + ", ".join(ok["lost"][:30]))
        cats = Counter(c["group"] for c in state.get("channels", {}).values())
        lines += ["", "Категории: " + ", ".join("%s — %d" % (g, cats[g]) for g in sorted(
            cats, key=lambda x: GROUP_ORDER.index(x) if x in GROUP_ORDER else 99))]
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
    atomic_write(os.path.join(pub, "status"), status_text(cfg, state))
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


def validate_new(cfg, main_text, count, prev_count):
    problems = []
    parsed = parse_m3u(main_text)[1]
    if len(parsed) != count:
        problems.append("плейлист не проходит разбор (%d из %d записей)" % (len(parsed), count))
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
    """Общая часть update/recheck: категории, плейлисты, проверка, публикация."""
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
    problems = validate_new(cfg, main, len(chans), prev_count)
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
    try:
        urls = read_list_file("sources.txt")
        if not urls:
            raise RuntimeError("в config/sources.txt нет источников")
        src_results = fetch_sources(cfg, urls)
        if not any(s["ok"] for s in src_results):
            raise RuntimeError("ни один источник не доступен — прежний плейлист сохранён")
        chans, stats, per_src = build_channels(cfg, src_results, cmap, rules, state)
        items = {}
        for ch in chans.values():
            for c in ch["cands"]:
                items[c["url"]] = c["opts"]
        log.info("каналов: %d, уникальных потоков: %d, дублей ссылок: %d", len(chans), len(items), stats["dups"])
        results = check_all(list(items.items()), cfg, cfg.i("sample_bytes"), "проверка потоков")
        update_url_stats(state, results)
        for si in range(len(src_results)):
            per_src[si]["good"] = per_src[si]["bad"] = 0
        for ch in chans.values():
            for c in ch["cands"]:
                r = results.get(c["url"])
                if r and 0 <= c["src"] < len(per_src) and not r.get("skipped"):
                    per_src[c["src"]]["good" if r["ok"] else "bad"] += 1
        chans = finalize_channels(cfg, chans, results, rules, state.get("urls", {}))
        apply_ffprobe(cfg, chans)
        summary["sources"] = [{"url": s["url"], "ok": s["ok"], "err": s["err"], "entries": per_src[i]["entries"],
                               "unique": per_src[i]["unique"], "good": per_src[i]["good"], "bad": per_src[i]["bad"]}
                              for i, s in enumerate(src_results)]
        summary.update({"checked": len(results), "ok_checked": sum(1 for r in results.values() if r["ok"]),
                        "dups": stats["dups"]})
        summary["bad_checked"] = summary["checked"] - summary["ok_checked"]
        # EPG
        epg_path, epg_stats = None, {}
        if cfg.b("epg_enabled") and not args.no_epg:
            extra = sorted(set(u for s in src_results for u in s["epg"]))
            tmp_epg = os.path.join(DATA_DIR, "epg.new.xml.gz")
            try:
                epg_path, epg_stats = build_epg(cfg, chans, extra, tmp_epg)
            except Exception as e:
                log.error("EPG: %s", e)
                epg_stats = {"error": str(e)}
            if not epg_path:  # EPG не собрался — оставляем прежний и прежние tvg-id
                prev = state.get("channels", {})
                for k, ch in chans.items():
                    ch["tvg_id"] = prev.get(k, {}).get("tvg_id", "") if state.get("epg_ok") else ""
        log.info("итого каналов: %d, потоков (до %d на канал): %d", len(chans), cfg.i("max_streams_per_channel"),
                 sum(len(c["streams"]) for c in chans.values()))
        ok = publish_flow(cfg, state, chans, canon, rules, summary, results, src_results, per_src, epg_path,
                          epg_stats, t0, "update")
        if epg_path and os.path.exists(epg_path):
            os.unlink(epg_path)
        return 0 if ok else 2
    except Busy:
        raise
    except Exception as e:
        log.error("ошибка обновления: %s", e, exc_info=not isinstance(e, RuntimeError))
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


def cmd_recheck(cfg, args):
    """Лёгкая перепроверка уже опубликованных потоков (по таймеру между полными обновлениями)."""
    t0 = time.time()
    state = load_json(STATE_FILE, {})
    if not state.get("channels"):
        log.info("нечего перепроверять — сначала iptv update")
        return 0
    canon, _ = load_canon()
    rules = load_rules()
    summary = make_summary("recheck", t0)
    chans = restore_state_channels(state["channels"], canon)
    items = {}
    for ch in chans.values():
        for s in ch["streams"] + ch.get("retry", []):
            items[s["url"]] = s.get("opts", [])
    results = check_all(list(items.items()), cfg, cfg.i("recheck_sample_bytes"), "перепроверка")
    update_url_stats(state, results)
    new = {}
    for key, ch in chans.items():
        good, retry = [], []
        for s in ch["streams"] + ch.get("retry", []):
            r = results.get(s["url"])
            if r is None or r.get("skipped"):
                (good if s in ch["streams"] else retry).append(s)
                continue
            if r["ok"]:
                s2 = dict(s)
                s2.update({"res": r["res"] or s.get("res", ""), "h": r["h"] or s.get("h", 0), "speed": r["speed"],
                           "lat": r["lat"], "kind": r["kind"] or s.get("kind", ""), "ts": r["ts"]})
                s2["score"] = stream_score(r, s.get("hint", 0), s["url"]) if r["h"] else s.get("score", 0)
                good.append(s2)
            elif state["urls"].get(s["url"], {}).get("fail", 0) <= 3:
                retry.append({"url": s["url"], "opts": s.get("opts", []), "src": s.get("src", -1)})
        if good:
            good.sort(key=lambda x: x["score"], reverse=True)
            ch["streams"], ch["retry"] = good, retry[:5]
            new[key] = ch
    base = state.get("last_ok") or {}
    summary.update({"checked": len(results), "ok_checked": sum(1 for r in results.values() if r["ok"]),
                    "sources": base.get("sources", []), "dups": base.get("dups", 0)})
    summary["bad_checked"] = summary["checked"] - summary["ok_checked"]
    summary["message"] = "Перепроверка: исключено каналов %d" % (len(chans) - len(new))
    ok = publish_flow(cfg, state, new, canon, rules, summary, None, None, None, None, base.get("epg", {}), t0,
                      "recheck")
    return 0 if ok else 2


def cmd_check(cfg, args):
    state = load_json(STATE_FILE, {})
    chans = state.get("channels", {})
    items, owner = {}, {}
    for k, c in chans.items():
        if args.name and args.name.lower() not in c["name"].lower():
            continue
        for s in c["streams"] + c.get("retry", []):
            items[s["url"]] = s.get("opts", [])
            owner[s["url"]] = c["name"]
    if not items:
        print("Нет потоков для проверки (сначала iptv update или проверьте имя канала).")
        return 1
    res = check_all(list(items.items()), cfg, cfg.i("sample_bytes"), "проверка")
    rows = [[owner[u], "OK" if r["ok"] else "FAIL", r["kind"] or "-", r["res"] or "-", r["speed"], r["lat"],
             r["err"], short_url(u)] for u, r in sorted(res.items(), key=lambda x: owner[x[0]])]
    print(table(rows, ["Канал", "Статус", "Тип", "Разр.", "кбит/с", "мс", "Ошибка", "Поток"]))
    good = sum(1 for r in res.values() if r["ok"])
    print("\nРабочих: %d из %d (плейлист не изменён; для публикации — iptv recheck)" % (good, len(res)))
    return 0


def cmd_status(cfg, args):
    state = load_json(STATE_FILE, {})
    print(status_text(cfg, state))
    if shutil.which("systemctl"):
        out = subprocess.run("systemctl list-timers 'iptv-*' --no-pager 2>/dev/null", shell=True,
                             capture_output=True, text=True).stdout.strip()
        if out:
            print("Расписание:\n" + out)
    if cfg.base_url:
        print("\nПлейлист: %s/" % cfg.base_url)
    return 0


def cmd_logs(cfg, args):
    if not os.path.exists(LOG_FILE):
        print("Логов пока нет.")
        return 0
    if args.follow:
        os.execvp("tail", ["tail", "-n", str(args.lines), "-f", LOG_FILE])
    os.execvp("tail", ["tail", "-n", str(args.lines), LOG_FILE])


def cmd_missing(cfg, args):
    state = load_json(STATE_FILE, {})
    miss = (state.get("last_ok") or {}).get("missing_priority")
    if miss is None:
        print("Данных нет — запустите iptv update.")
    else:
        print("Приоритетные каналы без рабочих потоков (%d):\n  %s" % (len(miss), "\n  ".join(miss) or "—"))
        no_epg = os.path.join(REPORTS_DIR, "no_epg.txt")
        if os.path.exists(no_epg):
            n = len([l for l in open(no_epg, encoding="utf-8").read().splitlines() if l.strip()])
            print("\nКаналов без программы передач: %d (список: %s)" % (n, no_epg))
    return 0


def cmd_restore(cfg, args):
    vs = list_versions()
    state = load_json(STATE_FILE, {})
    cur = state.get("published")
    if args.target == "list" or not vs:
        for v in vs:
            meta = load_json(os.path.join(VERSIONS_DIR, v, "meta.json"), {})
            print("%s %s каналов %s, потоков %s" % (v, "*" if v == cur else " ", meta.get("channels", "?"),
                                                    meta.get("streams_full", "?")))
        if not vs:
            print("Сохранённых версий нет.")
        return 0
    if args.target:
        ver = args.target if args.target in vs else None
        if ver is None and args.target.isdigit() and 1 <= int(args.target) <= len(vs):
            ver = vs[-int(args.target)]  # 1 = последняя, 2 = предыдущая...
        if ver is None:
            print("Версия не найдена. Список: iptv restore list")
            return 1
    else:
        older = [v for v in vs if cur is None or v < cur]
        if not older:
            print("Предыдущей версии нет.")
            return 1
        ver = older[-1]
    deploy_version(cfg, ver)
    gz = os.path.join(VERSIONS_DIR, ver, "state.json.gz")
    if os.path.exists(gz):
        state = json.loads(gzip.open(gz, "rb").read().decode("utf-8"))
    state["published"] = ver
    summary = make_summary("restore", time.time())
    summary.update({"message": "Восстановлена версия %s" % ver})
    meta = load_json(os.path.join(VERSIONS_DIR, ver, "meta.json"), {})
    summary.update({k: meta.get(k, 0) for k in ("channels", "streams_full")})
    state["summary"] = summary
    state["last_ok"] = meta or state.get("last_ok")
    save_json(STATE_FILE, state)
    add_history(summary)
    refresh_public_texts(cfg, state)
    print("Восстановлена версия %s" % ver)
    return 0


def sources_file_cmd(fname, args):
    path = os.path.join(CONF_DIR, fname)
    if not os.path.exists(path):
        os.makedirs(CONF_DIR, exist_ok=True)
        src = os.path.join(DEFAULT_CONF_DIR, fname)
        if os.path.exists(src):
            shutil.copy(src, path)
        else:
            open(path, "w").write("")
    lines = open(path, encoding="utf-8").read().split("\n")
    act = args.action
    if act == "list":
        for u in read_list_file(fname):
            print(u)
    elif act == "add":
        if not args.url or not re.match(r"https?://", args.url):
            print("Нужен URL вида https://...")
            return 1
        if args.url in read_list_file(fname):
            print("Уже есть.")
            return 0
        atomic_write(path, "\n".join(l for l in lines if l != "" or False).rstrip("\n") + "\n" + args.url + "\n")
        print("Добавлено: " + args.url)
    elif act == "remove":
        keep = [l for l in lines if l.split(" #")[0].strip() != args.url]
        if len(keep) == len(lines):
            print("Не найдено.")
            return 1
        atomic_write(path, "\n".join(keep))
        print("Удалено: " + args.url)
    elif act == "test":
        for u in read_list_file(fname):
            try:
                t0 = time.time()
                data = http_get(u, 40, max_bytes=2 * 1024 * 1024)
                if data[:2] == b"\x1f\x8b":
                    data = gzip.decompress(data)
                info = ""
                if fname == "sources.txt":
                    info = "каналов %d" % len(parse_m3u(data.decode("utf-8", "replace"))[1])
                print("OK   %-60s %s (%.1fс)" % (u[:60], info, time.time() - t0))
            except Exception as e:
                print("FAIL %-60s %s" % (u[:60], err_str(e)))
    return 0


def cmd_config(cfg, args):
    if args.action == "set":
        if args.key not in DEFAULTS:
            print("Неизвестный параметр. Доступные: " + ", ".join(sorted(DEFAULTS)))
            return 1
        set_conf_key(args.key, args.value)
        print("%s = %s" % (args.key, args.value))
        if args.key in ("update_hours", "recheck_hours") and not args.no_apply:
            apply_timers(Cfg())
    elif args.action == "get":
        print(cfg.s(args.key) if args.key in DEFAULTS else "")
    else:
        for k in DEFAULTS:
            print("%-26s = %s" % (k, cfg.s(k)))
        print("\nФайл: " + cfg.path)
    return 0


# ----------------------------------------------------------------------------
# Расписание: systemd timer (или cron, если systemd нет)
# ----------------------------------------------------------------------------
def timer_calendar(hours, minute, daily_hour):
    if hours < 1:
        return None
    if hours == 24:
        return "*-*-* %02d:%02d:00" % (daily_hour, minute)
    if hours < 24 and 24 % hours == 0:
        return "*-*-* 00/%d:%02d:00" % (hours, minute)
    return None


def apply_timers(cfg):
    uh, rh = cfg.i("update_hours"), cfg.i("recheck_hours")
    jobs = [("update", uh, 0, 4)]
    if rh and rh < uh:
        jobs.append(("recheck", rh, 30, 0))
    has_systemd = os.path.isdir("/run/systemd/system") and shutil.which("systemctl")
    if not has_systemd:
        lines = ["# Создано iptv.py — не редактируйте вручную (iptv config set update_hours N)"]
        for name, h, minute, dh in jobs:
            expr = "%d %d * * *" % (minute, dh) if h == 24 else "%d */%d * * *" % (minute, max(h, 1))
            lines.append("%s root /usr/local/bin/iptv %s >> %s 2>&1" % (expr, name, LOG_FILE))
        atomic_write("/etc/cron.d/iptv", "\n".join(lines) + "\n")
        print("Расписание записано в /etc/cron.d/iptv")
        return
    for name in ("update", "recheck"):
        atomic_write("/etc/systemd/system/iptv-%s.service" % name, (
            "[Unit]\nDescription=IPTV aggregator: %s\nAfter=network-online.target\nWants=network-online.target\n\n"
            "[Service]\nType=oneshot\nExecStart=/usr/local/bin/iptv %s\nNice=10\nTimeoutStartSec=3h\n") % (name, name))
    active = set()
    for name, h, minute, dh in jobs:
        cal = timer_calendar(h, minute, dh)
        if cal:
            sched = "OnCalendar=%s\nRandomizedDelaySec=300\nPersistent=true\n" % cal
        else:
            sched = "OnBootSec=20min\nOnUnitActiveSec=%dh\n" % max(h, 1)
        atomic_write("/etc/systemd/system/iptv-%s.timer" % name, (
            "[Unit]\nDescription=IPTV aggregator: %s (каждые %d ч)\n\n[Timer]\n%s\n[Install]\n"
            "WantedBy=timers.target\n") % (name, h, sched))
        active.add(name)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    for name in ("update", "recheck"):
        unit = "iptv-%s.timer" % name
        if name in active:
            subprocess.run(["systemctl", "enable", "--now", unit], check=False, capture_output=True)
            subprocess.run(["systemctl", "restart", unit], check=False, capture_output=True)
        else:
            subprocess.run(["systemctl", "disable", "--now", unit], check=False, capture_output=True)
    print("Расписание: полное обновление каждые %d ч%s" % (uh, ", перепроверка каждые %d ч" % rh if "recheck" in active
                                                          else ""))


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def main():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # iptv status | head — без трейсбека
    ap = argparse.ArgumentParser(prog="iptv", description="IPTV-агрегатор v%s" % VERSION)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("update", help="принудительное полное обновление")
    p.add_argument("--no-epg", action="store_true", help="не обновлять программу передач")
    sub.add_parser("recheck", help="перепроверить опубликованные потоки и обновить плейлист")
    p = sub.add_parser("check", help="проверить потоки и показать отчёт (ничего не публикует)")
    p.add_argument("name", nargs="?", help="часть названия канала")
    sub.add_parser("status", help="состояние сервиса")
    p = sub.add_parser("logs", help="лог")
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("-n", "--lines", type=int, default=60)
    p = sub.add_parser("restore", help="восстановить предыдущую версию (list | N | имя версии)")
    p.add_argument("target", nargs="?")
    sub.add_parser("missing", help="ненайденные приоритетные каналы")
    for nm, hp in (("sources", "источники плейлистов"), ("epg", "источники программы передач")):
        p = sub.add_parser(nm, help=hp)
        p.add_argument("action", choices=["list", "add", "remove", "test"])
        p.add_argument("url", nargs="?")
    p = sub.add_parser("config", help="настройки: iptv config [get K | set K V]")
    p.add_argument("action", nargs="?", default="show", choices=["show", "get", "set"])
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    p.add_argument("--no-apply", action="store_true")
    sub.add_parser("apply-timers", help="пересоздать расписание (служебная)")
    sub.add_parser("version")
    p = sub.add_parser("setup", help="повторный запуск установщика (смена домена, HTTPS, обновление кода)")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    sub.add_parser("https", help="получить сертификат и включить HTTPS")
    sub.add_parser("upgrade", help="обновить код из репозитория")
    p = sub.add_parser("rollback", help="откат установки/обновления кода (list | N)")
    p.add_argument("target", nargs="?")
    p.add_argument("-y", "--yes", action="store_true", help="без подтверждения")
    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 0
    cfg = Cfg()
    if args.cmd == "version":
        print("iptv %s" % VERSION)
        return 0
    if args.cmd == "rollback":
        os.execvp("bash", ["bash", os.path.join(REPO_DIR, "iptv.sh"), "--rollback"] + ([args.target] if args.target else [])
                  + (["--yes"] if args.yes else []))
    if args.cmd in ("setup", "https", "upgrade"):
        extra = {"https": ["--https"], "upgrade": ["--upgrade"], "setup": args.rest if args.cmd == "setup" else []}
        os.execvp("bash", ["bash", os.path.join(REPO_DIR, "iptv.sh")] + extra[args.cmd])
    if args.cmd in ("sources", "epg"):
        return sources_file_cmd("sources.txt" if args.cmd == "sources" else "epg_sources.txt", args)
    if args.cmd == "config":
        return cmd_config(cfg, args)
    if args.cmd == "apply-timers":
        apply_timers(cfg)
        return 0
    if args.cmd in ("update", "recheck", "check", "restore"):
        setup_logging(verbose=True)
    if args.cmd == "status":
        return cmd_status(cfg, args)
    if args.cmd == "logs":
        return cmd_logs(cfg, args)
    if args.cmd == "missing":
        return cmd_missing(cfg, args)
    fn = {"update": cmd_update, "recheck": cmd_recheck, "check": cmd_check, "restore": cmd_restore}[args.cmd]
    try:
        with Lock():
            return fn(cfg, args)
    except Busy:
        print("Уже выполняется другая операция (update/recheck) — повторите позже.")
        return 0 if args.cmd == "recheck" else 3


if __name__ == "__main__":
    sys.exit(main())
