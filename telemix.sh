#!/usr/bin/env bash
# ============================================================================
# telemix.sh — установщик и меню Telemix
#
# Установка одной командой:
#   curl -fsSL https://raw.githubusercontent.com/cryptonoise/telemix/main/telemix.sh | sudo bash
#
# Если Telemix уже стоит, скрипт это заметит и покажет меню:
# обновить, изменить настройки, служебные команды, откатиться (удалить всё, что он создал).
#
# Для автоматизации:  --domain D  --time ЧЧ:ММ  --mom yes|no  --yes  --no-https  --https
#                     --upgrade  --uninstall
# Без терминала можно задать TELEMIX_DOMAIN, TELEMIX_TIME, TELEMIX_MOM.
# ============================================================================
set -Eeuo pipefail

VERSION="0.26"
REPO_URL="${TELEMIX_REPO_URL:-https://github.com/cryptonoise/telemix.git}"
REPO_BRANCH="${TELEMIX_BRANCH:-main}"
RAW_SH_URL="${TELEMIX_RAW_URL:-https://raw.githubusercontent.com/cryptonoise/telemix/${REPO_BRANCH}/telemix.sh}"
INSTALL_DIR="/opt/telemix"
REPO_DIR="$INSTALL_DIR/repo"
CONF_DIR="$INSTALL_DIR/config"
WWW_DIR="/var/www/telemix"
BIN="/usr/local/bin/telemix"
MARK_DIR="/etc/telemix"
MARK="$MARK_DIR/installed.info"
BACKUP_ROOT="$INSTALL_DIR/backups"
KEEP_BACKUPS=3
LEGACY_DIR="/opt/iptv"          # прежнее название проекта — переезд на Telemix
MAIN_PID=$$
WORK_LOG="$(mktemp /tmp/telemix-step.XXXXXX)"
ROLLBACK_ARMED=0
CUR_BACKUP=""
SPIN_PID=""
PM=""
APT_UPDATED=0
STAGE_N=0

# ---------------------------- оформление вывода ------------------------------
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  TTY_OUT=1; C_H=$'\e[1;36m'; C_G=$'\e[32m'; C_Y=$'\e[33m'; C_R=$'\e[31m'; C_D=$'\e[2m'; C_B=$'\e[1m'; C_N=$'\e[0m'
else
  TTY_OUT=0; C_H=""; C_G=""; C_Y=""; C_R=""; C_D=""; C_B=""; C_N=""
fi
BRAILLE=(⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏)

line() { local n="$1" i; for ((i = 0; i < n; i++)); do printf '━'; done; }
banner() { printf '\n%s' "$C_H"; line 58; printf '\n  %s\n' "$1"; line 58; printf '%s\n' "$C_N"; }
stage()  { STAGE_N=$((STAGE_N + 1)); local pad=$((52 - ${#1})); [ "$pad" -lt 4 ] && pad=4
           printf '\n%s━━ %s. %s %s%s\n' "$C_H" "$STAGE_N" "$1" "$(line "$pad")" "$C_N"; }
ok()     { printf '  %s✔%s %s\n' "$C_G" "$C_N" "$*"; }
info()   { printf '  %s•%s %s\n' "$C_D" "$C_N" "$*"; }
warn()   { printf '  %s!%s %s\n' "$C_Y" "$C_N" "$*" >&2; }
bad()    { printf '  %s✘%s %s\n' "$C_R" "$C_N" "$*" >&2; }
die()    { bad "$*"; maybe_rollback; exit 1; }

# spin "Описание" команда аргументы… — выполняет команду, пока крутится брайль-анимация.
spin() {
  local msg="$1" i=0 rc=0; shift
  if [ "$TTY_OUT" = 0 ]; then
    info "$msg …"
    "$@" >"$WORK_LOG" 2>&1 && return 0 || { bad "$msg — ошибка"; tail -n 8 "$WORK_LOG" | sed 's/^/      /' >&2; return 1; }
  fi
  "$@" >"$WORK_LOG" 2>&1 &
  SPIN_PID=$!
  printf '\e[?25l'
  while kill -0 "$SPIN_PID" 2>/dev/null; do
    printf '\r\e[2K  %s%s%s %s' "$C_H" "${BRAILLE[i % 10]}" "$C_N" "$msg"
    i=$((i + 1)); sleep 0.1
  done
  wait "$SPIN_PID" || rc=$?
  SPIN_PID=""
  printf '\r\e[2K\e[?25h'
  if [ "$rc" -eq 0 ]; then ok "$msg"; return 0; fi
  bad "$msg — ошибка"; tail -n 8 "$WORK_LOG" | sed 's/^/      /' >&2
  return "$rc"
}

# ---------------------------- ошибки и автоматический откат ------------------
on_error() {
  [ "$BASHPID" = "$MAIN_PID" ] || return 0     # ERR наследуется подоболочками $(…)
  bad "Ошибка на строке $1 (команда: $2)"
  maybe_rollback; exit 1
}
on_signal() {
  [ -n "$SPIN_PID" ] && kill "$SPIN_PID" 2>/dev/null || true
  printf '\e[?25h\n'; warn "Прервано пользователем"; maybe_rollback; exit 130
}
cleanup() { printf '\e[?25h'; rm -f "$WORK_LOG"; }
trap 'on_error "$LINENO" "$BASH_COMMAND"' ERR
trap on_signal INT TERM
trap cleanup EXIT

# ---------------------------- аргументы --------------------------------------
DOMAIN="${TELEMIX_DOMAIN:-}"
UPD_TIME="${TELEMIX_TIME:-}"
MOM="${TELEMIX_MOM:-}"
ASSUME_YES=0
HTTPS_MODE="auto"       # auto | no | only
DO_UPGRADE=0
DO_UNINSTALL=0
DO_APPLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --domain)        DOMAIN="${2:-}"; shift ;;
    --time)          UPD_TIME="${2:-}"; shift ;;
    --mom)           MOM="${2:-}"; shift ;;
    --yes|-y)        ASSUME_YES=1 ;;
    --no-https)      HTTPS_MODE="no" ;;
    --https)         HTTPS_MODE="only" ;;
    --upgrade)       DO_UPGRADE=1 ;;
    --uninstall|--rollback) DO_UNINSTALL=1 ;;
    --apply-upgrade) DO_APPLY=1 ;;
    -h|--help)       sed -n '2,15p' "$0" 2>/dev/null || true; exit 0 ;;
    *) die "неизвестный параметр: $1" ;;
  esac
  shift
done
[ "${TELEMIX_YES:-0}" = 1 ] && ASSUME_YES=1

[ "$(id -u)" -eq 0 ] || die "запустите от root:  curl -fsSL https://raw.githubusercontent.com/cryptonoise/telemix/main/telemix.sh | sudo bash"

