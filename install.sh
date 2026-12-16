#!/usr/bin/env bash
# مشتی بات (MashtiBot) — اسکریپت نصب / ارتقا / مدیریت
# MashtiBot installer. GPL-3.0, see LICENSE. No credentials in this file.
#
# حالت‌ها (Modes):
#   systemd : سرور لینوکس با systemd (پیش‌فرض /opt/mashti-bot)
#   shared  : هاست اشتراکی با ترمینال — اجرای دائمی + کرون نگهبان (~/mashti-bot)
#   cron    : هاست cPanel فقط با کرون — چاپ چهار کرون پلکانی حالت سرعت
set -euo pipefail
umask 022

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ORIG_ARGS=("$@")
SERVICE_NAME="${MASHTI_SERVICE_NAME:-mashti-bot}"
SERVICE_USER="${MASHTI_SERVICE_USER:-mashti}"
TMP_WORK=""
SRC_DIR=""
SNAP_DIR=""
SYSTEMD_SCOPE=""   # system | user (systemd mode only)
WAS_RUNNING=0

# ---------- پیام‌ها (Messages) ----------
msg()  { printf '%s\n' "$*"; }
ok()   { printf '✅ %s\n' "$*"; }
warn() { printf '⚠️  %s\n' "$*" >&2; }
err()  { printf '❌ %s\n' "$*" >&2; }
die()  { err "$*"; exit 1; }
cleanup() {
  if [ -n "$TMP_WORK" ]; then rm -rf -- "$TMP_WORK"; fi
  if [ -n "$SNAP_DIR" ]; then rm -rf -- "$SNAP_DIR"; fi
  return 0
}
trap cleanup EXIT

# ---------- ورودی‌ها (Options) ----------
CMD="install"
MODE="${MODE:-}"
INSTALL_DIR="${INSTALL_DIR:-}"
ZIP_SRC=""
GIT_SRC=""
NO_START=0
ASSUME_YES=0
PURGE=0
NO_SUDO="${MASHTI_NO_SUDO:-0}"
MAKE_SETUP_CODE=0
BOT_TOKEN_IN="${BOT_TOKEN:-${TELEGRAM_BOT_TOKEN:-}}"
ADMIN_IDS_IN="${ADMIN_IDS:-${ADMIN_TELEGRAM_IDS:-}}"
BRAND_IN="${BRAND_NAME:-}"

usage() {
  cat <<'EOF'
مشتی بات — اسکریپت نصب و مدیریت

استفاده:
  ./install.sh [دستور] [گزینه‌ها]

دستورها:
  install     نصب (پیش‌فرض)؛ روی نصب موجود مثل ارتقا عمل می‌کند و داده‌ها حفظ می‌شوند
  update      ارتقا از سورس جدید (دیتابیس و .env و tenants حفظ و بکاپ گرفته می‌شوند)
  status      نمایش وضعیت اجرا
  restart     راه‌اندازی دوباره
  stop        توقف ربات
  uninstall   حذف برنامه (‏.env و دیتابیس حفظ می‌شوند؛ با --purge همه‌چیز حذف می‌شود)
  help        همین راهنما

گزینه‌ها:
  --mode systemd|shared|cron   حالت اجرا (پیش‌فرض: تشخیص خودکار)
  --cron-mode                  میان‌بُر حالت cron (هاست cPanel بدون ترمینال دائمی)
  --no-sudo                    روی VPS بدون sudo نصب کن (سرویس کاربری systemd + راهنمای linger)
  --service-name NAME          نام سرویس systemd (پیش‌فرض mashti-bot؛ یا MASHTI_SERVICE_NAME)
  --service-user USER          کاربر اجرای سرویس سیستمی (پیش‌فرض mashti؛ یا MASHTI_SERVICE_USER)
  --dir PATH                   پوشه نصب (پیش‌فرض systemd: ‎/opt/mashti-bot‎، بقیه: ‎~/mashti-bot)
  --zip PATH-OR-URL            نصب از فایل زیپ محلی یا آدرس https
  --git URL                    نصب از مخزن گیت
  --admin-ids "111,222"        آیدی عددی ادمین‌ها
  --brand "نام فروشگاه"         نام فروشگاه (برند شما)
  --no-start                   نصب بدون شروع ربات (برای تست/CI)
  --setup-code                 ساخت کد راه‌اندازی ادمین اول بعد از نصب
  --yes                        پاسخ مثبت به تأییدها (حذف و…)
  --purge                      همراه uninstall: حذف کامل شامل .env و دیتابیس
  -h, --help                   راهنما

متغیرهای محیطی برای نصب خودکار (توکن را هرگز در خط فرمان ندهید):
  BOT_TOKEN=... ADMIN_IDS=123456789 BRAND_NAME="فروشگاه من" ./install.sh --yes
  INSTALL_DIR=/path MODE=shared ./install.sh --yes --no-start

مثال‌ها:
  # روی VPS (systemd؛ بدون sudo هم خودش با sudo دوباره اجرا می‌شود):
  ./install.sh
  # یا صریح با root:
  sudo ./install.sh
  # روی هاست اشتراکی پایتون (ترمینال دارد):
  ./install.sh
  # هاست cPanel فقط کرون:
  ./install.sh --cron-mode
  # ارتقا از زیپ جدید:
  ./install.sh update --zip mashti-bot-3.5.1.zip
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    install|update|status|restart|stop|uninstall) CMD="$1"; shift ;;
    help|-h|--help) usage; exit 0 ;;
    --mode) [ $# -ge 2 ] || die "برای --mode مقدار لازم است (systemd|shared|cron)"; MODE="$2"; shift 2 ;;
    --cron-mode) MODE="cron"; shift ;;
    --no-sudo) NO_SUDO=1; shift ;;
    --service-name) [ $# -ge 2 ] || die "برای --service-name مقدار لازم است"; SERVICE_NAME="$2"; shift 2 ;;
    --service-user) [ $# -ge 2 ] || die "برای --service-user مقدار لازم است"; SERVICE_USER="$2"; shift 2 ;;
    --dir) [ $# -ge 2 ] || die "برای --dir مسیر لازم است"; INSTALL_DIR="$2"; shift 2 ;;
    --zip) [ $# -ge 2 ] || die "برای --zip مسیر یا آدرس لازم است"; ZIP_SRC="$2"; shift 2 ;;
    --git) [ $# -ge 2 ] || die "برای --git آدرس لازم است"; GIT_SRC="$2"; shift 2 ;;
    --admin-ids) [ $# -ge 2 ] || die "برای --admin-ids مقدار لازم است"; ADMIN_IDS_IN="$2"; shift 2 ;;
    --brand) [ $# -ge 2 ] || die "برای --brand مقدار لازم است"; BRAND_IN="$2"; shift 2 ;;
    --token|--bot-token) die "توکن را در خط فرمان ندهید (در تاریخچه و لیست فرایندها دیده می‌شود). از متغیر محیطی BOT_TOKEN استفاده کنید یا هنگام نصب واردش کنید." ;;
    --no-start) NO_START=1; shift ;;
    --setup-code) MAKE_SETUP_CODE=1; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --purge) PURGE=1; shift ;;
    *) err "گزینه ناشناخته: $1"; usage >&2; exit 2 ;;
  esac
done

