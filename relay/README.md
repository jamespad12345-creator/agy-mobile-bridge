# Antigravity Plan Relay (5-minute setup)

Lets `agy-mobile-bridge` answer phone messages with your own Antigravity plan while the PC is off. A small VM runs `relay.py`, which polls the Worker for queued messages and runs each through the `agy` CLI.

```
Phone --> Worker + D1 <-- outbound HTTPS polls -- relay.py on a VM --> agy
```

No inbound ports (beyond your own SSH). Idle polling (every 5 s) uses under ~17% of Cloudflare's free 100k requests/day and writes to D1 only on a heartbeat (every 2 min) or a change.

## 0. Worker (once)

On the PC, in `worker/`:

```powershell
npx.cmd wrangler d1 execute agy-mobile-bridge --remote --file=migrations/001_relay.sql
npx.cmd wrangler secret put RELAY_TOKEN   # optional, recommended: long random value used only by the relay
npx.cmd wrangler deploy
```

Without `RELAY_TOKEN`, the relay uses `SYNC_TOKEN`. Once `RELAY_TOKEN` is set, `SYNC_TOKEN` no longer works for the relay.

## 1. Get a $0/mo VM (pick one)

Free-tier terms change; confirm the current limits and set a billing alert.

**Google Cloud Always Free `e2-micro`**
1. Compute Engine > Create instance. Region `us-west1`, `us-central1` or `us-east1`; machine type `e2-micro`.
2. Boot disk: Ubuntu LTS (or Debian), **Standard persistent disk**, up to 30 GB (the default "balanced" disk is billed).
3. Leave HTTP/HTTPS firewall boxes unchecked. Check the first days of billing for external IPv4 charges.
4. Connect with the **SSH** button in the console.

The installer adds 2 GB swap for its 1 GB of RAM.

**Oracle Cloud Always Free (Ampere ARM, 24 GB)**
1. Compute > Create instance. Image: Ubuntu; shape `VM.Standard.A1.Flex` marked "Always Free eligible", up to 4 OCPU / 24 GB or whatever your account's current free limit is (AMD `VM.Standard.E2.1.Micro` also works).
2. Add your SSH public key, then `ssh ubuntu@<vm-ip>`.

Oracle may reclaim Always Free instances it considers idle, and a relay is mostly idle.

## 2. Install

From the PC, in the repo root (Google Cloud: use the SSH window's **Upload file** button or `gcloud compute scp`):

```powershell
scp relay/relay.py relay/install-linux.sh ubuntu@<vm-ip>:
```

On the VM:

```bash
bash install-linux.sh
```

It asks you to sign in to Antigravity (open the link on any device), then for the Worker URL and token, runs a check and starts the service. Re-run it to update `relay.py` or the config. If bash reports `$'\r'` errors, run `sed -i 's/\r$//' install-linux.sh` first.

On the phone, open **Models** to confirm the relay is online, then pick a model under **Antigravity Plan (Relay)**.

## Daily commands (on the VM)

```bash
R=~/.local/share/agy-mobile-relay
C=~/.config/agy-mobile-relay/config.json

$R/run-with-keyring.sh python3 $R/relay.py --config $C --check     # sign-in, models, usage, Worker
systemctl --user stop agy-mobile-relay                             # --once needs the service stopped
$R/run-with-keyring.sh python3 $R/relay.py --config $C --once      # one poll + job
systemctl --user start agy-mobile-relay
journalctl --user -u agy-mobile-relay -f                           # logs
$R/run-with-keyring.sh agy login --no-browser                      # re-authenticate
systemctl --user restart agy-mobile-relay                          # after re-auth or config edits
```

Tests (any machine, no `agy` needed): `python3 -m unittest discover -s relay`.

## Security

- **Read-only:** each turn runs with `toolPermission: strict`, no non-workspace access, slash commands disabled, in an empty temporary directory, and the prompt forbids tools. Enforcement depends on the `agy` CLI, so keep nothing else sensitive on this VM.
- **Ephemeral:** the temp directory is removed and the `agy` conversation cleaned after each turn (best-effort).
- **Scrubbing:** replies and errors pass through pattern-based secret redaction, including the literal relay token. It is not a guarantee.
- **Secrets on the VM:** `config.json` and `.keyring-pass` are mode 600. The passphrase sits beside the keyring it unlocks, so anyone with your VM user or root can read your Antigravity sign-in. Use SSH keys and apply updates.
- **Token:** `RELAY_TOKEN` keeps the VM from holding your sync token.
- **Privacy:** chat context goes to Antigravity, and replies are stored in D1.