# ---------------------------- ввод с терминала -------------------------------
# При «curl | bash» stdin занят самим скриптом, поэтому вопросы читаем из /dev/tty.
HAVE_TTY=0
if [ -t 0 ]; then exec 3<&0; HAVE_TTY=1
elif ( : </dev/tty ) 2>/dev/null; then exec 3</dev/tty; HAVE_TTY=1; fi

ask() {  # ask "вопрос" "по умолчанию"
  local q="$1" d="${2:-}" a=""
  if [ "$HAVE_TTY" = 1 ]; then
    if [ -n "$d" ]; then printf '  %s?%s %s %s[%s]%s: ' "$C_Y" "$C_N" "$q" "$C_D" "$d" "$C_N" >&2
    else printf '  %s?%s %s: ' "$C_Y" "$C_N" "$q" >&2; fi
    IFS= read -r a <&3 || a=""
  fi
  printf '%s' "${a:-$d}"
}
# Вопросы да/нет: Enter или 1 — да, 0 — нет.
confirm() {  # confirm "вопрос"
  local a
  [ "$ASSUME_YES" = 1 ] && return 0
  [ "$HAVE_TTY" = 1 ] || return 0
  a="$(ask "$1 ${C_D}(Enter или 1 — да / 0 — нет)${C_N}" "")"
  case "$a" in ""|1|y|Y|д|Д|да) return 0 ;; *) return 1 ;; esac
}
# Удаление: Enter или 1 — да. Без терминала (или если ввод оборвался) ничего не удаляем, нужен --yes.
confirm_delete() {  # confirm_delete "вопрос"
  local a=""
  [ "$ASSUME_YES" = 1 ] && return 0
  [ "$HAVE_TTY" = 1 ] || return 1
  printf '  %s?%s %s %s(Enter или 1 — да / 0 — нет)%s: ' "$C_Y" "$C_N" "$1" "$C_D" "$C_N" >&2
  IFS= read -r a <&3 || return 1
  case "$a" in ""|1|y|Y|д|Д|да) return 0 ;; *) return 1 ;; esac
}

has_systemd() { [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; }
valid_domain() { [[ "$1" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,}$ ]]; }
norm_time() {  # 4:30 / 0430 / 04.30 -> 04:30 (ошибка, если это не время)
  [[ "$1" =~ ^([01]?[0-9]|2[0-3])[:.]?([0-5][0-9])$ ]] || return 1
  printf '%02d:%s' "$((10#${BASH_REMATCH[1]}))" "${BASH_REMATCH[2]}"
}
ver_gt() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n1)" = "$1" ]; }

cfg_get() {  # значение ключа из config/telemix.conf без комментария
  [ -f "$CONF_DIR/telemix.conf" ] || return 0
  { grep -E "^[[:space:]]*$1[[:space:]]*=" "$CONF_DIR/telemix.conf" | head -1 \
      | sed -E 's/^[^=]*=[[:space:]]*//; s/[[:space:]]+#.*$//; s/[[:space:]]+$//'; } || true
}
tx() { python3 "$REPO_DIR/telemix.py" "$@"; }   # служебные вызовы движка

# ---------------------------- метка установки --------------------------------
marker_get() { [ -f "$MARK" ] && { sed -n "s/^$1=//p" "$MARK" | head -1; } || true; }
marker_set() {
  mkdir -p "$MARK_DIR"; touch "$MARK"
  { grep -v "^$1=" "$MARK" || true; printf '%s=%s\n' "$1" "$2"; } > "$MARK.tmp" && mv "$MARK.tmp" "$MARK"
}
write_marker() {
  [ -n "$(marker_get INSTALLED_AT)" ] || marker_set INSTALLED_AT "$(date '+%Y-%m-%d %H:%M')"
  marker_set VERSION "$VERSION"
  marker_set UPDATED_AT "$(date '+%Y-%m-%d %H:%M')"
  marker_set DOMAIN "$DOMAIN"
  marker_set SCHEME "$(cfg_get scheme)"
  marker_set UPDATE_TIME "$(cfg_get update_time)"
  marker_set NGINX_FILE "${NGX_FILE:-$(marker_get NGINX_FILE)}"
  marker_set INSTALL_DIR "$INSTALL_DIR"
  marker_set WWW_DIR "$WWW_DIR"
}

INSTALLED=0; LEGACY=0; INST_VERSION=""; INST_DOMAIN=""; INST_SCHEME=""; INST_AT=""
detect_installed() {
  if [ -f "$MARK" ] || [ -d "$REPO_DIR/.git" ]; then
    INSTALLED=1
    INST_VERSION="$(marker_get VERSION)"
    [ -n "$INST_VERSION" ] || INST_VERSION="$({ tx _version 2>/dev/null | awk '{print $2}'; } || true)"
    INST_VERSION="${INST_VERSION:-неизвестна}"
    INST_DOMAIN="$(marker_get DOMAIN)"; [ -n "$INST_DOMAIN" ] || INST_DOMAIN="$(cfg_get domain)"
    INST_SCHEME="$(marker_get SCHEME)"; [ -n "$INST_SCHEME" ] || INST_SCHEME="$(cfg_get scheme)"
    INST_AT="$(marker_get INSTALLED_AT)"
  fi
  [ -d "$LEGACY_DIR/repo" ] && LEGACY=1
  return 0
}

remote_version() {
  case "$REPO_URL" in
    file://*) { grep -m1 '^VERSION=' "${REPO_URL#file://}/telemix.sh" 2>/dev/null | cut -d'"' -f2; } || true ;;
    *) { curl -fsS -m 6 "$RAW_SH_URL" 2>/dev/null | grep -m1 '^VERSION=' | cut -d'"' -f2; } || true ;;
  esac
}

# ---------------------------- снимок для автоматического отката --------------
# Перед обновлением/переустановкой сохраняем состояние. Если что-то пошло не так
# (ошибка, Ctrl+C) — всё возвращается как было. Данные и плейлист снимок не затрагивает.
make_backup() {
  [ "$INSTALLED" = 1 ] || return 0
  CUR_BACKUP="$BACKUP_ROOT/snapshot-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$CUR_BACKUP/nginx" "$CUR_BACKUP/system"
  tar -C "$INSTALL_DIR" -czf "$CUR_BACKUP/repo.tgz" repo
  [ -d "$CONF_DIR" ] && cp -a "$CONF_DIR" "$CUR_BACKUP/config"
  [ -d "$MARK_DIR" ] && cp -a "$MARK_DIR" "$CUR_BACKUP/marker"
  local f
  for f in /etc/nginx/conf.d/telemix-*.conf /etc/nginx/sites-available/telemix-*.conf; do
    [ -e "$f" ] && cp -a "$f" "$CUR_BACKUP/nginx/$(basename "$(dirname "$f")")__$(basename "$f")"
  done
  for f in /etc/nginx/sites-enabled/telemix-*.conf; do
    { [ -e "$f" ] || [ -L "$f" ]; } && basename "$f" >> "$CUR_BACKUP/nginx/enabled.list"
  done
  for f in /etc/systemd/system/telemix-*.service /etc/systemd/system/telemix-*.timer; do
    [ -e "$f" ] && cp -a "$f" "$CUR_BACKUP/system/"
  done
  [ -e /etc/cron.d/telemix ] && cp -a /etc/cron.d/telemix "$CUR_BACKUP/system/cron-telemix"
  [ -e "$BIN" ] && cp -a "$BIN" "$CUR_BACKUP/system/bin-telemix"
  ROLLBACK_ARMED=1
  ls -1d "$BACKUP_ROOT"/snapshot-* 2>/dev/null | sort | head -n -"$KEEP_BACKUPS" | while read -r old; do rm -rf "$old"; done
  return 0
}

