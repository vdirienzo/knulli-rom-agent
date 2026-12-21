#!/bin/sh
# KnulliROM-Agent bootstrap wrapper: verify Python and install the pinned wheels.
set -eu

SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
ROOT=$(CDPATH= cd "$SCRIPT_DIR/.." && pwd)

if ! command -v python3 >/dev/null 2>&1; then
    echo "error: python3 was not found in PATH" >&2
    exit 1
fi

PY_VERSION=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)
if [ -z "$PY_VERSION" ]; then
    echo "error: could not determine the python3 version" >&2
    exit 1
fi

PY_MAJOR=${PY_VERSION%%.*}
PY_REST=${PY_VERSION#*.}
PY_MINOR=${PY_REST%%.*}

case "$PY_MAJOR" in
    ''|*[!0-9]*)
        echo "error: could not parse the python3 version: $PY_VERSION" >&2
        exit 1
        ;;
esac
case "$PY_MINOR" in
    ''|*[!0-9]*)
        echo "error: could not parse the python3 version: $PY_VERSION" >&2
        exit 1
        ;;
esac

if [ "$PY_MAJOR" -lt 3 ] || { [ "$PY_MAJOR" -eq 3 ] && [ "$PY_MINOR" -lt 10 ]; }; then
    echo "error: Python 3.10 or newer is required (found $PY_VERSION)" >&2
    exit 1
fi

exec python3 "$ROOT/scripts/fetch_wheels.py" "$@"