[[ "$SERVICE_NAME" =~ ^[A-Za-z0-9_.@-]+$ ]] || { err "نام سرویس نامعتبر است: $SERVICE_NAME"; exit 2; }
[[ "$SERVICE_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || { err "نام کاربر سرویس نامعتبر است: $SERVICE_USER"; exit 2; }

# ---------- ابزارها (Helpers) ----------
# شناسه کاربر جاری (MASHTI_UID_OVERRIDE فقط برای تست‌های خودکار است)
euid() { printf '%s' "${MASHTI_UID_OVERRIDE:-$(id -u)}"; }
is_root() { [ "$(euid)" = "0" ]; }
systemd_running() {
  if [ -n "${MASHTI_SYSTEMD_RUNNING:-}" ]; then [ "$MASHTI_SYSTEMD_RUNNING" = "1" ]; return; fi
  command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}
normalize_digits() { # ارقام فارسی/عربی -> انگلیسی (literal patterns; locale-independent)
  local s="$1"
  s="${s//۰/0}"; s="${s//۱/1}"; s="${s//۲/2}"; s="${s//۳/3}"; s="${s//۴/4}"
  s="${s//۵/5}"; s="${s//۶/6}"; s="${s//۷/7}"; s="${s//۸/8}"; s="${s//۹/9}"
  s="${s//٠/0}"; s="${s//١/1}"; s="${s//٢/2}"; s="${s//٣/3}"; s="${s//٤/4}"
  s="${s//٥/5}"; s="${s//٦/6}"; s="${s//٧/7}"; s="${s//٨/8}"; s="${s//٩/9}"
  printf '%s' "$s"
}
trim() { local s="$1"; s="${s#"${s%%[![:space:]]*}"}"; s="${s%"${s##*[![:space:]]}"}"; printf '%s' "$s"; }
is_tty() { [ -t 0 ]; }

valid_token() { # same rule as bot.valid_bot_token
  local t; t="$(normalize_digits "$(trim "$1")")"
  [[ "$t" =~ ^[0-9]{5,}:[A-Za-z0-9_-]{30,}$ ]]
}
normalize_admins() { # echoes "111,222" or returns 1
  local raw part out=""
  raw="$(normalize_digits "$1")"
  raw="${raw//,/ }"
  for part in $raw; do
    [[ "$part" =~ ^[0-9]{4,}$ ]] || return 1
    out="${out:+$out,}$part"
  done
  [ -n "$out" ] || return 1
  printf '%s' "$out"
}

find_python() {
  local cand
  # PYTHON_BIN صریح یعنی فقط همان (explicit override is exclusive)
  if [ -n "${PYTHON_BIN:-}" ]; then
    if { command -v "$PYTHON_BIN" >/dev/null 2>&1 || [ -x "$PYTHON_BIN" ]; } \
       && "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      command -v "$PYTHON_BIN" 2>/dev/null || printf '%s' "$PYTHON_BIN"; return 0
    fi
    return 1
  fi
  for cand in python3 python3.13 python3.12 python3.11 python3.10 \
              /usr/bin/python3 /usr/local/bin/python3 \
              /opt/alt/python313/bin/python3 /opt/alt/python312/bin/python3 \
              /opt/alt/python311/bin/python3 /opt/alt/python310/bin/python3 \
              /opt/cpanel/ea-python313/bin/python3 /opt/cpanel/ea-python312/bin/python3 \
              /opt/cpanel/ea-python311/bin/python3 /opt/cpanel/ea-python310/bin/python3; do
    [ -n "$cand" ] || continue
    command -v "$cand" >/dev/null 2>&1 || [ -x "$cand" ] || continue
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      command -v "$cand" 2>/dev/null || printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}

detect_mode() {
  if [ -n "$MODE" ]; then
    case "$MODE" in systemd|shared|cron) printf '%s' "$MODE"; return 0 ;;
      *) die "حالت نامعتبر: $MODE (فقط systemd یا shared یا cron)" ;; esac
  fi
  if systemd_running; then
    printf 'systemd'
  else
    printf 'shared'
  fi
}

default_dir() {
  if [ -n "$INSTALL_DIR" ]; then printf '%s' "$INSTALL_DIR"
  elif [ "$1" = "systemd" ] && [ "$SYSTEMD_SCOPE" = "system" ]; then printf '/opt/mashti-bot'
  else printf '%s/mashti-bot' "$HOME"; fi
}

# پیدا کردن نصب موجود برای status/restart/stop/uninstall
locate_install() {
  local d
  for d in "$INSTALL_DIR" "$SCRIPT_DIR" "$HOME/mashti-bot" /opt/mashti-bot; do
    [ -n "$d" ] || continue
    if [ -f "$d/bot.py" ] && { [ -f "$d/.install-state" ] || [ -f "$d/.env" ]; }; then
      printf '%s' "$d"; return 0
    fi
  done
  return 1
}

state_get() { # state_get KEY DIR
  [ -f "$2/.install-state" ] || return 0
  sed -n "s/^$1=//p" "$2/.install-state" | head -n 1
}
write_state() { # write_state DIR MODE PYTHON
  ( umask 077; printf 'MODE=%s\nPYTHON=%s\nSERVICE=%s\nSCOPE=%s\n' \
      "$2" "$3" "$SERVICE_NAME" "${SYSTEMD_SCOPE:-}" > "$1/.install-state" )
}

confirm() { # confirm "پرسش"
  [ "$ASSUME_YES" = "1" ] && return 0
  is_tty || die "برای ادامه تأیید لازم است؛ در حالت غیرتعاملی --yes بدهید."
  local ans; printf '%s [y/N] ' "$1"; read -r ans || ans=""
  case "$(normalize_digits "$ans")" in y|Y|yes|بله|آره) return 0 ;; *) return 1 ;; esac
}


# ---------- پیش‌نیاز VPS و sudo (VPS bootstrap / privilege) ----------
os_release_field() { # os_release_field ID|ID_LIKE
  local f="${MASHTI_OS_RELEASE:-/etc/os-release}"
  [ -f "$f" ] || return 0
  sed -n "s/^$1=//p" "$f" | head -n1 | tr -d '"'
}
pkg_manager() { # apt | dnf | yum | ""  (بر اساس خانواده توزیع)
  local id like
  id="$(os_release_field ID)"; like="$(os_release_field ID_LIKE)"
  case " $id $like " in
    *" debian "*|*" ubuntu "*) command -v apt-get >/dev/null 2>&1 && { printf 'apt'; return; } ;;
    *" rhel "*|*" fedora "*|*" centos "*|*" rocky "*|*" almalinux "*|*" ol "*)
      if command -v dnf >/dev/null 2>&1; then printf 'dnf'; return; fi
      if command -v yum >/dev/null 2>&1; then printf 'yum'; return; fi ;;
  esac
  if command -v apt-get >/dev/null 2>&1; then printf 'apt'
  elif command -v dnf >/dev/null 2>&1; then printf 'dnf'
  elif command -v yum >/dev/null 2>&1; then printf 'yum'; fi
}
# دستور دقیق نصب پیش‌نیازها را چاپ می‌کند (برای وقتی root/sudo نداریم)
print_prereq_commands() {
  local pm; pm="$(pkg_manager)"
  err "پیش‌نیازها کامل نیست (پایتون 3.10+، unzip و curl لازم است) و دسترسی root/sudo ندارید."
  msg "این دستورها را با کاربر مدیر (root) اجرا کنید، بعد دوباره ./install.sh را بزنید:"
  case "$pm" in
    apt) msg "  sudo apt-get update"
         msg "  sudo apt-get install -y --no-install-recommends python3 unzip curl ca-certificates" ;;
    dnf) msg "  sudo dnf install -y python3.11 unzip curl ca-certificates" ;;
    yum) msg "  sudo yum install -y python3.11 unzip curl ca-certificates" ;;
    *)   msg "  مدیر بسته شناخته‌شده‌ای (apt/dnf/yum) پیدا نشد؛ پایتون 3.10+ و unzip و curl را دستی نصب کنید." ;;
  esac
}
# نصب پیش‌نیازها روی VPS تازه؛ هرگز ارتقای کامل سیستم انجام نمی‌شود
ensure_prereqs() { # ensure_prereqs MODE
  local mode="$1" need_py=0 need_tools=0
  find_python >/dev/null 2>&1 || need_py=1
  command -v unzip >/dev/null 2>&1 || need_tools=1
  command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 || need_tools=1
  [ -n "$GIT_SRC" ] && ! command -v git >/dev/null 2>&1 && need_tools=1
  if [ "$need_py" = "0" ] && [ "$need_tools" = "0" ]; then return 0; fi
  if [ "$mode" != "systemd" ]; then
    # هاست اشتراکی: مدیر بسته در دسترس نیست؛ راهنمای دقیق بده
    if [ "$need_py" = "1" ]; then
      print_prereq_commands
      die "پایتون 3.10 یا بالاتر پیدا نشد. روی هاست اشتراکی از پشتیبانی مسیر پایتون را بپرسید و با PYTHON_BIN=/path/python3 دوباره اجرا کنید."
    fi
    return 0
  fi
  if ! is_root; then
    print_prereq_commands
    exit 1
  fi
  local pm; pm="$(pkg_manager)"
  [ -n "$pm" ] || { print_prereq_commands; exit 1; }
  msg "VPS تازه است؛ پیش‌نیازها نصب می‌شوند (فقط بسته‌های لازم، بدون ارتقای سیستم)…"
  local extra=""
  [ -n "$GIT_SRC" ] && extra="git"
  case "$pm" in
    apt)
      DEBIAN_FRONTEND=noninteractive apt-get update \
        || die "apt-get update ناموفق بود؛ اتصال شبکه/مخزن‌ها را بررسی کنید."
      # shellcheck disable=SC2086
      DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3 unzip curl ca-certificates $extra \
        || die "نصب پیش‌نیازها با apt ناموفق بود."
      if ! find_python >/dev/null 2>&1; then
        local pkg
        for pkg in python3.11 python3.12 python3.10; do
          msg "پایتون پیش‌فرض قدیمی است؛ تلاش با $pkg…"
          if DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$pkg" \
             && find_python >/dev/null 2>&1; then break; fi
        done
      fi ;;
    dnf|yum)
      local mgr="$pm" pkg done_ok=0
      for pkg in python3.11 python3.12 python3; do
        msg "تلاش نصب پیش‌نیازها با $mgr و $pkg…"
        # shellcheck disable=SC2086
        if "$mgr" install -y "$pkg" unzip curl ca-certificates $extra \
           && find_python >/dev/null 2>&1; then done_ok=1; break; fi
      done
      [ "$done_ok" = "1" ] || die "نصب پایتون 3.10+ با $mgr ممکن نشد؛ روی RHEL/CentOS 8 مخزن EPEL لازم است." ;;
  esac
  find_python >/dev/null 2>&1 \
    || die "بعد از نصب هم پایتون 3.10+ پیدا نشد؛ توزیع خیلی قدیمی است (اوبونتو 22.04+/دبیان 12+ پیشنهاد می‌شود)."
  ok "پیش‌نیازها آماده‌اند."
}

