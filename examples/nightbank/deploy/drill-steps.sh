#!/usr/bin/env bash
# drill-steps.sh -- the rows of the nightbank service drill (docs/deploy.md).
#
#   drill-steps.sh --list    print the rows, in the order they run
#   drill-steps.sh ROW       run one row; exit 0 only if it passed
#
# drill-local.sh runs each row in a podman container with systemd as PID 1, as `runner`. Each
# row is its own process and sources drill-lib.sh. The rows check what an operator reads:
# `systemctl`, `journalctl -u`, `dsl41 query status` and `dsl41 runs`. A wait polls with a
# deadline; the only fixed waits are the ones that prove systemd did not start the unit again.
#
# The reboot row has two halves, reboot-before and reboot-after; drill-local.sh restarts the
# container between them. diagnostics is not a row: drill-local.sh runs it after a failure.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=drill-lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/drill-lib.sh"

ROWS=(install start clock storage restart reboot restore kill-engine drain reload leak restart-faults refusal start-limit malformed-toml upgrade)

step_clock() { # docs/deploy.md: installed waiters and the serving Python interpreter
    local row_status=0
    timeout -k 10 180 bash "$REPO/examples/nightbank/deploy/clock-drill.sh" || row_status=$?
    timeout -k 5 120 bash "$REPO/examples/nightbank/deploy/clock-drill.sh" --cleanup ||
        fail 'clock cleanup failed within its separate 120 s budget'
    return "$row_status"
}

step_install() { # the wheel, the nightbank estate, the drill's jobs, the unit and its user
    local wheel out version
    sudo install -d -o "$(id -un)" -g "$(id -gn)" "$STATE"
    # the unit's User= and Group=; the drill's own user is `runner`
    getent group dsl41 >/dev/null || sudo groupadd --system dsl41
    id dsl41 >/dev/null 2>&1 || sudo useradd --system --gid dsl41 --create-home \
        --home-dir /var/lib/dsl41 --shell /usr/sbin/nologin dsl41
    # Engine releases occupy separate versioned directories (DL-437).
    wheel=$(find "$DELIVERY" -maxdepth 1 -name 'dsl41-*.whl' ! -name '*.post*' | head -n 1)
    [ -n "$wheel" ] || fail "no dsl41 wheel in $DELIVERY"
    version=$(basename "$wheel")
    version=${version#dsl41-}
    version=${version%%-*}
    VENV=/opt/dsl41/releases/$version
    DSL41=$VENV/bin/dsl41
    sudo python3.12 -m venv "$VENV"
    sudo "$VENV/bin/pip" install --quiet --disable-pip-version-check --no-index --find-links /wheelhouse \
        -r "$DELIVERY/requirements.txt"
    sudo "$VENV/bin/pip" install --quiet --disable-pip-version-check --no-deps "$wheel"
    installed_version | tee "$STATE/version-installed"
    # the estate is root's and read-only to the service, as a release's would be
    sudo install -d -m 0755 "$NIGHTBANK"
    sudo cp -R "$REPO/examples/nightbank/estate/small" "$ESTATE"
    sudo cp -R "$REPO/examples/nightbank/bin" "$NIGHTBANK/bin"
    sudo install -d -m 0755 "$(dirname "$DRILL_JOB")"
    sudo tee "$DRILL_JOB" >/dev/null <<'SH'
#!/bin/sh
# The service drill's one command. long: sleep until stopped. stubborn: ignore TERM, so a
# stop takes its KILL after the grace; it touches the file named by its argument once it
# ignores TERM. leak: leave a child behind in its own session, which keeps the attempt's
# DSL41_COOKIE, and exit 0. leak-and-run: leave the child and keep running. The child appends
# "PID ARMED" to the file named by its argument once it traps TERM, and "PID TERM" when
# TERMed. The shell never execs its sleep, so its command line names the mode on every sh.
set -eu
leave_child() {
    setsid sh -c 'trap "echo \$\$ TERM >>\"\$1\"; exit 0" TERM; echo $$ ARMED >>"$1"; while :; do sleep 1; done' \
        drill-leak-child "$1" </dev/null >/dev/null 2>&1 &
}
case $1 in
    long) sleep 600 ;;
    stubborn) trap '' TERM; touch "$2"; sleep 600 ;;
    leak) leave_child "$2"; exit 0 ;;
    leak-and-run) leave_child "$2"; sleep 600 ;;
    *) echo "drill-job: unknown mode $1" >&2; exit 2 ;;
