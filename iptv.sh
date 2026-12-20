#!/usr/bin/env bash
# ============================================================================
# iptv.sh — установщик IPTV-агрегатора (версия 0.1)
#
# Установка одной командой:
#   curl -fsSL https://raw.githubusercontent.com/cryptonoise/tv/main/iptv.sh | sudo bash
#
# Повторный запуск (смена домена/интервала, обновление кода) безопасен:
# конфиги и данные сохраняются:   iptv setup
# Откат: перед каждым запуском делается снимок; при ошибке откат автоматический,
#        вручную:  iptv rollback [list|N]
# Опции:  --domain D  --interval ЧАСОВ  --yes  --no-https  --https  --upgrade  --rollback [N|list]  --uninstall
# Для запуска без терминала можно задать переменные IPTV_DOMAIN и IPTV_INTERVAL.
# ============================================================================
set -Eeuo pipefail

VERSION="0.3"
REPO_URL="${IPTV_REPO_URL:-https://github.com/cryptonoise/tv.git}"
REPO_BRANCH="${IPTV_BRANCH:-main}"
INSTALL_DIR="/opt/iptv"
REPO_DIR="$INSTALL_DIR/repo"
CONF_DIR="$INSTALL_DIR/config"
WWW_DIR="/var/www/iptv"
BIN="/usr/local/bin/iptv"
BACKUP_ROOT="$INSTALL_DIR/backups"
KEEP_BACKUPS=5
ROLLBACK_ARMED=0
CUR_BACKUP=""
MAIN_PID=$$

# ---------------------------- вывод -----------------------------------------
if [ -t 1 ]; then B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; N=$'\e[0m'; else B=""; G=""; Y=""; R=""; N=""; fi
say()  { printf '%s\n' "$*"; }
step() { printf '%s==>%s %s\n' "$B" "$N" "$*"; }
ok()   { printf '  %s✔%s %s\n' "$G" "$N" "$*"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$*" >&2; }
die()  { printf '%sОшибка:%s %s\n' "$R" "$N" "$*" >&2; maybe_rollback; exit 1; }
on_error() {
  local line="$1" cmd="$2"
  # ERR наследуется подоболочками ($(...)); откатываем только из основного процесса
  [ "$BASHPID" = "$MAIN_PID" ] || return 0
  printf '%sОшибка на строке %s (команда: %s)%s\n' "$R" "$line" "$cmd" "$N" >&2
  maybe_rollback; exit 1
}
on_signal() { printf '\n%sПрервано пользователем%s\n' "$Y" "$N" >&2; maybe_rollback; exit 130; }
trap 'on_error "$LINENO" "$BASH_COMMAND"' ERR
trap on_signal INT TERM

# ---------------------------- аргументы --------------------------------------
DOMAIN="${IPTV_DOMAIN:-}"
INTERVAL="${IPTV_INTERVAL:-}"
ASSUME_YES=0
HTTPS_MODE="auto"      # auto | no | only
DO_UPGRADE=0
DO_UNINSTALL=0
DO_ROLLBACK=0
ROLLBACK_ARG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --domain)    DOMAIN="${2:-}"; shift ;;
    --interval)  INTERVAL="${2:-}"; shift ;;
    --yes|-y)    ASSUME_YES=1 ;;
    --no-https)  HTTPS_MODE="no" ;;
    --https)     HTTPS_MODE="only" ;;
    --upgrade)   DO_UPGRADE=1 ;;
    --uninstall) DO_UNINSTALL=1 ;;
    --rollback)  DO_ROLLBACK=1; if [ -n "${2:-}" ] && [[ "$2" != --* ]]; then ROLLBACK_ARG="$2"; shift; fi ;;
    -h|--help)   sed -n '2,15p' "$0" 2>/dev/null || true; exit 0 ;;
    *) die "неизвестный параметр: $1" ;;
  esac
  shift
done

[ "$(id -u)" -eq 0 ] || die "запустите от root:  curl -fsSL https://raw.githubusercontent.com/cryptonoise/tv/main/iptv.sh | sudo bash"

# ---------------------------- ввод с терминала -------------------------------
# При «curl | bash» stdin занят скриптом, поэтому вопросы читаем из /dev/tty.
HAVE_TTY=0
if [ -t 0 ]; then
  exec 3<&0; HAVE_TTY=1
