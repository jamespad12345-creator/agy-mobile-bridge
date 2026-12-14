# AGY Mobile Bridge

Mirrors local Antigravity conversations to a phone PWA (Cloudflare Workers + D1). With the PC off you can keep chatting through the Gemini API; replies return to the PC as `mobile_handoff.md`.

```
PC sync.py  <-- HTTPS + SYNC_TOKEN -->  Worker + D1  <-- passphrase cookie -->  Phone
```

## What you need

| | Item | Used for |
|---|---|---|
| **Required** | Cloudflare account (free tier) | Worker + D1 |
| **Required** | Node.js 22.13+ | Deploying and testing the Worker |
| **Required** | Python 3.9+ (`py`) | PC sync |
| **Required** | Gemini API key | Chat through the API |
| Optional | Linux VM | Primary Antigravity Plan relay (works with the PC off) |
| Optional | `agy` CLI signed in on the PC | Fallback relay (PC must be on) |
| Optional | `ANTHROPIC_API_KEY` | Claude models |
| Optional | Windows 11 | Logon tasks and the remote-control tray app |

## Folder guide

| Folder | What it is |
|---|---|
| `worker/` | The website and API on Cloudflare: phone app, database schema, tests. |
| `sync/` | Runs on your PC. Uploads conversations and brings phone replies back. |
| `relay/` | Answers phone messages with your Antigravity plan: on a Linux VM (primary) or your PC (fallback). |
| `setup/` | One-click Windows setup (`AgyBridgeSetup.exe`, built by `build-exe.ps1`) and the logon task scripts for sync. |
| `tray/` | Optional tray icon for `agy remote-control`. Not needed for the phone app. |

## Deploy (about 2 minutes)

The examples use `npm.cmd` / `npx.cmd` because the default PowerShell execution policy blocks the `npm` / `npx` script shims.

```powershell
cd c:\projects\agy-mobile-bridge\worker
npm.cmd install
npx.cmd wrangler login
# Creates wrangler.jsonc only if missing. If it holds someone else's database_id, replace that with yours below.
if (-not (Test-Path wrangler.jsonc)) { Copy-Item wrangler.example.jsonc wrangler.jsonc }
npx.cmd wrangler d1 create agy-mobile-bridge
# Paste the printed database_id into wrangler.jsonc (replace REPLACE_WITH_D1_ID)
npx.cmd wrangler d1 execute agy-mobile-bridge --remote --file=schema.sql

# Generate random values; run twice (one passphrase, one sync token)
py -c "import secrets; print(secrets.token_urlsafe(32))"

npx.cmd wrangler secret put GEMINI_API_KEY
npx.cmd wrangler secret put APP_PASSPHRASE
npx.cmd wrangler secret put SYNC_TOKEN
# If asked to create the Worker while adding the first secret, answer yes
npx.cmd wrangler deploy
```

### PC setup (one click)

Build the launcher once from the repo root, then double-click `AgyBridgeSetup.exe`:

```powershell
cd ..
powershell -ExecutionPolicy Bypass -File setup\build-exe.ps1
```

Enter the Worker URL and `SYNC_TOKEN`, pick the components (sync, PC relay fallback, tray) and click **Setup & Start Selected**. No JSON editing or further PowerShell is needed. The window also shows status, tests the connection, opens the bridge and uninstalls the checked components. Keep the exe inside the repo folder.

### PC setup (manual alternative)

From the repo root:

```powershell
Copy-Item sync\config.example.json sync\config.json
notepad sync\config.json          # set worker_url and sync_token
py sync/sync.py --dry-run         # preview what would be uploaded
py sync/sync.py --once
```

Open the Worker URL on the phone, sign in, and use "Add to Home screen".

## Antigravity Plan Relay (optional)

Answer phone messages with your Antigravity plan instead of API keys, using `relay.py`.

**Cloud VM primary, PC fallback:**

1. The Linux cloud VM relay takes every message while it is online (seen in the last 5 minutes).
2. If it goes offline, the PC relay takes over and the phone shows an amber banner. The PC stands by again when the VM returns.
3. On the phone, **Models & Relay** sets **PC Fallback** to **Auto** (default) or **Never**.

Failover is not instant: for up to 5 minutes after the VM dies the PC still stands by, and messages sent then fail after about 90 seconds. Resend them. Each running relay uses its own share of the free request quota (under ~17% each).

On the PC (needs `agy` signed in; reuses `sync\config.json`, or `relay\config.json` if present):

