CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, project_id TEXT DEFAULT '', pinned INTEGER DEFAULT 0,
  updated_at TEXT NOT NULL, content_hash TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
  source TEXT NOT NULL, synced_to_pc INTEGER DEFAULT 1, created_at TEXT NOT NULL,
  FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS artifacts(
  conversation_id TEXT NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY(conversation_id, name),
  FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_pending ON messages(source, synced_to_pc);
-- Antigravity Plan Relay (existing databases: migrations/001_relay.sql)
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
