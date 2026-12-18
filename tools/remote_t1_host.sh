#!/bin/bash
# Run once on a fresh c-8 with Git snapshots in /scratch.
set -eu
cd /scratch
# The DO image's UFW drops locally generated multicast arriving on eth0.
ip route replace 239.192.85.0/24 dev lo
export DEBIAN_FRONTEND=noninteractive
apt-get install -y cmake g++ make git libsqlite3-dev libssl-dev zlib1g-dev libexpat1-dev \
    pkg-config shellcheck rsync openssh-server iproute2 procps gpgv dbus-user-session python3-numpy python3-scipy >apt.log
git clone -q ale.bundle ale
if [ -d melpe ]; then
    mkdir -p ale/third_party/melpe
    cp -a melpe/. ale/third_party/melpe/
fi
# Station setup fixtures exercise the non-root refusal. Give tests a private
# home and access to the checkout without granting them host privileges.
useradd -m -U -d /scratch/worker -s /bin/bash bench
chgrp bench /scratch
chmod g+x /scratch
# The stands start user units. Keep the manager alive between runuser calls.
loginctl enable-linger bench
systemctl start "user@$(id -u bench).service"
install -d -m 700 -o bench -g bench "/run/user/$(id -u bench)" ale/.t/tmp results/units walks
# The UI audits also look for this checkout under HOME.
core=$(cd ale/tools/ui_audit && HOME=/scratch/worker python3 -B -c 'import coreref; print(coreref.DEFAULT_REPO)')
cat >as-bench <<'SH'
#!/bin/bash
runtime=/run/user/$(id -u bench)
exec runuser -u bench -- env HOME=/scratch/worker TMPDIR=/scratch/ale/.t/tmp \
    XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" \
    CI_CORE_REPO="$(cat /scratch/core.path)" "$@"
SH
chmod 755 as-bench
echo "$core" >core.path
git init -q "$core"
git -C "$core" index-pack --stdin <core.pack
git -C "$core" update-ref refs/remotes/saga/feat/appliance-core "$(cat core.head)"
chown -R bench:bench ale worker results
./as-bench systemd-run --user --collect --quiet --wait true
if [ "${2:-}" = firmware ]; then
    apt-get install -y qemu-user debian-archive-keyring g++-aarch64-linux-gnu curl >>apt.log
    # Match the CLI and board core used by the firmware compile test on Saga.
    curl -fsSL https://downloads.arduino.cc/arduino-cli/arduino-cli_1.5.0_Linux_64bit.tar.gz |
        tar xOz arduino-cli >arduino-cli
    echo "33eb851315471d5d4573454e03c29b66ee2a9f2a94ca30b08ce72e13e15d2118  arduino-cli" | sha256sum -c -
    install arduino-cli /usr/local/bin/
    ./as-bench arduino-cli core update-index >arduino.log 2>&1
    ./as-bench arduino-cli core install arduino:renesas_uno@1.6.0 >>arduino.log 2>&1
fi
if [ "$1" = bench ]; then exit 0; fi

if ! command -v npm >/dev/null; then
    apt-get install -y npm >>apt.log
fi
# Playwright rejects the image's Node 18. Keep Node 22 on PATH for later shells too.
npm install --global --prefix /usr/local node@22 --no-audit --no-fund >node.log 2>&1
hash -r
node -e 'process.exit(Number(process.versions.node.split(".")[0] !== "22"))'

(
    cd ale/apps/gale-web
    /scratch/as-bench npm ci --no-audit --no-fund >/scratch/npm.log 2>&1
    node_modules/.bin/playwright install-deps chromium >/scratch/deps.log 2>&1
)
if [ "$1" != t1 ]; then exit 0; fi
mkdir -p src/appliance-core
./as-bench git -C "$core" archive saga/feat/appliance-core:src/appliance-core | tar xf - -C src/appliance-core
cmake -S src/appliance-core -B build -DCMAKE_BUILD_TYPE=Release >build.log
cmake --build build -j8 --target appliance-core >>build.log
