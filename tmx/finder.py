# -*- coding: utf-8 -*-
"""Telemix: поиск новых источников на GitHub."""
import getpass
import gzip
import json
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from collections import defaultdict
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import Request
from urllib.request import urlopen

from . import srcconf
from .base import conf_path
from .base import (CONF_DIR, DATA_DIR, STATE_FILE, atomic_write, err_str, http_get, load_json, log, safe_url, short_url, ui)
from .playlist import load_canon, loose_key, norm_key, parse_m3u, parse_playlist, read_list_file
from .stream import check_all
from .channels import TIMESHIFT_RX
from .epg import download_epg
from .channels import ADULT_GROUP_RX, ru_verdict
from .playlist import bad_name, is_film, load_rules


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
    return [x["path"] for x in files[:40]]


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
            names = [n for n in names if n != "Первый канал"][:6]   # бережём лимиты GitHub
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
        return []
    print("\n  Каналов без программы: %d\n" % len(lack))
    known = set(epg_key(safe_url(u)) for u in srcconf.read()["epg"])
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
        return []
    print("\n%s▸ Программа найдётся ещё для %d каналов%s" % (ui.H, len(have), ui.N))
    for i, r in enumerate(ordered, 1):
        sample = sorted(names[k] for k in r["gain"])
        print("  %d. +%d: %s%s" % (i, len(sample), ", ".join(sample[:6]), "…" if len(sample) > 6 else ""))
    block = "\n".join(r["url"] for r in ordered)
    try:
        atomic_write(os.path.join(DATA_DIR, "finder_epg_last.txt"), block + "\n")
    except OSError:
        pass
    return [r["url"] for r in ordered]


# ----------------------------------------------------------------------------
# Сканер: что полезного в найденных плейлистах (для всех каналов, не только «Для мамы»)
# ----------------------------------------------------------------------------
REPO_SOURCES = "https://raw.githubusercontent.com/cryptonoise/telemix/main/config/"


def wanted_channels(state, canon):
    """(известные каналы без запаса потоков, ключи всех каналов, которые уже есть)."""
    have = state.get("channels", {})
    weak = {c["key"]: c for c in canon if len(have.get(c["key"], {}).get("streams", [])) < 2}
    return weak, set(have)


def file_offers(entries, cmap, rules, weak, have):
    """Из плейлиста: ссылки на недостающие известные каналы и на каналы, которых у нас ещё нет."""
    offers, per, new_keys = {}, Counter(), set()
    for e in entries:
        name, url = e["name"].strip(), e["url"]
        if (not name or bad_name(name) or is_film(name, url) or TIMESHIFT_RX.search(name)
                or ADULT_GROUP_RX.search(e.get("group", ""))
                or any(rx.search(name) or rx.search(e.get("group", "")) for rx in rules["exclude"])):
            continue
        ce = cmap.get(norm_key(name))
        key = ce["key"] if ce else norm_key(name)
        if key in weak and per[key] < 3:
            per[key] += 1
            offers[url] = (key, name, e["opts"], False)
        elif key not in have and key not in weak and key not in new_keys and len(new_keys) < 8:
            if ru_verdict(e, False, ce is not None) == "ok":
                new_keys.add(key)
                offers[url] = (key, name, e["opts"], True)
    return offers


