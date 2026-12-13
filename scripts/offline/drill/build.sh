#!/bin/bash
# DL-397 keeps the native target free of uv. Only fetch needs an index.
set -euo pipefail
[[ -f /run/.containerenv && "$PWD" == /drill ]]
export PYTHON=/usr/bin/python3.12
if command -v uv; then exit 1; fi
grep -q '^ID="\?rocky"\?$' /etc/os-release
grep -q '^VERSION_ID="\?8\.' /etc/os-release
uname -a
cat /etc/rocky-release
rpm -q python3.12 python3.12-pip rpm-build systemd
case "$1" in
    fetch)
        for side in old new; do
            bash "$side/scripts/offline/build-wheelhouse.sh" "$side"/inputs/*.whl \
                "$side/inputs" "$side/bundle"
        done
        ;;
    build)
        mkdir packages
        for side in old new; do
            tools="$side/scripts/offline"
            bundle="$PWD/$side/bundle"
            bash "$tools/qualify.sh" "$bundle" "/opt/qualify-$side"
            bash "$tools/build-rpm-source.sh" "$bundle" "$side/source"
            top="$PWD/$side/rpm"
            mkdir -p "$top"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}
            cp "$side/source/"*.tar.gz "$top/SOURCES/"
            version=$(jq -er .version "$bundle/manifest.json")
            rpmbuild -bb "$side/source/dsl41-offline.spec" --define "_topdir $top" \
                --define "dsl41_version $version" --define 'dsl41_release 1' \
                --define 'dsl41_profile base'
            cp "$top"/RPMS/*/*.rpm packages/
            cp "$bundle/manifest.json" "packages/$side.json"
        done
        (cd packages && sha256sum -- *.rpm > SHA256SUMS)
        ;;
    lifecycle)
        cp rpm-lifecycle.sh new/scripts/offline/
        bash new/scripts/offline/rpm-lifecycle.sh new/bundle /lifecycle
        ;;
    *) exit 2 ;;
esac
