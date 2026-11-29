#!/usr/bin/env bash
# One-time switch of a server from the separate recruiter-scout install to server-runner.
# Run as root from an unpacked copy of this repository:  bash deploy/migrate-from-recruiter-scout.sh
# Nothing is deleted: the old code, data, user and unit files stay in the backup and old folders.
set -euo pipefail

SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="/root/server-runner-migration-$STAMP"
UNIT_DIR=/etc/systemd/system
APP_DIR=/opt/server-runner
SCOUT_DATA=/var/lib/server-runner/scout
SCOUT_CONFIG=/etc/server-runner/scout
OLD_DATA=/var/lib/recruiter-scout
OLD_CONFIG=/etc/recruiter-scout
OLD_TIMERS=(recruiter-scout.timer recruiter-scout-invite.timer)
OLD_UNITS=(recruiter-scout.service recruiter-scout.timer recruiter-scout-invite.service recruiter-scout-invite.timer)
NEW_TIMERS=(server-runner-scout.timer server-runner-invite.timer)
POSTER_TIMERS=(server-runner-post.timer server-runner-metrics.timer)
ALL_SERVICES=(recruiter-scout.service recruiter-scout-invite.service server-runner-post.service server-runner-metrics.service)

BROWSER_SCRIPT=/opt/scout-browser/desktop-session.sh
BROWSER_HOME=/var/lib/scout-browser
# Both jobs now read one DeepSeek key; the scout's old key must be the same key, or its account would change.
SHARED_KEY=/etc/server-runner/deepseek-api-key
OLD_KEY=/etc/recruiter-scout/deepseek-api-key
SWITCHING=0
# 1 when the browser started at boot before the migration; the rollback then gives that boot start back.
BROWSER_WAS_ENABLED=0

say() { printf '==> %s\n' "$*"; }

rollback_hint() {
    printf '\nMigration stopped after the switch began. To go back, in this order:\n' >&2
    printf '  systemctl disable --now %s\n' "${NEW_TIMERS[*]}" >&2
    printf '  cp -a %s/units/. %s/ && systemctl daemon-reload\n' "$BACKUP_DIR" "$UNIT_DIR" >&2
    if (( BROWSER_WAS_ENABLED )); then
        printf '  systemctl enable --now scout-browser.service   # it started at boot before the migration\n' >&2
    fi
    printf '  if %s.old-%s exists: rm -rf %s && mv %s.old-%s %s\n' "$APP_DIR" "$STAMP" "$APP_DIR" "$APP_DIR" "$STAMP" "$APP_DIR" >&2
    printf '  cp -a %s/desktop-session.sh %s\n' "$BACKUP_DIR" "$BROWSER_SCRIPT" >&2
    printf '  mv %s %s.rolled-back-%s   # stale copy; the old install keeps using %s, a retry copies afresh\n' \
        "$SCOUT_DATA" "$SCOUT_DATA" "$STAMP" "$OLD_DATA" >&2
    printf '  systemctl enable --now %s %s\n' "${OLD_TIMERS[*]}" "${POSTER_TIMERS[*]}" >&2
    printf 'Old data in %s was never changed; %s/server-runner-before.tgz holds everything else.\n' "$OLD_DATA" "$BACKUP_DIR" >&2
}

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    if (( SWITCHING )); then rollback_hint; fi
    exit 1
}

# True when the scout's old key file holds exactly the key the shared file holds.
same_key() {
    [[ -f "$1" && -f "$2" ]] && cmp -s "$1" "$2"
}

# A Type=oneshot job is "activating" while it runs and "inactive" afterwards, so `is-active` misses it.
# Any state other than inactive or failed (activating, deactivating, auto-restart) means work in progress.
job_in_progress() {
    local state
    state="$(systemctl show -p ActiveState --value "$1")"
    [[ "$state" != inactive && "$state" != failed ]]
}

