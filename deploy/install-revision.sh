#!/usr/bin/env bash
# Install one committed revision of server-runner on this host; tools/deploy.py runs it as root.
#
#   install-revision.sh SOURCE REVISION [install|check]
#
# SOURCE is an unpacked `git archive` of REVISION. The script copies the code to a new directory,
# runs the test suite from SOURCE, refuses while a job or the shared browser lock is busy, swaps
# /opt/server-runner (the previous copy stays in /opt/server-runner.prev), installs the units and
# the browser desktop script, reloads systemd, restarts the timers that are enabled and finally
# checks every installed file against the checksums taken from SOURCE before the tests ran.
# Data under /var/lib and config under /etc/server-runner are never touched. "check" stops before
# the swap and only reports what would change.
#
# Test-only overrides: SERVER_RUNNER_PREFIX (a root for all paths), SERVER_RUNNER_SYSTEMCTL,
# SERVER_RUNNER_PYTHON and SERVER_RUNNER_SKIP_TESTS=1.
set -euo pipefail

SOURCE=${1:?source directory}
REVISION=${2:?revision}
MODE=${3:-install}
PREFIX=${SERVER_RUNNER_PREFIX:-}
SYSTEMCTL=${SERVER_RUNNER_SYSTEMCTL:-systemctl}
PYTHON=${SERVER_RUNNER_PYTHON:-python3}

APP_DIR=$PREFIX/opt/server-runner
BROWSER_SCRIPT=$PREFIX/opt/scout-browser/desktop-session.sh
UNIT_DIR=$PREFIX/etc/systemd/system
LOCK=$PREFIX/run/lock/linkedin-browser.lock
# Every server-runner-*.service in deploy/systemd: a running one refuses the deploy (tests/test_deploy.py).
JOBS=(server-runner-scout server-runner-invite server-runner-post server-runner-metrics server-runner-engage
      server-runner-collect server-runner-apply-dou server-runner-apply-companies)
RUNTIME=(server_runner.py runner README.md profile.example.md)
# Exit codes: 1 failed (nothing or everything rolled back), 4 refused because a job or the lock is busy.
BUSY_EXIT=4

say() { printf 'deploy: %s\n' "$*"; }
fail() { printf 'DEPLOY FAIL: %s\n' "$*" >&2; exit 1; }

[[ $REVISION =~ ^[0-9a-f]{40}$ ]] || fail "revision must be a full commit hash"
[[ $MODE == install || $MODE == check ]] || fail "mode must be install or check"
for item in "${RUNTIME[@]}" deploy/systemd deploy/scout-browser/desktop-session.sh; do
    [[ -e $SOURCE/$item ]] || fail "$item is missing from the archive"
done

WORK=$(mktemp -d "${TMPDIR:-/tmp}/server-runner-install.XXXXXX")
NEW=$APP_DIR.new
SWAPPED=0
UNITS_INSTALLED=0
BROWSER_WAS_ENABLED=0
cleanup() {
    status=$?
    if (( status != 0 && SWAPPED )); then
        say "rolling back to the previous install"
        rm -rf "$APP_DIR"
        [[ -d $APP_DIR.prev ]] && mv "$APP_DIR.prev" "$APP_DIR"
        if (( UNITS_INSTALLED )); then
            for unit in "$WORK"/units-before/*; do
                [[ -e $unit ]] && cp -a "$unit" "$UNIT_DIR/"
            done
            for unit in "$WORK"/units-new/*; do
                name=${unit##*/}
                [[ -e $WORK/units-before/$name ]] || rm -f "$UNIT_DIR/$name"
            done
            [[ -e $WORK/desktop-session.sh ]] && cp -a "$WORK/desktop-session.sh" "$BROWSER_SCRIPT"
            if (( BROWSER_WAS_ENABLED )); then
                "$SYSTEMCTL" enable scout-browser.service > /dev/null 2>&1 || true
            fi
            "$SYSTEMCTL" daemon-reload || true
        fi
    elif (( status != 0 )) && [[ ! -e $APP_DIR && -d $APP_DIR.prev ]]; then
        # Stopped right after the installed copy was moved aside, before the swap was recorded: put it back.
        say "restoring the installed copy that was moved aside"
        mv "$APP_DIR.prev" "$APP_DIR"
    fi
    rm -rf "$NEW" "$WORK"
    exit "$status"
}
trap cleanup EXIT

# 1. Checksums of what will be installed, taken before the tests can touch SOURCE.
(cd "$SOURCE" && find "${RUNTIME[@]}" -type f ! -name '*.pyc' -print0 | sort -z | xargs -0 sha256sum) > "$WORK/code.sha256"
(cd "$SOURCE/deploy/systemd" && sha256sum -- *.service *.timer) > "$WORK/units.sha256"
(cd "$SOURCE/deploy/scout-browser" && sha256sum desktop-session.sh) > "$WORK/browser.sha256"
rm -rf "$NEW"
mkdir -p "$NEW"
(cd "$SOURCE" && cp -a "${RUNTIME[@]}" "$NEW/")
find "$NEW" -name __pycache__ -type d -prune -exec rm -rf {} +
printf '%s\n' "$REVISION" > "$NEW/REVISION"
if [[ $(id -u) == 0 ]]; then
    chown -R root:root "$NEW"
fi
chmod -R u=rwX,go=rX "$NEW"

# 2. The suite of this very revision, on this host.
if [[ ${SERVER_RUNNER_SKIP_TESTS:-} != 1 ]]; then
    say "running the test suite of ${REVISION:0:12}"
    (cd "$SOURCE" && "$PYTHON" -B -m unittest discover -s tests) > "$WORK/tests.log" 2>&1 || {
        tail -n 40 "$WORK/tests.log" >&2
        fail "the test suite failed on this host; nothing was installed"
    }
    say "tests passed ($(grep -Eo '^Ran [0-9]+ tests' "$WORK/tests.log" || echo 'count unknown'))"
