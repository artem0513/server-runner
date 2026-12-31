#!/usr/bin/env bash
# One-time setup of server-runner on a fresh Ubuntu 24.04 (amd64) server, run as root from the
# unpacked archive. Running it again with a newer archive updates the code and keeps key and config.
#
#   sudo bash deploy/setup-new-server.sh [--deepseek-key-file PATH] [--replace-key] [--skip-key-check]
#                                        [--skip-job-search]
#
# It asks for your DeepSeek API key (input is not shown), checks it against the DeepSeek API, asks
# where and how to look for jobs (deploy/job-search-questions.sh) on a terminal where no answers exist
# yet (--skip-job-search leaves that for later), installs the system packages, Google Chrome and websockify, creates the system users
# server-runner (jobs) and scout-browser (the desktop with Chrome), installs the code and units,
# copies example config files that do not exist yet and starts the browser desktop. The job timers
# stay off until you have signed in to LinkedIn and edited your files; the script prints those steps.
#
# Test-only overrides: SERVER_RUNNER_PREFIX (a root for all paths), SERVER_RUNNER_SYSTEMCTL,
# SERVER_RUNNER_SKIP_TESTS=1, SERVER_RUNNER_OS_RELEASE and SERVER_RUNNER_CHROME_COMMAND.
set -euo pipefail

SOURCE=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PREFIX=${SERVER_RUNNER_PREFIX:-}
SYSTEMCTL=${SERVER_RUNNER_SYSTEMCTL:-systemctl}
OS_RELEASE=${SERVER_RUNNER_OS_RELEASE:-/etc/os-release}
CHROME_COMMAND=${SERVER_RUNNER_CHROME_COMMAND:-google-chrome-stable}

CONFIG_DIR=$PREFIX/etc/server-runner
KEY_FILE=$CONFIG_DIR/deepseek-api-key
DATA_DIR=$PREFIX/var/lib/server-runner
BROWSER_HOME=$PREFIX/var/lib/scout-browser
BROWSER_DIR=$PREFIX/opt/scout-browser
VENDOR_DIR=$BROWSER_DIR/vendor
UNIT_DIR=$PREFIX/etc/systemd/system
SUPPORTED_RELEASE="ubuntu 24.04"
DEEPSEEK_CHECK_URL=https://api.deepseek.com/models
CHROME_DEB_URL=https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
# Unix-socket listening (--unix-listen) needs websockify 0.11 or newer; Ubuntu 24.04 ships 0.10.
WEBSOCKIFY_VERSION=0.13.0
WEBSOCKIFY_URL=https://files.pythonhosted.org/packages/19/e8/6476cd85a71f7cfb04ca1e199809b75bc8580d075d4338ffcde4c761d620/websockify-0.13.0-py3-none-any.whl
WEBSOCKIFY_SHA256=ac497a8dafc7f51d28ca989f01cdf5f8add663a497d425a56b159dcb8d6a314c
PACKAGES=(python3 python3-requests python3-pil xvfb openbox x11vnc novnc xauth dbus-user-session dbus-x11
          fonts-dejavu-core fonts-liberation curl ca-certificates util-linux poppler-utils)
TIMERS=(server-runner-scout.timer server-runner-invite.timer server-runner-post.timer server-runner-metrics.timer
        server-runner-engage.timer server-runner-collect.timer server-runner-apply-dou.timer
        server-runner-apply-companies.timer)

say() { printf '\n== %s\n' "$*"; }
fail() { printf 'SETUP FAIL: %s\n' "$*" >&2; exit 1; }

key_source=""
replace_key=0
check_key=1
ask_job_search=1
while (( $# )); do
    case $1 in
        --deepseek-key-file) key_source=${2:?--deepseek-key-file needs a path}; shift 2 ;;
        --replace-key) replace_key=1; shift ;;
        --skip-key-check) check_key=0; shift ;;
        --skip-job-search) ask_job_search=0; shift ;;
        -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]}"; exit 0 ;;
        *) fail "unknown option $1 (see --help)" ;;
    esac
done