esac
SH
    sudo chmod 0755 "$DRILL_JOB"
    write_drill_jil v1
    # The host config owns the application input glob and properties (DL-437).
    sudo install -d -m 0755 /etc/dsl41
    sudo install -m 0644 "$REPO/examples/nightbank/deploy/dsl41.toml" "$CONFIG"
    # The region anchors are six hours out, so no calendar start falls inside the drill.
    "$VENV/bin/python" -I - "$NIGHT" <<'PY' | sudo tee "$ESTATE/night.properties" >/dev/null
import sys
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

night = sys.argv[1]
anchor = (datetime.now(UTC) + timedelta(hours=6)).replace(second=0, microsecond=0)
props = {
    "OWNER": "dsl41",
    "NB_DATA": f"{night}/data",
    "NB_LOGS": f"{night}/logs",
    "NB_PROFILE": f"{night}/profile.env",
}
for i, (region, tz) in enumerate(
    [("APAC", "Asia/Tokyo"), ("EMEA", "Europe/Zurich"), ("AMER", "America/New_York")]
):
    local = (anchor + timedelta(minutes=3 * i)).astimezone(ZoneInfo(tz))
    props[f"EOD_{region}"] = local.strftime("%H:%M")
end = min(anchor + timedelta(minutes=90), anchor.replace(hour=23, minute=59))
props["HB_WINDOW"] = f"{anchor:%H:%M}-{end:%H:%M}"
print("".join(f"{k}={v}\n" for k, v in props.items()), end="")
PY
    sudo chmod 0644 "$ESTATE/night.properties"
    # the night's data, logs and profile, the service user's own
    sudo install -d -m 0755 /srv/dsl41
    sudo install -d -o dsl41 -g dsl41 -m 0700 /srv/dsl41/nightbank "$NIGHT"
    as_dsl41 mkdir -p "$NIGHT/data/incoming" "$NIGHT/data/pending" "$NIGHT/data/current" \
        "$NIGHT/data/state" "$NIGHT/logs"
    as_dsl41 cp "$ESTATE/incidents.conf" "$NIGHT/incidents.conf"
    as_dsl41 tee "$NIGHT/profile.env" >/dev/null <<ENV
export NIGHTBANK_DATA="$NIGHT/data"
export NIGHTBANK_STATE="$NIGHT/data/state"
export NIGHTBANK_INCIDENTS="$NIGHT/incidents.conf"
export NIGHTBANK_SOCKET="$SOCK"
export PATH="$NIGHTBANK/bin:$VENV/bin:\$PATH"
ENV
    # docs/deploy.md: the run root is the service user's; the engine creates what is inside
    sudo install -d -m 0755 /srv/dsl41/runs
    sudo install -d -o dsl41 -g dsl41 -m 0700 "$ROOT"
    as_dsl41 touch "$HOOK_EVENTS"
    sudo tee /etc/dsl41/status-hook >/dev/null <<'SH'
#!/bin/sh
exec /bin/cat >> /srv/dsl41/nightbank/night/status-hooks.jsonl
SH
    sudo chmod 0755 /etc/dsl41/status-hook
    # The main config's declared lint policy determines admission (DL-437).
    out=$(as_dsl41 "$DSL41" lint --config "$CONFIG") || fail "lint refused the estate: $out"
    [ -z "$out" ] || fail "the installed estate does not lint clean: $out"
    sed "s/<version>/$version/g" "$REPO/examples/nightbank/deploy/dsl41-engine.service" | \
        sudo tee "/etc/systemd/system/$UNIT" >/dev/null
    sed "s/<version>/$version/g" "$REPO/examples/nightbank/deploy/dsl41-engine-down.service" | \
        sudo tee /etc/systemd/system/dsl41-engine-down.service >/dev/null
    sudo systemd-analyze verify "/etc/systemd/system/$UNIT"
    sudo systemctl daemon-reload
    sudo systemctl enable "$UNIT"
    [ "$(systemctl is-enabled "$UNIT")" = enabled ] || fail "$UNIT is not enabled"
    ok "dsl41 $(cat "$STATE/version-installed"), the estate and $UNIT are installed"
}

