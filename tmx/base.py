# -*- coding: utf-8 -*-
"""Telemix: пути, настройки, вывод в консоль, общие утилиты."""
import configparser
import fcntl
import json
import logging
import os
import re
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
from datetime import datetime
from datetime import timedelta
from logging.handlers import RotatingFileHandler
from urllib.parse import quote
from urllib.parse import urlparse
from urllib.parse import urlsplit
from urllib.parse import urlunsplit
from urllib.request import HTTPSHandler
from urllib.request import Request
from urllib.request import build_opener
from urllib.request import urlopen



VERSION = "0.17"


# ----------------------------------------------------------------------------
# Пути
# ----------------------------------------------------------------------------
HOME = os.environ.get("TELEMIX_HOME", "/opt/telemix")


REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # корень репозитория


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
    "update_days": "3",
    "publish_dir": "/var/www/telemix",
    "workers": "40",
    "ffprobe_workers": "24",
    "deep_workers": "80",
    "deep_ffmpeg": "0",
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
    "finder_max_repos": "150",
    "finder_daily": "yes",
    "finder_daily_repos": "40",
    "finder_days": "7",
    "drm_skip": "yes",
    "finder_files_per_repo": "12",
    "finder_found_max": "30",
    "finder_min_new": "3",
    "playlist_max_links": "5000",
    "playlist_max_mb": "50",
    "finder_max_epg": "25",
    "deep_check": "yes",
    "deep_wait": "25",
    "deep_static_mb": "2",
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
        self._overlay_sources()

    def _overlay_sources(self):
        """Секция [options] из sources.conf (всё, что касается источников) имеет приоритет над telemix.conf."""
        inside = False
        try:
            with open(conf_path("sources.conf"), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("["):
                        inside = line.lower() == "[options]"
                    elif inside and "=" in line and not line.startswith("#"):
                        k, _, v = line.partition("=")
                        if k.strip() in DEFAULTS:
                            if not self.p.has_section("telemix"):
                                self.p.add_section("telemix")
                            self.p.set("telemix", k.strip(), v.split(" #")[0].strip())
        except OSError:
            pass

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


def pmap(fn, items, workers, spin=None, label=""):
    """Параллельный map: результаты в порядке items, в анимации — счётчик «сделано/всего»."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    items = list(items)
    if not items:
        return []
    total = len(items)
    if spin:
        spin.set(label, 0, total)
    with ThreadPoolExecutor(max_workers=max(1, min(workers, total))) as ex:
        futs = [ex.submit(fn, it) for it in items]
        done, last = 0, 0.0
        for _ in as_completed(futs):
            done += 1
            if spin and (done == total or time.time() - last >= 0.25):
                last = time.time()
                spin.set(label, done, total)
        return [f.result() for f in futs]


class Spin:
    def __init__(self, ui, text):
        self.ui, self.text, self.final = ui, text, None
        self.title = text
        self._stop = threading.Event()
        self._th = None

    def set(self, text, done=None, total=None):
        """done/total — счётчик «33/444» в конце строки."""
        self.title = text
        self.text = text if done is None else "%s  %d/%d" % (text, done, total)
        text = self.text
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
            self.ui.item(self.final or self.title, "ok")
        else:
            self.ui.item("%s — ошибка" % self.title, "err")
        return False


ui = UI()


def spin_line(ui_, i, text, elapsed, started=None):
    """Одна строка анимации; обрезается по ширине окна, чтобы не переносилась."""
    tail = " (%s%s)" % (human_dur(elapsed), " · всего %s" % human_dur(time.time() - started) if started else "")
    width = max(20, shutil.get_terminal_size().columns - len(tail) - 5)
    if len(text) > width:   # счётчик «33/444» в конце всегда оставляем видимым
        m = re.search(r"\s{2}\d+/\d+$", text)
        cnt = m.group(0) if m else ""
        text = text[:max(10, width - len(cnt)) - 1] + "…" + cnt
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


# ----------------------------------------------------------------------------
# Сбор источников и построение каналов
# ----------------------------------------------------------------------------
def safe_url(u):
    """Ссылку вида github.com/…/blob/… превращает в raw и кодирует нелатинские имена файлов."""
    u = re.sub(r"^https?://github\.com/([^/]+)/([^/]+)/(?:blob|raw)/", r"https://raw.githubusercontent.com/\1/\2/", u)
    p = urlsplit(u)
    safe = "/:?&=%+@~,;!$'()*-._[]"
    return urlunsplit((p.scheme, p.netloc, quote(p.path, safe=safe), quote(p.query, safe=safe), ""))


def short_url(u):
    p = urlparse(u)
    tail = p.path.strip("/").split("/")
    return "%s/%s" % (p.netloc, "/".join(tail[-2:])) if tail != [""] else p.netloc


def table(rows, headers):
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(headers[i]), *(len(r[i]) for r in rows)) if rows else len(headers[i]) for i in range(len(headers))]
    fmt = "  ".join("%%-%ds" % x for x in w)
    return "\n".join([fmt % tuple(headers), fmt % tuple("-" * x for x in w)] + [fmt % tuple(r) for r in rows])


def valid_time(text):
    m = re.match(r"^\s*([01]?\d|2[0-3])[:.]?([0-5]\d)\s*$", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def every(cfg):
    n = max(1, cfg.i("update_days"))
    return "каждый день" if n == 1 else "раз в %d %s" % (n, "дня" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "дней")


def days_since_update():
    """Сколько календарных дней прошло с последнего удачного обновления (None — его не было)."""
    ts = (load_json(STATE_FILE, {}).get("last_ok") or {}).get("ts", "")
    try:
        return (datetime.now().date() - datetime.strptime(ts[:10], "%Y-%m-%d").date()).days
    except ValueError:
        return None


def next_run(cfg):
    hh, mm = valid_time(cfg.s("update_time")) or (3, 0)
    now = datetime.now()
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    since = days_since_update()
    if since is not None:
        left = cfg.i("update_days") - since - (nxt.date() - now.date()).days
        nxt += timedelta(days=max(0, left))
    return nxt


def human_delta(td):
    mins = int(td.total_seconds() // 60)
    return "%d ч %02d мин" % (mins // 60, mins % 60) if mins >= 60 else "%d мин" % mins