def scan_repos(cfg, gh, repos, state, known, max_repos, sp, scanned=None):
    """Проверяет плейлисты из репозиториев. Возвращает (полезные источники, ссылки на EPG, счётчики)."""
    canon, cmap = load_canon()
    rules = load_rules()
    weak, have = wanted_channels(state, canon)
    found, epg_cands, checked, notes = [], {}, {}, []
    n_repos = n_files = 0
    # сначала репозитории с совпадениями внутри файлов, затем RU; внутри группы — свежие выше
    order = sorted(repos.items(), key=lambda kv: kv[1]["pushed"], reverse=True)
    order.sort(key=lambda kv: (0 if kv[1]["hits"] else 1 if kv[1]["ru"] else 2))
    for full, info in order:
        if n_repos >= max_repos:
            break
        if scanned is not None and scanned.get(full) == info["pushed"]:
            continue          # с прошлой ночи репозиторий не менялся
        n_repos += 1
        sp.set("Репозиторий %d: %s · полезных плейлистов %d" % (n_repos, full[:34], len(found)))
        paths = info["files"]
        if not paths:
            try:
                tree = gh.get("/repos/%s/git/trees/%s" % (full, quote(info["branch"], safe="")), {"recursive": 1})
            except RateLimited as e:
                notes.append(str(e))
                break
            except Exception:
                continue
            paths = finder_files(tree.get("tree", []))
            for x in tree.get("tree", []):
                if x.get("type") == "blob" and re.search(r"(epg|xmltv|guide)[^/]*\.xml(\.gz)?$", x["path"], re.I):
                    epg_cands.setdefault(raw_url(full, info["branch"], x["path"]), None)
        if scanned is not None:
            scanned[full] = info["pushed"]
        for path in paths[:cfg.i("finder_files_per_repo")]:
            url = raw_url(full, info["branch"], path)
            if epg_key(url) in known:
                continue
            known.add(epg_key(url))
            try:
                data = http_get(url, 30, max_bytes=8 * 1024 * 1024, ua=cfg.s("user_agent"))
            except Exception:
                continue
            n_files += 1
            header, entries = parse_playlist(data.decode("utf-8", "replace"))
            for a in ("url-tvg", "x-tvg-url"):
                for u in header.get(a, "").split(","):
                    epg_cands.setdefault(u.strip(), None)
            if len(entries) > cfg.i("playlist_max_links"):
                continue
            offers = file_offers(entries, cmap, rules, weak, have)
            new = [(u, o[2]) for u, o in offers.items() if u not in checked]
            for u, r in check_all(new, cfg, cfg.i("sample_bytes"), "finder").items():
                checked[u] = r["ok"]
            good = [o for u, o in offers.items() if checked.get(u)]
            fill = {o[0] for o in good if not o[3]}
            fresh = {o[1] for o in good if o[3]}
            if fill or len(fresh) >= cfg.i("finder_min_new"):     # ради одного случайного канала источник не берём
                found.append({"url": url, "fill": fill, "fresh": fresh, "pushed": info["pushed"][:10]})
                have |= {o[0] for o in good if o[3]}
    found.sort(key=lambda f: (len(f["fill"]), len(f["fresh"]), f["pushed"]), reverse=True)
    return found, epg_cands, {"repos": n_repos, "files": n_files, "notes": notes}


def repo_sources_text():
    """sources.conf из репозитория на GitHub (там вы правите его руками); недоступен — берём серверный."""
    try:
        return http_get(REPO_SOURCES + "sources.conf", 20).decode("utf-8", "replace")
    except Exception as e:
        log.info("sources.conf из репозитория недоступен: %s", err_str(e))
    with open(conf_path("sources.conf"), encoding="utf-8") as f:
        return f.read()


def known_keys(repo_text):
    """Ключи всех уже известных ссылок: репозиторий, сервер и найденные раньше."""
    keys = set()
    for data in (srcconf.parse(repo_text), srcconf.read()):
        keys |= {srcconf.url_key(u) for sec in srcconf.SECTIONS for u in data[sec]}
    for name in ("sources_found.txt", "epg_sources_found.txt"):
        keys |= {srcconf.url_key(l) for l in read_list_file(name) if l.startswith("http")}
    return keys


def save_found(fname, urls, limit):
    """Найденное храним отдельно от ваших файлов: config/*_found.txt (самые новые — в конце, лишние вытесняются)."""
    have = [l.split()[0] for l in read_list_file(fname)]
    merged = (have + [u for u in urls if u not in have])[-limit:]
    text = "# Найдено Telemix на GitHub. Строку можно удалить; свои ссылки добавляйте в sources.conf\n"
    atomic_write(os.path.join(CONF_DIR, fname), text + "".join(u + "\n" for u in merged))
    return len(set(merged) - set(have))


def discover(cfg, gh, state, sp, max_repos, scanned=None):
    weak, _ = wanted_channels(state, load_canon()[0])
    since = (datetime.now(timezone.utc) - timedelta(days=cfg.i("finder_days"))).strftime("%Y-%m-%d")
    repos, notes = search_candidates(gh, cfg, list(weak.values()), since, sp)
    known = {re.sub(r"^https?://", "", k) for k in known_keys(repo_sources_text())}
    found, epg_cands, stats = scan_repos(cfg, gh, repos, state, known, max_repos, sp, scanned)
    stats["notes"] = notes + stats["notes"]
    stats["weak"] = len(weak)
    return found, epg_cands, stats


