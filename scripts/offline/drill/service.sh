#!/bin/bash
# Only the disposable target may own these paths (DL-389, DL-474).
set -euo pipefail
[[ -f /run/.containerenv && "$PWD" == /drill && ! -e /opt/dsl41 && ! -L /opt/dsl41 ]]
prefix=/opt/dsl41
active=$prefix/.venv
cli=$active/bin/dsl41
root=/srv/dsl41/runs/nightbank
unit=dsl41-engine.service
mkdir evidence
trap 'journalctl -u "$unit" --no-pager -o cat > evidence/unit.log' EXIT
timeout 45 systemctl is-system-running --wait
rpm -qa | sort > evidence/os-packages.txt
uname -a
cat /etc/rocky-release
(cd packages && sha256sum -c SHA256SUMS && rpm -K ./*.rpm)
if rpm -q dsl41-offline; then exit 1; fi

unselected() {
    if [[ "$1" == old ]]; then
        [[ ! -e "$active" && ! -L "$active" ]]
    else
        [[ "$(readlink "$active")" == "$old_link" ]]
        [[ "$(readlink -f "$active")" == "$(cat evidence/old-active)" ]]
        [[ "$(systemctl show -p ActiveState --value "$unit")" == inactive ]]
        diff -qr "backup$root" "$root"
    fi
}

install_package() {
    local side=$1 version=$2 delivery candidate package expected
    expected="dsl41-offline-$version-1.el8.$(uname -m)"
    package="packages/$expected.rpm"
    [[ "$(rpm -qp "$package")" == "$expected" ]]
    unselected "$side"
    rpm -Uvh "$package"
    [[ "$(rpm -q dsl41-offline)" == "$expected" ]]
    rpm -V dsl41-offline
    delivery=$prefix/delivery/$version-1.el8
    cmp "packages/$side.json" "$delivery/manifest.json"
    candidate=$(python3.12 -I "$delivery/tools/bundle.py" candidate "$delivery" "$prefix" base)
    python3.12 -I "$delivery/tools/bundle.py" verify "$delivery" "$candidate" base
    cp "$delivery/manifest.json" "evidence/$side-manifest.json"
    cp "$candidate/.dsl41/receipt.json" "evidence/$side-receipt.json"
    unselected "$side"
    [[ ! -e "$active.next" && ! -L "$active.next" ]]
    ln -s ".venvs/$(basename "$candidate")" "$active.next"
    mv -Tf "$active.next" "$active"
    readlink -f "$active" > "evidence/$side-active"
    [[ "$(cat "evidence/$side-active")" == "$candidate" ]]
    [[ "$("$cli" --version)" == "dsl41 $version" ]]
}

engine() {
    sudo -u dsl41 "$cli" "$@" --socket "$root/control.sock"
}

start() {
    systemctl start "$unit"
    for _ in {1..30}; do
        if engine query status --json > status.json &&
            jq -e '.engine=="RUNNING" and .update==null' status.json >/dev/null; then
            [[ "$(systemctl show -p NRestarts --value "$unit")" == 0 ]]
            return
        fi
        sleep 1
    done
    return 1
}

run_job() {
    engine sendevent STARTJOB -J probe | jq -e '.ok and .decision=="applied"'
    for _ in {1..30}; do
        engine query status --json > status.json
        if jq -e --argjson n "$1" '.engine=="RUNNING" and .update==null and
            .jobs.probe.run_number==$n and .jobs.probe.status=="SUCCESS"' status.json >/dev/null; then
            return 0
        fi
        sleep 1
    done
    return 1
}

stop() {
    systemctl stop "$unit"
    [[ "$(systemctl show -p ActiveState --value "$unit")" == inactive ]]
    [[ "$(systemctl show -p Result --value "$unit")" == success ]]
    [[ "$(systemctl show -p MainPID --value "$unit")" == 0 ]]
    if pgrep -a -u dsl41; then exit 1; else [[ $? == 1 ]]; fi
    [[ ! -s "$root/engine.db-wal" ]]
}

install_package old 2.1.0
old_link=$(readlink "$active")
useradd --system --user-group --home-dir /srv/dsl41 --no-create-home dsl41
install -d -m 0755 /etc/dsl41 /opt/nightbank/cfg /srv/dsl41/runs
install -d -o dsl41 -g dsl41 -m 0700 "$root"
sed -e 's@releases/<version>@.venv@g' -e '/^OnFailure=/d' "$unit" > "/etc/systemd/system/$unit"
printf '%s\n' 'insert_job: probe' 'job_type: c' 'command: /usr/bin/true' > /opt/nightbank/cfg/probe.jil
cat >/etc/dsl41/dsl41.toml <<'TOML'
format_version = 1
[engine]
run_root = "/srv/dsl41/runs/nightbank"
machine_policy = "local-eligible"
[estate]
include = ["/opt/nightbank/cfg/*.jil"]
properties = []
timezone = "UTC"
[lint]
refuse = "none"
ignore = []
TOML
systemctl daemon-reload
systemd-analyze verify "/etc/systemd/system/$unit"
start
run_job 1
engine query history --job probe > evidence/before.json
stop
(
    flock -n -x 9
    mkdir backup
    cp -a --parents "$root" /etc/dsl41 /opt/nightbank "$active" "$(readlink -f "$active")" \
        "/etc/systemd/system/$unit" backup
) 9<"$root/leader.lock"
cp "backup$root/engine.db" evidence/old.db
python3.12 -I check.py before evidence
install_package new 2.2.0
diff -qr "backup$root" "$root"
for phase in first second; do
    start
    engine query history --job probe > "evidence/$phase.json"
    cmp <(jq -S .runs evidence/before.json) <(jq -S .runs "evidence/$phase.json")
    python3.12 -I check.py "$phase" evidence "$root/engine.db"
    if [[ "$phase" == first ]]; then stop; fi
done
run_job 2
engine query history --job probe > evidence/final.json
stop
cp "$root/engine.db" evidence/final.db
journalctl -u "$unit" --no-pager -o cat > evidence/unit.log
python3.12 -I check.py check evidence
