# agy-mobile-bridge — Project Summary

Cloudflare Workers + D1 mobile PWA and pure-Python PC sync daemon that mirrors local Antigravity conversations to mobile (read-only chat via Gemini API while the PC is off) with safe two-way handoff back to PC.

## Components
- `worker/` — Self-contained Cloudflare Worker (`src/index.js`), D1 schema (`schema.sql`), `wrangler.jsonc`, and dark-mode mobile PWA with passphrase HttpOnly cookie login, live model discovery and switcher (Gemini, plus Claude with `ANTHROPIC_API_KEY`), 2-step draft/critic Orchestrator, compaction-aware history, artifacts viewer, and model API proxy.
- `sync/` — Zero-dependency Python 3 sync daemon/CLI (`sync.py` + unit tests in `test_sync.py`):
  - Discovers recent + pinned/mobile-tagged Antigravity conversations (`~/.gemini/antigravity/brain/`) and `ConversationService` metadata.
  - Scrubs secrets/tokens (API keys, private keys, URL credentials, env/JSON secrets, and runtime literal `sync_token`) before upload.
  - Uses stat-signature caching (`mtime_ns`, `size`) so unchanged conversations incur zero disk reads or regex work on 10 s polls.
  - Enforces single-instance locking (`.sync.lock`) and atomic temp-file state writes.
  - Pulls mobile replies back to `<brain>/<conv_id>/mobile_handoff.md` with ID deduplication.
- `setup/` — **`AgyBridgeSetup.exe`**, the one-click Windows setup and launcher (`AgyBridgeSetup.cs`, C# 5, built into the repo root by `build-exe.ps1`; `--check` prints token-free status JSON; tests in `test_setup_exe.py`), plus the Windows logon Task Scheduler installer/uninstaller (`install-startup.ps1`, `uninstall-startup.ps1`).
- `tray/` — Optional Windows 11 tray host for `agy remote-control serve` (`AgyRemoteTray.cs`, C# 5 built by `build.ps1`): Job Object child cleanup, auto-restart with backoff, status/log window, logon installer/uninstaller, stdlib icon generator (`make_icon.py`, tests in `test_tray.py`).
- `relay/` — Optional Antigravity Plan Relay, Linux cloud VM primary with Windows PC fallback (stdlib `relay.py --role cloud|pc`, tests in `test_relay.py`, `install-linux.sh` systemd installer, `install-windows.ps1`/`uninstall-windows.ps1` logon task, `README.md`): outbound polling only, runs queued turns through the local `agy` CLI in strict mode in an empty directory, cleans up the conversation, scrubs secrets.
- Worker relay support — `relay_state`/`relay_jobs` tables (`schema.sql`, `migrations/001_relay.sql`), `/api/relay/poll` and `/api/relay/complete` (bearer `RELAY_TOKEN`, else `SYNC_TOKEN`), stale-job reaping, `relay:` models and per-relay status in the PWA; tests in `test_worker.mjs` (`npm.cmd test`).
- Failover — `relay_state` rows `cloud` (legacy `default`), `pc`, and `_pref_pc_fallback` (`auto`/`never`, set via cookie-auth `/api/relay/pc-fallback`); the PC stands by while the cloud relay was seen in the last 5 minutes. The PWA shows a failover/offline banner.

## Next Step to Go Live
1. Install Node.js LTS (for `npx.cmd wrangler`) or sign in to the Cloudflare plugin, then follow `README.md` to create the D1 DB, set `GEMINI_API_KEY`, `APP_PASSPHRASE`, and `SYNC_TOKEN` secrets, and run `npx.cmd wrangler deploy`.
2. On Windows, build with `setup\build-exe.ps1`, double-click `AgyBridgeSetup.exe`, enter the Worker URL and token, and click **Setup & Start Selected** (no manual JSON or further PowerShell). Manual alternative: copy `sync/config.example.json` to `sync/config.json`, run `py sync/sync.py --once`, and optionally run `setup/install-startup.ps1`.
3. Optional relay: apply `worker/migrations/001_relay.sql` (existing DBs), deploy, then follow `relay/README.md` (VM) and/or run `relay\install-windows.ps1` (PC fallback).
