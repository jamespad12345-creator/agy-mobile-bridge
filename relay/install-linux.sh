#!/usr/bin/env bash
# Install the Antigravity Plan relay as a systemd user service (Ubuntu/Debian). Safe to re-run.
# Usage: [AGY_BRIDGE_URL=... AGY_RELAY_TOKEN=... AGY_RELAY_HOST=...] bash install-linux.sh
set -euo pipefail

die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "==> $*"; }

[[ $EUID -ne 0 ]] || die "run as your normal user (with sudo rights), not as root"
command -v apt-get >/dev/null || die "Ubuntu or Debian required"
command -v sudo >/dev/null || die "sudo is required"

src=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
[[ -f $src/relay.py ]] || die "relay.py must sit next to this script"
conf_dir=$HOME/.config/agy-mobile-relay
share_dir=$HOME/.local/share/agy-mobile-relay
unit_dir=$HOME/.config/systemd/user
cfg=$conf_dir/config.json
run=$share_dir/run-with-keyring.sh
user=$(id -un)

# 1. Swap for small VMs (e2-micro has 1 GB).
mem_kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
if (( mem_kb < 1800 * 1024 )) && [[ $(wc -l </proc/swaps) -le 1 ]]; then
  say "Enabling a 2 GB swap file"
  if [[ ! -e /swapfile ]]; then
    sudo fallocate -l 2G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile
  fi
  sudo chmod 600 /swapfile
  sudo swapon /swapfile || { sudo mkswap /swapfile && sudo swapon /swapfile; }
  grep -qE '^/swapfile[[:space:]]' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# 2. Packages.
missing=()
for pkg in ca-certificates curl python3 dbus dbus-x11 gnome-keyring libsecret-tools; do
  dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q 'ok installed' || missing+=("$pkg")
done
if (( ${#missing[@]} )); then
  say "Installing: ${missing[*]}"
  sudo apt-get update
  sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
fi

# 3. agy CLI.
export PATH="$HOME/.local/bin:$PATH"
if ! command -v agy >/dev/null; then
  say "Installing the agy CLI"
  curl -fsSL https://antigravity.google/cli/install.sh | bash
  hash -r
fi
agy=$(command -v agy) || die "agy not found after install (expected in ~/.local/bin)"

# 4. Keyring passphrase and wrapper (headless Secret Service for agy's credentials).
mkdir -p "$conf_dir" "$share_dir" "$unit_dir"
chmod 700 "$conf_dir"
if [[ ! -s $conf_dir/.keyring-pass ]]; then
  (umask 077; head -c 32 /dev/urandom | base64 | tr -d '\n' >"$conf_dir/.keyring-pass")
fi
chmod 600 "$conf_dir/.keyring-pass"

cat >"$run" <<'WRAPPER'
#!/usr/bin/env bash
# Run a command in a private D-Bus session with an unlocked gnome-keyring (secrets only).
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
pass=$HOME/.config/agy-mobile-relay/.keyring-pass
if [[ ${1:-} != --inner ]]; then
  if [[ -r $pass ]] && command -v dbus-run-session >/dev/null && command -v gnome-keyring-daemon >/dev/null; then
    # Private runtime dir: never attach to a keyring daemon that lives on another session bus.
    AGY_KEYRING_TMP=$(mktemp -d "${TMPDIR:-/tmp}/agy-keyring.XXXXXX")
    export AGY_KEYRING_TMP
    XDG_RUNTIME_DIR=$AGY_KEYRING_TMP exec dbus-run-session -- "$0" --inner "$@"
  fi
  exec "$@"  # no keyring tooling: run directly
fi
shift
trap '[[ -z ${AGY_KEYRING_TMP:-} ]] || rm -rf -- "$AGY_KEYRING_TMP"' EXIT
if out=$(gnome-keyring-daemon --components=secrets --unlock <"$pass"); then
  while IFS='=' read -r key value; do
    if [[ $key == GNOME_KEYRING_CONTROL ]]; then export GNOME_KEYRING_CONTROL="$value"; fi
  done <<<"$out"
else
  echo "warning: keyring unlock failed; continuing without it" >&2
fi
"$@"
WRAPPER
chmod 700 "$run"

# 5. Sign in.
if ! "$run" "$agy" login --status >/dev/null 2>&1; then
  say "Sign in to Antigravity (open the printed link on any device)"
  "$run" "$agy" login --no-browser
fi

# 6. Relay and config (token is never passed on a command line).
install -m 644 "$src/relay.py" "$share_dir/relay.py"
say "Writing $cfg"
AGY_BIN_PATH="$agy" python3 -c '
import getpass, json, os, socket, sys
path, env = sys.argv[1], os.environ
try:
    with open(path, encoding="utf-8") as f:
        old = json.load(f)
except (OSError, ValueError):
    old = {}

def ask(var, key, label, read=input):
    value = env.get(var, "")
    if not value:
        try:
            value = read(label + (" [Enter keeps current]" if old.get(key) else "") + ": ").strip()
        except EOFError:
            pass
    return value or old.get(key) or sys.exit("missing " + var)

cfg = {"worker_url": ask("AGY_BRIDGE_URL", "worker_url", "Worker URL (https://...)").rstrip("/"),
       "relay_token": ask("AGY_RELAY_TOKEN", "relay_token", "Token (RELAY_TOKEN if set, else SYNC_TOKEN)", getpass.getpass),
       "agy_bin": env["AGY_BIN_PATH"],
       "host": env.get("AGY_RELAY_HOST") or old.get("host") or socket.gethostname()}
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.fchmod(fd, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
' "$cfg"

# 7. Verify end to end before starting the service.
say "Checking agy and Worker access"
"$run" /usr/bin/python3 "$share_dir/relay.py" --config "$cfg" --role cloud --check || die "check failed (see above); fix it and re-run"

# 8. Service.
say "Installing the systemd user service"
sudo loginctl enable-linger "$user"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
cat >"$unit_dir/agy-mobile-relay.service" <<'UNIT'
[Unit]
Description=Antigravity Plan relay
StartLimitIntervalSec=0

[Service]
ExecStart=%h/.local/share/agy-mobile-relay/run-with-keyring.sh /usr/bin/python3 %h/.local/share/agy-mobile-relay/relay.py --config %h/.config/agy-mobile-relay/config.json --role cloud
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable agy-mobile-relay
systemctl --user restart agy-mobile-relay
sleep 2
systemctl --user status agy-mobile-relay --no-pager