step_start() { # the first start creates the store; the scheduled jobs are held
    local mark job
    mark=$(date +%s)
    manual start
    wait_running
    sudo test -f "$ROOT/engine.db" || fail "no $ROOT/engine.db after the first start"
    wait_for 10 "the journal says 'engine up'" journal_has "$mark" "engine up; control socket: $SOCK"
    for job in "${SCHEDULED[@]}"; do
        request ON_HOLD "$job"
    done
    [ "$(job_field APAC_EOD_B .on_hold)" = true ] || fail "APAC_EOD_B is not on hold"
    ok "the engine is up on $ROOT; the calendar's jobs are held"
}

step_restart() { # systemctl restart drains and starts on the same root
    local invocation mark
    invocation=$(prop InvocationID)
    mark=$(date +%s)
    manual restart
    wait_running
    [ "$(prop InvocationID)" != "$invocation" ] || fail "no new invocation"
    wait_for 10 "the stop was a clean drain" journal_has "$mark" "engine stopped: clean_shutdown"
    [ "$(job_field APAC_EOD_B .on_hold)" = true ] || fail "the hold did not survive the restart"
    ok "the restart resumed $ROOT: the operator's holds are still there"
}

step_reboot_before() { # before the host restarts: the unit is enabled and running
    [ "$(systemctl is-enabled "$UNIT")" = enabled ] || fail "$UNIT is not enabled"
    is_state active || fail "$UNIT is $(prop ActiveState)"
    prop InvocationID >"$STATE/invocation-before-reboot"
    ok "$UNIT is enabled and active before the reboot"
}

step_reboot_after() { # after the host restarts: the enabled unit resumed the same root
    wait_for 60 "$UNIT started at boot" is_state active
    wait_running
    [ "$(prop InvocationID)" != "$(cat "$STATE/invocation-before-reboot")" ] ||
        fail "the unit kept its invocation across the reboot"
    [ "$(job_field APAC_EOD_B .on_hold)" = true ] || fail "the hold did not survive the reboot"
    ok "the boot started $UNIT, which resumed $ROOT"
}

step_restore() { # O: installed backup and restore with independent pins (DL-443)
    sudo "$VENV/bin/python" "$REPO/examples/nightbank/deploy/restore-drill.py" \
        "$DSL41" "$ROOT" "$CONFIG" "$NIGHTBANK" "$NIGHT" "$STATE" "$UNIT"
}

step_boot_identity_before() { # O: record the container-visible identity (runner-design §6a)
    cat /proc/sys/kernel/random/boot_id >"$STATE/kernel-boot-before"
}

step_boot_identity_after() { # O: a container is not a new kernel boot (runner-design §6a)
    cat /proc/sys/kernel/random/boot_id >"$STATE/kernel-boot-after"
    ok "container-visible boot IDs: $(cat "$STATE/kernel-boot-before") -> $(cat "$STATE/kernel-boot-after"); real host reboot remains G-boot"
}

