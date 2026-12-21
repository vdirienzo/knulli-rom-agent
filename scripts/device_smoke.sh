#!/bin/sh
# KnulliROM-Agent device smoke test: no pytest, no pip, no mandatory network.
set -u

export LANG=
export LC_ALL=
export LC_MESSAGES=
export PYTHONDONTWRITEBYTECODE=1

SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
APP_DIR=$(CDPATH= cd "$SCRIPT_DIR/.." && pwd)
ONLINE=0
FAILED=0

usage() {
    cat <<'EOF'
Usage: device_smoke.sh [options]

Options:
  --app-dir DIR   Application root directory (default: project root)
  --online        Also run the optional real-network search in dry-run mode
  -h, --help      Show this help
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --app-dir)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                printf 'error: --app-dir requires a non-empty value\n' >&2
                exit 2
            fi
            APP_DIR=$2
            shift 2
            ;;
        --app-dir=*)
            APP_DIR=${1#*=}
            if [ -z "$APP_DIR" ]; then
                printf 'error: --app-dir requires a non-empty value\n' >&2
                exit 2
            fi
            shift
            ;;
        --online)
            ONLINE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf 'error: unknown option: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

case "$APP_DIR" in
    /*) ;;
    *) APP_DIR=$(pwd)/$APP_DIR ;;
esac
while [ "$APP_DIR" != "/" ] && [ "${APP_DIR%/}" != "$APP_DIR" ]; do
    APP_DIR=${APP_DIR%/}
done

if [ ! -f "$APP_DIR/main.py" ]; then
    printf 'FAIL: main.py not found under %s\n' "$APP_DIR"
    exit 1
fi

TMP=
cleanup() {
    if [ -n "$TMP" ] && [ -d "$TMP" ]; then
        rm -rf "$TMP"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

pass() {
    printf 'PASS: %s\n' "$*"
}

fail() {
    printf 'FAIL: %s\n' "$*"
    FAILED=1
}

skip() {
    printf 'SKIP: %s\n' "$*"
}

if ! command -v python3 >/dev/null 2>&1; then
    fail "python3 was not found in PATH"
    exit 1
fi

PY_VERSION=$(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null) || PY_VERSION=""
printf 'Python version: %s\n' "${PY_VERSION:-unknown}"
if [ -z "$PY_VERSION" ]; then
    fail "could not determine the Python version"
else
    PY_MAJOR=${PY_VERSION%%.*}
    PY_REST=${PY_VERSION#*.}
    PY_MINOR=${PY_REST%%.*}
    case "$PY_MAJOR" in
        ''|*[!0-9]*) fail "could not parse Python version $PY_VERSION" ;;
        *)
            case "$PY_MINOR" in
                ''|*[!0-9]*) fail "could not parse Python version $PY_VERSION" ;;
                *)
                    if [ "$PY_MAJOR" -gt 3 ] || { [ "$PY_MAJOR" -eq 3 ] && [ "$PY_MINOR" -ge 10 ]; }; then
                        pass "Python version $PY_VERSION is 3.10 or newer"
                    else
                        fail "Python 3.10 or newer is required (found $PY_VERSION)"
                    fi
                    ;;
            esac
            ;;
    esac
fi

version_out=$(python3 "$APP_DIR/main.py" --version 2>&1)
version_rc=$?
if [ "$version_rc" -eq 0 ] && printf '%s\n' "$version_out" | grep -q 'KnulliROM-Agent'; then
    pass "main.py --version (${version_out})"
else
    fail "main.py --version exited with $version_rc: $version_out"
fi

TMP=$(mktemp -d "${TMPDIR:-/tmp}/knulli-smoke.XXXXXX") || {
    printf 'FAIL: could not create temporary directory\n'
    exit 1
}

ROMS="$TMP/roms"
STATE="$TMP/state"
check_out=$(python3 "$APP_DIR/main.py" --check --roms-root "$ROMS" --state-dir "$STATE" 2>&1)
check_rc=$?
if [ "$check_rc" -eq 0 ] && printf '%s\n' "$check_out" | grep -q 'will be created at startup' && [ ! -e "$ROMS" ] && [ ! -e "$STATE" ]; then
    pass "main.py --check with fresh paths reports they will be created and creates nothing"
else
    fail "main.py --check failed (exit $check_rc)"
    printf '%s\n' "$check_out"
fi

OFFLINE_FIXTURE="$APP_DIR/scripts/fixtures/smoke_offline.txt"
if [ ! -f "$OFFLINE_FIXTURE" ]; then
    fail "offline fixture not found: $OFFLINE_FIXTURE"
else
    offline_out=$(python3 "$APP_DIR/main.py" --dry-run --lang es --roms-root "$ROMS" --state-dir "$STATE" < "$OFFLINE_FIXTURE" 2>&1)
    offline_rc=$?
    offline_valid=0
    if printf '%s' "$offline_out" | python3 -c '
import sys

raw = sys.stdin.buffer.read()
try:
    text = raw.decode("utf-8")
except UnicodeDecodeError:
    raise SystemExit(1)
if not text.strip():
    raise SystemExit(1)
if not any(ch in text for ch in "\u00e1\u00e9\u00ed\u00f3\u00fa\u00fc\u00f1"):
    raise SystemExit(1)
lowered = text.lower()
if "d-pad" not in lowered:
    raise SystemExit(1)
if "/" not in text:
    raise SystemExit(1)
if len(text.splitlines()) < 2:
    raise SystemExit(1)
'; then
        offline_valid=1
    fi
    if [ "$offline_rc" -eq 0 ] && [ "$offline_valid" -eq 1 ] && [ ! -e "$ROMS" ] && [ ! -e "$STATE" ]; then
        pass "offline dry-run with smoke_offline.txt (UTF-8 Spanish output, no files written)"
    else
        fail "offline dry-run failed (exit $offline_rc)"
        printf '%s\n' "$offline_out"
    fi
fi

ONLINE_FIXTURE="$APP_DIR/scripts/fixtures/smoke_online.txt"
if [ "$ONLINE" -eq 0 ]; then
    skip "online search not requested (use --online to enable it)"
elif [ ! -f "$ONLINE_FIXTURE" ]; then
    fail "online fixture not found: $ONLINE_FIXTURE"
elif ! python3 -c 'import socket; sock = socket.create_connection(("archive.org", 443), timeout=4); sock.close()' >/dev/null 2>&1; then
    skip "online search skipped (no network access to archive.org)"
else
    ONLINE_ROMS="$TMP/online-roms"
    ONLINE_STATE="$TMP/online-state"
    online_out=$(python3 "$APP_DIR/main.py" --dry-run --lang es --roms-root "$ONLINE_ROMS" --state-dir "$ONLINE_STATE" < "$ONLINE_FIXTURE" 2>&1)
    online_rc=$?
    online_valid=0
    if printf '%s' "$online_out" | python3 -c '
import sys

raw = sys.stdin.buffer.read()
try:
    text = raw.decode("utf-8")
except UnicodeDecodeError:
    raise SystemExit(1)
if not text.strip():
    raise SystemExit(1)
if "\ufffd" in text:
    raise SystemExit(1)
'; then
        online_valid=1
    fi
    if [ "$online_rc" -eq 0 ] && [ "$online_valid" -eq 1 ] && [ ! -e "$ONLINE_ROMS" ] && [ ! -e "$ONLINE_STATE" ]; then
        pass "online dry-run search with smoke_online.txt (no files written)"
    else
        fail "online dry-run search failed (exit $online_rc)"
        printf '%s\n' "$online_out"
    fi
fi

if [ "$FAILED" -ne 0 ]; then
    printf 'device smoke test failed\n'
    exit 1
fi
printf 'device smoke test passed\n'
exit 0
