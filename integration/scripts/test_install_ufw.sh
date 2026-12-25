#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Stage 7 of scripts/install.sh with ufw really active (docs/install-from-scratch.md, section 7).
# It changes the firewall and the system: never run it on a computer that you keep.
#   MARSCOM_DISPOSABLE=1 integration/scripts/test_install_ufw.sh BEFORE
# BEFORE is the script from before the ufw rule. The addresses are documentation addresses.
set -euo pipefail
[[ ${MARSCOM_DISPOSABLE-} == 1 ]] || { echo "Set MARSCOM_DISPOSABLE=1 on a disposable computer only." >&2; exit 2; }
before=$(realpath "$1")
here=$(cd "$(dirname "$0")/../.." && pwd)
install=$here/scripts/install.sh
work=$(mktemp -d "$HOME/ufw-test.XXXXXX")
vpn=192.0.2.1 other=192.0.2.2 vpn2=203.0.113.1 lan=198.51.100.1
mine="marscom-screen, made by scripts/install.sh"

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; sudo ufw status verbose >&2 || true; exit 1; }
screen() {  # screen SCRIPT ARG...: run stage 7 with no terminal and show its output
    local script=$1
    shift
    bash "$script" --stage 7 "$@" </dev/null >"$work/out.txt" 2>&1 || { cat "$work/out.txt"; fail "the run failed: $*"; }
    cat "$work/out.txt"
}
result() { grep -q "Station screen  *$1" "$work/out.txt" || fail "stage 7 is not '$1'"; }
said() { grep -qF -- "$1" "$work/out.txt" || fail "not said: $1"; }
rules() { sudo env LC_ALL=C ufw show added | grep '^ufw ' || true; }
rule() { echo "ufw allow in on $1 to any port 8101 proto tcp comment '$2'"; }
code() { curl -s -o /dev/null --max-time 4 -w '%{http_code}' "$@" || true; }
peer_code() { sudo ip netns exec peer curl -s -o /dev/null --max-time 5 -w '%{http_code}' "$1" || true; }
lan_code() { sudo ip netns exec lan curl -s -o /dev/null --max-time 4 -w '%{http_code}' "$1" || true; }
url=http://$vpn:8101/
reached() { [[ $(peer_code "$url") == 401 ]] || fail "the VPN peer gets no login: $*"; }
blocked() { [[ $(peer_code "$url") == 000 ]] || fail "the VPN peer reaches the screen: $*"; }
lan_closed() {
    [[ $(lan_code "$url") == 000 && $(lan_code "http://$lan:8101/") == 000 ]] || fail "open on the LAN side: $*"
}

sudo apt-get -o DPkg::Lock::Timeout=600 update >/dev/null
sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y --no-install-recommends \
    wireguard-tools iproute2 curl iputils-ping ufw >/dev/null
printf 'ufw-test-%s%s\n' "$RANDOM" "$RANDOM" >"$work/pw"
( umask 077; wg genkey >"$work/k1"; wg genkey >"$work/k2" )

# wg0 and a peer at the other end of the tunnel; an ordinary network; a second tunnel, wg2.
sudo ip netns add peer
sudo ip link add wg0 type wireguard
sudo ip link add wg1 type wireguard
sudo ip link set wg1 netns peer
sudo wg set wg0 private-key "$work/k1" listen-port 51820 peer "$(wg pubkey <"$work/k2")" allowed-ips "$other/32"
sudo ip addr add "$vpn/24" dev wg0
sudo ip link set wg0 up
sudo ip netns exec peer wg set wg1 private-key "$work/k2" \
    peer "$(wg pubkey <"$work/k1")" allowed-ips "$vpn/32" endpoint 127.0.0.1:51820 persistent-keepalive 2
sudo ip netns exec peer ip addr add "$other/24" dev wg1
sudo ip netns exec peer ip link set wg1 up
sudo ip link add wg2 type wireguard
sudo ip addr add "$vpn2/24" dev wg2
sudo ip link set wg2 up
sudo ip netns add lan
sudo ip link add lan0 type veth peer name lan1 netns lan
sudo ip addr add "$lan/24" dev lan0
sudo ip link set lan0 up
sudo ip netns exec lan ip addr add 198.51.100.2/24 dev lan1
sudo ip netns exec lan ip link set lan1 up
sudo ip netns exec lan ip route add "$vpn/32" via "$lan"

