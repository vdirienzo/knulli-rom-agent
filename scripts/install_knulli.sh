#!/bin/sh
# KnulliROM-Agent installer for KNULLI devices (local or remote over SSH).
set -eu

SCRIPT_DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)
SOURCE_ROOT=$(CDPATH= cd "$SCRIPT_DIR/.." && pwd)

HOST=${KNULLI_HOST:-}
TARGET=/userdata/knulli-rom-agent
STATE_DIR=/userdata/system/knulli-rom-agent
ROMS_DIR=/userdata/roms
ES_SYSTEMS=/usr/share/emulationstation/es_systems.cfg
SCRIPTS_DIR=
WHEEL_DIR=
ENV_FILE=
ICON_SRC="$SOURCE_ROOT/data/knulli-rom-agent.png"
ICON_FILENAME="knulli-rom-agent.png"
SKIP_BOOTSTRAP=0
NO_LAUNCHER=0
NO_RESTART=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: install_knulli.sh [options]

Options:
  --host HOST          Run remote operations over SSH/rsync (default: KNULLI_HOST or local)
  --target DIR         Installation directory (default: /userdata/knulli-rom-agent)
  --state-dir DIR      State directory (default: /userdata/system/knulli-rom-agent)
  --roms-dir DIR       ROMs root directory (default: /userdata/roms)
  --es-systems PATH    EmulationStation systems file
  --scripts-dir DIR    Override the detected scripts directory
  --wheel-dir DIR      Offline wheels directory for the bootstrap
  --env-file PATH      Explicitly install a local env file as TARGET/.env (optional; contains secrets)
  --skip-bootstrap     Do not run the wheel bootstrap
  --no-launcher        Do not create the launcher, icon or gamelist.xml entry
  --no-restart         Do not restart EmulationStation
  --dry-run            Print the actions without writing anything
  -h, --help           Show this help
EOF
}

error() {
    printf 'error: %s\n' "$*" >&2
}

die() {
    error "$@"
    exit 1
}

need_value() {
    # $1 is the option name; $2 is the remaining argument count
    if [ "$2" -lt 2 ]; then
        error "option $1 requires a value"
        exit 2
    fi
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --host)
            need_value "--host" "$#"
            HOST=$2
            shift 2
            ;;
        --host=*)
            HOST=${1#*=}
            shift
            ;;
        --target)
            need_value "--target" "$#"
            [ -n "$2" ] || { error "--target requires a non-empty value"; exit 2; }
            TARGET=$2
            shift 2
            ;;
        --target=*)
            TARGET=${1#*=}
            [ -n "$TARGET" ] || { error "--target requires a non-empty value"; exit 2; }
            shift
            ;;
        --state-dir)
            need_value "--state-dir" "$#"
            [ -n "$2" ] || { error "--state-dir requires a non-empty value"; exit 2; }
            STATE_DIR=$2
            shift 2
            ;;
        --state-dir=*)
            STATE_DIR=${1#*=}
            [ -n "$STATE_DIR" ] || { error "--state-dir requires a non-empty value"; exit 2; }
            shift
            ;;
        --roms-dir)
            need_value "--roms-dir" "$#"
            [ -n "$2" ] || { error "--roms-dir requires a non-empty value"; exit 2; }
            ROMS_DIR=$2
            shift 2
            ;;
        --roms-dir=*)
            ROMS_DIR=${1#*=}
            [ -n "$ROMS_DIR" ] || { error "--roms-dir requires a non-empty value"; exit 2; }
            shift
            ;;
        --es-systems)
            need_value "--es-systems" "$#"
            [ -n "$2" ] || { error "--es-systems requires a non-empty value"; exit 2; }
            ES_SYSTEMS=$2
            shift 2
            ;;
        --es-systems=*)
            ES_SYSTEMS=${1#*=}
            [ -n "$ES_SYSTEMS" ] || { error "--es-systems requires a non-empty value"; exit 2; }
            shift
            ;;
        --scripts-dir)
            need_value "--scripts-dir" "$#"
            [ -n "$2" ] || { error "--scripts-dir requires a non-empty value"; exit 2; }
            SCRIPTS_DIR=$2
            shift 2
            ;;
        --scripts-dir=*)
            SCRIPTS_DIR=${1#*=}
            [ -n "$SCRIPTS_DIR" ] || { error "--scripts-dir requires a non-empty value"; exit 2; }
            shift
            ;;
        --wheel-dir)
            need_value "--wheel-dir" "$#"
            [ -n "$2" ] || { error "--wheel-dir requires a non-empty value"; exit 2; }
            WHEEL_DIR=$2
            shift 2
            ;;
        --wheel-dir=*)
            WHEEL_DIR=${1#*=}
            [ -n "$WHEEL_DIR" ] || { error "--wheel-dir requires a non-empty value"; exit 2; }
            shift
            ;;
        --env-file)
            need_value "--env-file" "$#"
            [ -n "$2" ] || { error "--env-file requires a non-empty value"; exit 2; }
            ENV_FILE=$2
            shift 2
            ;;
        --env-file=*)
            ENV_FILE=${1#*=}
            [ -n "$ENV_FILE" ] || { error "--env-file requires a non-empty value"; exit 2; }
            shift
            ;;
        --skip-bootstrap)
            SKIP_BOOTSTRAP=1
            shift
            ;;
        --no-launcher)
            NO_LAUNCHER=1
            shift
            ;;
        --no-restart)
            NO_RESTART=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            if [ "$#" -gt 0 ]; then
                error "unexpected argument: $1"
                exit 2
            fi
            ;;
        *)
            error "unknown option: $1"
            usage >&2
            exit 2
            ;;
    esac