restore_backup() {
  local b="$1" f n
  [ -d "$b" ] || return 1
  set +e; trap - ERR
  [ -f "$b/repo.tgz" ] && { rm -rf "$REPO_DIR"; tar -C "$INSTALL_DIR" -xzf "$b/repo.tgz"; }
  [ -d "$b/config" ] && { rm -rf "$CONF_DIR"; cp -a "$b/config" "$CONF_DIR"; }
  [ -d "$b/marker" ] && { rm -rf "$MARK_DIR"; cp -a "$b/marker" "$MARK_DIR"; }
  rm -f /etc/nginx/conf.d/telemix-*.conf /etc/nginx/sites-available/telemix-*.conf /etc/nginx/sites-enabled/telemix-*.conf
  for f in "$b"/nginx/*__*.conf; do
    [ -e "$f" ] || continue
    n="$(basename "$f")"; mkdir -p "/etc/nginx/${n%%__*}"; cp -a "$f" "/etc/nginx/${n%%__*}/${n#*__}"
  done
  if [ -f "$b/nginx/enabled.list" ]; then
    while read -r n; do [ -n "$n" ] && ln -sf "/etc/nginx/sites-available/$n" "/etc/nginx/sites-enabled/$n"; done < "$b/nginx/enabled.list"
  fi
  if nginx -t >/dev/null 2>&1; then systemctl reload nginx 2>/dev/null || nginx -s reload 2>/dev/null; fi
  rm -f /etc/systemd/system/telemix-*.service /etc/systemd/system/telemix-*.timer /etc/cron.d/telemix
  for f in "$b"/system/*; do
    [ -e "$f" ] || continue
    case "$(basename "$f")" in
      bin-telemix)  cp -a "$f" "$BIN" ;;
      cron-telemix) cp -a "$f" /etc/cron.d/telemix ;;
      telemix-*)    cp -a "$f" /etc/systemd/system/ ;;
    esac
  done
  if has_systemd; then
    systemctl daemon-reload
    for f in "$b"/system/telemix-*.timer; do [ -e "$f" ] && systemctl enable --now "$(basename "$f")" >/dev/null 2>&1; done
  fi
  set -e; trap 'on_error "$LINENO" "$BASH_COMMAND"' ERR
  return 0
}

maybe_rollback() {
  [ "$BASHPID" = "$MAIN_PID" ] || return 0
  [ "$ROLLBACK_ARMED" = 1 ] && [ -n "$CUR_BACKUP" ] || return 0
  ROLLBACK_ARMED=0
  printf '\n%s━━ Откат изменений %s\n' "$C_Y" "$C_N" >&2
  if restore_backup "$CUR_BACKUP"; then
    ok "Всё возвращено как было: код, настройки, Nginx и расписание. Плейлист и данные не тронуты." >&2
  else
    bad "Автоматический откат не удался. Копия состояния: $CUR_BACKUP" >&2
  fi
}

# ---------------------------- справка по командам ----------------------------
show_commands() {
  STAGE_N=0; stage "Служебные команды"
  printf '  %stelemix playlist-update%s   обновить каналы и программу передач прямо сейчас\n' "$C_B" "$C_N"
  printf '  %stelemix full-update%s       найти новые плейлисты и обновить свой\n' "$C_B" "$C_N"
  printf '  %stelemix status%s   состояние: когда было последнее обновление и когда будет следующее\n' "$C_B" "$C_N"
  printf '  %stelemix time%s     изменить время ежедневного обновления (по умолчанию 03:00)\n' "$C_B" "$C_N"
  printf '\n  Этот установщик (меню) можно открыть снова той же командой, которой вы ставили Telemix.\n'
}

# ---------------------------- система и пакеты -------------------------------
detect_system() {
  local pretty="Linux" arch; arch="$(uname -m)"
  # os-release читаем в подоболочке: он определяет свою переменную VERSION
  if [ -r /etc/os-release ]; then pretty="$(. /etc/os-release; echo "${PRETTY_NAME:-${ID:-Linux}}")"; fi
  if   command -v apt-get >/dev/null 2>&1; then PM=apt
  elif command -v dnf     >/dev/null 2>&1; then PM=dnf
  elif command -v yum     >/dev/null 2>&1; then PM=yum
  else die "не нашёл apt/dnf/yum — поддерживаются Debian/Ubuntu и семейство RHEL"; fi
  ok "Система: $pretty, $arch"
}
apt_update() { DEBIAN_FRONTEND=noninteractive apt-get update -qq; }
pkg_install() {
  case "$PM" in
    apt) DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" ;;
    dnf) dnf install -y -q "$@" ;;
    yum) yum install -y -q "$@" ;;
  esac
}
install_pkg() {  # install_pkg "Описание" пакеты…
  local msg="$1"; shift
  if [ "$PM" = apt ] && [ "$APT_UPDATED" = 0 ]; then spin "Обновляю список пакетов" apt_update && APT_UPDATED=1 || true; fi
  spin "$msg" pkg_install "$@"
}
py_ok() { command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)'; }

install_ffmpeg() {  # тихая зависимость: без неё Telemix работает, поэтому сбой установку не прерывает
  command -v ffprobe >/dev/null 2>&1 && return 0
  if [ "$PM" = apt ]; then install_pkg "Ставлю зависимости" --no-install-recommends ffmpeg 2>/dev/null || true
  else install_pkg "Ставлю зависимости" ffmpeg 2>/dev/null || install_pkg "Ставлю зависимости" ffmpeg-free 2>/dev/null || true; fi
}
install_ocr() {     # чтение надписей на заглушках; тоже необязательно
  command -v tesseract >/dev/null 2>&1 && grep -qx rus <<<"$(tesseract --list-langs 2>&1)" && return 0   # без русского языка заглушки не читаются
  if [ "$PM" = apt ]; then install_pkg "Ставлю зависимости" --no-install-recommends tesseract-ocr tesseract-ocr-rus 2>/dev/null || true
  else install_pkg "Ставлю зависимости" tesseract tesseract-langpack-rus 2>/dev/null || true; fi
}
ensure_packages() {
  if py_ok; then ok "Python: $(python3 -V 2>&1 || true)"
  else install_pkg "Ставлю Python 3" python3 || die "не удалось поставить Python 3"
       py_ok || die "нужен Python 3.8 или новее"; fi
  if command -v git >/dev/null 2>&1; then ok "Git: $(git --version 2>&1 | awk '{print $3}' || true)"
  else install_pkg "Ставлю Git" git || die "не удалось поставить Git"; fi
  if command -v nginx >/dev/null 2>&1; then ok "Nginx: $(nginx -v 2>&1 | sed 's/.*\///' || true)"
  else install_pkg "Ставлю Nginx" nginx || die "не удалось поставить Nginx"; fi
  if has_systemd; then
    systemctl enable --now nginx >/dev/null 2>&1 || die "Nginx не запустился (порт 80 занят? смотрите: journalctl -u nginx)"
  elif ! pgrep -x nginx >/dev/null 2>&1; then nginx || die "Nginx не запустился"; fi
  ok "Nginx запущен и включён в автозагрузку"
  if command -v certbot >/dev/null 2>&1; then ok "Certbot: $({ certbot --version 2>&1 | grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' | head -1; } || true)"
  else install_pkg "Ставлю Certbot (для HTTPS)" certbot || warn "certbot не поставился — HTTPS настроить не получится (на RHEL нужен EPEL)"; fi
  install_ffmpeg
  install_ocr
}

# ---------------------------- код и настройки --------------------------------
git_fetch() {
  mkdir -p "$INSTALL_DIR"
  if [ -d "$REPO_DIR/.git" ]; then
    git -C "$REPO_DIR" remote set-url origin "$REPO_URL"
    git -C "$REPO_DIR" fetch --depth 1 origin "$REPO_BRANCH" -q && git -C "$REPO_DIR" reset --hard "origin/$REPO_BRANCH" -q
  else
    rm -rf "$REPO_DIR"; git clone --depth 1 --branch "$REPO_BRANCH" -q "$REPO_URL" "$REPO_DIR"
  fi
}
fetch_code() {
  spin "Скачиваю Telemix с GitHub" git_fetch || die "не удалось скачать код ($REPO_URL)"
  chmod +x "$REPO_DIR/telemix.py" "$REPO_DIR/telemix.sh" 2>/dev/null || true
  ok "Версия кода: $(tx _version | awk '{print $2}')"
}

# Файлы настроек: ваши правки не затираются. Если вы файл не меняли — он обновляется на новую версию;
# если меняли — новая версия кладётся рядом с суффиксом .new.
merge_config() {  # merge_config [файл со старыми md5 стандартных настроек]
  local oldmd5="${1:-}" f cur new
  mkdir -p "$CONF_DIR" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$WWW_DIR"; chmod 755 "$WWW_DIR"
  [ -e "$CONF_DIR/telemix.conf" ] || { cp "$REPO_DIR/config/telemix.conf" "$CONF_DIR/telemix.conf"; ok "Создан config/telemix.conf"; }
  local moved; moved="$(tx _migrate-sources)"
  [ -z "$moved" ] || ok "Списки объединены в config/sources.conf (ваших ссылок перенесено: $moved; прежние файлы — *.bak)"
  for f in sources.conf channels.conf rules.conf categories.conf mama.conf; do
    cur="$CONF_DIR/$f"; new="$REPO_DIR/config/$f"
    [ "$f" = sources.conf ] && [ -n "$moved" ] && continue   # только что собран при переезде
    if [ ! -e "$cur" ]; then cp "$new" "$cur"; ok "Создан config/$f"
    elif cmp -s "$cur" "$new"; then :
    elif [ -n "$oldmd5" ] && grep -q "^$(md5sum < "$cur" | cut -d' ' -f1)  $f$" "$oldmd5" 2>/dev/null; then
      cp "$new" "$cur"; ok "config/$f обновлён (вы его не меняли)"
    else cp "$new" "$cur.new"; warn "config/$f изменён вами — новая версия лежит рядом: $f.new"; fi
  done
}
write_wrapper() {
  printf '#!/bin/sh\nexec python3 %s/telemix.py "$@"\n' "$REPO_DIR" > "$BIN"; chmod 755 "$BIN"
  ok "Команда telemix готова"
}

# ---------------------------- Nginx ------------------------------------------
NGX_FILE=""; NGX_LINK=""
nginx_target() {
  local nc=/etc/nginx/nginx.conf
  [ -f "$nc" ] || die "не найден $nc"
  if grep -Eq 'include[[:space:]]+/etc/nginx/conf\.d/\*\.conf' "$nc"; then
    NGX_FILE="/etc/nginx/conf.d/telemix-$DOMAIN.conf"; NGX_LINK=""
  elif [ -d /etc/nginx/sites-enabled ] && grep -Eq 'include[[:space:]]+/etc/nginx/sites-enabled/' "$nc"; then
    NGX_FILE="/etc/nginx/sites-available/telemix-$DOMAIN.conf"; NGX_LINK="/etc/nginx/sites-enabled/telemix-$DOMAIN.conf"
    mkdir -p /etc/nginx/sites-available
  else die "в $nc нет include для conf.d или sites-enabled — добавьте его или настройте Nginx вручную"; fi
}
check_domain_conflict() {
  local re="${DOMAIN//./\\.}" files
  files="$({ grep -rlE "server_name[^;]*[[:space:]]${re}[[:space:];]" /etc/nginx 2>/dev/null | grep -v "telemix-${DOMAIN}.conf" | grep -vE '\.(bak|old|dpkg-.*)$'; } || true)"
  [ -z "$files" ] || die "домен $DOMAIN уже используется другим конфигом Nginx:
$files
    Чужие настройки я не трогаю — выберите другой поддомен."
}

app_locations() {
  local guard='if ($telemix_bot) { return 403; }'
  cat <<EOF
    # --- Публикуемые файлы Telemix (поисковикам и ботам не отдаются и не индексируются) ---
    autoindex off;
    add_header X-Robots-Tag "noindex, nofollow, noarchive, nosnippet, noimageindex" always;
    add_header Cache-Control "no-cache" always;

    location = /robots.txt { types { } default_type "text/plain; charset=utf-8"; return 200 "User-agent: *\nDisallow: /\n"; }
    # Корень сайта отдаёт M3U напрямую (без редиректов и HTML-страницы)
    location = /                  { $guard rewrite ^ /playlist.m3u last; }
    location = /playlist.m3u      { $guard types { } default_type "audio/x-mpegurl; charset=utf-8"; }
    location = /playlist_full.m3u { $guard types { } default_type "audio/x-mpegurl; charset=utf-8"; }
    location = /epg.xml.gz        { $guard types { } default_type "application/gzip"; }
    location = /status            { $guard types { } default_type "text/plain; charset=utf-8"; }
    location = /statistics        { $guard types { } default_type "text/plain; charset=utf-8"; }
    location = /history           { $guard types { } default_type "text/plain; charset=utf-8"; }
    location = /status.json       { $guard types { } default_type "application/json; charset=utf-8"; }
    location / { return 404; }
EOF
}
gen_nginx() {  # gen_nginx http|https
  local mode="$1" l6_80="" l6_443=""
  [ -f /proc/net/if_inet6 ] && { l6_80="    listen [::]:80;"; l6_443="    listen [::]:443 ssl;"; }
  echo "# Создано Telemix $VERSION. Файл пересоздаётся установщиком — свои настройки держите в $CONF_DIR."
  cat <<EOF
map \$http_user_agent \$telemix_bot {
    default 0;
    "~*(bot|crawl|spider|slurp|yandex|baidu|sogou|semrush|ahrefs|mj12|ia_archiver|facebookexternalhit|bytespider)" 1;
}

EOF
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
    add_header X-Robots-Tag "noindex, nofollow" always;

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
    ssl_session_cache shared:telemix_ssl:1m;
    ssl_session_timeout 1d;

$(app_locations)
}
EOF
  fi
}
nginx_apply() {  # nginx_apply http|https — пишет ТОЛЬКО свой файл; при ошибке возвращает как было
  local mode="$1" bak="" out=""
  nginx_target
  [ -f "$NGX_FILE" ] && { bak="$(mktemp)"; cp -p "$NGX_FILE" "$bak"; }
  gen_nginx "$mode" > "$NGX_FILE"
  [ -n "$NGX_LINK" ] && ln -sf "$NGX_FILE" "$NGX_LINK"
  if nginx -t >/dev/null 2>&1; then
    systemctl reload nginx 2>/dev/null || nginx -s reload 2>/dev/null
    [ -n "$bak" ] && rm -f "$bak"
    ok "Nginx настроен ($mode): $NGX_FILE"
  else
    out="$(nginx -t 2>&1 || true)"
    if [ -n "$bak" ]; then cp -p "$bak" "$NGX_FILE"; rm -f "$bak"; else rm -f "$NGX_FILE" "$NGX_LINK"; fi
    die "nginx -t не прошёл, изменения отменены (другие сайты не затронуты):
$out"
  fi
}

# ---------------------------- DNS, файервол, HTTPS ---------------------------
DNS_INFO=""
dns_matches() {
  local mine theirs
  mine="$({ curl -4 -fsS -m 8 https://api.ipify.org 2>/dev/null || curl -4 -fsS -m 8 https://ifconfig.me 2>/dev/null; } || true)"
  theirs="$({ getent ahostsv4 "$DOMAIN" 2>/dev/null | awk 'NR==1{print $1}'; } || true)"
  DNS_INFO="IP сервера: ${mine:-не определён}; A-запись $DOMAIN: ${theirs:-нет}"
  [ -n "$mine" ] && [ -n "$theirs" ] && [ "$mine" = "$theirs" ]
}
open_firewall() {
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    ufw allow 80/tcp >/dev/null 2>&1 || true; ufw allow 443/tcp >/dev/null 2>&1 || true; ok "ufw: порты 80 и 443 открыты"
  fi
  if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    { firewall-cmd --permanent --add-service=http --add-service=https && firewall-cmd --reload; } >/dev/null 2>&1 || true
    ok "firewalld: http и https разрешены"
  fi
}
run_certbot() {
  certbot certonly --webroot -w "$WWW_DIR" -d "$DOMAIN" --non-interactive --agree-tos \
    --register-unsafely-without-email --keep-until-expiring
}
setup_https() {  # 0 — HTTPS включён
  command -v certbot >/dev/null 2>&1 || { warn "certbot не установлен — HTTPS пропущен"; return 1; }
  if ! dns_matches; then
    warn "$DNS_INFO"
    warn "Домен пока не указывает на этот сервер. Настройте A-запись и запустите установщик снова — пункт «Изменить настройки»."
    return 1
  fi
  ok "$DNS_INFO"
  if ! spin "Получаю сертификат Let's Encrypt" run_certbot; then
    warn "Сертификат получить не удалось. Повторить можно позже через меню установщика."
    return 1
  fi
  marker_set CERT 1
  mkdir -p /etc/letsencrypt/renewal-hooks/deploy
  printf '#!/bin/sh\nsystemctl reload nginx 2>/dev/null || nginx -s reload\n' > /etc/letsencrypt/renewal-hooks/deploy/telemix-reload-nginx.sh
  chmod 755 /etc/letsencrypt/renewal-hooks/deploy/telemix-reload-nginx.sh
  # продление должно идти через наш каталог (важно при переезде со старой установки)
  [ -f "/etc/letsencrypt/renewal/$DOMAIN.conf" ] && sed -i "s#/var/www/iptv#$WWW_DIR#g" "/etc/letsencrypt/renewal/$DOMAIN.conf"
  if has_systemd && systemctl list-unit-files 2>/dev/null | grep -q '^certbot.timer'; then
    systemctl enable --now certbot.timer >/dev/null 2>&1 || true
  elif [ ! -e /etc/cron.d/certbot ]; then
    printf '17 3 * * * root certbot renew -q\n' > /etc/cron.d/telemix-certbot; marker_set CERT_CRON 1
  fi
  nginx_apply https
  tx _set scheme https
  ok "HTTPS включён, автопродление сертификата настроено"
  return 0
}

# ---------------------------- сборка плейлиста -------------------------------
PLAYLIST_OK=0
playlist_ready() { grep -q '^#EXTINF' "$WWW_DIR/playlist.m3u" 2>/dev/null; }
build_playlist() {  # идёт на переднем плане: этапы и анимацию показывает сам telemix
  stage "Сборка плейлиста"
  info "Обычно это занимает несколько десятков минут. Не закрывайте окно."
  # </dev/null обязательно: при «curl | bash» в stdin лежит сам скрипт
  if "$BIN" playlist-update </dev/null && playlist_ready; then PLAYLIST_OK=1
  else warn "Плейлист собрать не удалось. Причина выше и в telemix status. Повторить: telemix playlist-update"; fi
  printf '\e[?25h'          # вернуть курсор, если обновление оборвалось посреди анимации
}

final_screen() {  # final_screen URL
  local c="$C_G" title="Готово! Плейлист собран. Добавьте эту ссылку в плеер:"
  [ "$PLAYLIST_OK" = 1 ] || { c="$C_Y"; title="Telemix установлен, но плейлист пока пуст. Ссылка для плеера:"; }
  printf '\n%s' "$c"; line 58; printf '\n  %s\n\n      %s%s%s%s\n' "$title" "$C_B" "$1" "$C_N" "$c"; line 58
  printf '%s\n' "$C_N"
  [ "$PLAYLIST_OK" = 1 ] && info "Каналов в плейлисте: $(grep -c '^#EXTINF' "$WWW_DIR/playlist.m3u")"
  printf '    %stelemix status%s   состояние и время следующего обновления\n' "$C_B" "$C_N"
  printf '    %stelemix playlist-update%s   обновить прямо сейчас\n' "$C_B" "$C_N"
  printf '    %stelemix full-update%s       найти новые и обновить\n' "$C_B" "$C_N"
  printf '    %stelemix time%s     поменять время обновления (сейчас %s)\n' "$C_B" "$C_N" "$(cfg_get update_time)"
  printf '  Чтобы открыть это меню снова — запустите установку той же командой.\n\n'
}

# ---------------------------- переезд со старой установки (iptv) -------------
remove_legacy() {
  set +e; trap - ERR
  if has_systemd; then
    for u in iptv-update.timer iptv-recheck.timer; do systemctl disable --now "$u" >/dev/null 2>&1; done
    rm -f /etc/systemd/system/iptv-*.service /etc/systemd/system/iptv-*.timer; systemctl daemon-reload
  fi
  rm -f /etc/cron.d/iptv /etc/cron.d/iptv-certbot /usr/local/bin/iptv /etc/letsencrypt/renewal-hooks/deploy/iptv-reload-nginx.sh
  rm -f /etc/nginx/conf.d/iptv-*.conf /etc/nginx/sites-enabled/iptv-*.conf /etc/nginx/sites-available/iptv-*.conf
  nginx -t >/dev/null 2>&1 && { systemctl reload nginx 2>/dev/null || nginx -s reload 2>/dev/null; }
  rm -rf "$LEGACY_DIR" /var/www/iptv /etc/iptv
  set -e; trap 'on_error "$LINENO" "$BASH_COMMAND"' ERR
}
legacy_migration() {
  STAGE_N=0
  banner "Telemix $VERSION"
  stage "Найдена прежняя установка"
  info "Проект раньше назывался иначе (команда iptv, папка $LEGACY_DIR)."
  info "Её нужно убрать перед установкой Telemix. Сертификат и пакеты остаются."
  local old_dom
  old_dom="$({ sed -n 's/^domain[[:space:]]*=[[:space:]]*\([^[:space:]#]*\).*/\1/p' "$LEGACY_DIR/config/iptv.conf" 2>/dev/null | head -1; } || true)"
  [ -z "$DOMAIN" ] && DOMAIN="$old_dom"
  confirm "Убрать прежнюю установку и поставить Telemix?" || { info "Ничего не менял."; exit 0; }
  spin "Удаляю прежнюю установку" remove_legacy || true
}

