#!/usr/bin/env bash
# Asks where and how to look for jobs and writes the files the application job reads:
#   answers.md        where you live and may work, the locations, formats and levels to apply to,
#                     and the priority of the applications (most wanted first)
#   dou-searches.txt  the DOU searches: one keyword or jobs.dou.ua address per line
#   company-search.txt  the regions, stack and titles for applications sent straight to companies; not
#                     written when you want none
#
#   sudo bash deploy/job-search-questions.sh [--into DIR]
#
# DIR defaults to /etc/server-runner/apply. A file already there is kept as NAME.bak-TIME next to it.
# When the old answers.md was written by this script, its sections these questions do not cover (salary,
# notice, added by hand) are carried over; a hand-written one is only kept as the backup.
# setup-new-server.sh asks these questions on a new server; run this script to change the answers later.
#
# Test-only override: SERVER_RUNNER_PREFIX (a root for all paths). setup-new-server.sh passes
# --shown-as DIR: the folder its files will be installed to, named in the summary instead of --into.
set -euo pipefail

into=${SERVER_RUNNER_PREFIX:-}/etc/server-runner/apply
into_given=0
shown=""
while (( $# )); do
    case $1 in
        --into) into=${2:?--into needs a folder}; into_given=1; shift 2 ;;
        --shown-as) shown=${2:?--shown-as needs a folder}; shift 2 ;;
        -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]}"; exit 0 ;;
        *) printf 'unknown option %s (see --help)\n' "$1" >&2; exit 1 ;;
    esac
done
shown=${shown:-$into}
scout=$(dirname "$into")/scout
shown_scout=$(dirname "$shown")/scout
# The first line of every answers.md this script writes: only such a file has sections to carry over.
TITLE='# Answers for application forms (the model uses only these facts plus the CV)'
# The sections this script writes (compared in lower case); the other sections of its earlier file stay.
OWN_SECTIONS='^## (work authorization|locations and formats|level|priority)( [(].*)?$'

fail() { printf 'QUESTIONS FAIL: %s\n' "$*" >&2; exit 1; }
# Opening /dev/tty is the real test: it fails without a controlling terminal even when readable.
{ : < /dev/tty; } 2> /dev/null || fail "no terminal to ask the questions on"
# The job reads the files as server-runner: without that user they could not be given to it.
if (( ! into_given )) && ! id -u server-runner > /dev/null 2>&1; then
    fail "the user server-runner does not exist yet: run deploy/setup-new-server.sh, which asks these questions"
fi
# Checked before asking, so no answer is typed in vain.
install -d -m 0755 "$into" "$scout" 2> /dev/null && [[ -w $into && -w $scout ]] \
    || fail "cannot write to $into and $scout (run it as root)"

