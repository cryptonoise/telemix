# -*- coding: utf-8 -*-
"""Telemix: плейлисты, отчёты, версии и публикация."""
import gzip
import json
import os
import re
import shutil
import time
from collections import Counter
from datetime import datetime

from .health import EXPIRED, token_state
from .playlist import bad_name, is_drm, is_film, norm_key
from .base import (EPG_FILE, HISTORY_FILE, PL_FULL, PL_MAIN, REPORTS_DIR, STATE_FILE, VERSION, VERSIONS_DIR, atomic_write, every, human_delta, human_dur, log, next_run, now_str, save_json, short_url, table)
from .playlist import GROUP_ORDER, categorize, load_canon, parse_m3u, translit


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
              "Изменить время: telemix time (сейчас %s в %s, время сервера)" % (every(cfg), cfg.s("update_time"))]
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
            lines.append("Глубокая проверка: убрано зависших %d, заглушек %d; стоп-кадров отодвинуто %d" % (
                f.get("frozen", 0), f.get("stub", 0), f.get("static", 0)))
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


def comparable_count(cfg, channels):
    """Сколько прошлых каналов прошло бы нынешние правила (без мусора и дублей). С этим числом и сравниваем новый
    плейлист — иначе после ужесточения фильтров защита приняла бы чистку за сбой и оставила старый список."""
    keys = set()
    for c in channels.values():
        name = c.get("name", "")
        if not name or bad_name(name):
            continue
        for s in c.get("streams", []):
            url = s["url"]
            if is_film(name, url) or (cfg.b("drm_skip") and (s.get("drm") or is_drm(url) or token_state(url) == EXPIRED)):
                continue
            keys.add(c.get("canon_name") or norm_key(name))
            break
    return len(keys)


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
    has_epg = bool(epg_path) or os.path.exists(os.path.join(cfg.pub, EPG_FILE))
    main = render_playlist(cfg, chans, False, has_epg)
    full = render_playlist(cfg, chans, True, has_epg)
    summary.update({"channels": len(chans), "streams_main": len(chans),
                    "streams_full": sum(len(c["streams"]) for c in chans.values()),
                    "missing_priority": compute_missing(canon, chans), "epg": epg_stats or {}})
    old_keys, new_keys = set(state.get("channels", {})), set(chans)
    summary["new"] = sorted(chans[k]["name"] for k in new_keys - old_keys) if old_keys else []
    summary["lost"] = sorted(state["channels"][k]["name"] for k in old_keys - new_keys)
    problems = validate_new(cfg, main, len(chans), comparable_count(cfg, state.get("channels", {})), len(chans) + len(mom_channels(cfg, chans)))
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
