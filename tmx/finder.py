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

from .base import (CONF_DIR, DATA_DIR, STATE_FILE, atomic_write, err_str, http_get, load_json, log, safe_url, short_url, ui)
from .playlist import load_canon, loose_key, norm_key, parse_m3u, parse_playlist, read_list_file
from .stream import check_all
from .channels import TIMESHIFT_RX
from .epg import download_epg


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
