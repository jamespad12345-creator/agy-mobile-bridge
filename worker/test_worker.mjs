// Run: node --test worker/test_worker.mjs  (Node 22.13+: uses the built-in node:sqlite as an in-memory D1)
import test, { mock } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import worker from './src/index.js';

const sql = name => readFileSync(new URL(name, import.meta.url), 'utf8');
const NOW = () => new Date().toISOString(), OLD = () => new Date(Date.now() - 3600000).toISOString();

function d1() {
  const db = new DatabaseSync(':memory:');
  db.exec('PRAGMA foreign_keys=ON');
  db.exec(sql('./schema.sql'));
  db.exec(sql('./migrations/001_relay.sql'));
  db.exec(sql('./migrations/001_relay.sql')); // idempotent
  const d = { raw: db, writes: 0 };
  const statement = (text, args = []) => {
    // D1 uses ?N placeholders; bind them by name so every node:sqlite version agrees.
    const query = text.replace(/\?(\d+)/g, ':p$1');
    const params = Object.fromEntries([...text.matchAll(/\?(\d+)/g)].map(m => [':p' + m[1], args[m[1] - 1] ?? null]));
    const exec = method => { const s = db.prepare(query); return Object.keys(params).length ? s[method](params) : s[method](); };
    const run = () => { d.writes++; return { meta: { changes: Number(exec('run').changes) } }; };
    return { bind: (...a) => statement(text, a), first: async () => exec('get') ?? null, all: async () => ({ results: exec('all') }), run: async () => run(), runSync: run };
  };
  d.prepare = text => statement(text);
  d.batch = async list => {
    db.exec('BEGIN');
    try { const out = list.map(s => s.runSync()); db.exec('COMMIT'); return out; }
    catch (e) { db.exec('ROLLBACK'); throw e; }
  };
  return d;
}

async function setup(extra = {}) {
  const DB = d1(), env = { DB, APP_PASSPHRASE: 'test-passphrase', SYNC_TOKEN: 'test-sync-token', ...extra };
  DB.raw.prepare('INSERT INTO conversations(id,title,updated_at) VALUES(?,?,?)').run('c1', 'Demo', OLD());
  const call = async (path, { data, headers = {} } = {}) => {
    const res = await worker.fetch(new Request('https://bridge.test' + path, data === undefined ? { headers }
      : { method: 'POST', headers: { 'content-type': 'application/json', ...headers }, body: JSON.stringify(data) }), env, { waitUntil() {} });
    return { status: res.status, headers: res.headers, body: res.headers.get('content-type')?.includes('json') ? await res.json() : await res.text() };
  };
  const cookie = (await call('/api/login', { data: { passphrase: env.APP_PASSPHRASE } })).headers.get('set-cookie').split(';')[0];
  const user = (path, data) => call(path, { data, headers: { cookie } });
  const relay = (path, data, token = env.RELAY_TOKEN || env.SYNC_TOKEN) => call('/api/relay/' + path, { data, headers: { authorization: 'Bearer ' + token } });
  const online = () => relay('poll', { heartbeat: true, host: 'test-vm', usage: 'Gemini: 50% wk', models: [{ id: 'neon', name: 'Neon' }, { id: '-bad', name: 'x' }, { id: 'a b' }] });
  const send = (message, id = crypto.randomUUID(), model = 'relay:neon') => user('/api/conversations/c1/chat', { message, model, id });
  const count = table => DB.raw.prepare(`SELECT COUNT(*) AS n FROM ${table}`).get().n;
  return { env, DB, call, user, relay, online, send, count };
}

// The only outbound calls are to the model APIs.
mock.method(globalThis, 'fetch', async url => {
  const out = String(url).includes(':generateContent') ? { candidates: [{ content: { parts: [{ text: 'gemini says hi' }] } }] }
    : { models: [{ name: 'models/gemini-4-hydrogen', supportedGenerationMethods: ['generateContent'] }] };
  return new Response(JSON.stringify(out), { headers: { 'content-type': 'application/json' } });
});

test('relay routes require the token; RELAY_TOKEN overrides SYNC_TOKEN', async () => {
  const { call, relay } = await setup();
  assert.equal((await call('/api/relay/poll', { data: {} })).status, 401);
  assert.equal((await relay('poll', {}, 'wrong')).status, 401);
  assert.equal((await relay('complete', { id: 'x' }, 'wrong')).status, 401);
  const own = await setup({ RELAY_TOKEN: 'test-relay-token' });
  assert.equal((await own.relay('poll', {}, 'test-sync-token')).status, 401);
  assert.equal((await own.relay('poll', {})).status, 200);
});

test('idle and check polls write nothing', async () => {
  const { DB, relay, online, send, count } = await setup();
  DB.writes = 0;
  assert.deepEqual((await relay('poll', {})).body, { job: null });
  assert.equal(DB.writes, 0);
  assert.equal(count('relay_state'), 0);
  await online();
  await send('hello');
  DB.writes = 0;
  assert.equal((await relay('poll', { check: true })).body.job, null);
  assert.equal(DB.writes, 0);
});