step_kill_engine() { # SIGKILL of the engine: the unit restarts it and the run goes on
    local main restarts mark run old after
    request FORCE_STARTJOB DRILL_LONG_C
    wait_for 60 "DRILL_LONG_C is running" attempt_is DRILL_LONG_C 1 RUNNING
    run=$(job_field DRILL_LONG_C .run_number)
    old=$(pids_of "drill-job long")
    [ -n "$old" ] || fail "no DRILL_LONG_C process"
    main=$(prop MainPID)
    restarts=$(prop NRestarts)
    mark=$(date +%s)
    sudo kill -KILL "$main"
    wait_for 60 "systemd restarted the engine" replaced "$main"
    wait_running
    [ "$(prop NRestarts)" = $((restarts + 1)) ] || fail "NRestarts did not rise by one"
    wait_for 10 "the journal says status=9/KILL" journal_has "$mark" "status=9/KILL"
    # DL-433: the engine's death ended the attempt; the interruption rule reruns the job as a
    # new attempt of the same run, after the cause the restart read
    wait_for 60 "DRILL_LONG_C runs a second attempt" attempt_is DRILL_LONG_C 2 RUNNING
    [ "$(job_field DRILL_LONG_C .run_number)" = "$run" ] || fail "the rerun opened another run"
    after=$(job_field DRILL_LONG_C .attempt.after)
    case $after in
        '"engine_death"' | '"lifeline"') ;;
        *) fail "the second attempt follows $after, not the engine's death" ;;
    esac
    for pid in $old; do
        ! sudo kill -0 "$pid" 2>/dev/null || fail "the old command $pid outlived the engine"
    done
    ok "after a SIGKILL the unit resumed $ROOT; attempt 1 ended ($after), attempt 2 runs"
    request KILLJOB DRILL_LONG_C
    wait_for 60 "DRILL_LONG_C settled after KILLJOB" attempt_settled DRILL_LONG_C
}

# the stubborn command touched its mark after it began to ignore TERM
stubborn_armed() { sudo test -e "$STUBBORN_ARMED"; }
step_drain() { # systemctl stop with a live job: TERM, the grace, KILL, a clean shutdown
    local mark t0 took after down
    down=$(hook_count engine_down)
    sudo rm -f "$STUBBORN_ARMED"
    request FORCE_STARTJOB DRILL_STUBBORN_C
    wait_for 60 "DRILL_STUBBORN_C is running" attempt_is DRILL_STUBBORN_C 1 RUNNING
    wait_for 30 "DRILL_STUBBORN_C ignores TERM" stubborn_armed
    mark=$(date +%s)
    t0=$SECONDS
    sudo systemctl stop "$UNIT"
    took=$((SECONDS - t0))
    is_state inactive || fail "$UNIT is $(prop ActiveState) after the stop"
    # the job ignores TERM, so its stop takes grace_term_s (10 s) before the KILL
    ((took >= 10)) || fail "the stop took ${took}s, less than the TERM grace"
    # systemd 255 prints `status=0`, systemd 239 `status=0/SUCCESS`
    prop ExecStop | grep -qE 'code=exited ; status=0(/SUCCESS)? ' ||
        fail "ExecStop did not exit 0: $(prop ExecStop)"
    wait_for 10 "the drain was clean" journal_has "$mark" "engine stopped: clean_shutdown"
    gone "drill-job stubborn" || fail "the stubborn command outlived the drain"
    sleep 2
    hook_count_is engine_down "$down" || fail "normal stop activated OnFailure"
    ok "the drain took ${took}s, ExecStop exited 0 and the store says clean_shutdown"
    # the next start reads how the attempt ended: a rerun after engine_stop
    manual start
    wait_running
    wait_for 60 "DRILL_STUBBORN_C reran" attempt_is DRILL_STUBBORN_C 2 RUNNING
    after=$(job_field DRILL_STUBBORN_C .attempt.after)
    [ "$after" = '"engine_stop"' ] || fail "the rerun follows $after, not engine_stop"
    ok "the drained attempt is recorded as stopped by engine_stop"
    request KILLJOB DRILL_STUBBORN_C
    wait_for 60 "DRILL_STUBBORN_C settled after KILLJOB" attempt_settled DRILL_STUBBORN_C
}

