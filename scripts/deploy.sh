#!/usr/bin/env bash
# Deploy the checked-out source: secrets check → compile → libraries (only when they changed) → migrations and imports on a copy of the live data → restart → health → rollback on failure.
#   bash scripts/deploy.sh                  # deploy HEAD
#   bash scripts/deploy.sh --rollback       # go back to the last commit that passed the health check
#   FORCE_TESTS=1 bash scripts/deploy.sh    # run the whole test suite here too
# The tests do NOT run here by default (the owner, 2026-10-17: "the update is very slow"): the whole suite runs on the build server before a version is published, and running it again on the panel's own
# server took ten minutes of two cores that also watch the tunnels. What only THIS machine can answer is checked: the new code compiles, imports with the libraries installed here and migrates a COPY of the live
# database, and the panel answers after the restart (if not, the last good commit comes back). About fifteen seconds in all.
# LIVE (1.69.442): the Update button runs this script from a COPY of the new version (services/updater.py `stage`) and names the running panel's tree in LIVE. Everything is checked in the copy; `take` moves LIVE to
# exactly the commit that was checked, at the last moment before the restart. A version that fails its checks never touches the running files. Run by hand in the tree itself, LIVE is that tree.
# One run at a time ($STATE_DIR/update.lock): a second one stops at once and writes nothing.
# `step` keeps $PROGRESS - one small file - up to date: the Update button of the panel shows it (nikatel/services/updater.py), so a page that is refreshed, or the restart of the panel itself, loses nothing.
# Before the restart: a PasarGuard update of the panel (the night run, the Safe update buttons) may have a command running on a node right now - the panel writes $STEP_FILE while one does (services/pg_safe.py); the
# restart would kill it in the middle (2026-11-04: the owner's Update cut the first real night while a node was updating). The restart waits until the note is gone, up to NODE_WAIT seconds (a note older than 20 minutes is stale).
# Before the restart, too (1.69.390): the Doctor may be building or removing a tunnel right now - a move, a failover, a repair. A restart in the middle leaves a tunnel half built, or a move without its end (2026-12-23: four
# Updates in half an hour, a failover cut twice, one config down for 17 minutes). scripts/doctor_busy.py asks the live database (read-only) for the builds and removals that run; the restart waits until none has run
# for DOCTOR_CALM looks in a row, up to DOCTOR_WAIT seconds. The long waits of a move (for the DNS, for the users to leave) are NOT waited for: the panel takes them up again after a restart.
# The environment variables VENV, STATE_DIR, ENV_FILE, UNIT, SYSTEMCTL, HEALTH_TRIES, HEALTH_SLEEP, NODE_WAIT, NODE_POLL, DOCTOR_DB, DOCTOR_WAIT, DOCTOR_POLL and DOCTOR_CALM are for the tests of this script (tests/test_deploy_script.py).
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
LIVE=${LIVE:-$SRC}; STAGED=""; if [ "$LIVE" != "$SRC" ]; then STAGED=$SRC; fi
VENV=${VENV:-/opt/nikatel/venv}
STATE_DIR=${STATE_DIR:-/var/lib/nikatel}
STATE=$STATE_DIR/last-good-commit
PROGRESS=$STATE_DIR/update-progress.json
STEP_FILE=$STATE_DIR/pg-node-step.json
ENV_FILE=${ENV_FILE:-/etc/nikatel/nikatel.env}
UNIT=${UNIT:-/etc/systemd/system/nikatel.service}
SYSTEMCTL=${SYSTEMCTL:-systemctl}
PORT=$(grep -oE '^NIKATEL_LISTEN_PORT=[0-9]+' "$ENV_FILE" 2>/dev/null | cut -d= -f2 || true); PORT=${PORT:-9443}
cd "$SRC"
exec 9> "$STATE_DIR/update.lock"
if command -v flock >/dev/null && ! flock -n 9; then echo "another update is running: this one stops"; exit 1; fi
RUN=${UPDATE_RUN:-$(date +%s)}; FROM=${UPDATE_FROM:-}
TO=$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' nikatel/__init__.py 2>/dev/null | head -n 1 || true)
STEP=""; WHY=""; PREV=$(cat "$STATE" 2>/dev/null || true)

