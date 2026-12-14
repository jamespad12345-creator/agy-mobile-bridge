-- Antigravity Plan Relay. Additive and idempotent: safe to run more than once.
CREATE TABLE IF NOT EXISTS relay_state(
  id TEXT PRIMARY KEY, host TEXT NOT NULL DEFAULT '', models_json TEXT NOT NULL DEFAULT '[]',
  usage_text TEXT NOT NULL DEFAULT '', last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS relay_jobs(
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, user_message_id TEXT NOT NULL, model TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued', error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
  claimed_at TEXT NOT NULL DEFAULT '', finished_at TEXT NOT NULL DEFAULT '',
  FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_relay_jobs_status ON relay_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_relay_jobs_conv ON relay_jobs(conversation_id, status);
