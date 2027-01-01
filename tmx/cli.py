# -*- coding: utf-8 -*-
"""Telemix: команды telemix."""
import argparse
import os
import shutil
import signal
import subprocess
import sys
import time

from . import srcconf
from .base import (days_since_update, every, next_run, err_str, Busy, Cfg, DATA_DIR, DEFAULTS, LOG_FILE, Lock, PROGRESS_FILE, STATE_FILE, VERSION, atomic_write, human_dur, load_json, log, save_json, set_conf_key, setup_logging, short_url, spin_line, ui, valid_time, write_progress)
from .playlist import load_canon, load_rules, read_list_file
from .stream import check_all
from .sources import expand_sources, fetch_sources
from .health import annotate, deep_check, remember
from .channels import (apply_ffprobe, build_channels, finalize_channels, limit_channels, sort_streams,
                       verify_languages)
from .epg import build_epg
from .publish import (add_history, make_summary, mom_channels, publish_flow, refresh_public_texts, status_text, update_url_stats)
from .finder import cmd_find_sources, nightly_search, token_file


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
    if args.nightly:     # таймер срабатывает каждую ночь, а обновляемся раз в update_days дней
        since = days_since_update()
        if since is not None and since < cfg.i("update_days"):
            log.info("обновление было %d дн. назад, следующее — %s", since, next_run(cfg).strftime("%Y-%m-%d %H:%M"))
            return 0
    ui.banner("Telemix %s — обновление" % VERSION)
    try:
        if args.full or (args.nightly and cfg.b("finder_daily") and state.get("channels")):
            ui.stage(0, "Поиск новых источников")
            try:
                nightly_search(cfg, state)
            except Exception as e:    # поиск не должен мешать обновлению плейлиста
                log.error("поиск источников: %s", e, exc_info=True)
                ui.item("Поиск не удался: %s" % err_str(e), "warn")
        ui.stage(1, "Источники плейлистов")
        srcconf.migrate()
        lines = srcconf.playlist_lines() + read_list_file("sources_found.txt")
        if not lines:
            raise RuntimeError("в config/sources.conf нет источников")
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
            known = state.get("urls", {}) if state.get("channels") else {}
            plan = {}
            for ch in chans.values():
                if known:   # ночное обновление: прежние потоки + ссылки, которых раньше не видели
                    now_ = [c for c in ch["cands"] if c.get("prior") or c["url"] not in known]
                    later = [c for c in ch["cands"] if not (c.get("prior") or c["url"] not in known)]
                else:       # первая сборка: проверяем всё, начиная с лучших
                    now_, later = ch["cands"][:w1], ch["cands"][w1:]
                plan[ch["key"]] = (now_, later)
            wave1 = {c["url"]: c["opts"] for now_, _ in plan.values() for c in now_}
            results.update(check_all(list(wave1.items()), cfg, cfg.i("sample_bytes"), "Проверяю потоки", sp))
            want, wave2 = min(2, cfg.i("max_streams_per_channel")), {}
            for now_, later in plan.values():
                if sum(1 for c in now_ if results.get(c["url"], {}).get("ok")) < want:
                    for c in later:      # рабочих не хватает — ищем замену и среди ранее проверенных
                        wave2[c["url"]] = c["opts"]
            if wave2:
                results.update(check_all(list(wave2.items()), cfg, cfg.i("sample_bytes"), "Ищу запасные потоки", sp))
            lang_bad = verify_languages(cfg, chans, results, sp)
            ok_n = sum(1 for r in results.values() if r["ok"])
            sp.done_text("Проверено %d потоков — рабочих %d" % (len(results), ok_n))
        if lang_bad:
            ui.item("Без русской озвучки отброшено потоков: %d" % lang_bad, "info")
        update_url_stats(state, results)
        for ch in chans.values():    # непроверенные, но всё ещё встречающиеся ссылки не забываем
            for c in ch["cands"]:
                if c["url"] in state["urls"]:
                    state["urls"][c["url"]]["seen"] = int(time.time())
        for si in range(len(src_results)):
            per_src[si]["good"] = per_src[si]["bad"] = 0
        for ch in chans.values():
            for c in ch["cands"]:
                r = results.get(c["url"])
                if r and 0 <= c["src"] < len(per_src) and not r.get("skipped"):
                    per_src[c["src"]]["good" if r["ok"] else "bad"] += 1
        chans = finalize_channels(cfg, chans, results, rules, state.get("urls", {}), spare=2)
        if can_probe:
            with ui.spin("Уточняю качество потоков") as sp:
                sp.set("Уточняю качество потоков")
                apply_ffprobe(cfg, chans, sp)
        annotate(chans, state, cfg.i("update_days") * 86400 + 7200, cfg.b("drm_skip"))
        if cfg.b("deep_check") and not shutil.which("ffmpeg"):
            ui.item("ffmpeg не найден — чёрный экран и заглушки не распознаются", "warn")
        with ui.spin("Ищу зависшие потоки и заглушки") as sp:
            health_stats, bad_urls = deep_check(cfg, chans, sp, order=sort_streams)
            sp.done_text("Убрано неоткрывающихся: %d, зависших: %d, заглушек: %d; стоп-кадров отодвинуто: %d" % (
                health_stats["broken"] + health_stats["dead"] + health_stats["black"], health_stats["frozen"], health_stats["stub"], health_stats["static"]))
        stats.update(health_stats)
        for ch in chans.values():
            sort_streams(ch["streams"])
            del ch["streams"][cfg.i("max_streams_per_channel"):]   # два запасных были только для подмены плохих
        remember(state, {u: r["ok"] and u not in bad_urls for u, r in results.items() if not r.get("skipped")})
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
                    epg_path, epg_stats = build_epg(cfg, chans, extra, tmp_epg, sp)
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
        summary.get("message") or "Обновление завершилось без результата. Запустите: telemix playlist-update")
    ui.item(msg, "ok" if ok else "err")
    return 0 if ok else 2