def nightly_search(cfg, state):
    """Ночной поиск перед обновлением плейлиста: найденное само попадает в обновление."""
    gh = GitHub(get_token(cfg))
    with ui.spin("Ищу новые источники на GitHub") as sp:
        found, epg_cands, st = discover(cfg, gh, state, sp, cfg.i("finder_daily_repos"),
                                        state.setdefault("scanned_repos", {}))
        added = save_found("sources_found.txt", [f["url"] for f in found], cfg.i("finder_found_max"))
        sp.done_text("Репозиториев проверено: %d, новых источников: %d" % (st["repos"], added))
    for n in dict.fromkeys(st["notes"]):
        ui.item(n, "warn")
    canon = load_canon()[0]
    known_epg = known_keys(repo_sources_text())
    epg_cands = {u: None for u in epg_cands if u.startswith("http") and srcconf.url_key(u) not in known_epg}
    if epg_cands:
        save_found("epg_sources_found.txt", find_epg(cfg, gh, epg_cands, [c for c in canon if c.get("mom")]),
                   cfg.i("finder_found_max"))


def cmd_find_sources(cfg):
    """Ручной поиск из меню: выводит полный список ссылок (старые и новые) без повторов."""
    ui.track = False
    ui.banner("Telemix — поиск новых источников")
    print("\n  Ищу свежие плейлисты на GitHub: недостающие и новые каналы. Остановить: Ctrl+C.\n")
    token = get_token(cfg)
    if not token and sys.stdin.isatty():
        print("  Без токена GitHub позволяет проверить лишь около 50 репозиториев в час.")
        print("  Для сервера создайте отдельный токен без каких-либо прав.")
        token = getpass.getpass("  Вставьте токен (не отображается; Enter — без него): ").strip()
        if token:
            os.makedirs(CONF_DIR, exist_ok=True)
            atomic_write(token_file(), token + "\n", mode=0o600)
    gh = GitHub(token)
    state = load_json(STATE_FILE, {})
    repo_text = repo_sources_text()
    known_before = known_keys(repo_text)
    found, epg_cands, st = [], {}, {"notes": []}
    try:
        with ui.spin("Ищу и проверяю плейлисты") as sp:
            found, epg_cands, st = discover(cfg, gh, state, sp, cfg.i("finder_max_repos"))
            sp.done_text("Репозиториев: %d, плейлистов: %d, полезных: %d" % (st["repos"], st["files"], len(found)))
        for n in dict.fromkeys(st["notes"]):
            ui.item(n, "warn")
        canon = load_canon()[0]
        epg_new = find_epg(cfg, gh, {u: None for u in epg_cands}, [c for c in canon if c.get("mom")])
    except KeyboardInterrupt:
        sys.stdout.write("\033[?25h\n")
        print("  Поиск остановлен — показываю то, что есть.")
        epg_new = []
    new = [f["url"] for f in found[:20]]
    fresh = [u for u in dict.fromkeys(new) if srcconf.url_key(u) not in known_before]
    fresh_epg = [u for u in dict.fromkeys(epg_new) if srcconf.url_key(u) not in known_before]
    save_found("sources_found.txt", fresh, cfg.i("finder_found_max"))
    save_found("epg_sources_found.txt", fresh_epg, cfg.i("finder_found_max"))
    text, _ = srcconf.add_links(repo_text, "extra", fresh)
    text, _ = srcconf.add_links(text, "epg", fresh_epg)
    rule = "─" * 58
    print("\n%s▸ Новые ссылки (их нет ни на сервере, ни на GitHub)%s" % (ui.H, ui.N))
    print("\n".join(["[extra]"] + (fresh or ["# ничего нового"]) + ["", "[epg]"] + (fresh_epg or ["# ничего нового"])))
    print("\n%s▸ Готовый sources.conf целиком: старые и новые без повторов%s\n%s\n%s%s" % (ui.H, ui.N, rule, text, rule))
    out = os.path.join(DATA_DIR, "finder_sources.conf")
    try:
        atomic_write(out, text)
        print("  Сохранён в %s" % out)
    except OSError:
        pass
    print("\n  Новые ссылки уже подключены: обновление по расписанию будет их использовать.\n")
    return 0