main() {
    [[ $EUID -eq 0 ]] || fail "run as root"
    [[ -f "$SOURCE/server_runner.py" && -d "$SOURCE/runner" ]] || fail "run from an unpacked server-runner checkout"
    id server-runner >/dev/null 2>&1 || fail "user server-runner does not exist"
    [[ -d "$OLD_DATA/data" ]] || fail "$OLD_DATA/data not found: nothing to migrate"
    same_key "$OLD_KEY" "$SHARED_KEY" || fail "$OLD_KEY and $SHARED_KEY differ or are missing; the scout would change its DeepSeek account"
    for target in "$SCOUT_DATA/scout.sqlite3" "$SCOUT_DATA/invites.sqlite3" "$SCOUT_DATA/profile.local.md"; do
        [[ ! -e "$target" ]] || fail "$target already exists; refusing to overwrite newer data"
    done

    say "Stopping every LinkedIn timer so no job starts during the switch"
    systemctl stop "${OLD_TIMERS[@]}" "${POSTER_TIMERS[@]}"
    for service in "${ALL_SERVICES[@]}"; do
        if job_in_progress "$service"; then
            systemctl start "${OLD_TIMERS[@]}" "${POSTER_TIMERS[@]}"
            fail "$service is running right now ($(systemctl show -p ActiveState --value "$service")); timers restarted, try again after it finishes"
        fi
    done
    # Recorded before anything changes, so the printed rollback knows whether to give the boot start back.
    # Only "enabled" is a boot start; a unit without [Install] reports "static" and also exits 0.
    if [[ $(systemctl is-enabled scout-browser.service 2>/dev/null) == enabled ]]; then BROWSER_WAS_ENABLED=1; fi
    SWITCHING=1
    trap rollback_hint ERR

    say "Backing up code, data, config and units to $BACKUP_DIR"
    install -d -m 0700 "$BACKUP_DIR" "$BACKUP_DIR/units"
    tar -czf "$BACKUP_DIR/server-runner-before.tgz" -C / \
        opt/recruiter-scout opt/server-runner var/lib/recruiter-scout var/lib/server-runner etc/recruiter-scout etc/server-runner
    # deploy/systemd/ now also holds the browser units, which the install step below overwrites.
    for unit in "${OLD_UNITS[@]}" server-runner-post.service server-runner-post.timer server-runner-metrics.service server-runner-metrics.timer \
            scout-browser.service scout-browser-login.service; do
        [[ -e "$UNIT_DIR/$unit" ]] && cp -a "$UNIT_DIR/$unit" "$BACKUP_DIR/units/"
    done
    cp -a "$BROWSER_SCRIPT" "$BACKUP_DIR/desktop-session.sh"
    chmod 0600 "$BACKUP_DIR/server-runner-before.tgz"

    say "Disabling the old recruiter-scout timers before any new timer exists"
    systemctl disable --now "${OLD_TIMERS[@]}"
    for unit in "${OLD_UNITS[@]}"; do
        [[ -e "$UNIT_DIR/$unit" ]] && rm -f "$UNIT_DIR/$unit"
    done
    systemctl daemon-reload

    say "Installing code into $APP_DIR"
    install -d -m 0755 "$APP_DIR.new"
    cp -a "$SOURCE/server_runner.py" "$SOURCE/runner" "$SOURCE/README.md" "$SOURCE/profile.example.md" "$APP_DIR.new/"
    find "$APP_DIR.new" -name __pycache__ -prune -exec rm -rf {} +
    chown -R root:root "$APP_DIR.new"
    chmod -R u=rwX,go=rX "$APP_DIR.new"
    [[ -d "$APP_DIR" ]] && mv "$APP_DIR" "$APP_DIR.old-$STAMP"
    mv "$APP_DIR.new" "$APP_DIR"

    say "Moving scout data to $SCOUT_DATA and config to $SCOUT_CONFIG"
    install -d -m 0700 -o server-runner -g server-runner "$SCOUT_DATA"
    for file in "$OLD_DATA"/data/*.sqlite3* "$OLD_DATA/profile.local.md"; do
        [[ -e "$file" ]] && cp -a "$file" "$SCOUT_DATA/"
    done
    chown -R server-runner:server-runner "$SCOUT_DATA"
    install -d -m 0755 "$SCOUT_CONFIG"
    for name in exclusions.txt queries.txt stack.txt notes.txt; do
        if [[ -e "$OLD_CONFIG/$name" ]]; then
            install -m 0600 -o server-runner -g server-runner "$OLD_CONFIG/$name" "$SCOUT_CONFIG/$name"
        fi
    done

    say "Installing units and the browser session script (used from the next browser restart)"
    install -m 0644 "$SOURCE"/deploy/systemd/*.service "$SOURCE"/deploy/systemd/*.timer "$UNIT_DIR/"
    install -m 0755 -o root -g root "$SOURCE/deploy/scout-browser/desktop-session.sh" "$BROWSER_SCRIPT"
    # The browser now runs only while a job needs it; an old boot start would keep it running forever.
    systemctl disable scout-browser.service > /dev/null 2>&1 || true
    systemctl daemon-reload

    say "Checking that the new code runs as server-runner"
    runuser -u server-runner -- /usr/bin/python3 -B "$APP_DIR/server_runner.py" scout --db "$SCOUT_DATA/scout.sqlite3" list >/dev/null
    runuser -u server-runner -- env HOME=/var/lib/server-runner /usr/bin/python3 -B "$APP_DIR/server_runner.py" post status >/dev/null
    # The browser user only needs to read the code now: the desktop no longer starts the demo page.
    runuser -u scout-browser -- /usr/bin/python3 -B -c "import sys; sys.path.insert(0, '$APP_DIR'); import runner.browser.tidy_tabs"

    say "Enabling the new timers and restarting the poster timers"
    systemctl enable --now "${NEW_TIMERS[@]}"
    systemctl start "${POSTER_TIMERS[@]}"

    say "Verifying exactly one active timer per job"
    for pair in "recruiter-scout.timer server-runner-scout.timer" "recruiter-scout-invite.timer server-runner-invite.timer"; do
        read -r old new <<<"$pair"
        systemctl is-active --quiet "$old" && fail "$old is still active next to $new"
        systemctl is-active --quiet "$new" || fail "$new is not active"
    done
    for timer in "${POSTER_TIMERS[@]}"; do
        systemctl is-active --quiet "$timer" || fail "$timer is not active"
    done
    trap - ERR
    SWITCHING=0
    systemctl list-timers --all --no-pager | grep -E 'server-runner|recruiter-scout' || true
    say "Done. Backup: $BACKUP_DIR. Old folders, user recruiter-scout and $OLD_DATA stay until you remove them."
}

# Sourcing the file (tests) defines the functions without running the migration.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