elif ( : </dev/tty ) 2>/dev/null; then
  exec 3</dev/tty; HAVE_TTY=1
fi

ask() {  # ask "вопрос" "по умолчанию"
  local q="$1" d="${2:-}" a=""
  if [ "$HAVE_TTY" = 1 ]; then
    if [ -n "$d" ]; then printf '%s [%s]: ' "$q" "$d" >&2; else printf '%s: ' "$q" >&2; fi
    IFS= read -r a <&3 || a=""
  fi
  printf '%s' "${a:-$d}"
}
confirm() {  # confirm "вопрос" Y|N  -> 0 если «да»
  local def="${2:-Y}" a
  [ "$ASSUME_YES" = 1 ] && return 0
  [ "$HAVE_TTY" = 1 ] || { [ "$def" = "Y" ]; return; }
  a="$(ask "$1 [$( [ "$def" = Y ] && echo Y/n || echo y/N )]" "")"
  case "${a:-$def}" in [Yy]*|[Дд]*) return 0 ;; *) return 1 ;; esac
}

cfg_get() {  # cfg_get ключ — значение из config/iptv.conf (без комментария)
  [ -f "$CONF_DIR/iptv.conf" ] || return 0
  grep -E "^[[:space:]]*$1[[:space:]]*=" "$CONF_DIR/iptv.conf" | head -1 | sed -E 's/^[^=]*=[[:space:]]*//; s/[[:space:]]+#.*$//; s/[[:space:]]+$//' || true
}