# ---------------------------- удаление («Откатиться») ------------------------
do_uninstall() {
  STAGE_N=0
  banner "Telemix — откат: удалить всё, что создал установщик"
  local dom cert hook_cron
  dom="$(marker_get DOMAIN)"; [ -n "$dom" ] || dom="$(cfg_get domain)"
  cert="$(marker_get CERT)"
  [ -n "$cert" ] || { [ -f /etc/letsencrypt/renewal-hooks/deploy/telemix-reload-nginx.sh ] && cert=1; } || true
  hook_cron="$(marker_get CERT_CRON)"
  stage "Что будет удалено"
  info "Расписание обновлений (systemd-таймер или cron)"
  info "Конфиг Nginx: telemix-*.conf${dom:+ (домен $dom)}"
  [ "$cert" = 1 ] && [ -n "$dom" ] && info "Сертификат Let's Encrypt для $dom и задача его продления"
  info "Команда telemix ($BIN)"
  info "Папка $INSTALL_DIR: код, ваши настройки, данные, логи, снимки"
  info "Папка $WWW_DIR: опубликованные файлы"
  info "Метка установки $MARK_DIR"
  printf '\n  %sНе удаляется:%s программы и зависимости (python3, git, nginx, certbot, ffmpeg), правила файервола, чужие сайты Nginx.\n\n' "$C_B" "$C_N"
  confirm_delete "Откатиться и удалить всё перечисленное?" || { info "Ничего не удалено."; exit 0; }
  stage "Удаление"
  set +e; trap - ERR
  if has_systemd; then
    systemctl disable --now telemix-update.timer >/dev/null 2>&1
    rm -f /etc/systemd/system/telemix-*.service /etc/systemd/system/telemix-*.timer; systemctl daemon-reload
  fi
  rm -f /etc/cron.d/telemix; ok "Расписание удалено"
  rm -f /etc/nginx/conf.d/telemix-*.conf /etc/nginx/sites-enabled/telemix-*.conf /etc/nginx/sites-available/telemix-*.conf
  if command -v nginx >/dev/null 2>&1; then
    if nginx -t >/dev/null 2>&1; then systemctl reload nginx 2>/dev/null || nginx -s reload 2>/dev/null; ok "Конфиг Nginx удалён, Nginx перезагружен"
    else warn "после удаления конфига nginx -t выдаёт ошибку — проверьте остальные сайты вручную"; fi
  fi
  if [ "$cert" = 1 ] && [ -n "$dom" ] && command -v certbot >/dev/null 2>&1 && [ -d "/etc/letsencrypt/live/$dom" ]; then
    spin "Удаляю сертификат $dom" certbot delete --cert-name "$dom" --non-interactive
  fi
  rm -f /etc/letsencrypt/renewal-hooks/deploy/telemix-reload-nginx.sh
  [ "$hook_cron" = 1 ] && rm -f /etc/cron.d/telemix-certbot
  rm -f "$BIN"; ok "Команда telemix удалена"
  rm -rf "$INSTALL_DIR" "$WWW_DIR" "$MARK_DIR"; ok "Папки и метка установки удалены"
  set -e; trap 'on_error "$LINENO" "$BASH_COMMAND"' ERR
  printf '\n%s' "$C_G"; line 58; printf '\n  Готово. Telemix полностью удалён с этого сервера.\n'; line 58; printf '%s\n\n' "$C_N"
}

