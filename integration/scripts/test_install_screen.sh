# SPDX-License-Identifier: GPL-3.0-or-later
# shellcheck shell=bash
# The caller sets work, install, state and chrome. The user owns the redirected files.
# shellcheck disable=SC2154,SC2024,SC2033
# Stage 7 of scripts/install.sh (the remote screen). test_install.sh reads this file after its
# step 3: the core runs and no call is set. It uses a real WireGuard interface and two network
# namespaces: "peer" at the other end of the tunnel, "lan" on an ordinary network.
# The addresses are documentation addresses.

echo "== screen: tools for the test"
sudo apt-get -o DPkg::Lock::Timeout=600 update >/dev/null
sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y --no-install-recommends \
    wireguard-tools iproute2 curl iputils-ping >/dev/null

vpn=192.0.2.1 other=192.0.2.2 lan=198.51.100.1
url=http://$vpn:8101
pw=screen-test-$RANDOM$RANDOM
( umask 077
  printf '%s\n' "$pw" >"$work/pw"
  printf 'user = "operator:%s"\n' "$pw" >"$work/curl.auth"
  wg genkey >"$work/k1"
  wg genkey >"$work/k2" )
ws=(--http1.1 -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13'
    -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==')

screen() { "$install" --stage 7 "$@"; }
remote() { screen --screen remote --vpn wg0 --screen-password-file "$work/pw" "$@"; }
refused() {  # refused TEXT ARG...: the run stops, says TEXT and makes nothing
    local text=$1
    shift
    if screen "$@" >"$work/refused.txt" 2>&1; then cat "$work/refused.txt"; fail "accepted: $*"; fi
    grep -q -- "$text" "$work/refused.txt" || { cat "$work/refused.txt"; fail "no '$text' for: $*"; }
    [[ ! -e /etc/marscom-screen ]] || fail "a refused run made files: $*"
}
code() { curl -s -o /dev/null --max-time 4 -w '%{http_code}' "$@" || true; }
expect() {  # expect CODE ARG...
    local want=$1 got
    shift
    got=$(code "$@")
    [[ $got == "$want" ]] || fail "HTTP $got, not $want: ${*: -1}"
}
listeners() { sudo ss -Hltn 'sport = :8101' | awk '{print $4}'; }
wait_open() {
    for _ in {1..40}; do [[ $(code "$url/") == 401 ]] && return 0; sleep 1; done
    sudo journalctl -u marscom-screen --no-pager | tail -n 30
    fail "the screen did not open"
}
make_vpn() {
    sudo ip link add wg0 type wireguard
    sudo wg set wg0 private-key "$work/k1" listen-port 51820 peer "$(wg pubkey <"$work/k2")" allowed-ips "$other/32"
    sudo ip addr add "$vpn/24" dev wg0
    sudo ip link set wg0 up
}
make_peer() {
    local key
    key=$(wg pubkey <"$work/k1")
    sudo ip netns exec peer wg set wg1 peer "$key" remove
    sudo ip netns exec peer wg set wg1 peer "$key" allowed-ips "$vpn/32" endpoint 127.0.0.1:51820 persistent-keepalive 2
}

# A computer can have nginx already (the CI runner does): then the stage must leave it as it is.
had_nginx=0
[[ ! -x /usr/sbin/nginx ]] || had_nginx=1
nginx_state=$(systemctl is-enabled nginx.service 2>/dev/null || true)

echo "== screen 1: refusals"
refused 'Give --vpn NAME' --screen remote --screen-password-file "$work/pw"
refused 'not a VPN tunnel' --screen remote --vpn lo --screen-password-file "$work/pw"
refused 'not a VPN tunnel' --screen remote --vpn missing0 --screen-password-file "$work/pw"
refused 'not in this version' --screen monitor
make_vpn
sudo ip link add wg9 type wireguard
refused 'Give --vpn NAME' --screen remote --screen-password-file "$work/pw"
sudo ip link del wg9
refused 'no default password' --screen remote --vpn wg0 </dev/null
echo short >"$work/short"
refused 'less than 8' --screen remote --vpn wg0 --screen-password-file "$work/short"
screen </dev/null >"$work/none.txt"
grep -q 'Station screen  *not chosen' "$work/none.txt" || fail "no terminal and no option is not 'not chosen'"
pass "screen refusals"

echo "== screen 2: a dry run changes nothing"
snapshot >"$work/before"
remote --dry-run | tee "$work/screen-dry.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the dry run changed something"
grep -q 'would write /etc/marscom-screen/nginx.conf' "$work/screen-dry.txt" || fail "the dry run printed no file"
pass "screen dry run"

echo "== screen 3: install on a terminal, with the question and the password typed twice"
cat >"$work/type.py" <<'PY'
import os, pty, sys, time
password = open(sys.argv[1]).readline().strip().encode() + b'\n'
steps = [(b'Choose 1 or 2: ', b'1\n'), (b'characters or more): ', password), (b'password again: ', password)]
pid, fd = pty.fork()
if pid == 0:
    os.execv(sys.argv[2], sys.argv[2:])
seen = b''
while True:
    try:
        data = os.read(fd, 1024)
    except OSError:
        break
    if not data:
        break
    sys.stdout.buffer.write(data)
    sys.stdout.flush()
    seen += data
    if steps and steps[0][0] in seen:
        time.sleep(1)  # read -s turns the echo off
        os.write(fd, steps.pop(0)[1])
        seen = b''
status = os.waitpid(pid, 0)[1]
sys.exit(1 if steps else os.waitstatus_to_exitcode(status))
PY
while :; do ps -eww -o args= >>"$work/ps.txt"; sleep 0.1; done &
sampler=$!
python3 -I "$work/type.py" "$work/pw" "$install" --stage 7 | tee "$work/first.txt" ||
    { sudo journalctl -u marscom-screen --no-pager | tail -n 30; kill "$sampler"; fail "the install failed"; }
kill "$sampler"
grep -q 'Station screen  *done' "$work/first.txt" || fail "stage 7 is not done"
grep -q 'Lock check  *done' "$work/first.txt" || fail "the lock check did not pass"
[[ $(sudo stat -c '%U %a' /etc/marscom-screen/htpasswd) == "root 600" ]] || fail "the password file is readable"
sudo grep -q '^operator:\$6\$' /etc/marscom-screen/htpasswd || fail "the password is not hashed"
copy=$(sudo stat -L -c '%u %a' /run/marscom-screen/htpasswd)
[[ $copy == "$(ps -o uid= -p "$(systemctl show marscom-screen -p MainPID --value)" | tr -d ' ') 400" && $copy != "0 400" ]] ||
    fail "the service's copy of the password file: $copy"
sudo journalctl -u marscom-screen --no-pager >"$work/journal.txt"
if sudo grep -rF -- "$pw" "$state" /etc/marscom-screen "$work/ps.txt" "$work/first.txt" "$work/journal.txt"; then
    fail "the password is in a log, a file or the process list"
fi
if ((had_nginx)); then
    [[ $(systemctl is-enabled nginx.service 2>/dev/null || true) == "$nginx_state" ]] || fail "the computer's nginx was changed"
else
    [[ $(systemctl is-enabled nginx.service 2>/dev/null) == masked ]] || fail "the package's web site is not masked"
fi
pass "screen installed; password hashed, not in the log or process list"

echo "== screen 4: a login for every page, file and WebSocket"
status=$(curl -s -o "$work/page.html" -w '%{http_code}' -K "$work/curl.auth" "$url/")
asset=$(grep -o 'assets/[^"]*\.js' "$work/page.html" | head -n 1) || {
    echo "HTTP $status"
    head -c 600 "$work/page.html"
    sudo journalctl -u marscom-screen --no-pager | tail -n 30
    fail "no script in the page"
}
sleep 10  # the request limit
expect 401 "$url/"
expect 401 "$url/$asset"
expect 401 "${ws[@]}" -H "Origin: $url" "$url/ws"
expect 401 -u operator:not-the-password "$url/"
expect 200 -K "$work/curl.auth" "$url/"
expect 101 -K "$work/curl.auth" "${ws[@]}" -H "Origin: $url" "$url/ws"
curl -s -K "$work/curl.auth" "$url/$asset" >"$work/script.js"
grep -q "ws://$vpn:8101/ws" "$work/script.js" || fail "the script does not name the screen's WebSocket"
grep -q "connect-src ws://$vpn:8101" "$work/page.html" || fail "the content policy was not changed"
if grep -q 'ws://127\.0\.0\.1' "$work/script.js" "$work/page.html"; then fail "a loopback WebSocket is left"; fi
[[ $(curl -sI -K "$work/curl.auth" "$url/" | tr -d '\r' | grep -i '^server:') == "Server: nginx" ]] ||
    fail "a version banner"
pass "login"

echo "== screen 5: wrong Host, foreign Origin and other methods are refused, also with the right login"
sleep 10
auth=(-K "$work/curl.auth")
expect 403 "${auth[@]}" -H 'Host: other.example:8101' "$url/"
expect 403 "${auth[@]}" -H 'Host: 127.0.0.1:4101' "$url/"
expect 403 "${auth[@]}" -H 'Origin: http://other.example' "$url/"
expect 403 "${auth[@]}" "${ws[@]}" -H 'Origin: http://other.example' "$url/ws"
expect 403 "${auth[@]}" "${ws[@]}" -H 'Origin: http://127.0.0.1:4101' "$url/ws"
expect 403 "${auth[@]}" "${ws[@]}" "$url/ws"
expect 405 "${auth[@]}" -X POST "$url/"
for i in {1..40}; do code -u operator:wrong "$url/" >"$work/try.$i" & done
wait
grep -l 429 "$work"/try.* >/dev/null || fail "many wrong logins were not slowed"
sleep 12
pass "refusals"

echo "== screen 6: only on the VPN address"
[[ $(listeners) == "$vpn:8101" ]] || fail "it listens on: $(listeners)"
expect 000 http://127.0.0.1:8101/
sudo ip netns add peer
sudo ip link add wg1 type wireguard
sudo ip link set wg1 netns peer
sudo ip netns exec peer wg set wg1 private-key "$work/k2"
sudo ip netns exec peer ip addr add "$other/24" dev wg1
sudo ip netns exec peer ip link set wg1 up
make_peer
sudo ip netns add lan
sudo ip link add lan0 type veth peer name lan1 netns lan
sudo ip addr add "$lan/24" dev lan0
sudo ip link set lan0 up
sudo ip netns exec lan ip addr add 198.51.100.2/24 dev lan1
sudo ip netns exec lan ip link set lan1 up
sudo ip netns exec lan ip route add "$vpn/32" via "$lan"
peer_code() { sudo ip netns exec peer curl -s -o /dev/null --max-time 5 -w '%{http_code}' "$@" || true; }
lan_code() { sudo ip netns exec lan curl -s -o /dev/null --max-time 4 -w '%{http_code}' "$@" || true; }
sleep 2
[[ $(peer_code "$url/") == 401 ]] || fail "the VPN peer gets no login"
[[ $(peer_code -K "$work/curl.auth" "$url/") == 200 ]] || fail "the VPN peer cannot log in"
sudo ip netns exec lan ping -c 1 -W 3 "$vpn" >/dev/null || fail "the test route from the LAN does not work"
[[ $(lan_code "http://$lan:8101/") == 000 ]] || fail "reachable on the LAN address"
[[ $(lan_code "$url/") == 000 ]] || fail "the VPN address is reachable from the LAN"
pass "VPN only"

if [[ -n $chrome ]]; then
    echo "== screen 7: a browser logs in, gets the setup form and a working WebSocket"
    cat >"$work/remote.js" <<'JS'
const fs = require('fs');
const { chromium } = require(process.argv[2]);
(async () => {
  const password = fs.readFileSync(process.argv[4], 'utf8').trim();
  const browser = await chromium.launch({ executablePath: process.argv[3] });
  const context = await browser.newContext({ httpCredentials: { username: 'operator', password } });
  const page = await context.newPage();
  const sockets = [];
  let frames = 0;
  page.on('websocket', (ws) => { sockets.push(ws.url()); ws.on('framereceived', () => { frames += 1; }); });
  page.on('console', (m) => console.log('console: ' + m.text()));
  await page.goto(process.argv[5]);
  await page.getByTestId('screen-first-run').waitFor({ timeout: 30000 });
  await page.getByTestId('setup-f-call').waitFor({ timeout: 30000 });
  if (!sockets.length || !frames) throw new Error('no WebSocket traffic');
  console.log(`setup form through the proxy; WebSocket ${sockets[0]}, ${frames} replies`);
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
JS
    node "$work/remote.js" "$HOME/.local/share/marscom-install/src/mARScom-web/node_modules/@playwright/test" \
        "$chrome" "$work/pw" "$url/" || fail "the browser did not get the screen"
    pass "browser through the proxy"
    sleep 10
fi

echo "== screen 8: restart, a missing interface and a late interface"
sudo systemctl restart marscom-screen
wait_open
sudo ip link del wg0
for _ in {1..20}; do [[ -z $(listeners) ]] && break; sleep 1; done
sleep 12
[[ -z $(listeners) ]] || fail "open without the VPN interface: $(listeners)"
screen </dev/null >"$work/gone.txt" || fail "a run with the VPN down failed"
grep -q 'kept, VPN not there' "$work/gone.txt" || fail "the kept screen was not reported"
make_vpn
wait_open
make_peer
sleep 2
[[ $(peer_code -K "$work/curl.auth" "$url/") == 200 ]] || fail "the VPN peer cannot log in after the restart"
[[ $(lan_code "$url/") == 000 ]] || fail "the VPN address is reachable from the LAN after the restart"
pass "closed without the interface; opens when it comes"

echo "== screen 9: a second run changes nothing; a new password replaces the old one"
pid=$(systemctl show marscom-screen -p MainPID --value)
snapshot >"$work/before"
remote >"$work/again.txt"
screen </dev/null >"$work/again2.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the second run changed something"
[[ $(systemctl show marscom-screen -p MainPID --value) == "$pid" ]] || fail "the screen was restarted"
for f in again again2; do
    grep -q 'Station screen  *already there' "$work/$f.txt" || fail "not already there: $f"
done
printf 'another-%s\n' "$pw" >"$work/pw2"
screen --screen-password-file "$work/pw2" >"$work/newpw.txt"
grep -q 'Station screen  *done' "$work/newpw.txt" || fail "the new password was not taken"
sleep 10
expect 401 -K "$work/curl.auth" "$url/"
expect 200 -u "operator:another-$pw" "$url/"
pass "second run and new password"

echo "== screen 10: undo"
sudo nft list table inet marscom_screen >/dev/null || fail "no guard rule"
screen --screen none --dry-run >/dev/null
[[ -n $(listeners) ]] || fail "the dry run of the undo closed the screen"
screen --screen none | tee "$work/undo.txt"
grep -q 'Lock check  *done' "$work/undo.txt" || fail "the lock check did not pass"
[[ -z $(listeners) && ! -e /etc/marscom-screen && ! -e /etc/systemd/system/marscom-screen.service ]] ||
    fail "something is left"
if ((had_nginx)); then
    [[ -x /usr/sbin/nginx ]] || fail "the computer's nginx was removed"
else
    [[ ! -x /usr/sbin/nginx ]] || fail "nginx is left"
fi
[[ $(systemctl is-enabled nginx.service 2>/dev/null || true) == "$nginx_state" ]] || fail "nginx.service is not as before"
if sudo nft list table inet marscom_screen >/dev/null 2>&1; then fail "the guard rule is left"; fi
screen --screen none >"$work/undo2.txt"
grep -q 'Station screen  *already there' "$work/undo2.txt" || fail "the second undo did something"
sudo ip netns del peer
sudo ip netns del lan
sudo ip link del wg0
pass "undo"