WORK=$(mktemp -d "${TMPDIR:-/tmp}/server-runner-setup.XXXXXX")
chmod 0700 "$WORK"
trap 'rm -rf "$WORK"' EXIT

# --- 1. Preflight: who, where, which revision ------------------------------------------------
if [[ -z $PREFIX && $(id -u) != 0 ]]; then
    fail "run it as root: sudo bash deploy/setup-new-server.sh"
fi
# shellcheck disable=SC1090
release=$(. "$OS_RELEASE" && printf '%s %s' "${ID:-}" "${VERSION_ID:-}")
[[ $release == "$SUPPORTED_RELEASE" ]] || fail "this script supports Ubuntu 24.04 only, found '$release'"
[[ $(dpkg --print-architecture) == amd64 ]] || fail "Google Chrome for Linux needs an amd64 server"
REVISION=$(tr -d '[:space:]' < "$SOURCE/deploy/ARCHIVE_REVISION")
if [[ ! $REVISION =~ ^[0-9a-f]{40}$ ]]; then
    if [[ -d $SOURCE/.git ]]; then
        # The installed copy is the working tree, so it may carry the HEAD label only when it is exactly HEAD.
        [[ -z $(git -C "$SOURCE" status --porcelain) ]] \
            || fail "the checkout has uncommitted changes; commit them or use an archive made with git archive"
        REVISION=$(git -C "$SOURCE" rev-parse HEAD)
    else
        fail "deploy/ARCHIVE_REVISION holds no commit hash; use an archive made with git archive"
    fi
fi
printf 'server-runner %s from %s\n' "${REVISION:0:12}" "$SOURCE"

# --- 2. The DeepSeek key, asked first so the rest runs unattended ------------------------------
key=""
if [[ -e $KEY_FILE && $replace_key == 0 ]]; then
    printf 'Keeping the DeepSeek key already in %s (use --replace-key to change it).\n' "$KEY_FILE"
else
    if [[ -n $key_source ]]; then
        key=$(tr -d '\r\n' < "$key_source")
    else
        # Opening /dev/tty is the real test: it fails without a controlling terminal even when readable.
        { : < /dev/tty; } 2> /dev/null || fail "no terminal to ask for the key; pass --deepseek-key-file PATH"
        read -rsp "DeepSeek API key (input is hidden): " key < /dev/tty
        printf '\n'
    fi
    [[ -n $key ]] || fail "the DeepSeek key is empty"
    [[ $key =~ ^[[:graph:]]+$ ]] || fail "the DeepSeek key must be one word without spaces"
fi

# Where and how to look for jobs, asked now too; the answers are installed with the other config below.
ANSWERS_DIR=$CONFIG_DIR/apply
ANSWERS_FILE=$ANSWERS_DIR/answers.md
QUESTIONS="bash $SOURCE/deploy/job-search-questions.sh"
asked=""
if [[ -e $ANSWERS_FILE ]]; then
    printf 'Keeping your job-search answers in %s (to change them: %s).\n' "$ANSWERS_FILE" "$QUESTIONS"
elif (( ! ask_job_search )); then
    printf 'The job-search questions are skipped (--skip-job-search); ask them later with %s\n' "$QUESTIONS"
elif { : < /dev/tty; } 2> /dev/null; then
    bash "$SOURCE/deploy/job-search-questions.sh" --into "$WORK/apply" --shown-as "$ANSWERS_DIR"
    asked=$WORK
else
    printf 'No terminal: the job-search questions are skipped; ask them later with %s\n' "$QUESTIONS"
fi

# --- 3. System packages, Chrome and websockify ------------------------------------------------
say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends "${PACKAGES[@]}"
if ! command -v "$CHROME_COMMAND" > /dev/null; then
    say "Installing Google Chrome"
    curl -fsSL --retry 3 -o "$WORK/chrome.deb" "$CHROME_DEB_URL"
    apt-get install -y -q "$WORK/chrome.deb"