step() {      # step <name> [reason]: where the run is, for the page (GET /api/system/update): the file is replaced in one move, so a reader never sees half of it
    STEP=$1
    { printf '{"run":%s,"step":"%s","at":%s,"from":"%s","to":"%s","reason":"%s"}\n' "$RUN" "$1" "$(date +%s)" "$FROM" "$TO" "${2:-}" > "$PROGRESS.tmp" && mv -f "$PROGRESS.tmp" "$PROGRESS"; } 2>/dev/null || true
}
health() { for _ in $(seq 1 "${HEALTH_TRIES:-180}"); do sleep "${HEALTH_SLEEP:-0.5}"; curl -sk -m 5 "https://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -q '"ok":true' && return 0; done; return 1; }      # asked twice a second: the run ends as soon as the panel answers, not up to two seconds later
node_step() {      # the node and the step of the PasarGuard command that runs right now ("" when none, or the note is stale)
    [ -f "$STEP_FILE" ] || { echo ""; return 0; }
    local at; at=$(sed -n 's/.*"at": *\([0-9]*\).*/\1/p' "$STEP_FILE" 2>/dev/null | head -n 1); at=${at:-0}
    if [ $(( $(date +%s) - at )) -gt 1200 ]; then echo ""; return 0; fi
    sed -n 's/.*"node": *"\([^"]*\)".*"step": *"\([^"]*\)".*/\1 (\2)/p' "$STEP_FILE" 2>/dev/null | head -n 1
}
wait_node_step() {      # the restart waits for a command on a node to finish (up to NODE_WAIT seconds), so the PasarGuard update it belongs to is not cut in the middle
    local who; who=$(node_step); [ -n "$who" ] || return 0
    echo "== a PasarGuard update has a command running on a node: $who - waiting for it before the restart (up to ${NODE_WAIT:-600} s)"
    step wait "a PasarGuard update is working on the node $who: the restart waits for it"
    local end=$(( $(date +%s) + ${NODE_WAIT:-600} ))
    while [ -n "$who" ] && [ "$(date +%s)" -lt "$end" ]; do sleep "${NODE_POLL:-5}"; who=$(node_step); [ -z "$who" ] || step wait "a PasarGuard update is working on the node $who: the restart waits for it"; done      # (written again at every look: a step older than 7 minutes is taken for a run that died, and the button would start a second one)
    if [ -n "$who" ]; then echo "still working on $who after ${NODE_WAIT:-600} s: restarting anyway (the night run goes on after the restart)"; else echo "the node is done"; fi
}
doctor_busy() {      # what the Doctor does right now that a restart would cut in the middle ("" when nothing, or when it cannot be asked)
    "$VENV/bin/python" scripts/doctor_busy.py "${DOCTOR_DB:-$STATE_DIR/data/nikatel.db}" 2>/dev/null | head -n 1 || true
}
wait_doctor() {      # the restart waits while the Doctor builds or removes a tunnel (up to DOCTOR_WAIT seconds), and for DOCTOR_CALM quiet looks in a row: between two steps of one move nothing runs for a moment
    local what; what=$(doctor_busy); [ -n "$what" ] || return 0
    echo "== the Doctor is in the middle of its work: $what - waiting for it before the restart (up to ${DOCTOR_WAIT:-300} s)"
    step wait "the Doctor is $what: the restart waits for it"
    local end=$(( $(date +%s) + ${DOCTOR_WAIT:-300} )); local calm=0
    while [ "$calm" -lt "${DOCTOR_CALM:-2}" ] && [ "$(date +%s)" -lt "$end" ]; do
        sleep "${DOCTOR_POLL:-5}"; what=$(doctor_busy)
        if [ -n "$what" ]; then calm=0; step wait "the Doctor is $what: the restart waits for it"; else calm=$((calm + 1)); fi
    done
    if [ "$calm" -lt "${DOCTOR_CALM:-2}" ]; then echo "the Doctor is still at work after ${DOCTOR_WAIT:-300} s: restarting anyway (it takes its work up again after the restart)"; else echo "the Doctor is done"; fi
}
deps_changed() { [ -z "${1:-}" ] || ! git diff --quiet "$1" "$2" -- pyproject.toml 2>/dev/null; }      # true when the last good commit is not known, or pyproject.toml is not the same in the two commits
deps() { echo "== libraries: pyproject.toml changed, installing"; if [ "${FORCE_TESTS:-0}" = 1 ]; then "$VENV/bin/pip" install -q -e "$LIVE[dev]"; elif [ -f "$LIVE/requirements.lock" ]; then "$VENV/bin/pip" install -q -e "$LIVE" -c "$LIVE/requirements.lock"; else "$VENV/bin/pip" install -q -e "$LIVE"; fi; }      # the versions the tests ran on (requirements.lock), never whatever is newest on that day
unit_file() {      # the unit file travels with the source: install it when it changed
    if ! cmp -s scripts/nikatel.service "$UNIT"; then cp scripts/nikatel.service "$UNIT"; "$SYSTEMCTL" daemon-reload; echo "unit file updated"; fi
}
take() {      # the running panel's tree goes to the commit that was checked - a plain fast-forward, nothing else; from here on the script works in that tree
    [ "$LIVE" != "$SRC" ] || return 0
    git -C "$LIVE" merge -q --ff-only "$NEW"
    SRC=$LIVE; cd "$SRC"
    "$VENV/bin/python" -m compileall -q nikatel
}
drop_stage() { [ -z "$STAGED" ] || { cd "$LIVE" && git worktree remove --force "$STAGED" 2>/dev/null; } || true; }
back_to_last_good() {      # the files AND the branch go back to the last good commit, so the next update is a plain fast-forward again; uncommitted work is put aside first: git stash pop brings it back
    if [ -n "$(git status --porcelain)" ]; then git stash push -u -q -m "deploy failed $(date -u +%FT%TZ)" && echo "uncommitted work put aside (git stash pop brings it back)"; fi
    git reset -q --hard "$1"
    find "$SRC/nikatel" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true      # compiled files of the version that was put away must not be taken for the old one: a file of the same size rewritten in the same second looks unchanged to python (found for real: the version printed was the failed one)
}
finish() {      # any stop that was not planned: say it for the page, and while the panel still runs the old files put them back, so that a reboot does not start a version that failed its checks
    local rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ] && [ "$STEP" != failed ]; then
        echo "UPDATE STOPPED at '$STEP': ${WHY:-unknown}"
        if { [ "$STEP" = checks ] || [ "$STEP" = install ] || [ "$STEP" = wait ]; } && [ "$LIVE" = "$SRC" ] && [ -n "$PREV" ] && git cat-file -e "$PREV^{commit}" 2>/dev/null; then
            back_to_last_good "$PREV" && echo "rolled back: the files of ${PREV:0:7} are back, the panel was not restarted" || true
        fi
        step failed "${WHY:-the update stopped}"
    fi
    drop_stage
    exit "$rc"
}