step_restart_faults() { # O: installed fault orderings, DL-433, DL-576, DL-580
    local scenario unit
    sudo systemctl stop "$UNIT"
    sudo install -d -o dsl41 -g dsl41 -m 0700 "$STATE/restart-faults"
    local scenarios
    scenarios=$(as_dsl41 "$VENV/bin/python" -I "$REPO/examples/nightbank/deploy/restart_faults.py" list)
    for scenario in $scenarios; do
        unit=dsl41-restart-fault-$scenario
        # The driver and its engines use the installed release under systemd. Keeping the
        # driver alive across engine deaths preserves residue for recovery to prove (DL-433).
        sudo systemd-run --wait --pipe --collect --unit "$unit" \
            --property=User=dsl41 --property=Group=dsl41 \
            --property=Type=oneshot --property=TimeoutStartSec=90 \
            "$VENV/bin/python" -I "$REPO/examples/nightbank/deploy/restart_faults.py" \
            "$scenario" "$STATE/restart-faults/$scenario"
        ok "installed O restart fault: $scenario"
    done
    manual start
    wait_running
}

step_reload() { # reread and update with a live job and a changed definition (DL-432)
    local rev out rc=0
    request FORCE_STARTJOB DRILL_LONG_C
    wait_for 60 "DRILL_LONG_C is running" attempt_is DRILL_LONG_C 1 RUNNING
    rev=$(status | jq .config_rev)
    write_drill_jil v2
    out=$(cli reread -S "$SOCK") || rc=$?
    printf '%s\n' "$out"
    [ "$rc" = 1 ] || fail "reread exited $rc, not 1 (a plan that stops a running job)"
    status | jq -e '.jobs.DRILL_LONG_C.reread == {change: "changed", action: "rerun"}' >/dev/null ||
        fail "reread does not forecast DRILL_LONG_C changed and rerun"
    # the update applies the read this reread staged, by the name its own reply printed, so
    # another operator's later read is refused stale_plan, not applied (DL-569)
    name=$(printf '%s\n' "$out" | sed -n 's/^staged read \([0-9a-f]\{12\}\)\( .*\)\{0,1\}$/\1/p')
    [ -n "$name" ] || fail "reread staged no read"
    out=$(cli update -S "$SOCK" "$name" --wait) || fail "update --wait failed: $out"
    printf '%s\n' "$out"
    [ "$(status | jq .config_rev)" = $((rev + 1)) ] || fail "config_rev did not move past $rev"
    wait_for 60 "DRILL_LONG_C reran" attempt_is DRILL_LONG_C 2 RUNNING
    [ "$(job_field DRILL_LONG_C .attempt.after)" = '"update_stop"' ] ||
        fail "the rerun follows $(job_field DRILL_LONG_C .attempt.after), not update_stop"
    wait_for 30 "the rerun runs the new definition" alive "drill-job long v2"
    cli query spec --job DRILL_LONG_C --socket "$SOCK" | grep -qF "long v2" ||
        fail "spec does not serve the new definition"
    ok "the update stopped DRILL_LONG_C (update_stop) and reran it under revision $((rev + 1))"
    request KILLJOB DRILL_LONG_C
    wait_for 60 "DRILL_LONG_C settled after KILLJOB" attempt_settled DRILL_LONG_C
}

# a leak row's child wrote that it traps TERM
armed() { sudo grep -qx '[0-9][0-9]* ARMED' "$LEAK_MARK" 2>/dev/null; }
# the leak row's child PID wrote that it got TERM, and is gone
termed() { # termed PID
    sudo grep -qx "$1 TERM" "$LEAK_MARK" 2>/dev/null && ! sudo kill -0 "$1" 2>/dev/null
}
# a child wrote that it got TERM, and no child is left
some_termed() {
    sudo grep -qx '[0-9][0-9]* TERM' "$LEAK_MARK" 2>/dev/null && gone drill-leak-child
}

# the start-up line of this serving invocation names PID among those it signalled (DL-580)
startup_signalled() { # startup_signalled PID
    sudo journalctl -u "$UNIT" "_SYSTEMD_INVOCATION_ID=$(prop InvocationID)" -o cat --no-pager |
        grep "^dsl41: start-up scan of this run root's marker: " | grep -qw -- "$1"
}

