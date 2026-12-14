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
- `setup/` — Windows logon Task Scheduler installer/uninstaller (`install-startup.ps1`, `uninstall-startup.ps1`).

## Next Step to Go Live
1. Install Node.js LTS (for `npx wrangler`) or sign in to the Cloudflare plugin, then follow `README.md` to create the D1 DB, set `GEMINI_API_KEY`, `APP_PASSPHRASE`, and `SYNC_TOKEN` secrets, and run `npx wrangler deploy`.
2. Copy `sync/config.example.json` to `sync/config.json`, run `py sync/sync.py --once`, and optionally run `setup/install-startup.ps1`.