# اجرای دوباره با sudo برای سرویس سیستمی روی VPS؛ توکن فقط در محیط می‌ماند، نه در argv
sudo_reexec() {
  [ "${MASHTI_REEXEC:-0}" = "1" ] && return 1
  [ "$NO_SUDO" = "1" ] && return 1
  command -v sudo >/dev/null 2>&1 || return 1
  msg "برای سرویس سیستمی روی VPS دسترسی مدیر لازم است؛ با sudo دوباره اجرا می‌شوم…"
  if ! sudo -v; then
    warn "sudo تأیید نشد."
    return 1
  fi
  local preserve="BOT_TOKEN,TELEGRAM_BOT_TOKEN,ADMIN_IDS,ADMIN_TELEGRAM_IDS,BRAND_NAME,INSTALL_DIR,MODE,PYTHON_BIN,SYSTEMD_UNIT_DIR,MASHTI_CRONTAB_FILE,MASHTI_SERVICE_NAME,MASHTI_SERVICE_USER,MASHTI_OS_RELEASE,MASHTI_SYSTEMD_RUNNING,MASHTI_UID_OVERRIDE,MASHTI_NO_SUDO,MASHTI_TEST_MODE"
  # در حالت تست (MASHTI_TEST_MODE=1) مسیر استاب‌ها و HOME هم حفظ می‌شود تا
  # sudo با secure_path آن‌ها را گم نکند و تست‌ها هرگز apt/systemctl واقعی نزنند.
  local -a extra_env=()
  if [ "${MASHTI_TEST_MODE:-0}" = "1" ]; then
    extra_env+=("PATH=$PATH" "HOME=$HOME" "MASHTI_TEST_MODE=1")
    [ -n "${STUB_LOG:-}" ] && extra_env+=("STUB_LOG=$STUB_LOG")
  fi
  MASHTI_REEXEC=1 sudo --preserve-env="$preserve" \
    env MASHTI_REEXEC=1 "${extra_env[@]}" \
    bash "$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")" "${ORIG_ARGS[@]}"
  exit $?
}