fi
install -d -m 0755 "$BROWSER_DIR"
if [[ ! -d $VENDOR_DIR/websockify-$WEBSOCKIFY_VERSION.dist-info ]]; then
    say "Installing websockify $WEBSOCKIFY_VERSION"
    curl -fsSL --retry 3 -o "$WORK/websockify.whl" "$WEBSOCKIFY_URL"
    printf '%s  %s\n' "$WEBSOCKIFY_SHA256" "$WORK/websockify.whl" | sha256sum --quiet -c - \
        || fail "the websockify download does not match its checksum"
    rm -rf "$WORK/vendor"
    python3 -m zipfile -e "$WORK/websockify.whl" "$WORK/vendor"
    rm -rf "$VENDOR_DIR"
    mv "$WORK/vendor" "$VENDOR_DIR"
    chmod -R u=rwX,go=rX "$VENDOR_DIR"
fi

# --- 4. Check and store the key ---------------------------------------------------------------
if [[ -n $key ]]; then
    if (( check_key )); then
        say "Checking the DeepSeek key"
        # The key goes to curl in a private header file, never on a command line.
        (umask 077 && printf 'Authorization: Bearer %s\n' "$key" > "$WORK/auth-header")
        status=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 30 -H @"$WORK/auth-header" "$DEEPSEEK_CHECK_URL" \
                 || true)
        rm -f "$WORK/auth-header"
        case $status in
            200) printf 'DeepSeek accepted the key.\n' ;;
            401|403) fail "DeepSeek rejected the key (HTTP $status); nothing was stored" ;;
            *) fail "could not check the key (HTTP ${status:-none}); rerun later or add --skip-key-check" ;;
        esac
    fi
    install -d -m 0755 "$CONFIG_DIR"
    (umask 077 && printf '%s\n' "$key" > "$WORK/deepseek-api-key")
    install -m 0600 "$WORK/deepseek-api-key" "$KEY_FILE"
    chown root:root "$KEY_FILE"
    rm -f "$WORK/deepseek-api-key"
    key=""
    printf 'Stored the key in %s (root only, mode 0600).\n' "$KEY_FILE"
fi

# --- 5. Users and their private directories ---------------------------------------------------
say "Creating users and directories"
for user in server-runner scout-browser; do
    if ! id -u "$user" > /dev/null 2>&1; then
        useradd --system --user-group --home-dir "/var/lib/$user" --no-create-home --shell /usr/sbin/nologin "$user"
    fi
done
# The browser user reads the poster's images, so the jobs' home is traversable; scout data stays private.
install -d -m 0755 "$DATA_DIR"
install -d -m 0700 "$DATA_DIR/scout"
# The browser attaches the CV from here: others may pass through the folder but not list it.
install -d -m 0711 "$DATA_DIR/apply"
chown server-runner:server-runner "$DATA_DIR" "$DATA_DIR/scout" "$DATA_DIR/apply"
install -d -m 0700 "$BROWSER_HOME" "$BROWSER_HOME/logs" "$BROWSER_HOME/data"
chown scout-browser:scout-browser "$BROWSER_HOME" "$BROWSER_HOME/logs" "$BROWSER_HOME/data"
# The browser lock lives in /run/lock, which is emptied at every boot. Created there by root with mode
# 0666 at boot, every job can open it: one created by a job with a private umask would lock the others
# out, and with fs.protected_regular root could not open one owned by a job user.
install -d -m 0755 "$PREFIX/etc/tmpfiles.d"
printf 'f /run/lock/linkedin-browser.lock 0666 root root -\n' > "$PREFIX/etc/tmpfiles.d/server-runner.conf"
if [[ -z $PREFIX ]]; then
    systemd-tmpfiles --create /etc/tmpfiles.d/server-runner.conf
fi