step_leak() { # a left child runs on live; the restart TERMs it (DL-576, DL-580)
    local main child
    # live: the command exits 0 and leaves a child that carries its cookie. Nothing is looked
    # for after an attempt ended, so the child runs on and nothing signals it (DL-576)
    sudo rm -f "$LEAK_MARK"
    request FORCE_STARTJOB DRILL_LEAK_C
    wait_for 60 "DRILL_LEAK_C succeeded" job_is DRILL_LEAK_C SUCCESS
    wait_for 30 "DRILL_LEAK_C settled" attempt_settled DRILL_LEAK_C
    wait_for 30 "the child DRILL_LEAK_C left runs on" alive drill-leak-child
    wait_for 30 "the child DRILL_LEAK_C left traps TERM" armed
    if sudo grep -q TERM "$LEAK_MARK" 2>/dev/null; then
        fail "the engine signalled the child DRILL_LEAK_C left"
    fi
    sudo pkill -TERM -f drill-leak-child || true
    wait_for 30 "the drill ended the child DRILL_LEAK_C left" some_termed
    # at a restart: the shipped unit's KillMode=control-group ends every process of the unit
    # when the engine dies, so nothing would be left for the restart to find. A drill-only
    # drop-in, KillMode=process, leaves the child alive, as an engine run outside a unit
    # would. The wrapper's lifeline ends only its command's process group, so the TERM the
    # child records comes from the restarted engine's start-up function.
    sudo install -d "$(dirname "$LEAK_DROP_IN")"
    printf '[Service]\nKillMode=process\n' | sudo tee "$LEAK_DROP_IN" >/dev/null
    sudo systemctl daemon-reload
    sudo rm -f "$LEAK_MARK"
    request FORCE_STARTJOB DRILL_LEAK_LIVE_C
    wait_for 60 "DRILL_LEAK_LIVE_C is running" attempt_is DRILL_LEAK_LIVE_C 1 RUNNING
    wait_for 30 "the child is there" alive drill-leak-child
    wait_for 30 "the child traps TERM" armed
    child=$(pids_of drill-leak-child)
    [ "$(wc -w <<<"$child")" = 1 ] || fail "more than one child: $child"
    main=$(prop MainPID)
    sudo kill -KILL "$main"
    wait_for 60 "systemd restarted the engine" replaced "$main"
    wait_for 60 "the restarted engine TERMed the child $child left from before" termed "$child"
    wait_running
    wait_for 10 "the start-up function names the child $child" startup_signalled "$child"
    sudo rm -f "$LEAK_DROP_IN"
    sudo systemctl daemon-reload
    ok "the child a command left ran on live and was TERMed at the restart"
    # the rerun left a child of its own outside its group: KILLJOB ends the command, and the
    # drill ends the child, which no stop reaches (DL-576)
    request KILLJOB DRILL_LEAK_LIVE_C
    wait_for 60 "DRILL_LEAK_LIVE_C settled" attempt_settled DRILL_LEAK_LIVE_C
    sudo pkill -TERM -f drill-leak-child || true
    wait_for 30 "no child is left" gone drill-leak-child
}

# The unit failed with exit CODE and systemd left it there: no new invocation and no restart
# for twice RestartSec and more.
assert_stays_failed() { # assert_stays_failed CODE
    local invocation restarts
    wait_for 60 "$UNIT is failed" is_state failed
    invocation=$(prop InvocationID)
    restarts=$(prop NRestarts)
    sleep 12
    is_state failed || fail "$UNIT left failed: $(prop ActiveState)"
    [ "$(prop InvocationID)" = "$invocation" ] || fail "$UNIT was started again"
    [ "$(prop NRestarts)" = "$restarts" ] || fail "$UNIT was restarted"
    [ "$(prop ExecMainStatus)" = "$1" ] || fail "exit $(prop ExecMainStatus), expected $1"
}

