#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Prove scripts/install.sh on a disposable computer (docs/install-from-scratch.md, section 6).
# It installs packages and changes the system: never run it on a computer that you keep.
#   MARSCOM_DISPOSABLE=1 integration/scripts/test_install.sh [CHROME]
set -euo pipefail
[[ ${MARSCOM_DISPOSABLE-} == 1 ]] || { echo "Set MARSCOM_DISPOSABLE=1 on a disposable computer only." >&2; exit 2; }
chrome=${1-}
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
here=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d "$HOME/install-test.XXXXXX")
mkdir "$work/a folder with a space"
cp "$here/scripts/install.sh" "$work/a folder with a space/"
install="$work/a folder with a space/install.sh"
bin=$HOME/.local/bin data=$HOME/.local/share/phoenix-nest-mars state=$HOME/.local/state/marscom-install

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

# What a run can change. The logs, the live data of the core and the files of the CI runner stay out.
snapshot() {
    {
        find "$HOME" /etc /usr/local /opt /srv /var/lib/gale-key -xdev \
            \( -path "$work" -o -path "$state" -o -path "$data" -o -path "$HOME/work" -o -path "$HOME/actions-runner" \
               -o -path "$HOME/runners" \) -prune -o ! -type d -printf '%p %s %T@\n' 2>/dev/null || true
        dpkg-query -W -f='${Package} ${Version} ${db:Status-Status}\n'
        systemctl list-unit-files --no-legend
    } | sort
}

echo "== 1. a dry run changes nothing"
snapshot >"$work/before"
"$install" --dry-run | tee "$work/dry.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the dry run changed something"
grep -q 'would run: sudo env DEBIAN_FRONTEND' "$work/dry.txt" || grep -q 'would run: npm' "$work/dry.txt" ||
    fail "the dry run printed no command"
pass "dry run"

echo "== 2. full run"
"$install" || { tail -n 60 "$state"/run-*.log; fail "the full run failed"; }
pass "full run"
echo "node $(/usr/bin/node --version), npm $(/usr/bin/npm --version)"
grep -h -A2 EBADENGINE "$state"/run-*.log | grep -E 'package|current' | head -n 12 || true

echo "== 3. unit active, API status ok, HTTP 200, setup form"
systemctl --user is-active appliance-core || fail "the unit is not active"
"$bin/appliance-cli" status || fail "status"
code=$(python3 -I -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:4101/").status)')
[[ $code == 200 ]] || fail "HTTP $code"
if [[ -n $chrome ]]; then
    cat >"$work/form.js" <<'JS'
const { chromium } = require(process.argv[2]);
(async () => {
  const browser = await chromium.launch({ executablePath: process.argv[3] });
  const page = await browser.newPage();
  await page.goto('http://127.0.0.1:4101/');
  await page.getByTestId('screen-first-run').waitFor({ timeout: 30000 });
  await page.getByTestId('setup-f-call').waitFor({ timeout: 30000 });
  console.log('setup form heading: ' + await page.getByRole('heading').innerText());
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
JS
    node "$work/form.js" "$HOME/.local/share/marscom-install/src/mARScom-web/node_modules/@playwright/test" "$chrome" ||
        fail "the setup form did not appear"
    pass "unit, status, HTTP 200, setup form in a headless browser"
else
    pass "unit, status, HTTP 200 (no browser on this target)"
fi

# shellcheck source=/dev/null  # stage 7, while no call is set
. "$here/integration/scripts/test_install_screen.sh"

echo "== 4. a send with a made-up call is refused"
"$bin/appliance-cli" setup TEST-A
for _ in {1..30}; do
    "$bin/appliance-cli" api setup_status 2>/dev/null | grep -q '"setup_needed": *false' && break
    sleep 1
done
sleep 2
rc=0
reply=$("$bin/appliance-cli" send --to TEST-B "INSTALL TEST" 2>&1) || rc=$?
echo "$reply (exit $rc)"
if ((rc == 0)) || grep -q '"ok": *true' <<<"$reply"; then fail "the send was accepted"; fi
# And with a service named: there is no service table, so it is refused too.
rc=0
reply=$("$bin/appliance-cli" api send to=TEST-B body="INSTALL TEST" service=amateur 2>&1) || rc=$?
echo "$reply (exit $rc)"
if ((rc == 0)) || grep -q '"ok": *true' <<<"$reply"; then fail "the send with a service was accepted"; fi
[[ -z $(find "$data" -name '*.wav') ]] || fail "a burst was written"
pass "send refused"

echo "== 5. a second run changes nothing"
pid=$(systemctl --user show appliance-core -p MainPID --value)
snapshot >"$work/before"
"$install" | tee "$work/second.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the second run changed something"
[[ $(systemctl --user show appliance-core -p MainPID --value) == "$pid" ]] || fail "the core was restarted"
[[ $(grep -c 'already there$' "$work/second.txt") == 7 ]] || fail "stages 1 to 6 and the call must be already there"
pass "second run"

echo "== 6. a marked file in the data directory survives"
echo marked >"$data/marked-file"
mark=$(stat -c '%s %Y' "$data/marked-file")
"$install" >/dev/null
[[ $(stat -c '%s %Y' "$data/marked-file") == "$mark" && $(cat "$data/marked-file") == marked ]] ||
    fail "the marked file changed"
pass "marked file"

echo "== 7. the lock check fails when a marker is present"
sudo mkdir -p /var/lib/gale-key
sudo touch /var/lib/gale-key/DUMMY_LOAD_CONFIRMED
if "$install" --stage 10; then fail "the lock check passed with a marker"; fi
sudo rm /var/lib/gale-key/DUMMY_LOAD_CONFIRMED
sudo rmdir /var/lib/gale-key
"$install" --stage 10 || fail "the lock check failed without a marker"
pass "lock check"

echo "== extra: refusals and the log"
mkdir "$work/a home"
if HOME="$work/a home" "$install" --dry-run; then fail "a home path with a space was accepted"; fi
mkdir "$work/otherhome" "$work/otherhome/.local" "$work/otherhome/.local/share" "$work/otherhome/.local/share/phoenix-nest-mars"
touch "$work/otherhome/.local/share/phoenix-nest-mars/records"
if HOME="$work/otherhome" "$install" --dry-run; then fail "unknown data was accepted"; fi
[[ -e $work/otherhome/.local/share/phoenix-nest-mars/records ]] || fail "unknown data was removed"
if grep -hE "TEST-A|TEST-B|$HOME" "$state"/run-*.log; then fail "the log holds a call or the home path"; fi
if grep -hoE '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b' "$state"/run-*.log | grep -v '^127\.0\.0\.1$'; then
    fail "the log holds an address"
fi
pass "refusals and the log"
echo "ALL CHECKS PASSED"