# ---------------------------- установка / смена настроек ---------------------
ask_params() {
  stage "Параметры"
  local d t tt mom_def
  d="${DOMAIN:-$INST_DOMAIN}"; t="${UPD_TIME:-$(cfg_get update_time)}"; t="${t:-03:00}"
  if [ "$HAVE_TTY" = 1 ] && [ "$ASSUME_YES" = 0 ]; then
    while true; do
      d="$(ask "Домен или поддомен для плейлиста (например, tv.example.com)" "$d")"
      d="$(printf '%s' "$d" | tr 'A-Z' 'a-z' | sed -E 's#^[a-z]+://##; s#/.*$##; s/[[:space:]]//g')"
      valid_domain "$d" && break
      bad "«$d» не похоже на домен. Пример: tv.example.com"; d=""
    done
    while true; do
      tt="$(ask "Во сколько обновлять (раз в 3 дня, ЧЧ:ММ, время сервера)" "$t")"
      if t="$(norm_time "$tt")"; then break; fi
      bad "Введите время в формате ЧЧ:ММ, например 03:00"; t="03:00"
    done
    if [ -z "$MOM" ]; then
      printf '\n  Категория «!Для мамы ❤» — подборка любимых каналов (Мир, Звезда, Мелодрамы, Первый канал и др.).\n'
      printf '  Они остаются и в своих категориях; «!» в названии ставит её на первое место в списке.\n'
      if confirm "Создать категорию «Для мамы»?"; then MOM=yes; else MOM=no; fi
    fi
  fi
  DOMAIN="$(printf '%s' "$d" | tr 'A-Z' 'a-z')"
  valid_domain "$DOMAIN" || die "не задан корректный домен. Без терминала: TELEMIX_DOMAIN=tv.example.com bash telemix.sh --yes"
  UPD_TIME="$(norm_time "$t")" || die "некорректное время: $t"
  mom_def="$(cfg_get mom_category)"; MOM="${MOM:-${mom_def:-yes}}"
  case "$MOM" in yes|no) ;; 1|y|да) MOM=yes ;; *) MOM=no ;; esac
  printf '\n'
  info "Домен:        $DOMAIN"
  info "Обновление:   раз в 3 дня в $UPD_TIME (время сервера)"
  info "Для мамы:     $( [ "$MOM" = yes ] && echo "создать категорию" || echo "не создавать" )"
  info "HTTPS:        $( [ "$HTTPS_MODE" = no ] && echo "отключён" || echo "автоматически, Let's Encrypt (без e-mail)" )"
  info "Папки:        $INSTALL_DIR, публикация $WWW_DIR"
  printf '\n'
  confirm "Всё верно, начинаем?" || { info "Отменено."; exit 0; }
}