test('heartbeat feeds live model discovery', async () => {
  const { DB, user, relay, online } = await setup({ GEMINI_API_KEY: 'test-key' });
  let { body } = await user('/api/models?refresh=1');
  assert.equal(body.providers.relay.configured, false);
  await online();
  ({ body } = await user('/api/models')); // API listings are cached, relay state is not
  assert.deepEqual(body.models.filter(m => m.provider === 'relay').map(m => [m.id, m.name, m.available]), [['relay:neon', 'Neon', true]]);
  assert.deepEqual([body.providers.relay.ok, body.providers.relay.host, body.providers.relay.usage], [true, 'test-vm', 'Gemini: 50% wk']);
  await relay('poll', { heartbeat: true }); // lightweight heartbeat keeps everything
  assert.equal((await user('/api/models')).body.providers.relay.count, 1);
  DB.raw.prepare('UPDATE relay_state SET last_seen=?').run(OLD());
  ({ body } = await user('/api/models'));
  assert.equal(body.providers.relay.error, 'Relay offline');
  assert.equal(body.models.find(m => m.id === 'relay:neon').available, false);
});

test('chat queues once, and returns 503 when offline', async () => {
  const { DB, online, send, count } = await setup();
  assert.equal((await send('hello')).status, 503);
  assert.equal(count('messages'), 0);
  await online();
  const id = crypto.randomUUID(), first = await send('hello', id), again = await send('hello', id);
  assert.equal(first.status, 202);
  assert.ok(first.body.relay && first.body.jobId);
  assert.equal(again.status, 202);
  assert.equal(again.body.jobId, undefined);
  assert.deepEqual([count('relay_jobs'), count('messages')], [1, 1]);
  DB.raw.prepare('UPDATE relay_state SET last_seen=?').run(OLD());
  assert.equal((await send('later')).status, 503);
});

test('claim, complete, duplicate completion', async () => {
  const { DB, user, relay, online, send, count } = await setup();
  await online();
  const { body: { jobId } } = await send('what next?');
  assert.equal((await relay('complete', { id: jobId, reply: 'early' })).status, 409);
  const { body: { job } } = await relay('poll', {});
  assert.deepEqual([job.id, job.model, job.turns], [jobId, 'neon', [{ role: 'user', texts: ['what next?'] }]]);
  assert.match(job.system, /Demo/);
  assert.equal(job.claim_ttl_ms, 240000);
  assert.equal((await relay('poll', {})).body.job, null);
  const done = await relay('complete', { id: jobId, reply: 'do this\n[[meta: imitation]]', usage: 'Gemini: 40% wk' });
  assert.deepEqual(done.body, { ok: true, status: 'done' });
  assert.deepEqual((await relay('complete', { id: jobId, reply: 'again' })).body, { ok: true, duplicate: true });
  const { messages } = (await user('/api/conversations/c1')).body;
  assert.equal(messages.length, 2);
  assert.deepEqual([messages[1].id, messages[1].content, messages[1].synced_to_pc], ['relay:' + jobId, 'do this\n[[meta: Antigravity Plan · neon]]', 0]);
  assert.equal(DB.raw.prepare('SELECT usage_text FROM relay_state').get().usage_text, 'Gemini: 40% wk');
  assert.equal((await relay('complete', { id: 'missing' })).status, 404);
  assert.equal(count('messages'), 2);
});