if [ "${1:-}" = "--rollback" ]; then
    [ -f "$STATE" ] || { echo "no known good commit"; exit 1; }
    LAST=$(cat "$STATE"); BAD=$(git rev-parse HEAD)
    back_to_last_good "$LAST"
    if deps_changed "$LAST" "$BAD"; then deps; fi
    unit_file; "$SYSTEMCTL" restart nikatel
    health && echo "rolled back to $(git rev-parse --short HEAD)" || { echo "still unhealthy"; exit 1; }
    exit 0
fi

NEW=$(git rev-parse HEAD)
trap finish EXIT
step checks
WHY="the secrets check found something in the new version"
echo "== no secrets in the repo";  bash scripts/check_no_secrets.sh
if [ "${FORCE_TESTS:-0}" = 1 ]; then
    WHY="the tests of the new version failed"
    echo "== tests";                "$VENV/bin/python" -m pytest -q
else
    echo "== tests skipped: the whole suite ran on the build server before this version was published (FORCE_TESTS=1 runs it here too)"
fi
WHY="a file of the new version does not compile"
echo "== compile";                  "$VENV/bin/python" -m compileall -q nikatel
step install
if deps_changed "$PREV" "$NEW"; then WHY="the files of this panel were changed by hand: the new version cannot be put over them"; take; WHY="the libraries of the new version could not be installed"; deps; fi      # (the libraries are installed from the tree itself)
WHY="the new version does not start with the live data (an import or a migration fails)"
echo "== migrations on a copy of the live database"; PYTHONPATH="$SRC${PYTHONPATH:+:$PYTHONPATH}" "$VENV/bin/python" scripts/migrate_check.py "$STATE_DIR/data"
WHY="the unit file could not be installed"
echo "== install $(git rev-parse --short HEAD)"; unit_file
wait_node_step
wait_doctor
WHY="the files of this panel were changed by hand: the new version cannot be put over them"
take
WHY="the service could not be restarted"
step restart
if "$SYSTEMCTL" restart nikatel && { step health; health; }; then
    git rev-parse HEAD > "$STATE"; step done; echo "DEPLOY OK $(git rev-parse --short HEAD)"
else
    echo "HEALTH CHECK FAILED"; journalctl -u nikatel -n 20 --no-pager || true
    if [ -n "$PREV" ] && git cat-file -e "$PREV^{commit}" 2>/dev/null; then
        echo "rolling back to ${PREV:0:7}"; step rollback
        back_to_last_good "$PREV"
        if deps_changed "$PREV" "$NEW"; then deps; fi
        unit_file; "$SYSTEMCTL" restart nikatel || true
        if health; then echo "rolled back: the panel runs ${PREV:0:7} again"; step failed "the new version did not answer: the old version runs again"
        else echo "STILL DOWN after the rollback: journalctl -u nikatel -n 50"; step failed "the new version did not answer and the old one did not come back either"; fi
    else
        step failed "the new version did not answer and there is no earlier version to go back to"
    fi
    exit 1
fi
