# -*- coding: utf-8 -*-
"""Telemix: фильтры, склейка дублей, отбор лучших потоков."""
import os
import re
import shutil
import subprocess
from collections import Counter
from collections import defaultdict

from .base import DEFAULT_CONF_DIR, log, pmap
from .health import EXPIRED, EXPIRING, SHARED_KEY_RX, token_state
from .playlist import REGIONS, bad_name, clean_name, is_film, read_list_file, is_drm, loose_key, name_height_hint, norm_key, translit_key, is_latin_key
from .stream import ffprobe_resolution, hdrs_from_opts, stream_score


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


def verify_languages(cfg, chans, results, spin=None):
    """Мировые бренды из «смешанных» источников берём только если в потоке есть русская звуковая дорожка."""
    todo = [c for ch in chans.values() for c in ch["cands"] if c.get("need_lang") and results.get(c["url"], {}).get("ok")]
    if not todo:
        return 0
    langs = pmap(lambda c: probe_audio_langs(c["url"], c["opts"], cfg), todo, cfg.i("ffprobe_workers"),
                 spin, "Проверяю русскую озвучку")
    bad = 0
    for c, l in zip(todo, langs):
        if not any(x in ("rus", "ru", "russian") for x in l):
            results[c["url"]]["ok"], results[c["url"]]["err"] = False, "нет русской озвучки"
            bad += 1
    return bad


def absorb(main, ch):
    """Переносит в main всё из дубля ch."""
    have = set(c["url"] for c in main["cands"])
    main["cands"] += [c for c in ch["cands"] if c["url"] not in have]
    main.setdefault("prior", []).extend(ch.get("prior", []))
    main["had"] = main.get("had") or ch.get("had")
    main["names"].update(ch["names"])
    main["src_groups"] |= ch["src_groups"]
    main["src_tvg"] |= ch["src_tvg"]     # программа найдётся по любому из вариантов
    main["logo"] = main["logo"] or ch["logo"]


def translit_canon(canon_map):
    """Русские названия известных каналов, записанные латиницей: «spas» -> канал «Спас»."""
    return {translit_key(k): c for k, c in canon_map.items() if re.search("[а-я]", k)}


def find_canon(k, canon_map, latin_map):
    return canon_map.get(k) or (latin_map.get(translit_key(k)) if is_latin_key(k) else None)