step_refusal() { # pending source changes cannot deploy or refuse restart (DL-437)
    local mark rev down refused
    # the estate the row found, restored afterwards whichever rows ran before it
    cp "$DRILL_JIL" "$STATE/drill.jil.before"
    rev=$(status | jq .config_rev)
    write_drill_jil v3
    mark=$(date +%s)
    manual restart
    wait_running
    wait_for 10 "the journal reports pending sources" \
        journal_has "$mark" "1 pending source changes; run dsl41 reread"
    [ "$(status | jq .config_rev)" = "$rev" ] || fail "restart applied an unreviewed source"
    ok "restart retained revision $rev and reported the pending source"
    sudo install -m 0644 "$STATE/drill.jil.before" "$DRILL_JIL"
    # A store version mismatch still refuses startup (DL-433, DL-437).
    sudo systemctl stop "$UNIT"
    down=$(hook_count engine_down)
    refused=$(hook_count engine_refused)
    sudo "$VENV/bin/python" - "$ROOT/engine.db" <<'PY'
import sqlite3
import sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("UPDATE meta SET value = '999' WHERE key = 'state_version'")
PY
    manual start
    assert_stays_failed 2
    wait_for 10 "startup refusal delivered engine_refused" hook_count_is engine_refused "$((refused + 1))"
    wait_for 10 "startup refusal activated OnFailure" hook_count_is engine_down "$((down + 1))"
    sudo "$VENV/bin/python" - "$ROOT/engine.db" <<'PY'
import sqlite3
import sys
from dsl41.runner_ledger import STATE_MACHINE_VERSION
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("UPDATE meta SET value = ? WHERE key = 'state_version'", (str(STATE_MACHINE_VERSION),))
PY
    manual start
    wait_running
    ok "a named state version refusal kept the unit down; restoring the store recovered it"
}

step_start_limit() { # five crashes in 300 s leave the unit failed; reset-failed recovers
    local mark kills=0 pid down
    down=$(hook_count engine_down)
    sudo systemctl reset-failed "$UNIT"
    mark=$(date +%s)
    while ((kills < 10)) && ! is_state failed; do
        wait_running
        pid=$(prop MainPID)
        sudo kill -KILL "$pid"
        kills=$((kills + 1))
        wait_for 60 "the unit restarted the engine or gave up" moved_on "$pid"
    done
    is_state failed || fail "$UNIT was still restarted after $kills kills"
    # reset-failed cleared the counter: five restarts fit StartLimitBurst, the sixth does not
    [ "$kills" = 6 ] || fail "the unit gave up after $kills kills, not 6"
    wait_for 10 "the journal names the start limit" journal_has "$mark" "repeated too quickly"
    wait_for 10 "crash-loop exhaustion activated OnFailure" hook_count_at_least engine_down "$((down + 1))"
    ok "after $kills kills the unit stays failed (StartLimitBurst=5)"
    manual start
    wait_running
    ok "reset-failed and a start recovered the engine on $ROOT"
}

step_malformed_toml() { # OnFailure has no dependency on TOML readability (DL-446)
    local down refused
    sudo systemctl stop "$UNIT"
    down=$(hook_count engine_down)
    refused=$(hook_count engine_refused)
    sudo cp "$CONFIG" "$STATE/config.before"
    printf 'invalid = [\n' | sudo tee "$CONFIG" >/dev/null
    manual start
    assert_stays_failed 2
    wait_for 10 "malformed TOML activated the independent helper" hook_count_is engine_down "$((down + 1))"
    hook_count_is engine_refused "$refused" || fail "malformed TOML invoked the engine hook"
    as_dsl41 cat "$HOOK_EVENTS" | jq -e -s --arg root "$ROOT" \
        '[.[] | select(.event == "engine_down")] | all(.v == 1 and .unit == "dsl41-engine.service" and .run_root == $root and .job == null and .run_number == null and .transition == null and .threshold_s == null)' >/dev/null ||
        fail "engine_down payload differs from its literal unit arguments"
    sudo cp "$STATE/config.before" "$CONFIG"
    manual start
    wait_running
    ok "malformed TOML leaves engine_refused silent and delivers engine_down"
}