fi

# 3. Nothing may drive the browser or run a job while the code changes under it.
busy_jobs() {
    local job state
    for job in "${JOBS[@]}"; do
        state=$("$SYSTEMCTL" show -p ActiveState --value "$job.service" 2>/dev/null || echo unknown)
        case $state in
            active|activating|deactivating|reloading) printf '%s(%s) ' "$job" "$state" ;;
        esac
    done
}
busy=$(busy_jobs)
[[ -z $busy ]] || { printf 'DEPLOY REFUSED: running now: %s\n' "$busy" >&2; exit "$BUSY_EXIT"; }
mkdir -p "${LOCK%/*}"
[[ -e $LOCK ]] || : > "$LOCK"
exec 9<"$LOCK"
flock -n 9 || { printf 'DEPLOY REFUSED: %s is held by a job\n' "$LOCK" >&2; exit "$BUSY_EXIT"; }
# A timer may have started a job between the first look and the lock.
busy=$(busy_jobs)
[[ -z $busy ]] || { printf 'DEPLOY REFUSED: running now: %s\n' "$busy" >&2; exit "$BUSY_EXIT"; }

if [[ $MODE == check ]]; then
    if [[ -d $APP_DIR ]]; then
        changes=$(diff -rq -x __pycache__ "$APP_DIR" "$NEW" || true)
        say "check only; code changes against the installed copy:"
        printf '%s\n' "${changes:-  none}"
    else
        say "check only; $APP_DIR does not exist yet"
    fi
    for unit in "$SOURCE"/deploy/systemd/*.service "$SOURCE"/deploy/systemd/*.timer; do
        cmp -s "$unit" "$UNIT_DIR/${unit##*/}" || say "unit would change: ${unit##*/}"
    done
    printf 'CHECK PASS: %s can be installed now\n' "${REVISION:0:12}"
    exit 0
fi

# 4. Swap the code; the cleanup trap restores the previous copy if anything below fails.
rm -rf "$APP_DIR.prev"
mkdir -p "${APP_DIR%/*}"
if [[ -d $APP_DIR ]]; then
    # Until this move has succeeded the installed copy is untouched, and the rollback must leave it so.
    mv "$APP_DIR" "$APP_DIR.prev"
fi
SWAPPED=1
mv "$NEW" "$APP_DIR"
say "code of ${REVISION:0:12} is in $APP_DIR (previous copy: $APP_DIR.prev)"

# 5. Units and the browser desktop script, keeping copies for the rollback.
mkdir -p "$WORK/units-before" "$WORK/units-new" "$UNIT_DIR"
for unit in "$SOURCE"/deploy/systemd/*.service "$SOURCE"/deploy/systemd/*.timer; do
    name=${unit##*/}
    [[ -e $UNIT_DIR/$name ]] && cp -a "$UNIT_DIR/$name" "$WORK/units-before/"
    cp -a "$unit" "$WORK/units-new/"
done
[[ -e $BROWSER_SCRIPT ]] && cp -a "$BROWSER_SCRIPT" "$WORK/desktop-session.sh"
UNITS_INSTALLED=1
install -m 0644 "$SOURCE"/deploy/systemd/*.service "$SOURCE"/deploy/systemd/*.timer "$UNIT_DIR/"
if [[ -d ${BROWSER_SCRIPT%/*} ]]; then
    install -m 0755 "$SOURCE/deploy/scout-browser/desktop-session.sh" "$BROWSER_SCRIPT"
fi
# The browser desktop runs only while a job needs it (StopWhenUnneeded). An older install enabled it
# at boot; that link would keep it needed, and so running, forever.
# The rollback restores that boot start if this install fails later.
# Only the exact state "enabled" is a boot start: without [Install] the unit reports "static",
# and is-enabled succeeds for that too.
if [[ $("$SYSTEMCTL" is-enabled scout-browser.service 2> /dev/null) == enabled ]]; then
    BROWSER_WAS_ENABLED=1
    "$SYSTEMCTL" disable scout-browser.service > /dev/null 2>&1 || true
fi
"$SYSTEMCTL" daemon-reload
for unit in "$SOURCE"/deploy/systemd/*.timer; do
    name=${unit##*/}
    if "$SYSTEMCTL" is-enabled --quiet "$name"; then
        "$SYSTEMCTL" restart "$name"
    else
        say "$name is not enabled; left as it is"
    fi
done

# 6. What is installed must be exactly what the archive held.
(cd "$APP_DIR" && sha256sum --quiet -c "$WORK/code.sha256") || fail "installed code differs from the archive"
(cd "$UNIT_DIR" && sha256sum --quiet -c "$WORK/units.sha256") || fail "installed units differ from the archive"
browser_checked="not installed: no ${BROWSER_SCRIPT%/*}"
if [[ -d ${BROWSER_SCRIPT%/*} ]]; then
    (cd "${BROWSER_SCRIPT%/*}" && sha256sum --quiet -c "$WORK/browser.sha256") \
        || fail "installed desktop-session.sh differs from the archive"
    browser_checked="matches"
fi
[[ $(cat "$APP_DIR/REVISION") == "$REVISION" ]] || fail "REVISION file is wrong"
SWAPPED=0
printf 'VERIFY PASS: %s files and %s units of %s match the archive; desktop-session.sh %s\n' \
    "$(wc -l < "$WORK/code.sha256" | tr -d ' ')" "$(wc -l < "$WORK/units.sha256" | tr -d ' ')" "${REVISION:0:12}" \
    "$browser_checked"