# ---------- سورس (Source acquisition) ----------
find_source_root() { # پوشه‌ای که bot.py و panels.py دارد
  local base="$1" d
  if [ -f "$base/bot.py" ] && [ -f "$base/panels.py" ]; then printf '%s' "$base"; return 0; fi
  for d in "$base"/*/; do
    [ -d "$d" ] || continue
    if [ -f "${d}bot.py" ] && [ -f "${d}panels.py" ]; then printf '%s' "${d%/}"; return 0; fi
  done
  return 1
}

acquire_source() {
  if [ -n "$ZIP_SRC" ]; then
    TMP_WORK="$(mktemp -d)"
    local zipfile="$ZIP_SRC"
    case "$ZIP_SRC" in
      https://*)
        zipfile="$TMP_WORK/release.zip"
        msg "در حال دانلود زیپ انتشار…"
        if command -v curl >/dev/null 2>&1; then curl -fsSL -o "$zipfile" "$ZIP_SRC"
        elif command -v wget >/dev/null 2>&1; then wget -q -O "$zipfile" "$ZIP_SRC"
        else die "برای دانلود، curl یا wget لازم است."; fi ;;
      http://*) die "فقط آدرس https قبول است (نه http)." ;;
      *) [ -f "$ZIP_SRC" ] || die "فایل زیپ پیدا نشد: $ZIP_SRC" ;;
    esac
    # بررسی سلامت زیپ قبل از استخراج (integrity check, no code execution)
    "$PYTHON" - "$zipfile" <<'PYEOF' || die "فایل زیپ سالم نیست یا خراب است؛ دوباره دانلودش کنید."
import sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
bad = z.testzip()
if bad:
    print("خراب:", bad); raise SystemExit(1)
names = z.namelist()
if not any(n.endswith("bot.py") for n in names):
    print("bot.py در زیپ نیست"); raise SystemExit(1)
PYEOF
    mkdir -p "$TMP_WORK/extract"
    "$PYTHON" - "$zipfile" "$TMP_WORK/extract" <<'PYEOF' || die "استخراج زیپ ناموفق بود."
import sys, zipfile
from pathlib import Path
dest = Path(sys.argv[2]).resolve()
with zipfile.ZipFile(sys.argv[1]) as z:
    for info in z.infolist():
        target = (dest / info.filename).resolve()
        if dest not in target.parents and target != dest:
            raise SystemExit(f"مسیر ناامن در زیپ: {info.filename}")
    z.extractall(dest)
PYEOF
    SRC_DIR="$(find_source_root "$TMP_WORK/extract")" || die "در زیپ، bot.py و panels.py پیدا نشد."
  elif [ -n "$GIT_SRC" ]; then
    command -v git >/dev/null 2>&1 || die "برای نصب از گیت، git لازم است."
    TMP_WORK="$(mktemp -d)"
    msg "در حال کلون مخزن…"
    git clone --depth 1 -- "$GIT_SRC" "$TMP_WORK/repo" >/dev/null 2>&1 \
      || die "کلون مخزن ناموفق بود: $GIT_SRC"
    SRC_DIR="$(find_source_root "$TMP_WORK/repo")" || die "در مخزن، bot.py و panels.py پیدا نشد."
  elif SRC_DIR="$(find_source_root "$SCRIPT_DIR")"; then
    : # اجرا از داخل انتشار استخراج‌شده
  elif SRC_DIR="$(find_source_root "$PWD")"; then
    :
  else
    die "سورس پیدا نشد. اسکریپت را داخل پوشه انتشار اجرا کنید، یا --zip <فایل/آدرس> یا --git <آدرس> بدهید."
  fi
  ok "سورس: $SRC_DIR"
}

copy_source() { # copy_source SRC DST — داده‌ها (.env/دیتابیس/tenants) دست نمی‌خورند
  local src="$1" dst="$2" f base
  if [ "$(cd "$src" && pwd)" = "$(cd "$dst" && pwd)" ]; then
    msg "نصب در همان پوشه سورس انجام می‌شود."
    return 0
  fi
  for f in "$src"/*; do
    [ -e "$f" ] || continue
    base="$(basename "$f")"
    case "$base" in
      .env|.env.bak-*|*.db|*.db-wal|*.db-shm|*.log|*.zip|tenants|backups|__pycache__|.install-state|bot.pid|watchdog.sh) continue ;;
    esac
    if [ -d "$f" ]; then
      case "$base" in examples|web|tests) cp -a "$f" "$dst/" ;; *) : ;; esac
    else
      cp -a "$f" "$dst/"
    fi
  done
  [ -f "$src/.env.example" ] && cp -a "$src/.env.example" "$dst/"
  [ -f "$src/install.sh" ] && cp -a "$src/install.sh" "$dst/" && chmod +x "$dst/install.sh"
  for f in bot.py panels.py; do
    [ -f "$dst/$f" ] || die "فایل ضروری $f در سورس نیست."
  done
}

backup_data() { # بکاپ .env و دیتابیس قبل از ارتقا
  local dir="$1" ts bdir f
  ts="$(date +%Y%m%d-%H%M%S)"
  if [ -f "$dir/.env" ]; then
    ( umask 077; cp -a "$dir/.env" "$dir/.env.bak-$ts" )
    chmod 600 "$dir/.env.bak-$ts"
    msg "بکاپ .env: .env.bak-$ts"
  fi
  for f in "$dir"/*.db; do
    [ -e "$f" ] || continue
    bdir="$dir/backups/db-$ts"; mkdir -p "$bdir"; chmod 700 "$dir/backups" "$bdir" 2>/dev/null || true
    cp -a "$f" "$bdir/" 2>/dev/null || true
    [ -f "$f-wal" ] && cp -a "$f-wal" "$bdir/" || true
    [ -f "$f-shm" ] && cp -a "$f-shm" "$bdir/" || true
    msg "بکاپ دیتابیس: backups/db-$ts/$(basename "$f")"
  done
}

# ---------- .env ----------
env_has() { [ -f "$1/.env" ] && grep -q "^$2=.." "$1/.env"; }
env_set() { # env_set DIR KEY VALUE — مقدار از راه محیط به پایتون می‌رسد، نه آرگومان
  _MB_FILE="$1/.env" _MB_KEY="$2" _MB_VAL="$3" "$PYTHON" - <<'PYEOF'
import os
from pathlib import Path
p = Path(os.environ["_MB_FILE"]); key = os.environ["_MB_KEY"]; val = os.environ["_MB_VAL"]
lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
out, done = [], False
for line in lines:
    if line.startswith(key + "=") and not done:
        out.append(f"{key}={val}"); done = True
    else:
        out.append(line)
if not done:
    out.append(f"{key}={val}")
p.write_text("\n".join(out) + "\n", encoding="utf-8")
PYEOF
  chmod 600 "$1/.env"
}

prompt_token() {
  local t=""
  if is_tty; then
    printf 'توکن ربات از BotFather را وارد کنید (نمایش داده نمی‌شود): ' >&2
    read -r -s t || t=""; printf '\n' >&2
  else
    die "توکن ربات لازم است: متغیر محیطی BOT_TOKEN را تنظیم کنید یا اسکریپت را در ترمینال اجرا کنید."
  fi
  printf '%s' "$(normalize_digits "$(trim "$t")")"
}

ensure_env() { # ensure_env DIR
  local dir="$1" token="" admins="" brand=""
  if [ -f "$dir/.env" ]; then
    # دسترسی .env نباید عمومی باشد (fix world-readable .env)
    local perm; perm="$(stat -c '%a' "$dir/.env" 2>/dev/null || stat -f '%Lp' "$dir/.env" 2>/dev/null || echo 600)"
    case "$perm" in *[!0]??|??[!0]|*[2367])
      warn ".env دسترسی عمومی داشت ($perm)؛ به 600 محدود شد."; chmod 600 "$dir/.env" ;; esac
    chmod 600 "$dir/.env"
    msg ".env موجود حفظ می‌شود؛ فقط کلیدهای گمشده اضافه می‌شوند."
  fi

  # توکن (Token)
  if [ -n "$BOT_TOKEN_IN" ]; then
    token="$(normalize_digits "$(trim "$BOT_TOKEN_IN")")"
    valid_token "$token" || die "قالب توکن ربات درست نیست (باید شبیه 123456789:AA... باشد). توکن را از BotFather دوباره بگیرید."
  elif ! env_has "$dir" TELEGRAM_BOT_TOKEN; then
    local tries=0
    while :; do
      token="$(prompt_token)"; tries=$((tries+1))
      valid_token "$token" && break
      [ "$tries" -ge 3 ] && die "قالب توکن ربات درست نیست (باید شبیه 123456789:AA... باشد)."
      warn "قالب توکن درست نیست؛ دوباره وارد کنید."
    done
  fi
  # آیدی ادمین‌ها (Admin IDs)
  if [ -n "$ADMIN_IDS_IN" ]; then
    admins="$(normalize_admins "$ADMIN_IDS_IN")" \
      || die "آیدی ادمین باید عددی باشد (مثل 123456789؛ چند ادمین با کاما جدا شوند)."
  elif ! env_has "$dir" ADMIN_TELEGRAM_IDS; then
    # v3.6.0: admin id is OPTIONAL.  Whoever owns the BotFather
    # token starts the fresh bot first and becomes its owner
    # (or /claim CODE when --setup-code was used).
    admins=""
    if is_tty; then
      local raw tries=0
      while :; do
        printf 'آیدی عددی تلگرام ادمین (اختیاری؛ خالی = خودتان با اولین /start صاحب ربات می‌شوید): ' >&2; read -r raw || raw=""
        [ -z "$(trim "$raw")" ] && break
        tries=$((tries+1))
        if admins="$(normalize_admins "$raw")"; then break; fi
        [ "$tries" -ge 3 ] && die "آیدی ادمین باید عددی باشد (مثل 123456789)."
        warn "آیدی عددی نیست؛ دوباره وارد کنید."
      done
    fi
  fi
  # نام فروشگاه (Brand)
  brand="$(trim "$BRAND_IN")"
  if [ -z "$brand" ] && ! env_has "$dir" BRAND_NAME && is_tty; then
    printf 'نام فروشگاه شما [فروشگاه اشتراک]: ' >&2; read -r brand || brand=""
    brand="$(trim "$brand")"
  fi
  [ -n "$brand" ] || brand="فروشگاه اشتراک"

  if [ ! -f "$dir/.env" ]; then
    ( umask 077; cat > "$dir/.env" <<EOF
# مشتی بات — هرگز این فایل را منتشر نکنید (contains secrets, keep private)
TELEGRAM_BOT_TOKEN=$token
ADMIN_TELEGRAM_IDS=$admins
BRAND_NAME=$brand
DB_PATH=mashti_bot.db
BUILDER_MODE=0
TENANTS_DIR=tenants
EOF
    )
    chmod 600 "$dir/.env"
    ok ".env ساخته شد (دسترسی 600)."
    return 0
  fi
  # ارتقا: فقط مقادیر صریح داده‌شده یا کلیدهای گمشده (never overwrite secrets silently)
  [ -n "$token" ] && env_set "$dir" TELEGRAM_BOT_TOKEN "$token"
  [ -n "$admins" ] && env_set "$dir" ADMIN_TELEGRAM_IDS "$admins"
  if [ -n "$BRAND_IN" ]; then env_set "$dir" BRAND_NAME "$brand"; fi
  env_has "$dir" DB_PATH || env_set "$dir" DB_PATH "mashti_bot.db"
  grep -q '^BUILDER_MODE=' "$dir/.env" || env_set "$dir" BUILDER_MODE "0"
  grep -q '^TENANTS_DIR=' "$dir/.env" || env_set "$dir" TENANTS_DIR "tenants"
  chmod 600 "$dir/.env"
}

# ---------- کرون (Cron helpers) ----------
cron_marker() { printf '# mashti-bot-watchdog:%s' "$1"; }
cron_read() {
  if [ -n "${MASHTI_CRONTAB_FILE:-}" ]; then
    [ -f "$MASHTI_CRONTAB_FILE" ] && cat "$MASHTI_CRONTAB_FILE"; return 0
  fi
  command -v crontab >/dev/null 2>&1 || return 1
  crontab -l 2>/dev/null || true
}
cron_write() { # stdin -> crontab
  local tmp; tmp="$(mktemp)"
  cat > "$tmp"
  if [ -n "${MASHTI_CRONTAB_FILE:-}" ]; then mv "$tmp" "$MASHTI_CRONTAB_FILE"; return 0; fi
  if command -v crontab >/dev/null 2>&1 && crontab "$tmp" 2>/dev/null; then rm -f "$tmp"; return 0; fi
  rm -f "$tmp"; return 1
}
cron_install_watchdog() { # cron_install_watchdog DIR
  local dir="$1" line current
  if command -v flock >/dev/null 2>&1; then
    line="* * * * * flock -n \"$dir/.watchdog.lock\" \"$dir/watchdog.sh\" >> \"$dir/bot.log\" 2>&1 $(cron_marker "$dir")"
  else
    line="* * * * * \"$dir/watchdog.sh\" >> \"$dir/bot.log\" 2>&1 $(cron_marker "$dir")"
  fi
  if current="$(cron_read)"; then
    { printf '%s\n' "$current" | grep -v -F "$(cron_marker "$dir")" || true; printf '%s\n' "$line"; } \
      | grep -v '^$' | cron_write \
      && { ok "کرون نگهبان نصب شد (هر دقیقه چک می‌کند ربات زنده باشد)."; return 0; }
  fi
  warn "نصب خودکار کرون ممکن نشد؛ این خط را دستی در کرون هاست اضافه کنید:"
  msg "$line"
}
cron_remove_watchdog() {
  local dir="$1" current
  current="$(cron_read)" || return 0
  printf '%s\n' "$current" | grep -v -F "$(cron_marker "$dir")" | grep -v '^$' | cron_write || true
}

print_cron_lines() { # print_cron_lines DIR PYTHON — چهار کرون پلکانی حالت سرعت
  local dir="$1" py="$2" s
  msg "در cPanel بخش Cron Jobs چهار کرون با زمان‌بندی ‎* * * * *‎ بسازید و این چهار دستور را دقیق وارد کنید:"
  msg ""
  msg "cd \"$dir\" && \"$py\" bot.py --cron --cron-seconds 12 >> bot.log 2>&1"
  for s in 15 30 45; do
    msg "sleep $s; cd \"$dir\" && \"$py\" bot.py --cron --cron-seconds 12 >> bot.log 2>&1"
  done
  msg ""
  msg "کرون تکی قدیمی (۵۵ ثانیه‌ای) را حذف کنید تا دو پولر هم‌زمان نشود (خطای 409)."
}

# ---------- اجرا (Run modes) ----------
write_watchdog() { # write_watchdog DIR PYTHON
  cat > "$1/watchdog.sh" <<EOF
#!/usr/bin/env bash
# نگهبان مشتی بات — اگر ربات خوابیده بود بیدارش می‌کند (watchdog, no secrets here)
set -u
DIR="$1"
PY="$2"
PIDFILE="\$DIR/bot.pid"
if [ -f "\$PIDFILE" ]; then
  pid="\$(cat "\$PIDFILE" 2>/dev/null || true)"
  if [ -n "\$pid" ] && kill -0 "\$pid" 2>/dev/null; then
    if [ ! -r "/proc/\$pid/cmdline" ] || tr '\\0' ' ' < "/proc/\$pid/cmdline" | grep -q 'bot.py'; then
      exit 0
    fi
  fi
fi
cd "\$DIR" || exit 1
nohup "\$PY" bot.py >> bot.log 2>&1 &
echo \$! > "\$PIDFILE"
EOF
  chmod +x "$1/watchdog.sh"
}

shared_pid() { [ -f "$1/bot.pid" ] && cat "$1/bot.pid" 2>/dev/null || true; }
shared_running() {
  local pid; pid="$(shared_pid "$1")"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}
shared_start() {
  local dir="$1" py="$2"
  if shared_running "$dir"; then ok "ربات همین حالا در حال اجراست (PID $(shared_pid "$dir"))."; return 0; fi
  ( cd "$dir" && nohup "$py" bot.py >> bot.log 2>&1 & echo $! > bot.pid )
  sleep 2
  if shared_running "$dir"; then ok "ربات شروع شد (PID $(shared_pid "$dir")). لاگ: $dir/bot.log"
  else err "ربات شروع نشد؛ آخر لاگ:"; tail -n 20 "$dir/bot.log" >&2 2>/dev/null || true; return 1; fi
}
shared_stop() {
  local dir="$1" pid; pid="$(shared_pid "$dir")"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    local i; for i in 1 2 3 4 5; do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    kill -9 "$pid" 2>/dev/null || true
    ok "ربات متوقف شد."
  else msg "ربات در حال اجرا نبود."; fi
  rm -f "$dir/bot.pid"
}

systemd_unit_dir() {
  if [ -n "${SYSTEMD_UNIT_DIR:-}" ]; then printf '%s' "$SYSTEMD_UNIT_DIR"
  elif [ "$SYSTEMD_SCOPE" = "system" ]; then printf '/etc/systemd/system'
  else printf '%s/.config/systemd/user' "$HOME"; fi
}
systemctl_cmd() {
  if [ "$SYSTEMD_SCOPE" = "user" ]; then systemctl --user "$@"
  else systemctl "$@"; fi
}
# متن یونیت systemd (سخت‌سازی بدون شکستن نوشتن دیتابیس/tenants)
systemd_unit_text() { # systemd_unit_text DIR PYTHON
  local dir="$1" py="$2" user_line="" wanted="multi-user.target" protect_home=""
  if [ "$SYSTEMD_SCOPE" = "system" ]; then
    id "$SERVICE_USER" >/dev/null 2>&1 && user_line="User=$SERVICE_USER"
    case "$dir" in /home/*|/root/*) : ;; *) protect_home="ProtectHome=true" ;; esac
  else
    wanted="default.target"
  fi
  cat <<EOF
[Unit]
Description=MashtiBot (مشتی بات)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$dir
ExecStart=$py $dir/bot.py --env $dir/.env
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
$user_line
UMask=0027
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$dir
$protect_home
LockPersonality=true
RestrictSUIDSGID=true
StandardOutput=journal
StandardError=journal
SyslogIdentifier=$SERVICE_NAME

[Install]
WantedBy=$wanted
EOF
}
systemd_install() { # systemd_install DIR PYTHON ; برمی‌گرداند 0 موفق، 1 ناموفق شروع
  local dir="$1" py="$2" unit_dir unit_file old_unit="" new_unit
  unit_dir="$(systemd_unit_dir)"; mkdir -p "$unit_dir" || return 1
  unit_file="$unit_dir/$SERVICE_NAME.service"
  [ -f "$unit_file" ] && old_unit="$(cat "$unit_file")"
  if [ "$SYSTEMD_SCOPE" = "system" ] && is_root; then
    if ! id "$SERVICE_USER" >/dev/null 2>&1; then
      useradd --system --home-dir "$dir" --shell /usr/sbin/nologin "$SERVICE_USER" 2>/dev/null \
        || useradd --system --home-dir "$dir" --shell /bin/false "$SERVICE_USER" \
        || warn "ساخت کاربر $SERVICE_USER ممکن نشد؛ سرویس با root اجرا می‌شود."
    fi
    if id "$SERVICE_USER" >/dev/null 2>&1; then
      # در حالت تست مالکیت عوض نمی‌شود تا پاک‌سازی پوشه موقت روی CI ممکن بماند
      [ "${MASHTI_TEST_MODE:-0}" = "1" ] || chown -R "$SERVICE_USER" "$dir" 2>/dev/null || true
      chmod 600 "$dir/.env" 2>/dev/null || true
    fi
  fi
  new_unit="$(systemd_unit_text "$dir" "$py")"
  printf '%s\n' "$new_unit" > "$unit_file"
  ok "سرویس systemd نوشته شد: $unit_file"
  if [ "$SYSTEMD_SCOPE" = "user" ]; then
    msg "سرویس کاربری است؛ برای اجرای بعد از خروج از حساب، یک بار این را اجرا کنید:"
    msg "  loginctl enable-linger \"\$USER\"   # اگر نشد: sudo loginctl enable-linger \"\$USER\""
  fi
  if [ "$NO_START" = "1" ]; then
    if [ "$SYSTEMD_SCOPE" = "user" ]; then
      msg "حالت --no-start: سرویس فعال/شروع نشد. برای شروع: systemctl --user enable --now $SERVICE_NAME"
    else
      msg "حالت --no-start: سرویس فعال/شروع نشد. برای شروع: sudo systemctl enable --now $SERVICE_NAME"
    fi
    return 0
  fi
  command -v systemctl >/dev/null 2>&1 || { err "systemctl پیدا نشد؛ حالت shared یا cron را انتخاب کنید."; return 1; }
  if [ "$new_unit" != "$old_unit" ]; then
    systemctl_cmd daemon-reload || return 1
  fi
  if ! systemctl_cmd enable --now "$SERVICE_NAME"; then
    err "شروع سرویس ناموفق بود. لاگ: journalctl -u $SERVICE_NAME -n 50 --no-pager"
    [ "$SYSTEMD_SCOPE" = "user" ] && err "برای سرویس کاربری: journalctl --user -u $SERVICE_NAME -n 50 --no-pager"
    return 1
  fi
  ok "سرویس فعال و شروع شد."
  msg "لاگ زنده: journalctl -u $SERVICE_NAME -f"
  [ "$SYSTEMD_SCOPE" = "user" ] && msg "لاگ زنده (کاربری): journalctl --user -u $SERVICE_NAME -f"
  systemctl_cmd --no-pager status "$SERVICE_NAME" 2>/dev/null | head -n 12 || true
  return 0
}

# ---------- بررسی راه‌اندازی (Setup check) ----------
run_setup_check() { # run_setup_check DIR PYTHON
  local dir="$1" py="$2" out rc=0
  msg "در حال بررسی راه‌اندازی (setup-check)…"
  out="$(cd "$dir" && "$py" bot.py --setup-check 2>&1)" || rc=$?
  printf '%s\n' "$out"
  if [ "$rc" = "0" ]; then
    if printf '%s' "$out" | grep -q '❌'; then
      warn "تنظیمات محلی سالم است، ولی پنلی هنوز وصل/قابل‌دسترس نیست؛ از پنل مدیریت ربات (‎/admin‎) پنل فروش را اضافه و تست کنید."
    else
      ok "بررسی راه‌اندازی سالم است."
    fi
    return 0
  fi
  if printf '%s' "$out" | grep -q 'تنظیم نشده\|خطای دیتابیس'; then
    warn "مشکل محلی در تنظیمات/دیتابیس هست (بالا ببینید)."
    return 2
  else
    warn "بررسی کامل نشد (احتمالاً اتصال پنل/شبکه)؛ نصب متوقف نشد. بعد از وصل‌کردن پنل دوباره اجرا کنید: cd \"$dir\" && \"$py\" bot.py --setup-check"
  fi
  return 0
}


# فقط کد محلی setup-check: 0 سالم/شبکه، 2 مشکل محلی (بدون چاپ)
setup_check_local_rc() { # setup_check_local_rc DIR PYTHON
  local out rc=0
  out="$(cd "$1" && "$2" bot.py --setup-check 2>&1)" || rc=$?
  if [ "$rc" != "0" ] && printf '%s' "$out" | grep -q 'تنظیم نشده\|خطای دیتابیس'; then
    printf '2'
  else
    printf '0'
  fi
}

# ---------- عکس لحظه‌ای و برگشت ارتقا (Update snapshot / rollback) ----------
snapshot_install() { # snapshot_install DIR — قبل از جایگزینی کد
  local dir="$1" f
  SNAP_DIR="$(mktemp -d)"
  mkdir -p "$SNAP_DIR/code" "$SNAP_DIR/data"
  for f in bot.py panels.py qrgen.py gateways.py webapp.py build_release.py \
           install.sh README.md INSTALL.md CHANGELOG.md CONTRIBUTING.md \
           SECURITY.md LICENSE .env.example watchdog.sh .install-state; do
    [ -f "$dir/$f" ] && cp -a "$dir/$f" "$SNAP_DIR/code/" || true
  done
  for f in examples web tests; do
    [ -d "$dir/$f" ] && cp -a "$dir/$f" "$SNAP_DIR/code/" || true
  done
  ( umask 077
    [ -f "$dir/.env" ] && cp -a "$dir/.env" "$SNAP_DIR/data/.env" || true
    for f in "$dir"/*.db "$dir"/*.db-wal "$dir"/*.db-shm; do
      [ -e "$f" ] && cp -a "$f" "$SNAP_DIR/data/" || true
    done )
  local unit_file; unit_file="$(systemd_unit_dir)/$SERVICE_NAME.service"
  [ -f "$unit_file" ] && cp -a "$unit_file" "$SNAP_DIR/unit.service" || true
}
rollback_install() { # rollback_install DIR MODE PYTHON — برگشت کد+دیتابیس+یونیت و شروع دوباره نسخه قبلی
  local dir="$1" mode="$2" py="$3" f
  [ -n "$SNAP_DIR" ] && [ -d "$SNAP_DIR" ] || return 1
  warn "ارتقا ناموفق بود؛ به نسخه قبلی برمی‌گردم (rollback)…"
  if [ "$mode" = "systemd" ] && command -v systemctl >/dev/null 2>&1; then
    systemctl_cmd stop "$SERVICE_NAME" 2>/dev/null || true
  fi
  if [ "$mode" = "shared" ]; then shared_stop "$dir" >/dev/null 2>&1 || true; fi
  for f in bot.py panels.py qrgen.py gateways.py webapp.py build_release.py \
           install.sh README.md INSTALL.md CHANGELOG.md CONTRIBUTING.md \
           SECURITY.md LICENSE .env.example watchdog.sh .install-state; do
    if [ -f "$SNAP_DIR/code/$f" ]; then cp -a "$SNAP_DIR/code/$f" "$dir/$f"; else rm -f "$dir/$f"; fi
  done
  for f in examples web tests; do
    rm -rf "$dir/$f"
    [ -d "$SNAP_DIR/code/$f" ] && cp -a "$SNAP_DIR/code/$f" "$dir/" || true
  done
  if [ -f "$SNAP_DIR/data/.env" ]; then
    ( umask 077; cp -a "$SNAP_DIR/data/.env" "$dir/.env" ); chmod 600 "$dir/.env"
  fi
  rm -f "$dir"/*.db "$dir"/*.db-wal "$dir"/*.db-shm
  for f in "$SNAP_DIR"/data/*.db "$SNAP_DIR"/data/*.db-wal "$SNAP_DIR"/data/*.db-shm; do
    [ -e "$f" ] && cp -a "$f" "$dir/" || true
  done
  if [ "$mode" = "systemd" ]; then
    local unit_file; unit_file="$(systemd_unit_dir)/$SERVICE_NAME.service"
    if [ -f "$SNAP_DIR/unit.service" ]; then
      mkdir -p "$(dirname "$unit_file")"; cp -a "$SNAP_DIR/unit.service" "$unit_file"
    else
      rm -f "$unit_file"
    fi
    if [ "$NO_START" != "1" ] && command -v systemctl >/dev/null 2>&1; then
      systemctl_cmd daemon-reload 2>/dev/null || true
      if [ "$WAS_RUNNING" = "1" ]; then
        systemctl_cmd start "$SERVICE_NAME" 2>/dev/null \
          && ok "نسخه قبلی دوباره شروع شد." \
          || warn "شروع نسخه قبلی هم ناموفق بود؛ لاگ: journalctl -u $SERVICE_NAME -n 50 --no-pager"
      fi
    fi
  elif [ "$mode" = "shared" ] && [ "$NO_START" != "1" ] && [ "$WAS_RUNNING" = "1" ]; then
    shared_start "$dir" "$py" || warn "شروع نسخه قبلی ناموفق بود؛ لاگ: $dir/bot.log"
  fi
  ok "برگشت به نسخه قبلی انجام شد؛ داده‌ها سالم‌اند."
}

# ---------- نصب / ارتقا (Install / update) ----------
do_install() {
  local mode dir
  mode="$(detect_mode)"
  # دامنه سرویس روی VPS: root یا sudo یعنی سرویس سیستمی؛ وگرنه سرویس کاربری
  if [ "$mode" = "systemd" ]; then
    if is_root; then
      SYSTEMD_SCOPE="system"
    elif sudo_reexec; then
      : # هرگز به اینجا نمی‌رسد (sudo_reexec خودش خارج می‌شود)
    else
      SYSTEMD_SCOPE="user"
      warn "دسترسی مدیر (sudo) نیست؛ سرویس کاربری systemd ساخته می‌شود (بدون نیاز به root)."
    fi
  fi
  dir="$(default_dir "$mode")"
  case "$dir" in /|"$HOME"|"") die "پوشه نصب نامعتبر است: $dir" ;; esac
  ensure_prereqs "$mode"
  PYTHON="$(find_python)" || die "پایتون 3.10 یا بالاتر پیدا نشد."
  ok "پایتون: $PYTHON ($("$PYTHON" -c 'import sys; print(sys.version.split()[0])'))"
  msg "حالت اجرا: $mode${SYSTEMD_SCOPE:+ ($SYSTEMD_SCOPE)} | پوشه نصب: $dir"

  acquire_source
  local existed=0 PRE_CHECK_RC=0
  [ -f "$dir/bot.py" ] && existed=1
  mkdir -p "$dir" || die "ساخت پوشه نصب ممکن نشد: $dir"
  [ -w "$dir" ] || die "پوشه نصب قابل نوشتن نیست: $dir"
  # فضای دیسک (disk sanity)
  local free_kb; free_kb="$(df -Pk "$dir" 2>/dev/null | awk 'NR==2{print $4}')"
  if [ -n "${free_kb:-}" ] && [ "$free_kb" -lt 10240 ] 2>/dev/null; then
    die "فضای دیسک خیلی کم است (کمتر از ۱۰ مگابایت)."
  elif [ -n "${free_kb:-}" ] && [ "$free_kb" -lt 51200 ] 2>/dev/null; then
    warn "فضای دیسک کم است (کمتر از ۵۰ مگابایت)؛ بکاپ‌ها جا می‌خواهند."
  fi

  if [ "$existed" = "1" ]; then
    msg "نصب موجود پیدا شد؛ ارتقا انجام می‌شود و داده‌ها حفظ می‌شوند."
    # توقف قبل از بکاپ/جایگزینی تا دیتابیس یکدست باشد
    if [ "$mode" = "shared" ] && shared_running "$dir"; then
      WAS_RUNNING=1; shared_stop "$dir"
    fi
    if [ "$mode" = "systemd" ] && command -v systemctl >/dev/null 2>&1; then
      if systemctl_cmd is-active --quiet "$SERVICE_NAME" 2>/dev/null; then WAS_RUNNING=1; fi
      if [ "$NO_START" != "1" ]; then systemctl_cmd stop "$SERVICE_NAME" 2>/dev/null || true; fi
    fi
    backup_data "$dir"
    snapshot_install "$dir"
    PRE_CHECK_RC="$(setup_check_local_rc "$dir" "$PYTHON")"
  fi

  copy_source "$SRC_DIR" "$dir"
  ensure_env "$dir"
  write_state "$dir" "$mode" "$PYTHON"
  write_watchdog "$dir" "$PYTHON"
  ok "فایل‌ها نصب شدند."

  local check_rc=0
  run_setup_check "$dir" "$PYTHON" || check_rc=$?
  if [ "$check_rc" = "2" ] && [ "$existed" = "1" ] && [ "$PRE_CHECK_RC" != "2" ]; then
    rollback_install "$dir" "$mode" "$PYTHON"
    die "ارتقا به‌خاطر مشکل محلی نسخه جدید لغو و نسخه قبلی برگردانده شد."
  fi

  # کد راه‌اندازی ادمین اول (first-admin setup code)
  if [ "$MAKE_SETUP_CODE" = "1" ]; then
    ( cd "$dir" && "$PYTHON" bot.py --make-setup-code )
  elif is_tty && [ "$existed" != "1" ] && confirm "کد راه‌اندازی ادمین اول ساخته شود؟"; then
    ( cd "$dir" && "$PYTHON" bot.py --make-setup-code )
  else
    msg "👑 صاحب توکن BotFather ربات را استارت کند تا صاحب ربات شود (اولین /start)."
    msg "برای امنیت بیشتر می‌توانید کد راه‌اندازی بسازید: cd \"$dir\" && \"$PYTHON\" bot.py --make-setup-code"
    msg "بعد کد چاپ‌شده را در ربات بفرستید: ‎/claim <code>‎ (یک ساعت اعتبار دارد)."
  fi

  local start_rc=0
  case "$mode" in
    systemd) systemd_install "$dir" "$PYTHON" || start_rc=$? ;;
    shared)
      if [ "$NO_START" = "1" ]; then
        msg "حالت --no-start: ربات شروع نشد و کرون نگهبان نصب نشد."
        if [ -n "${MASHTI_CRONTAB_FILE:-}" ]; then cron_install_watchdog "$dir"; fi
      else
        cron_install_watchdog "$dir"
        shared_start "$dir" "$PYTHON" || start_rc=$?
      fi ;;
    cron)
      print_cron_lines "$dir" "$PYTHON"
      [ "$NO_START" = "1" ] && msg "حالت --no-start: فقط دستورهای کرون چاپ شدند." ;;
  esac
  if [ "$start_rc" != "0" ]; then
    if [ "$existed" = "1" ]; then
      rollback_install "$dir" "$mode" "$PYTHON"
      die "شروع نسخه جدید ناموفق بود؛ نسخه قبلی برگردانده شد."
    fi
    die "شروع ربات ناموفق بود؛ لاگ بالا را ببینید و دوباره تلاش کنید."
  fi

  msg ""
  ok "نصب تمام شد 🎉"
  msg "پوشه نصب: $dir"
  if [ "$mode" = "systemd" ]; then
    if [ "$SYSTEMD_SCOPE" = "user" ]; then
      msg "مدیریت سرویس: systemctl --user status|restart|stop $SERVICE_NAME"
      msg "لاگ: journalctl --user -u $SERVICE_NAME -f"
    else
      msg "مدیریت سرویس: sudo systemctl status|restart|stop $SERVICE_NAME"
      msg "لاگ: journalctl -u $SERVICE_NAME -f"
    fi
  fi
  msg "وضعیت: $dir/install.sh status   |   راه‌اندازی دوباره: $dir/install.sh restart   |   توقف: $dir/install.sh stop"
  msg "قدم بعدی: در ربات ‎/admin‎ بزنید، پنل فروش (مثلاً ردوکس) و پلن‌ها و کارت پرداخت را تنظیم کنید و یک خرید آزمایشی بگیرید."
}

# ---------- مدیریت (Status / restart / stop / uninstall) ----------
resolve_mgmt() {
  local dir
  dir="$(locate_install)" || die "نصب مشتی بات پیدا نشد. با --dir مسیر نصب را بدهید."
  MGMT_DIR="$dir"
  MGMT_MODE="$(state_get MODE "$dir")"
  [ -n "$MGMT_MODE" ] || MGMT_MODE="$(detect_mode)"
  local saved_service; saved_service="$(state_get SERVICE "$dir")"
  [ -n "$saved_service" ] && SERVICE_NAME="$saved_service"
  SYSTEMD_SCOPE="$(state_get SCOPE "$dir")"
  if [ "$MGMT_MODE" = "systemd" ] && [ -z "$SYSTEMD_SCOPE" ]; then
    if [ -f "/etc/systemd/system/$SERVICE_NAME.service" ] || is_root; then
      SYSTEMD_SCOPE="system"
    else
      SYSTEMD_SCOPE="user"
    fi
  fi
  MGMT_PY="$(state_get PYTHON "$dir")"
  [ -n "$MGMT_PY" ] && [ -x "$MGMT_PY" ] || MGMT_PY="$(find_python || echo python3)"
}

# دستورهای تغییردهنده سرویس سیستمی به root/sudo نیاز دارند
mgmt_require_privilege() {
  [ "$MGMT_MODE" = "systemd" ] || return 0
  [ "$SYSTEMD_SCOPE" = "system" ] || return 0
  is_root && return 0
  if sudo_reexec; then return 0; fi
  die "برای این کار دسترسی مدیر لازم است؛ با sudo اجرا کنید: sudo $MGMT_DIR/install.sh $CMD --dir \"$MGMT_DIR\""
}

do_status() {
  resolve_mgmt
  local ver; ver="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' "$MGMT_DIR/bot.py" | head -n1)"
  msg "مشتی بات نسخه ${ver:-نامشخص} | حالت: $MGMT_MODE${SYSTEMD_SCOPE:+ ($SYSTEMD_SCOPE)} | پوشه: $MGMT_DIR"
  msg "پایتون: $MGMT_PY"
  if [ -f "$MGMT_DIR/.env" ]; then
    msg ".env: هست (دسترسی $(stat -c '%a' "$MGMT_DIR/.env" 2>/dev/null || echo '?'))"
  else warn ".env نیست!"; fi
  [ -f "$MGMT_DIR/mashti_bot.db" ] && msg "دیتابیس: هست ($(du -h "$MGMT_DIR/mashti_bot.db" | cut -f1))" || msg "دیتابیس: هنوز ساخته نشده"
  case "$MGMT_MODE" in
    systemd)
      if command -v systemctl >/dev/null 2>&1; then
        msg "سرویس $SERVICE_NAME: $(systemctl_cmd is-active "$SERVICE_NAME" 2>/dev/null || echo نامشخص)"
        if [ "$SYSTEMD_SCOPE" = "user" ]; then msg "لاگ: journalctl --user -u $SERVICE_NAME -f"
        else msg "لاگ: journalctl -u $SERVICE_NAME -f"; fi
        systemctl_cmd --no-pager status "$SERVICE_NAME" 2>/dev/null | head -n 12 || true
      else warn "systemctl نیست."; fi ;;
    shared)
      if shared_running "$MGMT_DIR"; then ok "ربات در حال اجراست (PID $(shared_pid "$MGMT_DIR"))."
      else warn "ربات در حال اجرا نیست. شروع: $MGMT_DIR/install.sh restart"; fi ;;
    cron) msg "حالت کرون: اجرا با چهار کرون cPanel است؛ لاگ را ببینید: tail -f \"$MGMT_DIR/bot.log\"" ;;
  esac
}

do_stop() {
  resolve_mgmt; mgmt_require_privilege
  case "$MGMT_MODE" in
    systemd) systemctl_cmd stop "$SERVICE_NAME" && ok "سرویس متوقف شد." || die "توقف سرویس ناموفق بود؛ لاگ: journalctl -u $SERVICE_NAME -n 50 --no-pager" ;;
    shared) shared_stop "$MGMT_DIR"; cron_remove_watchdog "$MGMT_DIR"; msg "کرون نگهبان هم برداشته شد تا ربات خودکار برنگردد." ;;
    cron) warn "در حالت کرون، چهار کرون را در cPanel غیرفعال/حذف کنید." ;;
  esac
}

do_restart() {
  resolve_mgmt; mgmt_require_privilege
  case "$MGMT_MODE" in
    systemd) systemctl_cmd restart "$SERVICE_NAME" && ok "سرویس راه‌اندازی دوباره شد." || die "راه‌اندازی دوباره ناموفق بود؛ لاگ: journalctl -u $SERVICE_NAME -n 50 --no-pager" ;;
    shared) shared_stop "$MGMT_DIR"; cron_install_watchdog "$MGMT_DIR"; shared_start "$MGMT_DIR" "$MGMT_PY" ;;
    cron) warn "در حالت کرون راه‌اندازی دوباره لازم نیست؛ نوبت بعدی کرون خودش اجرا می‌شود." ;;
  esac
}

do_uninstall() {
  resolve_mgmt; mgmt_require_privilege
  local dir="$MGMT_DIR"
  case "$dir" in /|"$HOME"|"") die "مسیر حذف نامعتبر است: $dir" ;; esac
  if [ "$PURGE" = "1" ]; then
    warn "حذف کامل: .env و دیتابیس و همه داده‌های $dir برای همیشه حذف می‌شوند!"
    confirm "مطمئنید؟ حذف کامل انجام شود؟" || die "لغو شد."
  else
    confirm "برنامه حذف شود؟ (.env و دیتابیس و tenants حفظ می‌شوند)" || die "لغو شد."
  fi
  case "$MGMT_MODE" in
    systemd)
      if command -v systemctl >/dev/null 2>&1; then
        systemctl_cmd disable --now "$SERVICE_NAME" 2>/dev/null || true
      fi
      rm -f "$(systemd_unit_dir)/$SERVICE_NAME.service"
      command -v systemctl >/dev/null 2>&1 && systemctl_cmd daemon-reload 2>/dev/null || true ;;
    shared) shared_stop "$dir"; cron_remove_watchdog "$dir" ;;
    cron) warn "چهار کرون را در cPanel دستی حذف کنید." ;;
  esac
  if [ "$PURGE" = "1" ]; then
    rm -rf -- "$dir"
    ok "حذف کامل انجام شد: $dir"
    return 0
  fi
  local f
  for f in bot.py panels.py qrgen.py gateways.py webapp.py build_release.py install.sh \
           README.md INSTALL.md CHANGELOG.md CONTRIBUTING.md SECURITY.md LICENSE \
           .env.example watchdog.sh bot.pid .install-state .watchdog.lock; do
    rm -f "$dir/$f"
  done
  rm -rf "$dir/examples" "$dir/web" "$dir/tests" "$dir/__pycache__"
  ok "برنامه حذف شد. داده‌های شما در $dir حفظ شدند (.env، دیتابیس، tenants، بکاپ‌ها)."
  msg "برای حذف کامل: install.sh uninstall --purge --dir \"$dir\""
}

case "$CMD" in
  install|update) do_install ;;
  status) do_status ;;
  restart) do_restart ;;
  stop) do_stop ;;
  uninstall) do_uninstall ;;
esac