done

make_absolute() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s/%s\n' "$(pwd)" "$1" ;;
    esac
}

normalize_path() {
    npath=$(make_absolute "$1")
    while [ "$npath" != "/" ] && [ "${npath%/}" != "$npath" ]; do
        npath=${npath%/}
    done
    printf '%s\n' "$npath"
}

TARGET=$(normalize_path "$TARGET")
STATE_DIR=$(normalize_path "$STATE_DIR")
ROMS_DIR=$(normalize_path "$ROMS_DIR")
ES_SYSTEMS=$(normalize_path "$ES_SYSTEMS")
if [ -n "$SCRIPTS_DIR" ]; then
    SCRIPTS_DIR=$(normalize_path "$SCRIPTS_DIR")
fi
if [ -n "$WHEEL_DIR" ]; then
    WHEEL_DIR=$(normalize_path "$WHEEL_DIR")
fi
if [ -n "$ENV_FILE" ]; then
    ENV_FILE=$(normalize_path "$ENV_FILE")
fi

say_dry() {
    printf 'dry-run: %s\n' "$*"
}

quote_arg() {
    printf "'"
    printf '%s' "$1" | sed "s/'/'\\\\''/g"
    printf "'"
}

run_on_target() {
    if [ -n "$HOST" ]; then
        BUILD_COMMAND=
        for BUILD_ARG in "$@"; do
            BUILD_Q=$(quote_arg "$BUILD_ARG")
            if [ -z "$BUILD_COMMAND" ]; then
                BUILD_COMMAND=$BUILD_Q
            else
                BUILD_COMMAND="$BUILD_COMMAND $BUILD_Q"
            fi
        done
        ssh "$HOST" "$BUILD_COMMAND"
    else
        "$@"
    fi
}

have_command() {
    run_on_target sh -c 'command -v "$1" >/dev/null 2>&1' sh "$1"
}

target_path_exists() {
    if [ -n "$HOST" ]; then
        run_on_target sh -c 'test -e "$1"' sh "$1"
    else
        [ -e "$1" ]
    fi
}

target_file_exists() {
    if [ -n "$HOST" ]; then
        run_on_target sh -c 'test -f "$1"' sh "$1"
    else
        [ -f "$1" ]
    fi
}

check_python_version() {
    if ! have_command python3; then
        if [ -n "$HOST" ]; then
            die "python3 was not found on $HOST"
        fi
        die "python3 was not found in PATH"
    fi
    py_version=$(run_on_target python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null) || {
        die "could not determine the python3 version"
    }
    py_major=${py_version%%.*}
    py_minor=${py_version#*.}
    case "$py_major" in
        ''|*[!0-9]*)
            die "could not parse the python3 version: $py_version"
            ;;
    esac
    case "$py_minor" in
        ''|*[!0-9]*)
            die "could not parse the python3 version: $py_version"
            ;;
    esac
    if [ "$py_major" -lt 3 ] || { [ "$py_major" -eq 3 ] && [ "$py_minor" -lt 10 ]; }; then
        die "Python 3.10 or newer is required (found $py_version)"
    fi
}