do_setup() {
  STAGE_N=0
  banner "Telemix $VERSION — $( [ "$INSTALLED" = 1 ] && echo "настройка" || echo "установка" )"
  printf '\n  Сам собирает плейлист RU-каналов с программой передач и обновляет его раз в 3 дня.\n'
  printf '  Другие сайты на сервере не затрагиваются: Nginx — только свой файл конфигурации.\n'
  if [ "$HAVE_TTY" = 1 ] && [ "$ASSUME_YES" = 0 ] && [ "$INSTALLED" = 0 ]; then ask "Нажмите Enter, чтобы начать" "" >/dev/null; fi
  ask_params
  make_backup

  stage "Система и зависимости"
  detect_system; ensure_packages

  stage "Загрузка Telemix"
  fetch_code; merge_config; write_wrapper
  tx _set domain "$DOMAIN"; tx _set update_time "$UPD_TIME"; tx _set scheme http; tx _set mom_category "$MOM"
  tx _migrate >/dev/null
  ok "Настройки записаны: $CONF_DIR/telemix.conf"

  stage "Nginx"
  local old_dom; old_dom="$(marker_get DOMAIN)"
  if [ -n "$old_dom" ] && [ "$old_dom" != "$DOMAIN" ]; then
    rm -f "/etc/nginx/conf.d/telemix-$old_dom.conf" "/etc/nginx/sites-enabled/telemix-$old_dom.conf" "/etc/nginx/sites-available/telemix-$old_dom.conf"
    info "Удалён конфиг для прежнего домена $old_dom"
  fi
  check_domain_conflict
  if [ ! -s "$WWW_DIR/playlist.m3u" ]; then   # заглушка, чтобы адрес отвечал сразу
    printf '#EXTM3U\n' > "$WWW_DIR/playlist.m3u"; printf 'Идёт первое обновление. Смотрите: telemix status\n' > "$WWW_DIR/status"
    chmod 644 "$WWW_DIR/playlist.m3u" "$WWW_DIR/status"
  fi
  nginx_apply http
  open_firewall

  local https_on=0
  if [ "$HTTPS_MODE" != no ]; then
    stage "HTTPS"
    if setup_https; then https_on=1; fi
  fi

  stage "Расписание"
  ok "Расписание: $(tx _apply-timers)"
  write_marker
  ROLLBACK_ARMED=0      # установка завершена: сбой или Ctrl+C при сборке плейлиста её не откатывают
  build_playlist

  local scheme=http; [ "$https_on" = 1 ] && scheme=https
  final_screen "$scheme://$DOMAIN"
  if [ "$https_on" = 0 ] && [ "$HTTPS_MODE" != no ]; then
    warn "HTTPS пока не включён. Когда домен начнёт указывать на этот сервер — запустите установщик снова и выберите «Изменить настройки»."
  fi
}