test('failed and oversized replies', async () => {
  const { DB, relay, online, send } = await setup();
  await online();
  const finish = async data => {
    const { body: { jobId } } = await send('q');
    await relay('poll', {});
    const res = await relay('complete', { id: jobId, ...data });
    return { res, row: DB.raw.prepare('SELECT content, synced_to_pc FROM messages WHERE id=?').get('relay:' + jobId) };
  };
  const bad = await finish({ error: 'quota\nexhausted' });
  assert.equal(bad.res.body.status, 'failed');
  assert.deepEqual([bad.row.content, bad.row.synced_to_pc], ['[Error: quota exhausted]\n[[meta: Error]]', 1]);
  assert.match((await finish({ reply: 'x'.repeat(30000) })).row.content, /^x{24000}\n…\[truncated\]\n\[\[meta: /);
});

test('stale queued and claimed jobs are reaped', async () => {
  const { DB, user, relay, online, send, count } = await setup();
  await online();
  const { body: { jobId } } = await send('one');
  DB.raw.prepare('UPDATE relay_jobs SET created_at=?').run(OLD());
  let { messages } = (await user('/api/conversations/c1')).body;
  assert.match(messages.at(-1).content, /^\[Error: .*did not pick up/);
  await user('/api/conversations/c1');
  assert.equal(count('messages'), 2);
  assert.ok((await relay('complete', { id: jobId, reply: 'late' })).body.duplicate);
  await send('two');
  await relay('poll', {});
  DB.raw.prepare("UPDATE relay_jobs SET claimed_at=? WHERE status='claimed'").run(OLD());
  ({ messages } = (await user('/api/conversations/c1')).body);
  assert.match(messages.at(-1).content, /timed out/);
});

test('queued jobs wait while another job is claimed, then from its finish', async () => {
  const { DB, user, relay, online, send } = await setup();
  await online();
  const { body: { jobId: a } } = await send('first');
  await relay('poll', {});
  const { body: { jobId: b } } = await send('second');
  const status = id => DB.raw.prepare('SELECT status FROM relay_jobs WHERE id=?').get(id).status;
  DB.raw.prepare('UPDATE relay_jobs SET created_at=? WHERE id=?').run(OLD(), b);
  await user('/api/conversations/c1');
  await relay('poll', { check: true });
  assert.deepEqual([status(a), status(b)], ['claimed', 'queued']); // relay busy: old queued job survives
  assert.deepEqual((await relay('complete', { id: a, reply: 'ok' })).body, { ok: true, status: 'done' });
  const ago = s => new Date(Date.now() - s * 1000).toISOString();
  DB.raw.prepare('UPDATE relay_jobs SET finished_at=? WHERE id=?').run(ago(60), a);
  await user('/api/conversations/c1');
  assert.equal(status(b), 'queued'); // only 60 s since the relay became free
  DB.raw.prepare('UPDATE relay_jobs SET finished_at=? WHERE id=?').run(ago(100), a);
  const { messages } = (await user('/api/conversations/c1')).body;
  assert.equal(status(b), 'failed');
  assert.match(messages.at(-1).content, /did not pick up/);
});

test('late success after a claim timeout replaces the error reply', async () => {
  const { DB, user, relay, online, send } = await setup();
  await online();
  const { body: { jobId } } = await send('slow one');
  await relay('poll', {});
  DB.raw.prepare('UPDATE relay_jobs SET claimed_at=? WHERE id=?').run(OLD(), jobId);
  await user('/api/conversations/c1');
  const row = () => DB.raw.prepare('SELECT content, synced_to_pc FROM messages WHERE id=?').get('relay:' + jobId);
  const job = () => DB.raw.prepare('SELECT status, error FROM relay_jobs WHERE id=?').get(jobId);
  assert.match(row().content, /timed out waiting for reply/);
  assert.equal(row().synced_to_pc, 1);
  assert.equal(job().status, 'failed');
  assert.deepEqual((await relay('complete', { id: jobId, error: 'also late' })).body, { ok: true, duplicate: true });
  assert.deepEqual((await relay('complete', { id: jobId, reply: 'real answer' })).body, { ok: true, status: 'done', late: true });
  assert.deepEqual([row().content, row().synced_to_pc], ['real answer\n[[meta: Antigravity Plan · neon]]', 0]);
  assert.deepEqual([job().status, job().error], ['done', '']);
  assert.deepEqual((await relay('complete', { id: jobId, reply: 'again' })).body, { ok: true, duplicate: true });
  assert.equal((await user('/api/conversations/c1')).body.messages.length, 2);
});

test('relay models not offered by the connected relay are rejected', async () => {
  const { online, send, count } = await setup();
  await online();
  const res = await send('hi', undefined, 'relay:nonexistent-model');
  assert.equal(res.status, 400);
  assert.match(res.body.error, /nonexistent-model is not offered by the connected relay/);
  assert.deepEqual([count('relay_jobs'), count('messages')], [0, 0]);
});

test('Gemini chat still works and unsafe model IDs are rejected', async () => {
  const { user, send, count } = await setup({ GEMINI_API_KEY: 'test-key' });
  for (const model of ['bad:model', 'relay:-rf', 'relay:a:b', 'relay:', '../x']) assert.equal((await send('hi', undefined, model)).status, 400, model);
  const res = await user('/api/conversations/c1/chat', { message: 'hi', model: 'gemini-4-hydrogen' });
  assert.equal(res.status, 200);
  assert.equal(res.body.assistantMessage.content, 'gemini says hi\n[[meta: gemini-4-hydrogen]]');
  assert.equal(count('relay_jobs'), 0);
});

test('unmigrated database keeps working', async () => {
  const { DB, user, send } = await setup();
  DB.raw.exec('DROP TABLE relay_jobs; DROP TABLE relay_state');
  assert.equal((await user('/api/models?refresh=1')).status, 200);
  assert.equal((await user('/api/conversations/c1')).status, 200);
  assert.equal((await send('hi')).status, 503);
});

test('PWA script parses', async () => {
  const { call } = await setup();
  const script = (await call('/')).body.match(/<script nonce="\w+">([\s\S]*)<\/script>/)[1];
  assert.doesNotThrow(() => new Function(script));
});
