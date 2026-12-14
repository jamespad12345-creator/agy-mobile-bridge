# AGY Mobile Bridge

Mirrors local Antigravity conversations to a phone PWA (Cloudflare Workers + D1). With the PC off you can keep chatting through the Gemini API; replies return to the PC as `mobile_handoff.md`.

```
PC sync.py  <-- HTTPS + SYNC_TOKEN -->  Worker + D1  <-- passphrase cookie -->  Phone
```

## Deploy (about 2 minutes)

Needs Node.js, Python 3.9+, a Cloudflare account and a Gemini API key.

```powershell
cd c:\projects\agy-mobile-bridge\worker
npm install
npx wrangler login
npx wrangler d1 create agy-mobile-bridge
# Paste the printed database_id into wrangler.jsonc (replace REPLACE_WITH_D1_ID)
npx wrangler d1 execute agy-mobile-bridge --remote --file=schema.sql

# Generate random values; run twice (one passphrase, one sync token)
py -c "import secrets; print(secrets.token_urlsafe(32))"

npx wrangler secret put GEMINI_API_KEY
npx wrangler secret put APP_PASSPHRASE
npx wrangler secret put SYNC_TOKEN
# If asked to create the Worker while adding the first secret, answer yes
npx wrangler deploy
```

Then, on the PC:

```powershell
cd ..
Copy-Item sync\config.example.json sync\config.json
notepad sync\config.json          # set worker_url and sync_token
py sync/sync.py --dry-run         # preview what would be uploaded
py sync/sync.py --once
```

Open the Worker URL on the phone, sign in, and use "Add to Home screen".

## Antigravity Plan Relay (optional)

Answer phone messages with your Antigravity plan (instead of API keys) while the PC is off, using `relay.py` on a small cloud VM.

A database created before the relay existed needs the additive, re-runnable migration (new ones get the tables from `schema.sql`):

```powershell
cd worker
npx wrangler d1 execute agy-mobile-bridge --remote --file=migrations/001_relay.sql
npx wrangler deploy
```

Then follow [`relay/README.md`](relay/README.md) to set up the VM. Tests: `py -m unittest discover -s relay`.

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
- **Models:** discovered live from Google (and Anthropic) and cached for 5 minutes; use the **Models** button to check status or force a refresh. To enable Claude, run `npx wrangler secret put ANTHROPIC_API_KEY` in `worker/`. `GEMINI_FLASH_MODEL` / `GEMINI_PRO_MODEL` are optional fallbacks, used only if the Gemini listing fails.
- **Orchestrator:** the newest Flash model drafts and a second model reviews (Claude Opus/Sonnet if a key is set, otherwise the best Pro model). Each message makes two API calls, and with a Claude key the context also goes to Anthropic. If the review fails, the draft is shown and the footer says why.
- **Long conversations:** the last 500 messages are synced. The model receives the latest compaction summary plus the messages after it, up to about 380,000 characters.
- **Reset:** after recreating the D1 database, delete `sync/.sync_state.json` to upload everything again.
- **Local dev:** put the three secrets in `worker/.dev.vars`, run `npx wrangler d1 execute agy-mobile-bridge --local --file=schema.sql`, then `npm run dev`.