# ----------------------------------------------------------------------------
# Расписание: один раз в сутки (systemd timer или cron)
# ----------------------------------------------------------------------------
def apply_timers(cfg):
    hh, mm = valid_time(cfg.s("update_time")) or (3, 0)
    has_systemd = os.path.isdir("/run/systemd/system") and shutil.which("systemctl")
    if not has_systemd:
        atomic_write("/etc/cron.d/telemix", "# Создано Telemix — меняется командой: telemix time\n"
                     "%d %d * * * root /usr/local/bin/telemix playlist-update --nightly >> %s 2>&1\n" % (mm, hh, LOG_FILE))
        return "cron: %s в %02d:%02d" % (every(cfg), hh, mm)
    atomic_write("/etc/systemd/system/telemix-update.service", (
        "[Unit]\nDescription=Telemix: ежедневное обновление\nAfter=network-online.target\n"
        "Wants=network-online.target\n\n[Service]\nType=oneshot\nExecStart=/usr/local/bin/telemix playlist-update --nightly\n"
        "Nice=10\nTimeoutStartSec=8h\n"))
    atomic_write("/etc/systemd/system/telemix-update.timer", (
        "[Unit]\nDescription=Telemix: ночное обновление в %02d:%02d\n\n[Timer]\n"
        "OnCalendar=*-*-* %02d:%02d:00\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n") % (hh, mm, hh, mm))
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "enable", "telemix-update.timer"], check=False, capture_output=True)
    subprocess.run(["systemctl", "restart", "telemix-update.timer"], check=False, capture_output=True)
    return "%s в %02d:%02d" % (every(cfg), hh, mm)


def cmd_time(cfg, args):
    cur = cfg.s("update_time")
    val = args.value
    if not val:
        if not sys.stdin.isatty():
            print("Сейчас обновление идёт %s в %s (время сервера). Пример: telemix time 04:30" % (every(cfg), cur))
            return 0
        ui.banner("Telemix — время обновления")
        print("\n  Сейчас обновление идёт %s в %s (время сервера: %s)." % (
            every(cfg), cur, time.strftime("%H:%M %Z")))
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
    key = token_file()
    line = "Ключ GitHub: %s (%s)" % (key, "сохранён" if os.path.exists(key) else "не задан")
    ui.out("\n  " + line)
    if not ui.tty:
        print(line)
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
    elif cmd == "_migrate-sources":
        n = srcconf.migrate()
        if n:
            print(n)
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
    if len(sys.argv) > 1 and sys.argv[1].startswith("_"):
        return hidden_command(sys.argv[1:])
    ap = argparse.ArgumentParser(prog="telemix", description="Telemix v%s" % VERSION)
    sub = ap.add_subparsers(dest="cmd", metavar="команда")
    for name, full, text in (("playlist-update", False, "обновить каналы и программу передач прямо сейчас"),
                             ("full-update", True, "найти новые плейлисты и обновить свой")):
        p = sub.add_parser(name, help=text)
        p.set_defaults(full=full)
        p.add_argument("--no-epg", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--nightly", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("status", help="состояние, когда было последнее обновление и когда будет следующее")
    p = sub.add_parser("time", help="изменить время ежедневного обновления (по умолчанию 03:00)")
    p.add_argument("value", nargs="?", help="например 04:30")
    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 0
    cfg = Cfg()
    if args.cmd == "status":
        # только для status: «telemix status | head» без трейсбека. При обновлении SIGPIPE трогать нельзя —
        # иначе процесс молча умирает, когда ffmpeg или сервер закрывает канал раньше, чем мы дописали.
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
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
            print("\n  Показ закрыт, обновление продолжается. Посмотреть снова: telemix playlist-update")
            return 130
    except KeyboardInterrupt:
        sys.stdout.write("\r\033[2K\033[?25h\n  Обновление прервано, прежний плейлист не изменён.\n")
        sys.stdout.flush()
        os._exit(130)   # не ждём, пока доработают потоки проверки