step_upgrade() { # select a compatible engine release independently of app inputs (DL-437)
    local wheel before after rev version
    wheel=$(find "$DELIVERY" -maxdepth 1 -name 'dsl41-*.post*.whl' | head -n 1)
    [ -n "$wheel" ] || fail "no newer dsl41 wheel in $DELIVERY"
    before=$(installed_version)
    rev=$(status | jq .config_rev)
    sudo systemctl stop "$UNIT"
    version=$(basename "$wheel")
    version=${version#dsl41-}
    version=${version%%-*}
    VENV=/opt/dsl41/releases/$version
    DSL41=$VENV/bin/dsl41
    sudo python3.12 -m venv "$VENV"
    sudo "$VENV/bin/pip" install --quiet --disable-pip-version-check --no-index --find-links /wheelhouse -r "$DELIVERY/requirements.txt"
    sudo "$VENV/bin/pip" install --quiet --disable-pip-version-check --no-deps "$wheel"
    after=$(installed_version)
    [ "$after" != "$before" ] || fail "the venv still has dsl41 $before"
    sed "s/<version>/$version/g" "$REPO/examples/nightbank/deploy/dsl41-engine.service" | \
        sudo tee "/etc/systemd/system/$UNIT" >/dev/null
    sed "s/<version>/$version/g" "$REPO/examples/nightbank/deploy/dsl41-engine-down.service" | \
        sudo tee /etc/systemd/system/dsl41-engine-down.service >/dev/null
    sudo systemctl daemon-reload
    installed_version >"$STATE/version-installed"
    manual start
    wait_running
    sudo grep -qF "$VENV/bin/python" "/proc/$(prop MainPID)/cmdline" ||
        fail "the engine does not run from $VENV"
    [ "$(status | jq .config_rev)" = "$rev" ] || fail "config_rev moved across the upgrade"
    [ "$(job_field APAC_EOD_B .on_hold)" = true ] || fail "the hold did not survive the upgrade"
    ok "dsl41 $before -> $after in $VENV; the restart resumed $ROOT at revision $rev"
}

step_diagnostics() { # what an operator reads after a failure; never fails
    sudo systemctl status "$UNIT" --no-pager || true
    sudo journalctl -u "$UNIT" -o short-precise --no-pager | tail -n 300 || true
    cli runs "$ROOT" || true
    status || true
}

step_storage() { # O: DL-99/DL-428, installed exclusion and real full-filesystem admission
    local refusals
    refusals=$(hook_count engine_refused)
    sudo install -d -o dsl41 -g dsl41 -m 0700 "$STATE/storage"
    as_dsl41 timeout -k 15 180 "$VENV/bin/python" -I "$REPO/examples/nightbank/deploy/storage_probe.py" \
        unit --work "$STATE/storage/unit" --unit "$UNIT" --config "$CONFIG" --root "$ROOT"
    wait_for 10 "both refused contenders delivered outside the run root" \
        hook_count_is engine_refused "$((refusals + 2))"
    as_dsl41 timeout -k 15 180 "$VENV/bin/python" -I "$REPO/examples/nightbank/deploy/storage_probe.py" \
        leader --work "$STATE/storage/leader"
    as_dsl41 timeout -k 15 180 "$VENV/bin/python" -I "$REPO/examples/nightbank/deploy/storage_probe.py" \
        admission --work "$STATE/storage/admission" --bounded /srv/dsl41-storage
    as_dsl41 cp -a /srv/dsl41-storage/admission "$STATE/storage/filesystem"
    ok 'installed storage: frozen leader exclusion, UNKNOWN on ENOSPC and exact recovery'
}

case ${1-} in
    --list) printf '%s\n' "${ROWS[@]}" ;;
    reboot-before | reboot-after | boot-identity-before | boot-identity-after | diagnostics) "step_${1//-/_}" ;;
    *)
        for row in "${ROWS[@]}"; do
            if [ "$row" = "${1-}" ] && [ "$row" != reboot ]; then
                "step_${row//-/_}"
                exit 0
            fi
        done
        fail "usage: drill-steps.sh --list | ROW (one of: ${ROWS[*]}; reboot runs as" \
            "reboot-before and reboot-after) | diagnostics"
        ;;
esac
