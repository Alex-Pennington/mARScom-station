#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Local install or --root DIR for staging. Install the shutdown-aware gale-key (see docs/gale-power.md).
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
root=
if [[ ${1:-} == --root ]]; then
    root=${2:?staging directory required}
    [[ $root == /* && $root != / ]] || exit 2
    shift 2
fi
uid=${1:?station user numeric UID required}
mount=${2:-srv-greybeard-store.mount}
[[ $uid =~ ^[0-9]+$ && $mount =~ ^[a-zA-Z0-9_.@-]+\.mount$ ]] || exit 2
units=$root/etc/systemd/system
lib=$root/usr/local/lib/greybeard-ale
if [[ -z $root ]]; then
    id "$uid" >/dev/null
fi
install -Dm644 "$repo/scripts/units/gale-power.service" "$units/gale-power.service"
# Retire the previous power installer's socket and polkit overrides on upgrade.
rm -f "$units/gale-key.service.d/70-gale-power.conf" "$root/etc/polkit-1/rules.d/49-gale-power.rules"
install -d "$lib"
install -m644 "$repo"/tools/{gale_power,power_primitive}.py "$lib/"

# The dev stations run scan, LQA and the transient mover under the station user's manager.
# Keep that manager up until the ordered stop jobs have reached it.
install_user_stop_unit() {
    local name=$1 after=$2
    shift 2
    cat > "$units/$name.service" <<EOF
[Unit]
Description=Stop station user units at the ordered power boundary ($name)
After=user@$uid.service $after
[Service]
Type=oneshot
RemainAfterExit=yes
User=$uid
Environment=XDG_RUNTIME_DIR=/run/user/$uid
ExecStart=/usr/bin/true
ExecStop=-/usr/bin/systemctl --user stop $*
TimeoutStopSec=30
EOF
}
install_user_stop_unit gale-power-writers "$mount" ale-lqa.service gale-rx-mover.service
install_user_stop_unit gale-power-scan gale-power-writers.service ale-scan.service

install_stop_order() {
    local name=$1 after=$2 timeout=$3
    mkdir -p "$units/$name.service.d"
    cat > "$units/$name.service.d/70-gale-power.conf" <<EOF
[Unit]
After=$after
[Service]
TimeoutStopSec=$timeout
EOF
}
install_stop_order gale-kiosk appliance-core.service 10
install_stop_order appliance-core 'gale-rx.service ale-scan.service gale-power-scan.service' 90
# Only the public status directory is visible in the core's static web root.
echo 'BindReadOnlyPaths=-/run/gale-power/public:/opt/gale/web/power' >> "$units/appliance-core.service.d/70-gale-power.conf"
writers="ale-lqa.service gale-rx-mover.service gale-power-writers.service"
install_stop_order gale-rx "$writers" 30
install_stop_order ale-scan "$writers" 30
install_stop_order ale-lqa "$mount" 30
install_stop_order gale-rx-mover "$mount" 30
for name in ale-scan ale-lqa gale-rx-mover; do
    dir=$root/etc/systemd/user/$name.service.d
    mkdir -p "$dir"
    printf '[Service]\nTimeoutStopSec=25\n' > "$dir/70-gale-power.conf"
done
mkdir -p "$units/gale-power.service.d"
printf '[Unit]\nWants=gale-power-scan.service gale-power-writers.service\n' > "$units/gale-power.service.d/70-users.conf"
if [[ -z $root ]]; then
    systemctl daemon-reload
    systemctl enable gale-power.service
fi