check_disk_usage() {
    disk_usage=$(run_on_target df -P "$ROMS_DIR" 2>/dev/null | awk 'NR==2 { gsub(/%/, "", $5); print $5 }' 2>/dev/null) || disk_usage=""
    case "$disk_usage" in
        ''|*[!0-9]*)
            return 0
            ;;
    esac
    if [ "$disk_usage" -gt 90 ]; then
        printf 'warning: %s usage is %s%% (above 90%%); the installation is small and will continue, but large downloads may be blocked by the space check.\n' "$ROMS_DIR" "$disk_usage"
    fi
}

copy_file_atomic() {
    copy_src=$1
    copy_dest=$2
    copy_tmp="${copy_dest}.tmp.$$"
    if [ -n "$HOST" ]; then
        if ! ssh "$HOST" "cat > $(quote_arg "$copy_tmp")" < "$copy_src"; then
            ssh "$HOST" "rm -f $(quote_arg "$copy_tmp")" 2>/dev/null || true
            return 1
        fi
        if ! run_on_target mv -f "$copy_tmp" "$copy_dest"; then
            ssh "$HOST" "rm -f $(quote_arg "$copy_tmp")" 2>/dev/null || true
            return 1
        fi
    else
        if ! cp "$copy_src" "$copy_tmp"; then
            rm -f "$copy_tmp" 2>/dev/null || true
            return 1
        fi
        if ! mv -f "$copy_tmp" "$copy_dest"; then
            rm -f "$copy_tmp" 2>/dev/null || true
            return 1
        fi
    fi
}

write_file_atomic() {
    wf_dest=$1
    wf_content=$2
    wf_tmp="${wf_dest}.tmp.$$"
    if [ -n "$HOST" ]; then
        if ! printf '%s\n' "$wf_content" | ssh "$HOST" "cat > $(quote_arg "$wf_tmp")"; then
            ssh "$HOST" "rm -f $(quote_arg "$wf_tmp")" 2>/dev/null || true
            return 1
        fi
        if ! run_on_target mv -f "$wf_tmp" "$wf_dest"; then
            ssh "$HOST" "rm -f $(quote_arg "$wf_tmp")" 2>/dev/null || true
            return 1
        fi
    else
        if ! printf '%s\n' "$wf_content" > "$wf_tmp"; then
            rm -f "$wf_tmp" 2>/dev/null || true
            return 1
        fi
        if ! mv -f "$wf_tmp" "$wf_dest"; then
            rm -f "$wf_tmp" 2>/dev/null || true
            return 1
        fi
    fi
}