# ---------------------------- обновление -------------------------------------
do_upgrade() {
  STAGE_N=0
  banner "Telemix — обновление"
  make_backup
  stage "Загрузка новой версии"
  local old_md5="$INSTALL_DIR/.old-defaults.md5" f
  : > "$old_md5"
  for f in sources.conf channels.conf rules.conf categories.conf mama.conf; do
    [ -f "$REPO_DIR/config/$f" ] && printf '%s  %s\n' "$(md5sum < "$REPO_DIR/config/$f" | cut -d' ' -f1)" "$f" >> "$old_md5"
  done
  fetch_code
  export TELEMIX_SNAPSHOT="$CUR_BACKUP" TELEMIX_YES="$ASSUME_YES" TELEMIX_STAGE_N="$STAGE_N"
  exec bash "$REPO_DIR/telemix.sh" --apply-upgrade
}
apply_upgrade() {   # выполняется уже новой версией скрипта
  STAGE_N="${TELEMIX_STAGE_N:-1}"
  if [ -n "${TELEMIX_SNAPSHOT:-}" ]; then CUR_BACKUP="$TELEMIX_SNAPSHOT"; ROLLBACK_ARMED=1; fi
  DOMAIN="$(cfg_get domain)"; [ -n "$DOMAIN" ] || DOMAIN="$(marker_get DOMAIN)"
  [ -n "$DOMAIN" ] || die "не удалось определить домен установки"
  stage "Применяю обновление"
  detect_system; ensure_packages
  merge_config "$INSTALL_DIR/.old-defaults.md5"
  rm -f "$INSTALL_DIR/.old-defaults.md5"
  if [ -n "$(tx _migrate)" ]; then ok "Лимиты подняты: до 5000 каналов в плейлисте"; fi
  write_wrapper
  local mode=http
  [ "$(cfg_get scheme)" = https ] && [ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ] && mode=https
  check_domain_conflict
  nginx_apply "$mode"
  ok "Расписание: $(tx _apply-timers)"
  write_marker
  ROLLBACK_ARMED=0
  if ! playlist_ready; then build_playlist; fi
  printf '\n%s' "$C_G"; line 58; printf '\n  Telemix обновлён до версии %s. Настройки и данные сохранены.\n' "$VERSION"; line 58; printf '%s\n' "$C_N"
  info "Чтобы применить новые правила отбора к плейлисту: пункт «Обновить плейлист» или telemix playlist-update"
}

# ---------------------------- обновление плейлиста из меню -------------------
update_playlist() {  # то же, что telemix playlist-update: этапы, анимацию и время показывает сам telemix
  [ -x "$BIN" ] || { warn "Команда telemix не найдена — выберите «Обновить Telemix»"; return 0; }
  "$BIN" playlist-update </dev/null || warn "Обновление не удалось. Подробности: telemix status"
  printf '\e[?25h'          # вернуть курсор, если обновление оборвалось посреди анимации
}

