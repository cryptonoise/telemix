# -*- coding: utf-8 -*-
"""Telemix: разбор плейлистов, имена и категории каналов."""
import configparser
import re

from .base import conf_path, log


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
    r"(?<![\w])(?:hd|fhd|uhd|sd|hq|4k|8k|1080[pi]?|720p?|576p?|480p?|360p?|240p?|orig|original|drm|\d{3,4}\s?[xх×*]\s?\d{3,4})(?![\w])", re.I)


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
JUNK_RX = re.compile(r"^T\.ME/|Поддержи плейлист|^Обновление \d|vitrina|витрина|^channel ?4(?!\d)|(?-i:(?<![A-Za-z])UA(?![A-Za-z]))|[іїєґ]|україн|разработчик|обнови(ть|те)?(?![а-яё])|обновлени|масон ?(тв|tv)|kinomix юрич(?!\s*2)", re.I)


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


FILM_URL_RX = re.compile(r"\.(mp4|mkv|avi|mov)(\?|$)", re.I)
YEAR_RX = re.compile(r"[\(\[](19[3-9]\d|20[0-4]\d)[\)\]]")   # «Название фильма (2024)»
RELAX_RX = re.compile(r"релакс|природ|пейзаж|камин|аквариум|океан|животн|закат|красот|птиц|relax|nature|landscape|"
                      r"animals|ambient|(?<![\w])[48]k(?![\w])|60 ?fps", re.I)


def bad_name(name):
    """Не канал: мусорная надпись, название без единой буквы (кроме «360») или фильм с годом."""
    if JUNK_RX.search(name) or YEAR_RX.search(name):
        return True
    return not re.search(r"[A-Za-zА-Яа-яЁё]", name) and not name.strip().startswith("360")


def is_film(name, url):
    """Плейлист-фильм или запись вместо прямого эфира: файл видео либо VOD, не похожий на «релакс»."""
    return bool(FILM_URL_RX.search(url) or (VOD_RX.search(url) and not RELAX_RX.search(name)))


# Точные поправки категорий (главнее categories.conf и channels.conf, но слабее ваших правил в rules.conf)
OVERRIDES = [(g, re.compile(rx, re.I)) for g, rx in (
    ("Кулинария и дом", r"аппетитн"),
    ("Детские", r"^мама$|k?srlson|губка боб|спанч ?боб|утиные истории|симпсон|супер ?крылья|том и джерри|"
                r"ч[её]рный плащ|щенячий патруль|рик и морти"),
    ("Юмор", r"vf юмор"),
)]


def categorize(ch, rules):
    global _CATS
    name = ch["name"]
    for rx, g in rules["group"]:
        if rx.search(name):
            return g
    for g, rx in OVERRIDES:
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


ZONE_RX = re.compile(r"дальний восток|(?<![\w])дв(?![\w])|сибирь|(?<![\w])урал(?![\w])|зауралье|владивосток|"
                     r"хабаровск|якутск|камчатк|магадан|сахалин|иркутск|новосибирск|омск|красноярск|екатеринбург|"
                     r"челябинск|калининград|(?<![\w])siberia|(?<![\w])ural|far east|vladivostok", re.I)