```powershell
powershell -ExecutionPolicy Bypass -File relay\install-windows.ps1     # hidden logon task, log: relay\relay.log
powershell -ExecutionPolicy Bypass -File relay\uninstall-windows.ps1
```

If the Worker has a `RELAY_TOKEN` secret, add it as `relay_token` to that config file. After updating from an older version, redeploy the Worker and re-run `install-linux.sh` on the VM.

A database created before the relay existed needs the additive, re-runnable migration (new ones get the tables from `schema.sql`):

```powershell
cd worker
npx.cmd wrangler d1 execute agy-mobile-bridge --remote --file=migrations/001_relay.sql
npx.cmd wrangler deploy
```

Then follow [`relay/README.md`](relay/README.md) to set up the VM.

## Tests

```powershell
py -m unittest discover -s sync
py -m unittest discover -s relay
py -m unittest discover -s tray
py -m unittest discover -s setup     # Windows; builds AgyBridgeSetup.exe if needed
cd worker; npm.cmd test
```

## Remote control tray app (optional, Windows 11)

`tray/` runs `agy remote-control serve` from the system tray instead of a console window. It builds with the compiler included in Windows and needs only Python (`py`) for the icon.

```powershell
powershell -ExecutionPolicy Bypass -File tray\install-startup.ps1            # add -Rebuild after source changes
powershell -ExecutionPolicy Bypass -File tray\uninstall-startup.ps1
```

Install registers the HKCU Run value `AgyRemoteControlTray`. It also replaces agy's own `AntigravityCliDaemon` entry, saving a backup under `HKCU\Software\AgyRemoteTray`, and uninstall puts that entry back. Double-click the tray icon for status and logs. **Exit** also stops `agy.exe`. Tests: `py -m unittest discover -s tray`.

## Daily use

| Command | Effect |
|---|---|
| `py sync/sync.py --watch` | Sync every `poll_seconds` until Ctrl+C |
| `py sync/sync.py --watch --when-open` | Sync changes every `poll_seconds` (default 5) while Antigravity/CLI is open; check for it every `idle_seconds` (default 60) otherwise |
| `setup\install-startup.ps1` | Run the `--when-open` watcher hidden at logon |
| `setup\uninstall-startup.ps1` | Remove that task |
| `py -m unittest discover -s sync` | Run tests |

If PowerShell blocks the scripts: `powershell -ExecutionPolicy Bypass -File setup\install-startup.ps1`.

**Handoff:** back at the PC, tell the Antigravity agent to read `mobile_handoff.md` in that conversation's folder. It is not inserted into the Antigravity chat history.

## Notes

- **Live sync:** the PC watcher pulls mobile replies every 60 s while Antigravity is open, and every 3 h while it is closed. It holds the sync lock, so a manual `--once` exits without syncing; restart the task after editing `config.json`. The phone app refreshes the open conversation every 5 s while visible.

- **Privacy:** conversation text and `.md` artifacts are stored in your D1 database, and chat context is sent to the Gemini API. Secret scrubbing is pattern-based and best-effort; review `--dry-run` output and do not rely on it for sensitive projects.
- **Passphrase:** there is no login rate limit and it also signs session cookies, so use a long random value. Changing it logs out all devices.
- **Titles and pins:** read from Antigravity only when `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are set (run the sync from an Antigravity terminal), then cached. Otherwise the title is the first user message.
- **Subagents:** subagent conversations (a parent conversation, or no user messages) appear only while running or changed in the last 60 s; afterwards they are deleted from D1.
- **Models:** discovered live from Google (and Anthropic) and cached for 5 minutes; use the **Models** button to check status or force a refresh. To enable Claude, run `npx.cmd wrangler secret put ANTHROPIC_API_KEY` in `worker/`. `GEMINI_FLASH_MODEL` / `GEMINI_PRO_MODEL` are optional fallbacks, used only if the Gemini listing fails.
- **Orchestrator:** the newest Flash model drafts and a second model reviews (Claude Opus/Sonnet if a key is set, otherwise the best Pro model). Each message makes two API calls, and with a Claude key the context also goes to Anthropic. If the review fails, the draft is shown and the footer says why.
- **Long conversations:** the last 500 messages are synced. The model receives the latest compaction summary plus the messages after it, up to about 380,000 characters.
- **Reset:** after recreating the D1 database, delete `sync/.sync_state.json` to upload everything again.
- **Local dev:** put the three secrets in `worker/.dev.vars`, run `npx.cmd wrangler d1 execute agy-mobile-bridge --local --file=schema.sql`, then `npm.cmd run dev`.