# ---------------------------- поиск новых источников -------------------------
# Только ручной запуск из меню уже установленного Telemix; при установке не выполняется.
update_sources() {   # свежие списки из репозитория; прежние файлы сохраняются рядом как .bak
  local files="sources.conf" f tmp
  [ "$(cfg_get mom_category)" = no ] || files="$files mama.conf"
  spin "Скачиваю списки с GitHub" git -C "$REPO_DIR" fetch --depth 1 -q origin "$REPO_BRANCH" || return 0
  for f in $files; do
    tmp="$(mktemp)"
    if ! git -C "$REPO_DIR" show "FETCH_HEAD:config/$f" > "$tmp" 2>/dev/null; then rm -f "$tmp"; warn "в репозитории нет config/$f"; continue; fi
    if cmp -s "$tmp" "$CONF_DIR/$f"; then info "$f — без изменений"
    else
      [ -f "$CONF_DIR/$f" ] && cp "$CONF_DIR/$f" "$CONF_DIR/$f.bak"
      cp "$tmp" "$CONF_DIR/$f"; ok "$f обновлён (прежний — $f.bak)"
    fi
    rm -f "$tmp"
  done
  info "Изменения подхватит ближайшее обновление плейлиста (пункт «Обновить плейлист» или по расписанию)."
}

find_sources() {
  [ -f "$REPO_DIR/telemix.py" ] && grep -q '_find-sources' "$REPO_DIR/telemix.py" || {
    warn "в установленной версии поиска ещё нет — сначала обновите программу "; return 0; }
  trap : INT        # Ctrl+C останавливает только поиск, а не меню
  if [ "$HAVE_TTY" = 1 ]; then tx _find-sources <&3 || warn "поиск завершился с ошибкой"
  else tx _find-sources || warn "поиск завершился с ошибкой"; fi
  trap on_signal INT
}

# ---------------------------- меню повторного запуска ------------------------
show_menu() {
  local remote newest="$VERSION" upd=0 choice last
  remote="$(remote_version)"
  [ -n "$remote" ] && ver_gt "$remote" "$newest" && newest="$remote"
  if [ "$INST_VERSION" = "неизвестна" ]; then upd=1
  elif ver_gt "$newest" "$INST_VERSION"; then upd=1; fi
  while true; do
    STAGE_N=0
    banner "Telemix уже установлен на этом сервере"
    printf '\n  Установлено:  %s%s%s' "$C_B" "$INST_VERSION" "$C_N"
    [ -n "$INST_AT" ] && printf '  (с %s)' "$INST_AT"
    printf '\n  Домен:        %s (%s)\n' "${INST_DOMAIN:-—}" "${INST_SCHEME:-http}"
    last="$(tx _last 2>/dev/null || true)"
    [ -z "$last" ] || printf '  Плейлист:     %s\n' "$last"
    if [ "$INST_VERSION" != "неизвестна" ] && ver_gt "$INST_VERSION" "$newest"; then
      warn "Установленная версия новее этого скрипта — обновление не предлагается."; upd=0
    fi
    if [ "$upd" = 1 ]; then printf '  Доступна:     %s%s%s  ← можно обновить\n' "$C_G" "$newest" "$C_N"
    else printf '  Версия:       последняя\n'; fi
    printf '\n'
    local -a acts=() names=()
    if [ "$upd" = 1 ]; then acts+=(upgrade); names+=("Обновить Telemix до версии $newest"); fi
    acts+=(playlist sources find settings help remove)
    names+=("Обновить плейлист" "Обновить источники (списки плейлистов, программ и «Для мамы» из репозитория)"
            "Найти новые источники" "Изменить настройки (домен, время, «Для мамы», HTTPS)" "Служебные команды"
            "Удалить всё, что создал скрипт")
    local i
    for i in "${!names[@]}"; do printf '   %s%d%s  %s\n' "$C_B" "$((i + 1))" "$C_N" "${names[$i]}"; done
    printf '   %s0%s  Выход\n\n' "$C_B" "$C_N"
    choice="$(ask "Ваш выбор" "0")"
    case "$choice" in
      0|"") printf '\n'; return ;;
    esac
    if ! [[ "$choice" =~ ^[1-9]$ ]] || [ "$choice" -gt "${#acts[@]}" ]; then warn "Нет такого пункта: $choice"; continue; fi
    case "${acts[$((choice - 1))]}" in
      upgrade)  do_upgrade; return ;;
      playlist) update_playlist; return ;;
      sources)  update_sources; ask "Нажмите Enter, чтобы вернуться в меню" "" >/dev/null ;;
      find)     find_sources; return ;;     # после поиска скрипт завершается
      settings) do_setup; return ;;
      help)     show_commands; printf '\n'; ask "Нажмите Enter, чтобы вернуться в меню" "" >/dev/null ;;
      remove)   do_uninstall; return ;;
    esac
  done
}

# ============================================================================
# Точка входа
# ============================================================================
detect_installed

if [ "$DO_APPLY" = 1 ]; then apply_upgrade; exit 0; fi
if [ "$DO_UNINSTALL" = 1 ]; then
  if [ "$INSTALLED" = 1 ]; then do_uninstall
  elif [ "$LEGACY" = 1 ]; then
    banner "Удаление прежней установки (iptv)"
    confirm_delete "Удалить прежнюю установку?" && spin "Удаляю прежнюю установку" remove_legacy || info "Ничего не удалено."
  else die "Telemix не установлен на этом сервере"; fi
  exit 0
fi
if [ "$DO_UPGRADE" = 1 ]; then
  [ "$INSTALLED" = 1 ] || die "Telemix не установлен — сначала запустите установку"
  do_upgrade; exit 0
fi
if [ "$HTTPS_MODE" = only ]; then
  [ "$INSTALLED" = 1 ] || die "Telemix не установлен — сначала запустите установку"
  DOMAIN="$INST_DOMAIN"; HTTPS_MODE=auto; STAGE_N=0; banner "Telemix — HTTPS"
  make_backup; stage "HTTPS"; detect_system; ensure_packages; nginx_apply http
  setup_https || die "HTTPS не настроен (см. сообщения выше)"
  write_marker; ROLLBACK_ARMED=0; ok "Готово: https://$DOMAIN"; exit 0
fi

if [ "$INSTALLED" = 0 ] && [ "$LEGACY" = 1 ]; then legacy_migration; detect_installed; fi

if [ "$INSTALLED" = 1 ]; then
  if [ "$ASSUME_YES" = 1 ] || { [ "$HAVE_TTY" = 0 ] && [ -n "$DOMAIN" ]; }; then do_setup
  elif [ "$HAVE_TTY" = 1 ]; then show_menu
  else
    remote="$(remote_version)"
    if [ -n "$remote" ] && [ "$INST_VERSION" != "неизвестна" ] && ver_gt "$remote" "$INST_VERSION"; then do_upgrade
    else info "Telemix $INST_VERSION уже установлен, обновлений нет."; fi
  fi
else
  do_setup
fi
exit 0