# ufw on, with rules of the operator that must stay.
sudo ufw allow 22/tcp >/dev/null
sudo ufw allow 9999/tcp comment 'another rule' >/dev/null
sudo ufw --force enable
rules >"$work/operator.txt"
sudo ip netns exec lan ping -c 1 -W 3 "$vpn" >/dev/null || fail "the test route from the LAN does not work"

echo "== ufw 1: the fault: installed with ufw active and no rule"
screen "$before" --screen remote --vpn wg0 --screen-password-file "$work/pw"
result 'done'
[[ $(code "$url") == 401 ]] || fail "the station itself gets no login"
blocked "before the fix"
pass "the old script leaves the port blocked, and its own check passes"

echo "== ufw 2: a dry run adds nothing"
screen "$install" --dry-run
said "would run: sudo ufw allow in on wg0 to any port 8101"
[[ $(rules) == "$(cat "$work/operator.txt")" ]] || fail "the dry run changed the rules"
pass "dry run"

echo "== ufw 3: a second run adds the rule"
screen "$install"
result 'done'
said "it cannot see a firewall that blocks other computers"
[[ $(rules | grep -F 8101) == "$(rule wg0 "$mine")" ]] || fail "the rule is: $(rules | grep -F 8101)"
reached "with the rule"
lan_closed "with the rule"
pass "reachable over the VPN, closed on the LAN side"

echo "== ufw 4: a run again changes nothing"
sudo sha256sum /etc/ufw/user.rules /etc/ufw/user6.rules /etc/marscom-screen/* /etc/systemd/system/marscom-screen.service |
    sudo tee "$work/sums" >/dev/null
pid=$(systemctl show marscom-screen -p MainPID --value)
screen "$install"
result "already there"
sudo sha256sum -c --quiet "$work/sums" || fail "a file changed"
[[ $(systemctl show marscom-screen -p MainPID --value) == "$pid" ]] || fail "the screen was restarted"
pass "second run"

echo "== ufw 5: the undo removes that rule only"
screen "$install" --screen none
[[ $(rules) == "$(cat "$work/operator.txt")" ]] || fail "the rules are not as before: $(rules)"
pass "undo"

echo "== ufw 6: ufw off at the install, then enabled"
sudo ufw disable
screen "$install" --screen remote --vpn wg0 --screen-password-file "$work/pw"
result 'done'
[[ $(rules) == "$(cat "$work/operator.txt")" ]] || fail "a rule was added with ufw off"
sudo ufw status | grep -q inactive || fail "the script enabled ufw"
sudo ufw --force enable
blocked "after ufw was enabled"
screen "$install"
result 'done'
reached "after the second run"
pass "a second run adds the rule"

echo "== ufw 7: a new --vpn moves the rule"
screen "$install" --screen remote --vpn wg2
result 'done'
[[ $(rules | grep -F 8101) == "$(rule wg2 "$mine")" ]] || fail "the rules are: $(rules)"
pass "moved"

echo "== ufw 8: a rule of the operator is not changed or removed"
screen "$install" --screen none
sudo ufw allow in on wg0 to any port 8101 proto tcp comment 'mine' >/dev/null
screen "$install" --screen remote --vpn wg0 --screen-password-file "$work/pw"
result 'done'
[[ $(rules | grep -F 8101) == "$(rule wg0 mine)" ]] || fail "the operator's rule changed: $(rules)"
reached "with the operator's rule"
screen "$install" --screen none
[[ $(rules | grep -F 8101) == "$(rule wg0 mine)" ]] || fail "the undo removed the operator's rule"
sudo ufw delete allow in on wg0 to any port 8101 proto tcp >/dev/null
sudo ufw deny in on wg0 to any port 8101 proto tcp >/dev/null
screen "$install" --screen remote --vpn wg0 --screen-password-file "$work/pw"
said "A rule of ufw blocks TCP port 8101 on wg0"
[[ $(rules | grep -F 8101) == "ufw deny in on wg0 to any port 8101 proto tcp" ]] || fail "the deny rule changed: $(rules)"
blocked "with the operator's deny rule"
pass "operator's rules"

echo "== ufw 9: firewalld is named, not changed"
sudo systemd-run --quiet --unit=firewalld sleep 300  # a stand-in with the unit's name
screen "$install"
said "firewalld is active. This script does not change it: open TCP port 8101 on wg0 yourself."
sudo systemctl stop firewalld
screen "$install" --screen none
sudo ufw delete deny in on wg0 to any port 8101 proto tcp >/dev/null
[[ $(rules) == "$(cat "$work/operator.txt")" ]] || fail "the rules are not as before: $(rules)"
sudo ufw disable
pass "firewalld"
echo "ALL CHECKS PASSED"