# --- 6. Example config where none exists yet --------------------------------------------------
copy_example() {  # source, target, mode
    if [[ ! -e $2 ]]; then
        install -m "$3" "$1" "$2"
        chown server-runner:server-runner "$2"
        printf 'Created %s from an example: edit it.\n' "$2"
    fi
}
install -d -m 0755 "$CONFIG_DIR" "$CONFIG_DIR/scout"
copy_example "$SOURCE/profile.example.md" "$DATA_DIR/scout/profile.local.md" 0600
copy_example "$SOURCE/deploy/examples/topics.example.txt" "$CONFIG_DIR/topics.txt" 0600
copy_example "$SOURCE/deploy/examples/style.example.md" "$CONFIG_DIR/style.md" 0644
install -d -m 0755 "$ANSWERS_DIR"
if [[ -n $asked ]]; then
    for name in apply/answers.md apply/dou-searches.txt apply/company-search.txt scout/recruiters.txt; do
        [[ -e $asked/$name ]] || continue
        target=$CONFIG_DIR/$name
        if [[ -e $target ]]; then
            cp -p "$target" "$target.bak-$(date +%Y%m%d-%H%M%S)"
        fi
        install -m 0600 "$asked/$name" "$target"
        chown server-runner:server-runner "$target"
        printf 'Installed your job-search answers as %s\n' "$target"
    done
fi

# --- 7. Code and units, through the same installer as every later update ----------------------
say "Installing server-runner ${REVISION:0:12} (runs the test suite first)"
SERVER_RUNNER_PREFIX=$PREFIX SERVER_RUNNER_SYSTEMCTL=$SYSTEMCTL \
    bash "$SOURCE/deploy/install-revision.sh" "$SOURCE" "$REVISION" install
# The browser desktop runs only while a job needs it (StopWhenUnneeded); the sign-in session lives in
# its profile on disk. An older setup enabled it at boot, which would keep it running forever.
"$SYSTEMCTL" disable scout-browser.service > /dev/null 2>&1 || true
"$SYSTEMCTL" start scout-browser-login.service

# --- 8. What is left for you ------------------------------------------------------------------
enabled=()
for timer in "${TIMERS[@]}"; do
    "$SYSTEMCTL" is-enabled --quiet "$timer" && enabled+=("$timer")
done
cat <<EOF

== Done. server-runner ${REVISION:0:12} is installed; the browser desktop is up for one hour.

Next steps:

1. Sign in to LinkedIn in the server's Chrome. It is up for an hour now; later start it again with
       systemctl start scout-browser-login.service
   On YOUR computer run
       ssh -L 6080:/run/scout-browser/view.sock root@YOUR-SERVER
   keep it open, then open http://localhost:6080/vnc.html in your browser, press Connect
   and sign in to LinkedIn in the Chrome window you see there.

2. Edit your files on the server:
       $DATA_DIR/scout/profile.local.md     who you are and what you look for
       $CONFIG_DIR/topics.txt               post topics, one per line
       $CONFIG_DIR/style.md                 your field and the voice of your posts
       $CONFIG_DIR/trend-queries.txt        optional: LinkedIn searches in your field, one per line
   The recruiter search, stack weights and invitation notes are derived from profile.local.md
   with your DeepSeek key on the first run, so write the profile first (role, stack, locations).
   Optional, see README "Кому не пишем" and "Приоритет рекрутеров": exclusions.txt, queries.txt,
   stack.txt, harvest.txt, locations.txt, pitches.txt and notes.txt in $CONFIG_DIR/scout/ override the
   derived settings.
   recruiters.txt there names the countries whose recruiters go first and the languages of the notes;
   texts in those languages go to notes-<code>.txt and answers.txt.
   Job applications: add your salary expectations and notice period to $ANSWERS_FILE
   (where and how to look for jobs: $QUESTIONS) and put your CV at $DATA_DIR/apply/resume.pdf
   (mode 0644, see README "apply").

3. Try it without sending anything (the browser is up for the hour started above; later run
   systemctl start scout-browser-login.service first):
       runuser -u server-runner -- python3 -B /opt/server-runner/server_runner.py scout \\
           --db /var/lib/server-runner/scout/scout.sqlite3 invite \\
           --profile /var/lib/server-runner/scout/profile.local.md --dry-run --no-pause

4. Switch the jobs on (schedules are in deploy/systemd/*.timer, Europe/Bucharest and Europe/Kyiv):
       systemctl enable --now ${TIMERS[*]}
EOF
if (( ${#enabled[@]} )); then
    printf '\nAlready enabled: %s\n' "${enabled[*]}"
fi