valid_domain() { [[ "$1" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,}$ ]]; }
valid_interval() { [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 720 ]; }
has_systemd() { [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; }

# ---------------------------- снимки и откат ---------------------------------
# Перед изменениями сохраняем: код, config/, конфиг Nginx, расписание, команду iptv.
# Данные (data/, плейлисты) установщик не меняет, поэтому в снимок не входят.
list_backups() { [ -d "$BACKUP_ROOT" ] && ls -1 "$BACKUP_ROOT" 2>/dev/null | grep '^setup-' | sort || true; }

make_backup() {
  [ -d "$REPO_DIR/.git" ] || return 0     # первая установка — откатывать нечего
  CUR_BACKUP="$BACKUP_ROOT/setup-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$CUR_BACKUP/nginx" "$CUR_BACKUP/system"
  tar -C "$INSTALL_DIR" -czf "$CUR_BACKUP/repo.tgz" repo
  [ -d "$CONF_DIR" ] && cp -a "$CONF_DIR" "$CUR_BACKUP/config"
  local f
  for f in /etc/nginx/conf.d/iptv-*.conf /etc/nginx/sites-available/iptv-*.conf; do
    [ -e "$f" ] && cp -a "$f" "$CUR_BACKUP/nginx/$(basename "$(dirname "$f")")__$(basename "$f")"
  done
  for f in /etc/nginx/sites-enabled/iptv-*.conf; do [ -e "$f" ] || [ -L "$f" ] && basename "$f" >> "$CUR_BACKUP/nginx/enabled.list"; done
  for f in /etc/systemd/system/iptv-*.service /etc/systemd/system/iptv-*.timer; do
    [ -e "$f" ] && cp -a "$f" "$CUR_BACKUP/system/"
  done
  # cron-файл и команда называются одинаково (iptv) — сохраняем под разными именами
  [ -e /etc/cron.d/iptv ] && cp -a /etc/cron.d/iptv "$CUR_BACKUP/system/cron-iptv"
  [ -e "$BIN" ] && cp -a "$BIN" "$CUR_BACKUP/system/bin-iptv"
  ROLLBACK_ARMED=1
  # храним последние $KEEP_BACKUPS снимков
  list_backups | head -n -"$KEEP_BACKUPS" | while read -r old; do rm -rf "$BACKUP_ROOT/$old"; done
  ok "Снимок для отката: ${CUR_BACKUP#"$INSTALL_DIR"/}"
}

restore_backup() {   # restore_backup /путь/к/снимку — не должен падать на мелочах
  local b="$1" f n
  [ -d "$b" ] || { echo "снимок не найден: $b" >&2; return 1; }
  set +e; trap - ERR
  [ -f "$b/repo.tgz" ] && { rm -rf "$REPO_DIR"; tar -C "$INSTALL_DIR" -xzf "$b/repo.tgz"; }
  [ -d "$b/config" ] && { rm -rf "$CONF_DIR"; cp -a "$b/config" "$CONF_DIR"; }
  # Nginx: убираем только свои файлы iptv-*, потом возвращаем сохранённые
  rm -f /etc/nginx/conf.d/iptv-*.conf /etc/nginx/sites-available/iptv-*.conf /etc/nginx/sites-enabled/iptv-*.conf
  for f in "$b"/nginx/*__*.conf; do
    [ -e "$f" ] || continue
    n="$(basename "$f")"; mkdir -p "/etc/nginx/${n%%__*}"; cp -a "$f" "/etc/nginx/${n%%__*}/${n#*__}"
  done
  if [ -f "$b/nginx/enabled.list" ]; then
    while read -r n; do [ -n "$n" ] && ln -sf "/etc/nginx/sites-available/$n" "/etc/nginx/sites-enabled/$n"; done < "$b/nginx/enabled.list"
  fi
  if nginx -t >/dev/null 2>&1; then systemctl reload nginx 2>/dev/null || nginx -s reload 2>/dev/null
  else echo "  ! nginx -t не прошёл после отката — проверьте конфигурацию Nginx вручную" >&2; fi
  # расписание и команда
  rm -f /etc/systemd/system/iptv-*.service /etc/systemd/system/iptv-*.timer /etc/cron.d/iptv
  for f in "$b"/system/*; do
    [ -e "$f" ] || continue
    case "$(basename "$f")" in
      bin-iptv)  cp -a "$f" "$BIN" ;;
      cron-iptv) cp -a "$f" /etc/cron.d/iptv ;;
      iptv-*)    cp -a "$f" /etc/systemd/system/ ;;
    esac
  done
  if has_systemd; then
    systemctl daemon-reload
    for f in "$b"/system/iptv-*.timer; do [ -e "$f" ] && systemctl enable --now "$(basename "$f")" >/dev/null 2>&1; done
  fi
  set -e; trap 'on_error "$LINENO" "$BASH_COMMAND"' ERR
  return 0
}

maybe_rollback() {
  [ "$ROLLBACK_ARMED" = 1 ] && [ -n "$CUR_BACKUP" ] || return 0
  ROLLBACK_ARMED=0
  printf '%s==>%s Откат к состоянию до запуска (%s)\n' "$Y" "$N" "$(basename "$CUR_BACKUP")" >&2
  if restore_backup "$CUR_BACKUP"; then
    printf '  %s✔%s Предыдущая версия, конфиги, Nginx и расписание восстановлены. Данные и плейлист не затронуты.\n' "$G" "$N" >&2
  else
    printf '  %s!%s Автоматический откат не удался; снимок: %s\n' "$Y" "$N" "$CUR_BACKUP" >&2
  fi
}

# ---------------------------- удаление ---------------------------------------
if [ "$DO_ROLLBACK" = 1 ]; then
  step "Откат установки"
  mapfile -t BK < <(list_backups)
  [ "${#BK[@]}" -gt 0 ] || die "снимков для отката нет (они создаются при повторных запусках установщика)"
  if [ "$ROLLBACK_ARG" = "list" ]; then
    i=1; for b in $(printf '%s\n' "${BK[@]}" | sort -r); do
      printf '  %d  %s  (код %s)\n' "$i" "$b" "$(tar -xzOf "$BACKUP_ROOT/$b/repo.tgz" repo/iptv.py 2>/dev/null | grep -m1 '^VERSION' | tr -d ' "' | cut -d= -f2 || true)"; i=$((i+1))
    done
    exit 0
  fi
  if [[ "$ROLLBACK_ARG" =~ ^[0-9]+$ ]]; then
    TARGET="$(printf '%s\n' "${BK[@]}" | sort -r | sed -n "${ROLLBACK_ARG}p")"
  elif [ -n "$ROLLBACK_ARG" ]; then TARGET="$ROLLBACK_ARG"
  else TARGET="$(printf '%s\n' "${BK[@]}" | sort -r | sed -n 1p)"; fi
  [ -n "$TARGET" ] && [ -d "$BACKUP_ROOT/$TARGET" ] || die "снимок не найден (список: iptv rollback list)"
  confirm "Вернуть состояние на $TARGET (текущее будет сохранено отдельным снимком)?" Y || die "отменено"
  make_backup; ROLLBACK_ARMED=0            # откат сам обратим: текущее состояние сохраняем
  restore_backup "$BACKUP_ROOT/$TARGET" || die "откат не удался"
  ok "Восстановлено: $TARGET. Данные и плейлист не затронуты."
  exit 0
fi

if [ "$DO_UNINSTALL" = 1 ]; then
  step "Удаление IPTV-агрегатора"
  confirm "Удалить расписание, конфигурацию Nginx и команду iptv?" N || die "отменено"
  OLD="$(cfg_get domain)"
  if has_systemd; then
    for u in iptv-update.timer iptv-recheck.timer; do systemctl disable --now "$u" 2>/dev/null || true; done
    rm -f /etc/systemd/system/iptv-*.service /etc/systemd/system/iptv-*.timer
    systemctl daemon-reload || true
  fi
  rm -f /etc/cron.d/iptv "$BIN" /etc/letsencrypt/renewal-hooks/deploy/iptv-reload-nginx.sh
  if [ -n "$OLD" ]; then
    rm -f "/etc/nginx/conf.d/iptv-$OLD.conf" "/etc/nginx/sites-enabled/iptv-$OLD.conf" "/etc/nginx/sites-available/iptv-$OLD.conf"
    nginx -t >/dev/null 2>&1 && { systemctl reload nginx 2>/dev/null || nginx -s reload || true; }
  fi
  if confirm "Удалить также данные ($INSTALL_DIR) и опубликованные файлы ($WWW_DIR)?" N; then
    rm -rf "$INSTALL_DIR" "$WWW_DIR"
  fi
  ok "Готово. Сертификат Let's Encrypt не удалялся (certbot delete --cert-name ...)."
  exit 0
fi

# ---------------------------- определение системы ----------------------------
detect_system() {
  local pretty="Linux" arch; arch="$(uname -m)"
  # os-release читаем в подоболочке: он определяет свою переменную VERSION
  if [ -r /etc/os-release ]; then pretty="$(. /etc/os-release; echo "${PRETTY_NAME:-${ID:-Linux}}")"; fi
  if   command -v apt-get >/dev/null 2>&1; then PM=apt
  elif command -v dnf     >/dev/null 2>&1; then PM=dnf
  elif command -v yum     >/dev/null 2>&1; then PM=yum
  else die "не найден apt/dnf/yum — поддерживаются Debian/Ubuntu и RHEL-семейство"; fi
  ok "Система: $pretty, архитектура: $arch, пакетный менеджер: $PM"
  case "$arch" in x86_64|aarch64|armv7l|armv6l|i686|riscv64|ppc64le|s390x) ;; *) warn "необычная архитектура $arch — программа на чистом Python, должно работать" ;; esac
}
APT_UPDATED=0
pkg_install() {
  case "$PM" in
    apt) if [ "$APT_UPDATED" = 0 ]; then DEBIAN_FRONTEND=noninteractive apt-get update -qq; APT_UPDATED=1; fi
         DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" ;;
    dnf) dnf install -y -q "$@" ;;
    yum) yum install -y -q "$@" ;;
  esac
}
py_ok() { command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)'; }

ensure_packages() {
  step "Проверка и установка зависимостей"
  if py_ok; then ok "Python: $(python3 -V 2>&1 || true)"; else
    pkg_install python3
    py_ok || die "нужен Python 3.8+; установите его вручную (python3 --version: $(python3 -V 2>&1 || echo нет))"
    ok "Python установлен: $(python3 -V 2>&1 || true)"
  fi
  if command -v git >/dev/null 2>&1; then ok "Git: $(git --version 2>&1 || true)"; else pkg_install git; ok "Git установлен"; fi
  if command -v nginx >/dev/null 2>&1; then ok "Nginx: $(nginx -v 2>&1 || true)"; else
    pkg_install nginx; ok "Nginx установлен"
  fi
  if has_systemd; then systemctl enable --now nginx >/dev/null 2>&1 || die "Nginx не запустился (занят порт 80? смотрите: journalctl -u nginx)"; 
  elif ! pgrep -x nginx >/dev/null 2>&1; then nginx || die "Nginx не запустился"; fi
  ok "Nginx запущен и включён в автозагрузку"
  if command -v certbot >/dev/null 2>&1; then ok "Certbot: $(certbot --version 2>&1 || true)"; else
    if pkg_install certbot; then ok "Certbot установлен"; else warn "certbot не установился — HTTPS настроить не получится (на RHEL нужен репозиторий EPEL)"; fi
  fi
  command -v ffprobe >/dev/null 2>&1 && ok "ffprobe найден — будет определять разрешение потоков" || \
    say "  · ffprobe не установлен (необязательно): разрешение берётся из HLS-манифестов. Для точности: apt install ffmpeg"
}

# ---------------------------- репозиторий и конфиги --------------------------
fetch_code() {
  step "Загрузка исходников ($REPO_URL, ветка $REPO_BRANCH)"
  mkdir -p "$INSTALL_DIR"
  if [ -d "$REPO_DIR/.git" ]; then
    git -C "$REPO_DIR" fetch --depth 1 origin "$REPO_BRANCH" -q && git -C "$REPO_DIR" reset --hard "origin/$REPO_BRANCH" -q
  else
    rm -rf "$REPO_DIR"
    git clone --depth 1 --branch "$REPO_BRANCH" -q "$REPO_URL" "$REPO_DIR"
  fi
  chmod +x "$REPO_DIR/iptv.py" "$REPO_DIR/iptv.sh" 2>/dev/null || true
  ok "Код обновлён: iptv $(python3 "$REPO_DIR/iptv.py" version | awk '{print $2}' || true)"
}

seed_config() {
  mkdir -p "$CONF_DIR" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$WWW_DIR"
  chmod 755 "$WWW_DIR"
  local f
  for f in iptv.conf sources.txt epg_sources.txt channels.conf rules.conf; do
    [ -e "$CONF_DIR/$f" ] || { cp "$REPO_DIR/config/$f" "$CONF_DIR/$f"; ok "Создан config/$f"; }
  done
  printf '#!/bin/sh\nexec python3 %s/iptv.py "$@"\n' "$REPO_DIR" > "$BIN"
  chmod 755 "$BIN"
  ok "Команда iptv установлена ($BIN)"
}

# ---------------------------- Nginx ------------------------------------------
NGX_FILE=""
nginx_target() {
  local nc=/etc/nginx/nginx.conf
  [ -f "$nc" ] || die "не найден $nc"
  if grep -Eq 'include[[:space:]]+/etc/nginx/conf\.d/\*\.conf' "$nc"; then
    NGX_FILE="/etc/nginx/conf.d/iptv-$DOMAIN.conf"; NGX_LINK=""
  elif [ -d /etc/nginx/sites-enabled ] && grep -Eq 'include[[:space:]]+/etc/nginx/sites-enabled/' "$nc"; then
    NGX_FILE="/etc/nginx/sites-available/iptv-$DOMAIN.conf"; NGX_LINK="/etc/nginx/sites-enabled/iptv-$DOMAIN.conf"
    mkdir -p /etc/nginx/sites-available
  else
    die "в $nc нет include для conf.d или sites-enabled; добавьте его или настройте Nginx вручную"
  fi
}

check_domain_conflict() {
  local re="${DOMAIN//./\\.}" files
  files="$(grep -rlE "server_name[^;]*[[:space:]]${re}[[:space:];]" /etc/nginx 2>/dev/null | grep -v "iptv-${DOMAIN}.conf" | grep -vE '\.(bak|old|dpkg-.*)$' || true)"
  if [ -n "$files" ]; then
    die "домен $DOMAIN уже обслуживается другим конфигом Nginx:
$files
Чужие настройки не трогаю — выберите другой поддомен."
  fi
}

app_locations() {
  cat <<'EOF'
    # --- Публикуемые файлы IPTV-агрегатора ---
    autoindex off;
    add_header Cache-Control "no-cache" always;
    add_header Access-Control-Allow-Origin "*" always;

    # Корень сайта отдаёт M3U напрямую (без редиректов и HTML)
    location = / { rewrite ^ /playlist.m3u last; }
    location = /playlist.m3u      { types { } default_type "audio/x-mpegurl; charset=utf-8"; }
    location = /playlist_full.m3u { types { } default_type "audio/x-mpegurl; charset=utf-8"; }
    location = /epg.xml.gz        { types { } default_type "application/gzip"; }
    location = /status            { types { } default_type "text/plain; charset=utf-8"; }
    location = /statistics        { types { } default_type "text/plain; charset=utf-8"; }
    location = /history           { types { } default_type "text/plain; charset=utf-8"; }
    location = /status.json       { types { } default_type "application/json; charset=utf-8"; }
    location / { return 404; }
EOF
}

gen_nginx() {  # gen_nginx http|https
  local mode="$1" l6_80="" l6_443=""
  [ -f /proc/net/if_inet6 ] && { l6_80="    listen [::]:80;"; l6_443="    listen [::]:443 ssl;"; }
  echo "# Создано iptv.sh $VERSION. Файл перезаписывается установщиком — правьте config/, а не его."
  if [ "$mode" = http ]; then
    cat <<EOF
server {
    listen 80;
$l6_80
    server_name $DOMAIN;
    root $WWW_DIR;

    location ^~ /.well-known/acme-challenge/ { root $WWW_DIR; default_type text/plain; }

$(app_locations)
}
EOF
  else
    cat <<EOF
server {
    listen 80;
$l6_80
    server_name $DOMAIN;
    root $WWW_DIR;

    location ^~ /.well-known/acme-challenge/ { root $WWW_DIR; default_type text/plain; }
    location / { return 301 https://\$host\$request_uri; }
}

server {
    listen 443 ssl;
$l6_443
    server_name $DOMAIN;
    root $WWW_DIR;

    ssl_certificate     /etc/letsencrypt/live/$DOMAIN/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$DOMAIN/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_cache shared:iptv_ssl:1m;
    ssl_session_timeout 1d;

$(app_locations)
}
EOF
  fi
}

nginx_apply() {  # nginx_apply http|https — пишет ТОЛЬКО свой файл; при ошибке откатывает
  local mode="$1" bak=""
  nginx_target
  [ -f "$NGX_FILE" ] && { bak="$(mktemp)"; cp -p "$NGX_FILE" "$bak"; }
  gen_nginx "$mode" > "$NGX_FILE"
  [ -n "${NGX_LINK:-}" ] && ln -sf "$NGX_FILE" "$NGX_LINK"
  if nginx -t >/dev/null 2>&1; then
    systemctl reload nginx 2>/dev/null || nginx -s reload
    [ -n "$bak" ] && rm -f "$bak"
    ok "Nginx: $NGX_FILE ($mode), конфигурация проверена и применена"
  else
    local out; out="$(nginx -t 2>&1 || true)"
    if [ -n "$bak" ]; then cp -p "$bak" "$NGX_FILE"; rm -f "$bak"; else rm -f "$NGX_FILE" "${NGX_LINK:-}"; fi
    die "nginx -t не прошёл, изменения отменены (другие сайты не затронуты):
$out"
  fi
}

# ---------------------------- DNS и HTTPS ------------------------------------
dns_matches() {
  local mine theirs
  mine="$(curl -4 -fsS -m 8 https://api.ipify.org 2>/dev/null || curl -4 -fsS -m 8 https://ifconfig.me 2>/dev/null || true)"
  theirs="$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk 'NR==1{print $1}' || true)"
  DNS_INFO="IP сервера: ${mine:-не определён}, A-запись $DOMAIN: ${theirs:-нет}"
  [ -n "$mine" ] && [ -n "$theirs" ] && [ "$mine" = "$theirs" ]
}

open_firewall() {
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow 80/tcp >/dev/null 2>&1 || true; ufw allow 443/tcp >/dev/null 2>&1 || true; ok "ufw: порты 80 и 443 открыты"
  fi
  if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --permanent --add-service=http --add-service=https >/dev/null 2>&1 && firewall-cmd --reload >/dev/null 2>&1 || true
    ok "firewalld: http/https разрешены"
  fi
}

setup_https() {  # возвращает 0, если HTTPS включён
  command -v certbot >/dev/null 2>&1 || { warn "certbot не установлен — HTTPS пропущен"; return 1; }
  step "HTTPS (Let's Encrypt)"
  if ! dns_matches; then
    warn "$DNS_INFO"
    warn "Домен не указывает на этот сервер. Настройте A-запись, затем выполните:  iptv https"
    return 1
  fi
  ok "$DNS_INFO"
  if certbot certonly --webroot -w "$WWW_DIR" -d "$DOMAIN" --non-interactive --agree-tos \
       --register-unsafely-without-email --keep-until-expiring >/tmp/iptv-certbot.log 2>&1; then
    ok "Сертификат получен"
  else
    warn "Не удалось получить сертификат (лог: /tmp/iptv-certbot.log). Повторить позже:  iptv https"
    tail -n 5 /tmp/iptv-certbot.log >&2 || true
    return 1
  fi
  mkdir -p /etc/letsencrypt/renewal-hooks/deploy
  printf '#!/bin/sh\nsystemctl reload nginx 2>/dev/null || nginx -s reload\n' > /etc/letsencrypt/renewal-hooks/deploy/iptv-reload-nginx.sh
  chmod 755 /etc/letsencrypt/renewal-hooks/deploy/iptv-reload-nginx.sh
  if has_systemd && systemctl list-unit-files 2>/dev/null | grep -q '^certbot.timer'; then
    systemctl enable --now certbot.timer >/dev/null 2>&1 || true
  elif [ ! -e /etc/cron.d/certbot ]; then
    printf '17 3 * * * root certbot renew -q\n' > /etc/cron.d/iptv-certbot
  fi
  nginx_apply https
  python3 "$REPO_DIR/iptv.py" config set scheme https --no-apply >/dev/null
  ok "HTTPS включён, автопродление настроено"
  return 0
}

# ---------------------------- режимы «только HTTPS» и «upgrade» --------------
if [ "$DO_UPGRADE" = 1 ]; then
  [ -d "$REPO_DIR/.git" ] || die "агрегатор не установлен — запустите установщик без --upgrade"
  make_backup
  detect_system; fetch_code
  python3 "$REPO_DIR/iptv.py" apply-timers
  ROLLBACK_ARMED=0
  say "Готово: код обновлён, конфиги и данные сохранены."; exit 0
fi
if [ "$HTTPS_MODE" = only ]; then
  [ -d "$REPO_DIR/.git" ] || die "агрегатор не установлен — запустите установщик"
  DOMAIN="$(cfg_get domain)"; [ -n "$DOMAIN" ] || die "в config/iptv.conf не задан domain"
  make_backup
  detect_system; ensure_packages
  nginx_apply http
  setup_https || die "HTTPS не настроен (см. сообщения выше)"
  ROLLBACK_ARMED=0
  say "Плейлист: https://$DOMAIN/"; exit 0
fi

# ============================================================================
# ОСНОВНАЯ УСТАНОВКА
# ============================================================================
clear 2>/dev/null || true
cat <<EOF
${B}IPTV-агрегатор $VERSION${N}
Автономный сбор, проверка и публикация плейлиста российских телеканалов:
  • собирает потоки из публичных источников и раскладывает по категориям;
  • проверяет, что видео реально идёт, оставляет лучшие ссылки;
  • подтягивает программу передач (EPG);
  • публикует M3U по постоянному адресу и обновляется сам по расписанию.
Установщик не трогает существующие сайты на этом сервере (Nginx: только свой файл конфигурации).

EOF
if [ "$HAVE_TTY" = 1 ] && [ "$ASSUME_YES" = 0 ]; then
  ask "Нажмите Enter, чтобы начать" "" >/dev/null
fi

OLD_DOMAIN="$(cfg_get domain)"; OLD_INTERVAL="$(cfg_get update_hours)"
[ -z "$DOMAIN" ] && DOMAIN="$OLD_DOMAIN"
[ -z "$INTERVAL" ] && INTERVAL="${OLD_INTERVAL:-24}"

if [ "$HAVE_TTY" = 1 ] && [ "$ASSUME_YES" = 0 ]; then
  while true; do
    DOMAIN="$(ask "Домен или поддомен для плейлиста (например, tv.example.com)" "$DOMAIN")"
    DOMAIN="$(printf '%s' "$DOMAIN" | tr 'A-Z' 'a-z' | sed -E 's#^[a-z]+://##; s#/.*$##; s/[[:space:]]//g')"
    valid_domain "$DOMAIN" && break
    warn "Некорректный домен «$DOMAIN». Пример: tv.example.com"; DOMAIN=""
  done
  while true; do
    INTERVAL="$(ask "Как часто обновлять плейлист, часов (24 = раз в сутки)" "$INTERVAL")"
    valid_interval "$INTERVAL" && break
    warn "Введите целое число часов от 1 до 720"
  done
fi
DOMAIN="$(printf '%s' "$DOMAIN" | tr 'A-Z' 'a-z')"
valid_domain "$DOMAIN" || die "не задан корректный домен. Без терминала: IPTV_DOMAIN=tv.example.com [IPTV_INTERVAL=24] bash iptv.sh"
valid_interval "$INTERVAL" || die "некорректный интервал: $INTERVAL"

cat <<EOF

${B}Итоговые настройки${N}
  Домен:       $DOMAIN
  Обновление:  каждые $INTERVAL ч (плюс лёгкая перепроверка каждые 4 ч)
  HTTPS:       $( [ "$HTTPS_MODE" = no ] && echo "отключён (--no-https)" || echo "автоматически (Let's Encrypt, без e-mail)" )
  Каталог:     $INSTALL_DIR, публикация: $WWW_DIR
EOF
confirm "Начать установку?" Y || die "установка отменена"
echo

step "Проверка системы"
make_backup
detect_system
ensure_packages
fetch_code
seed_config

step "Настройка"
python3 "$REPO_DIR/iptv.py" config set domain "$DOMAIN" --no-apply >/dev/null
python3 "$REPO_DIR/iptv.py" config set update_hours "$INTERVAL" --no-apply >/dev/null
python3 "$REPO_DIR/iptv.py" config set scheme http --no-apply >/dev/null
ok "Параметры записаны в $CONF_DIR/iptv.conf"

if [ -n "$OLD_DOMAIN" ] && [ "$OLD_DOMAIN" != "$DOMAIN" ]; then
  rm -f "/etc/nginx/conf.d/iptv-$OLD_DOMAIN.conf" "/etc/nginx/sites-enabled/iptv-$OLD_DOMAIN.conf" "/etc/nginx/sites-available/iptv-$OLD_DOMAIN.conf"
  ok "Удалён прежний конфиг Nginx для $OLD_DOMAIN"
fi

step "Nginx"
check_domain_conflict
if [ ! -s "$WWW_DIR/playlist.m3u" ]; then   # заглушка, чтобы адрес отвечал сразу
  printf '#EXTM3U\n' > "$WWW_DIR/playlist.m3u"
  printf 'Идёт первое обновление. Следите: iptv logs -f\n' > "$WWW_DIR/status"
  chmod 644 "$WWW_DIR/playlist.m3u" "$WWW_DIR/status"
fi
nginx_apply http
open_firewall

HTTPS_ON=0
if [ "$HTTPS_MODE" != no ]; then
  if setup_https; then HTTPS_ON=1; fi
fi

step "Расписание"
python3 "$REPO_DIR/iptv.py" apply-timers

step "Первое обновление"
if has_systemd; then
  systemctl start --no-block iptv-update.service || warn "не удалось запустить сервис; запустите вручную: iptv update"
  ok "Запущено в фоне (занимает несколько минут). Ход: iptv logs -f"
else
  nohup "$BIN" update >>"$INSTALL_DIR/logs/first-run.log" 2>&1 &
  ok "Запущено в фоне. Ход: iptv logs -f"
fi

ROLLBACK_ARMED=0     # установка завершена успешно — откат больше не нужен
SCHEME=http; [ "$HTTPS_ON" = 1 ] && SCHEME=https
URL="$SCHEME://$DOMAIN"
RESOLVE=(); [ "$HTTPS_ON" = 1 ] && RESOLVE=(--resolve "$DOMAIN:443:127.0.0.1")
CT="$(curl -sSI -m 8 ${RESOLVE[@]+"${RESOLVE[@]}"} "$URL/" 2>/dev/null | awk -F': ' 'tolower($1)=="content-type"{print $2}' | tr -d '\r' || true)"
[ -n "$CT" ] && ok "Проверка адреса: $URL/ отдаёт $CT"

cat <<EOF

${G}${B}Готово.${N} Добавьте в Televizo (и другие плееры) ссылку:

    ${B}$URL${N}

  $URL/playlist_full.m3u   — все резервные потоки (до 5 на канал)
  $URL/epg.xml.gz          — программа передач (уже прописана в плейлисте)
  $URL/status | /statistics | /history

Первое наполнение плейлиста — через несколько минут. Управление:
  iptv status | logs | update | check | restore | missing | sources | config | https | setup
EOF
[ "$HTTPS_ON" = 0 ] && [ "$HTTPS_MODE" != no ] && say "
${Y}HTTPS пока не включён${N} — после настройки DNS выполните:  iptv https"
exit 0