detect_scripts_dir() {
    if [ -n "$SCRIPTS_DIR" ]; then
        DETECTED_SCRIPTS_DIR=$SCRIPTS_DIR
        return 0
    fi
    es_text=$(run_on_target cat "$ES_SYSTEMS" 2>/dev/null) || es_text=""
    if [ -n "$es_text" ]; then
        detected=$(printf '%s' "$es_text" | python3 -c '
import re
import sys

roms = sys.argv[1].rstrip("/")
text = sys.stdin.read()
entries = []
xml_blocks = re.findall(r"<system\b[^>]*>(.*?)</system>", text, re.DOTALL | re.IGNORECASE)
if xml_blocks:
    for block in xml_blocks:
        name_match = re.search(r"<name\b[^>]*>(.*?)</name>", block, re.DOTALL | re.IGNORECASE)
        ext_match = re.search(r"<extension\b[^>]*>(.*?)</extension>", block, re.DOTALL | re.IGNORECASE)
        name = name_match.group(1).strip().lower() if name_match else ""
        ext = ext_match.group(1).lower() if ext_match else ""
        entries.append((name, ext))
else:
    blocks = re.split(r"(?m)^[ \t]*-[ \t]+(?=name[ \t]*:)", text)
    for block in blocks[1:] if len(blocks) > 1 else []:
        quote_chars = chr(34) + chr(39)
        name_match = re.search(
            "(?m)^[ \\t]*name[ \\t]*:[ \\t]*[" + quote_chars + "]?([^" + quote_chars + "\\s#]+)",
            block,
        )
        ext_match = re.search("(?m)^[ \\t]*extension[ \\t]*:(.*)$", block)
        name = name_match.group(1).strip().lower() if name_match else ""
        ext = ext_match.group(1).lower() if ext_match else ""
        entries.append((name, ext))
accepted = []
for name, ext in entries:
    if name and re.search(r"\.sh\b", ext):
        accepted.append(name)
if not accepted:
    print(roms + "/ports")
elif "tools" in accepted:
    print(roms + "/tools")
elif "ports" in accepted:
    print(roms + "/ports")
else:
    print(roms + "/" + accepted[0])
' "$ROMS_DIR" 2>/dev/null) || detected=""
        if [ -n "$detected" ]; then
            DETECTED_SCRIPTS_DIR=$detected
            return 0
        fi
    fi
    printf 'warning: could not detect a .sh scripts system from %s; using %s/ports\n' "$ES_SYSTEMS" "$ROMS_DIR" >&2
    DETECTED_SCRIPTS_DIR="$ROMS_DIR/ports"
}

LAUNCHER_TEMPLATE=$(cat <<'EOF'
#!/bin/bash
# KnulliROM-Agent launcher. EmulationStation runs it with /bin/bash.
# No VaixTerm OSK flags: the installed build's on-screen keyboard is unusable.
# Use absolute paths only; the app must work from any CWD.
APP_DIR=@APP_DIR@
STATE_DIR=@STATE_DIR@
LOG="$STATE_DIR/launch.log"
mkdir -p "$STATE_DIR/tmp"
if ! command -v vaixterm >/dev/null 2>&1; then
  echo "vaixterm not found; run from SSH: python3 $APP_DIR/main.py" >>"$LOG"
  exit 1
fi
if [ ! -d "$APP_DIR/vendor/rich" ]; then
  # Pre-seed fallback: bootstrap again if vendor/ is missing or incomplete.
  /bin/bash "$APP_DIR/scripts/bootstrap.sh" >>"$LOG" 2>&1 || exit 1
fi
exec vaixterm -e "python3 $APP_DIR/main.py" --no-credit -s 14
EOF
)

render_launcher() {
    printf '%s\n' "$LAUNCHER_TEMPLATE" | python3 -c '
import sys

text = sys.stdin.read()
quote = chr(39)
backslash = chr(92)
safe = set("._/-")

def render(value):
    if value and value.isascii() and all(ch.isalnum() or ch in safe for ch in value):
        return value
    return quote + value.replace(quote, quote + backslash + quote + quote) + quote

sys.stdout.write(text.replace("@APP_DIR@", render(sys.argv[1])).replace("@STATE_DIR@", render(sys.argv[2])))
' "$TARGET" "$STATE_DIR"
}

GAMELIST_PY=$(cat <<'PY'
import os
import sys
import tempfile
import xml.etree.ElementTree as ET

ENTRY_PATH = "./KnulliROM-Agent.sh"
ENTRY_NAME = "KnulliROM-Agent"
ENTRY_IMAGE = "./images/knulli-rom-agent.png"
ENTRY_DESC = (
    "ROM search, download and file organization assistant for KNULLI, with explicit "
    "user confirmation, checksum verification and a gamepad-driven on-screen keyboard."
)


def child_text(element, tag):
    child = element.find(tag)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def ensure_child(element, tag, text):
    child = element.find(tag)
    if child is None:
        child = ET.SubElement(element, tag)
    child.text = text
    return child


def update_gamelist(path):
    if os.path.exists(path) and not os.path.isfile(path):
        raise ValueError("gamelist path is not a regular file: %s" % path)
    data = b""
    if os.path.isfile(path):
        with open(path, "rb") as handle:
            data = handle.read()
    if data.strip():
        try:
            root = ET.fromstring(data)
        except ET.ParseError as exc:
            raise ValueError("invalid gamelist.xml: %s" % exc)
        if root.tag != "gameList":
            raise ValueError("unexpected gamelist.xml root element: %s" % root.tag)
    else:
        root = ET.Element("gameList")
    matches = []
    for game in list(root.findall("game")):
        game_path = child_text(game, "path")
        game_name = child_text(game, "name")
        if game_path in (ENTRY_PATH, "KnulliROM-Agent.sh") or game_name == ENTRY_NAME:
            matches.append(game)
    if matches:
        target_game = matches[0]
        ensure_child(target_game, "path", ENTRY_PATH)
        ensure_child(target_game, "name", ENTRY_NAME)
        ensure_child(target_game, "image", ENTRY_IMAGE)
        if not child_text(target_game, "desc"):
            ensure_child(target_game, "desc", ENTRY_DESC)
        for duplicate in matches[1:]:
            root.remove(duplicate)
    else:
        game = ET.SubElement(root, "game")
        ET.SubElement(game, "path").text = ENTRY_PATH
        ET.SubElement(game, "name").text = ENTRY_NAME
        ET.SubElement(game, "desc").text = ENTRY_DESC
        ET.SubElement(game, "image").text = ENTRY_IMAGE
        ET.SubElement(game, "developer").text = "Local"
        ET.SubElement(game, "genre").text = "Utility"
    payload = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if not payload.endswith(b"\n"):
        payload += b"\n"
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix=".gamelist.xml.tmp.", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(temporary, path)
        temporary = ""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def main():
    if len(sys.argv) != 2:
        sys.stderr.write("error: gamelist helper expects one path\n")
        return 2
    try:
        update_gamelist(sys.argv[1])
    except Exception as exc:
        sys.stderr.write("error: could not update gamelist.xml: %s\n" % exc)
        return 1
    return 0


sys.exit(main())
PY
)

update_gamelist() {
    gamelist_path=$1
    if ! printf '%s' "$GAMELIST_PY" | run_on_target python3 - "$gamelist_path"; then
        return 1
    fi
}

# Resolve canonical paths to decide whether source and target are the same tree.
SOURCE_CANON=$(CDPATH= cd "$SOURCE_ROOT" && pwd -P)
if [ -d "$TARGET" ]; then
    TARGET_CANON=$(CDPATH= cd "$TARGET" && pwd -P)
else
    TARGET_CANON=$TARGET
fi
if [ "$SOURCE_CANON" = "$TARGET_CANON" ]; then
    SAME_TREE=1
else
    SAME_TREE=0
fi

STATE_EXCLUDE=
case "$STATE_DIR" in
    "$SOURCE_ROOT"/*)
        STATE_EXCLUDE=${STATE_DIR#"$SOURCE_ROOT"/}
        ;;
esac

check_python_version
check_disk_usage

if [ "$SAME_TREE" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        say_dry "source and target are the same directory; skipping code synchronization and configuration copy"
    else
        printf 'source and target are the same directory; skipping code synchronization and configuration copy\n'
    fi
else
    if [ "$DRY_RUN" -eq 1 ]; then
        if [ -n "$HOST" ]; then
            say_dry "would synchronize $SOURCE_ROOT/ to $HOST:$TARGET/"
        else
            say_dry "would synchronize $SOURCE_ROOT/ to $TARGET/"
        fi
        if target_path_exists "$TARGET/config.yaml"; then
            say_dry "would preserve existing $TARGET/config.yaml and write the new configuration to $TARGET/config.yaml.new"
        else
            say_dry "would copy configuration to $TARGET/config.yaml"
        fi
    else
        run_on_target mkdir -p "$TARGET" || die "could not create target directory $TARGET"
        set -- rsync --recursive --times --whole-file --no-perms --no-owner --no-group --delete \
            --exclude=__pycache__ --exclude='*.pyc' --exclude=.git --exclude=.pytest_cache \
            --exclude=tests --exclude=docs --exclude=PROMPT.md --exclude=plan.md \
            --exclude=plan-gap-analysis.md --exclude=vendor --exclude=.env \
            --exclude=config.yaml --exclude='*.log' --exclude='.state.*'
        if [ -n "$STATE_EXCLUDE" ]; then
            set -- "$@" "--exclude=$STATE_EXCLUDE"
        fi
        if [ -n "$HOST" ]; then
            set -- "$@" "$SOURCE_ROOT/" "$HOST:$TARGET/"
        else
            set -- "$@" "$SOURCE_ROOT/" "$TARGET/"
        fi
        if ! "$@"; then
            die "code synchronization failed"
        fi
        src_config="$SOURCE_ROOT/config.yaml"
        if [ -f "$src_config" ]; then
            if target_path_exists "$TARGET/config.yaml"; then
                copy_file_atomic "$src_config" "$TARGET/config.yaml.new" || die "could not write $TARGET/config.yaml.new"
                printf 'warning: existing configuration preserved at %s; new configuration written to %s\n' "$TARGET/config.yaml" "$TARGET/config.yaml.new"
            else
                copy_file_atomic "$src_config" "$TARGET/config.yaml" || die "could not write $TARGET/config.yaml"
                printf 'configuration written to %s\n' "$TARGET/config.yaml"
            fi
        else
            printf 'warning: source configuration %s was not found\n' "$src_config" >&2
        fi
    fi
fi

if [ -n "$ENV_FILE" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        say_dry "would install explicit environment file $ENV_FILE to $TARGET/.env"
    else
        if [ ! -f "$ENV_FILE" ]; then
            die "environment file not found: $ENV_FILE"
        fi
        if [ "$ENV_FILE" != "$TARGET/.env" ]; then
            copy_file_atomic "$ENV_FILE" "$TARGET/.env" || die "could not install environment file $TARGET/.env"
            run_on_target chmod 600 "$TARGET/.env" 2>/dev/null || true
            printf 'environment file installed: %s/.env\n' "$TARGET"
            printf 'warning: %s/.env may be readable over SMB/exFAT; prefer an environment variable on the console\n' "$TARGET" >&2
        fi
    fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
    say_dry "would create state directories $STATE_DIR and $STATE_DIR/tmp"
else
    run_on_target mkdir -p "$STATE_DIR" "$STATE_DIR/tmp" || die "could not create state directory $STATE_DIR"
fi

if [ "$SKIP_BOOTSTRAP" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        say_dry "bootstrap skipped (--skip-bootstrap)"
    else
        printf 'wheel bootstrap skipped (--skip-bootstrap)\n'
    fi
elif [ "$DRY_RUN" -eq 1 ]; then
    if [ -n "$WHEEL_DIR" ]; then
        say_dry "would run sh $TARGET/scripts/bootstrap.sh --vendor $TARGET/vendor --wheel-dir $WHEEL_DIR"
    else
        say_dry "would run sh $TARGET/scripts/bootstrap.sh --vendor $TARGET/vendor"
    fi
else
    if [ -n "$WHEEL_DIR" ]; then
        run_on_target sh "$TARGET/scripts/bootstrap.sh" --vendor "$TARGET/vendor" --wheel-dir "$WHEEL_DIR" || die "wheel bootstrap failed"
    else
        run_on_target sh "$TARGET/scripts/bootstrap.sh" --vendor "$TARGET/vendor" || die "wheel bootstrap failed"
    fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
    say_dry "would verify python3 $TARGET/main.py --version from /"
else
    if ! run_on_target sh -c 'cd / && PYTHONDONTWRITEBYTECODE=1 python3 "$1/main.py" --version' sh "$TARGET"; then
        die "installed application failed to report its version"
    fi
fi

LAUNCHER_CREATED=0
WOULD_CREATE_LAUNCHER=0
if [ "$NO_LAUNCHER" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        say_dry "launcher skipped (--no-launcher)"
    else
        printf 'launcher skipped (--no-launcher)\n'
    fi
else
    detect_scripts_dir
    SCRIPTS_DIR=$DETECTED_SCRIPTS_DIR
    if [ "$DRY_RUN" -eq 1 ]; then
        if have_command vaixterm; then
            WOULD_CREATE_LAUNCHER=1
            if [ ! -f "$ICON_SRC" ]; then
                die "icon file not found: $ICON_SRC"
            fi
            if [ "$(basename "$SCRIPTS_DIR")" = "tools" ] && target_file_exists "$ROMS_DIR/ports/KnulliROM-Agent.sh"; then
                say_dry "would remove old Ports launcher $ROMS_DIR/ports/KnulliROM-Agent.sh"
            fi
            if [ "$(basename "$SCRIPTS_DIR")" = "tools" ] && target_file_exists "$ROMS_DIR/ports/images/$ICON_FILENAME"; then
                say_dry "would remove old Ports icon $ROMS_DIR/ports/images/$ICON_FILENAME"
            fi
            say_dry "would install icon $ICON_SRC to $SCRIPTS_DIR/images/$ICON_FILENAME"
            say_dry "would create launcher $SCRIPTS_DIR/KnulliROM-Agent.sh"
            say_dry "would update $SCRIPTS_DIR/gamelist.xml"
        else
            printf 'warning: vaixterm was not found in PATH; launcher not created\n'
            printf 'from SSH run: python3 "%s/main.py"\n' "$TARGET"
        fi
    else
        if have_command vaixterm; then
            if [ ! -f "$ICON_SRC" ]; then
                die "icon file not found: $ICON_SRC"
            fi
            run_on_target mkdir -p "$SCRIPTS_DIR" "$SCRIPTS_DIR/images" || die "could not create scripts directory $SCRIPTS_DIR"
            if [ "$(basename "$SCRIPTS_DIR")" = "tools" ] && target_file_exists "$ROMS_DIR/ports/KnulliROM-Agent.sh"; then
                run_on_target rm -f "$ROMS_DIR/ports/KnulliROM-Agent.sh" || die "could not remove old Ports launcher"
                printf 'removed old Ports launcher: %s\n' "$ROMS_DIR/ports/KnulliROM-Agent.sh"
            fi
            if [ "$(basename "$SCRIPTS_DIR")" = "tools" ] && target_file_exists "$ROMS_DIR/ports/images/$ICON_FILENAME"; then
                run_on_target rm -f "$ROMS_DIR/ports/images/$ICON_FILENAME" || die "could not remove old Ports icon"
                printf 'removed old Ports icon: %s\n' "$ROMS_DIR/ports/images/$ICON_FILENAME"
            fi
            copy_file_atomic "$ICON_SRC" "$SCRIPTS_DIR/images/$ICON_FILENAME" || die "could not install menu icon $SCRIPTS_DIR/images/$ICON_FILENAME"
            printf 'icon installed: %s/images/%s\n' "$SCRIPTS_DIR" "$ICON_FILENAME"
            launcher_content=$(render_launcher)
            write_file_atomic "$SCRIPTS_DIR/KnulliROM-Agent.sh" "$launcher_content" || die "could not write launcher $SCRIPTS_DIR/KnulliROM-Agent.sh"
            update_gamelist "$SCRIPTS_DIR/gamelist.xml" || die "could not update $SCRIPTS_DIR/gamelist.xml"
            LAUNCHER_CREATED=1
            printf 'launcher installed: %s/KnulliROM-Agent.sh\n' "$SCRIPTS_DIR"
            printf 'open KnulliROM-Agent from %s with East (A) after EmulationStation refreshes\n' "$(basename "$SCRIPTS_DIR")"
        else
            printf 'warning: vaixterm was not found in PATH; launcher not created\n'
            printf 'from SSH run: python3 "%s/main.py"\n' "$TARGET"
        fi
    fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$NO_RESTART" -eq 1 ]; then
        say_dry "would skip EmulationStation restart (--no-restart)"
    elif [ "$WOULD_CREATE_LAUNCHER" -eq 1 ]; then
        say_dry "would restart EmulationStation with knulli-es-swissknife --restart"
    fi
else
    if [ "$NO_RESTART" -eq 1 ]; then
        printf 'EmulationStation restart skipped (--no-restart)\n'
    elif [ "$LAUNCHER_CREATED" -eq 1 ]; then
        if have_command knulli-es-swissknife; then
            if ! run_on_target knulli-es-swissknife --restart; then
                printf 'warning: EmulationStation restart failed; restart it manually\n' >&2
            fi
        elif run_on_target sh -c '[ -x /etc/init.d/S31emulationstation ]'; then
            if ! run_on_target /etc/init.d/S31emulationstation restart; then
                printf 'warning: EmulationStation restart failed; restart it manually\n' >&2
            fi
        else
            printf 'warning: EmulationStation restart command not found; restart EmulationStation manually\n' >&2
        fi
    fi
fi