def merge_translit(chans):
    """Склеивает дубли «СПАС» и «SPAS»: латинское написание присоединяется к русскому."""
    russian = {}
    for k, ch in chans.items():
        if re.search("[а-я]", k):
            russian.setdefault(translit_key(k), k)
    merged = 0
    for k in [k for k in chans if is_latin_key(k)]:
        tk = translit_key(k)
        target = russian.get(tk)
        if not target or len(tk) < 3:
            continue
        main, ch = chans[target], chans[k]
        if ch["canon"] and main["canon"] is not ch["canon"]:
            continue
        absorb(main, ch)
        if not main["canon"]:       # показываем русское название
            ru = next((n for n, _ in main["names"].most_common() if re.search("[А-Яа-яЁё]", n)), None)
            if ru:
                main["names"][ru] += 10 ** 6
        del chans[k]
        merged += 1
    return merged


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
            absorb(main, ch)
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
            absorb(main, ch)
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
        return (0 if ch.get("had") else 1, 0 if c and c["priority"] else 1 if c else 2, -sum(1 for x in ch["cands"] if x.get("trusted")),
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
    blocked = read_list_file("blocked.txt")
    shared = os.path.join(DEFAULT_CONF_DIR, "blocked.txt")     # общий список из репозитория действует всегда
    if os.path.exists(shared):
        with open(shared, encoding="utf-8") as f:
            blocked += [l.split()[0] for l in f if l.strip() and not l.startswith("#")]
    drm_skip = cfg.b("drm_skip")
    keys_skip = cfg.b("shared_keys_skip")
    latin_map = translit_canon(canon_map)

    def unplayable(url, name="", group="", drm=False):
        """Плеер это всё равно не откроет: чёрный список, DRM без ключей, просроченный токен."""
        return (any(x in url for x in blocked) or token_state(url) == EXPIRED
                or (keys_skip and bool(SHARED_KEY_RX.match(url)))
                or (drm_skip and (drm or is_drm(url, name, group))))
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
            ce = find_canon(k, canon_map, latin_map) or (canon_map.get(norm_key(e["tvg_name"])) if e["tvg_name"] else None)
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
            if bad_name(name) or is_film(name, e["url"]) or unplayable(e["url"], e["name"], e["group"], e.get("drm")):
                stats["junk"] += 1
                continue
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
    for key, old in prev.get("channels", {}).items():
        name = old.get("name", "")
        groups = old.get("src_groups", [])
        if not name or bad_name(name) or any(rx.search(name) for rx in rules["exclude"]):
            continue
        k = norm_key(name)
        ce = find_canon(k, canon_map, latin_map)
        new_key = ce["key"] if ce else k
        ch = chans.get(new_key) or chans.get(key)
        if ch is None:
            ch = chans[new_key] = {"key": new_key, "names": Counter({name: 1}), "src_groups": set(groups), "logo": old.get("logo", ""),
                                   "src_tvg": set(old.get("src_tvg", [])), "cands": [], "canon": ce}
        ch["had"] = True
        for n, st in enumerate(old.get("streams", []) + old.get("retry", [])):
            url = st["url"]
            if is_film(name, url) or unplayable(url, drm=bool(st.get("drm"))):
                continue
            ch.setdefault("prior", []).append({
                "url": url, "opts": st.get("opts", []), "src": -1, "hint": st.get("hint", 0), "trusted": True,
                "need_lang": False, "drm": bool(st.get("drm")) or is_drm(url), "prior": True, "primary": n == 0})
    stats["merged"] = merge_translit(chans) + merge_loose(chans) + merge_regional(chans, canon_map)
    cap = cfg.i("max_candidates_per_channel")
    for key, ch in chans.items():
        # сначала надёжные источники, потом HD, потом порядок источников (sort устойчивый)
        ch["cands"].sort(key=lambda c: (token_state(c["url"]) == EXPIRED, c["drm"], 0 if c["trusted"] else 1, -c["hint"], c["src"]))
        ch["cands"] = ch["cands"][:cap]
        prior = ch.pop("prior", [])   # прошлые рабочие потоки — первыми в очереди на проверку
        if prior:
            old_urls = set(c["url"] for c in prior)
            ch["cands"] = sorted(prior + [c for c in ch["cands"] if c["url"] not in old_urls], key=lambda c: c["drm"])
    stats["trimmed"] = trim_channels(cfg, chans)
    return chans, stats, per_src


def quality_tier(h):
    return 3 if h >= 1000 else 2 if h >= 700 else 1 if h >= 400 else 0


def sort_streams(streams):
    """Порядок важности: токен жив → не стоп-кадр → без DRM → токен доживёт до завтра → поток не «мигает» →
    качество (HD выше SD) → стабильность за прошлые дни → скорость и задержка."""
    streams.sort(key=lambda s: (s.get("token", 0) != EXPIRED, not s.get("suspect"), not s.get("drm"),
                                s.get("token", 0) != EXPIRING, not s.get("flaky"), not s.get("slow"),
                                quality_tier(s.get("h") or s.get("hint") or 0), s.get("stab", 1), bool(s.get("keep")), s["score"]),
                 reverse=True)


def finalize_channels(cfg, chans, results, rules, prev_urls, spare=0):
    """Выбирает лучшие потоки, считает итоговые поля канала."""
    n_max = cfg.i("max_streams_per_channel") + spare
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
                             "drm": c["drm"] or bool(r.get("drm")),
                             "keep": bool(c.get("primary"))})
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
                    "tvg_id": "", "group": "", "had": bool(ch.get("had"))}
    return out


def limit_channels(cfg, chans):
    """Итоговый размер плейлиста: канонические важные выше, потом по качеству лучшего потока."""
    limit = cfg.i("max_channels")
    if len(chans) <= limit:
        return 0

    def rank(ch):
        c = ch.get("canon")
        best = ch["streams"][0]
        return (0 if ch.get("had") else 1, 0 if c and c["priority"] else 1 if c else 2, -quality_tier(best.get("h") or best.get("hint") or 0),
                -best["score"], ch["key"])

    keep = set(c["key"] for c in sorted(chans.values(), key=rank)[:limit])
    n = len(chans) - len(keep)
    for k in [k for k in chans if k not in keep]:
        del chans[k]
    return n


def apply_ffprobe(cfg, chans, spin=None):
    want = (cfg.s("use_ffprobe") or "auto").lower()
    if want in ("no", "false", "0") or not shutil.which("ffprobe"):
        return
    todo = [(ch, s) for ch in chans.values() for s in ch["streams"] if not s["h"]]
    todo = todo[:cfg.i("ffprobe_max")]
    if not todo:
        return
    log.info("ffprobe: определяю разрешение у %d потоков", len(todo))
    res = pmap(lambda t: ffprobe_resolution(t[1]["url"], t[1]["opts"], cfg), todo, cfg.i("ffprobe_workers"),
               spin, "Уточняю качество потоков")
    for (ch, s), wh in zip(todo, res):
        if wh:
            s["res"], s["h"] = "%dx%d" % wh, wh[1]
            s["score"] = stream_score(s, 0, s["url"])
    for ch in chans.values():
        sort_streams(ch["streams"])