trim() { sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'; }

# ask NAME QUESTION [optional]: one line of input, trimmed; a required answer is asked again until given.
ask() {
    local answer
    while true; do
        IFS= read -r -p "$2 " answer < /dev/tty || fail "the input ended before every question was answered"
        answer=$(printf '%s' "${answer//$'\r'/}" | trim)
        if [[ -n $answer || ${3:-} == optional ]]; then
            printf -v "$1" '%s' "$answer"
            return
        fi
        printf 'An answer is needed here.\n' > /dev/tty
    done
}

# items TEXT SEPARATOR: the non-empty, trimmed items of a list, one per line.
items() {
    printf '%s\n' "$1" | tr "$2" '\n' | trim | grep -v '^$' || true
}

write_answers() {
    printf '%s\n\n' "$TITLE"
    printf '## Work authorization\n'
    printf -- '- Lives in %s.\n' "$home"
    printf -- '- Has the right to work in: %s. Never claim a right to work anywhere else.\n\n' "$rights"
    printf '## Locations and formats\n'
    printf -- '- Work formats that fit: %s.\n' "${formats:-remote, hybrid and office}"
    if [[ -n $places ]]; then
        printf -- '- Apply to roles in or open to: %s. Apply also when such a role asks to live or work there.\n' \
            "$places"
    else
        printf -- '- Apply only where the facts above allow work: in those countries, or remote roles open to their residents.\n'
    fi
    if [[ -n $never ]]; then
        printf -- '- Not a fit: %s.\n' "$never"
    fi
    printf -- '- These answers override the location and format lines of the profile, which are for the recruiter search.\n'
    if [[ -n $levels ]]; then
        printf '\n## Level\n- Levels that fit: %s. Other levels do not.\n' "$levels"
    fi
    local ranked
    ranked=$(items "$priority" ';')
    if [[ -n $ranked ]]; then
        printf '\n## Priority (most wanted first)\n'
        printf '%s\n' "$ranked" | awk '{ printf "%d. %s\n", NR, $0 }'
    fi
    if [[ -n $kept ]]; then
        printf '\n%s\n' "$kept"
    fi
}

write_searches() {
    printf '# DOU searches, one keyword or jobs.dou.ua address per line (written by job-search-questions.sh)\n'
    items "$searches" ','
}

# "no" and "none" typed out mean the same as an empty answer.
declined() { [[ -z $(items "$1" ',') || $1 =~ ^[[:space:]]*([Nn][Oo]([Nn][Ee])?|[Nn])[[:space:]]*$ ]]; }

write_companies() {
    printf '# Applications to companies (written by job-search-questions.sh, read by runner/apply/companies.py)\n'
    printf 'regions: %s\n' "$regions"
    printf 'main: %s\n' "$main"
    printf 'stack: %s\n' "$stack"
    printf 'skip: %s\n' "$skip"
    printf 'daily limit: %s\n' "${limit:-5}"
}

write_recruiters() {
    printf '# Recruiters (written by job-search-questions.sh, read by runner/scout/candidates.py)\n'
    printf 'priority: %s\n' "$countries"
    printf 'notes: %s\n' "$languages"
}

cat > /dev/tty <<'EOF'

== Where and how to look for jobs
The application job and its model read these answers: they decide which vacancies fit and which go first.
Write them in English. Press Enter to take the choice shown in brackets.

EOF
ask home "Where do you live? City and country, for example: Lisbon, Portugal:"
ask rights "Countries where you have the right to work, comma-separated, for example: Portugal:"
ask formats "Work formats you accept: remote, hybrid, office, comma-separated [all three]:" optional
ask places "Where to apply, also where you have no right to work yet, for example: any EU country, remote worldwide [only where you may work]:" optional
ask never "Locations that never fit, for example: US-only roles [none]:" optional
ask levels "Levels that fit, for example: Middle, Senior, Lead [as your profile says]:" optional
ask priority "Priority, most wanted first, separated by ';', for example: remote worldwide; remote in the EU; office in Portugal [none: the vacancy judged first goes first]:" optional
ask searches "DOU searches: keywords, comma-separated, or jobs.dou.ua addresses, for example: Python, LLM:"
while [[ -z $(items "$searches" ',') ]]; do
    printf 'An answer is needed here.\n' > /dev/tty
    ask searches "DOU searches: keywords, comma-separated, or jobs.dou.ua addresses, for example: Python, LLM:"
done

ask regions "Send your CV straight to companies too? Their regions, most wanted first, comma-separated: ua (Ukrainian companies), eu (European ones), or regions of your own companies.txt [no]:" optional
main="" stack="" skip="" limit=""
if ! declined "$regions"; then
    while [[ -z $(items "$main" ',') ]]; do
        ask main "The main words of your stack, comma-separated: such vacancies go first, for example: Java, Spring:"
    done
    ask stack "Other words of your stack, for example: AWS, React [none]:" optional
    ask skip "Words of job titles that never fit you, for example: junior, QA, manager, PHP [none]:" optional
    if declined "$stack"; then stack=""; fi
    if declined "$skip"; then skip=""; fi
    while true; do
        ask limit "How many companies a day at most [5]:" optional
        [[ $limit =~ ^[1-9][0-9]?$ || -z $limit ]] && break
        printf 'A number from 1 to 99 is needed here.\n' > /dev/tty
    done
fi

if [[ -e $scout/recruiters.txt ]]; then
    printf 'Your recruiters.txt stays as it is if you press Enter at both questions about recruiters.\n' > /dev/tty
fi
ask countries "Countries whose recruiters go first, most wanted first, for example: Portugal, Portugal abroad (from there, living elsewhere), Spain. Known names: COUNTRY_ALIASES in runner/scout/candidates.py [no order]:" optional
while true; do
    ask languages "Languages besides English for the invitation notes to recruiters, as country and two-letter code, for example: Portugal pt, Portugal abroad pt (from there, living elsewhere), Spain es. Their texts go to notes-<code>.txt, answers in any language to answers.txt, both in $shown_scout [English only]:" optional
    declined "$languages" && break
    items "$languages" ',' | grep -qvE '.[[:space:]][A-Za-z]{2}$' || break
    printf 'Each country needs its two-letter language code here, for example: Portugal pt.\n' > /dev/tty
done
recruiters=$countries$languages
if declined "$countries"; then countries=""; fi
if declined "$languages"; then languages=""; fi

# Sections of this script's earlier answers that these questions do not cover, such as salary, stay.
# A hand-written file is not merged: its own location or work-permit lines could contradict the new ones.
kept=""
had_answers=0
if [[ -r $into/answers.md ]]; then
    had_answers=1
    if [[ $(head -n 1 "$into/answers.md") == "$TITLE" ]]; then
        kept=$(awk -v own="$OWN_SECTIONS" '/^## / { keep = (tolower($0) !~ own) } keep' "$into/answers.md")
    fi
fi

stamp=$(date +%Y%m%d-%H%M%S)
next=""
trap 'rm -f "$next"' EXIT
for name in answers.md dou-searches.txt company-search.txt ${recruiters:+recruiters.txt}; do
    folder=$into shown_in=$shown
    if [[ $name == recruiters.txt ]]; then folder=$scout shown_in=$shown_scout; fi
    target=$folder/$name
    if [[ $name == company-search.txt && -z $main ]]; then
        if [[ -e $target ]]; then
            mv "$target" "$target.bak-$stamp"
            printf 'No applications straight to companies: the previous settings are kept as %s\n' "$shown/$name.bak-$stamp"
        fi
        continue
    fi
    # Written beside the target and moved over it, so the job never reads a half-written or unreadable file.
    next=$(mktemp "$folder/.$name.XXXXXX")
    case $name in
        answers.md) write_answers > "$next" ;;
        dou-searches.txt) write_searches > "$next" ;;
        company-search.txt) write_companies > "$next" ;;
        recruiters.txt) write_recruiters > "$next" ;;
    esac
    chmod 0600 "$next"
    if id -u server-runner > /dev/null 2>&1; then
        chown server-runner:server-runner "$next"
    fi
    if [[ -e $target ]]; then
        cp -p "$target" "$target.bak-$stamp"
        printf 'Kept the previous %s as %s\n' "$name" "$shown_in/$name.bak-$stamp"
    fi
    mv -f "$next" "$target"
done
printf '\nYour answers for %s:\n\n' "$shown/answers.md"
cat "$into/answers.md"
printf '\nDOU searches for %s:\n' "$shown/dou-searches.txt"
grep -v '^#' "$into/dou-searches.txt" | sed 's/^/  /' || true
if [[ -n $main ]]; then
    printf '\nApplications to companies, for %s:\n' "$shown/company-search.txt"
    grep -v '^#' "$into/company-search.txt" | sed 's/^/  /'
fi
if [[ -n $recruiters ]]; then
    printf '\nRecruiters, for %s:\n' "$shown_scout/recruiters.txt"
    grep -v '^#' "$scout/recruiters.txt" | sed 's/^/  /'
fi
if [[ -n $kept ]]; then
    printf '\nCarried over from your earlier answers: %s\n' \
        "$(printf '%s\n' "$kept" | grep '^## ' | sed 's/^## //' | paste -sd ',' - | sed 's/,/, /g')"
else
    printf '\nAdd your salary expectations and notice period to %s by hand.\n' "$shown/answers.md"
fi
if (( had_answers )); then
    printf 'Vacancies judged before this keep the priority they were given until they are sent.\n'
fi
