'use strict';

/**
 * Issue #331：内核按 msgId 的送达四态、桥接 delivery-ack 回写与对账补答。
 * 这里走真实 HTTP 路由与临时数据目录，不用真实聊天数据。
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { startServer } = require('../server');
const { Gateway } = require('../src/adapters/gateway');

const TOKEN = 'receipt-test-token';
const opened = new Set();

async function boot() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'whale-receipt-'));
  fs.writeFileSync(path.join(root, 'config.json'), JSON.stringify({
    server: { port: 0, openBrowser: false },
    gateway: { wechat: { enabled: true, inboundToken: TOKEN, outboundUrl: '' } },
  }));
  const app = await startServer({ root, env: { WHALE_LOG_FILE: '' }, port: 0, openBrowser: false });
  app.runtime.bot.mockChunkDelayMs = 0;
  opened.add(app);
  return { app, root };
}

test.after(async () => {
  for (const app of opened) { try { await app.close(); } catch { /* 已关闭 */ } }
  opened.clear();
});

const headers = { 'content-type': 'application/json', 'x-bot-token': TOKEN, 'x-whale-bridge': '1' };
async function reply(app, msgId) {
  const res = await fetch(app.url + '/webhook/wechat', {
    method: 'POST', headers,
    body: JSON.stringify({ chat_id: 'fixture-chat', chat_type: 'private', sender_id: 'fixture-user', sender_name: '小明', text: '在吗', msg_id: msgId }),
  });
  return res.json();
}
async function status(app, msgId, extra = {}) {
  const res = await fetch(app.url + '/api/bridge/message-status?msgId=' + encodeURIComponent(msgId), { headers: { ...headers, ...extra } });
  return { status: res.status, body: await res.json() };
}
async function ack(app, body, extra = {}) {
  const res = await fetch(app.url + '/api/bridge/delivery-ack', {
    method: 'POST', headers: { ...headers, ...extra }, body: JSON.stringify(body),
  });
  return { status: res.status, body: await res.json() };
}

test('送达四态：pending → done，终态不可降级，重复回执幂等', async t => {
  const { app } = await boot();
  t.after(() => app.close());
  const first = await reply(app, 'receipt-done-1');
  assert.match(first.deliveryId, /^[a-f0-9]{32}$/);
  let out = await status(app, 'receipt-done-1');
  assert.equal(out.status, 200);
  assert.equal(out.body.status, 'pending');
  assert.equal(out.body.msgId, 'receipt-done-1');
  out = await ack(app, { msgId: 'receipt-done-1', deliveryId: first.deliveryId, status: 'done', note: 'sent' });
  assert.deepEqual(out.body, { ok: true, msgId: 'receipt-done-1', status: 'done', note: 'sent' });
  out = await status(app, 'receipt-done-1');
  assert.equal(out.body.status, 'done');
  assert.equal(out.body.note, 'sent');
  // 已确认送达后，迟到的 uncertain/failed 不能把它改回去。
  assert.equal((await ack(app, { msgId: 'receipt-done-1', deliveryId: first.deliveryId, status: 'uncertain' })).body.status, 'done');
  assert.equal((await ack(app, { msgId: 'receipt-done-1', deliveryId: first.deliveryId, status: 'failed' })).body.status, 'done');
  assert.equal((await ack(app, { msgId: 'receipt-done-1', deliveryId: first.deliveryId, status: 'done', note: 'again' })).body.status, 'done');
  assert.equal((await status(app, 'receipt-done-1')).body.note, 'sent');
  // 旧 delivery-fail 的迟到失败同样不能覆盖已确认的 done。
  const late = await fetch(app.url + '/api/bridge/delivery-fail', {
    method: 'POST', headers, body: JSON.stringify({ deliveryId: first.deliveryId, reason: 'text_not_sent' }),
  });
  assert.equal(late.status, 200);
  assert.equal((await status(app, 'receipt-done-1')).body.status, 'done');
});

test('送达四态：只靠 deliveryId 也能回写，uncertain 可由后到的确证改成 done', async t => {
  const { app } = await boot();
  t.after(() => app.close());
  const first = await reply(app, 'receipt-uncertain-1');
  let out = await ack(app, { deliveryId: first.deliveryId, status: 'uncertain', note: 'text_unconfirmed' });
  assert.equal(out.body.msgId, 'receipt-uncertain-1');
  assert.equal((await status(app, 'receipt-uncertain-1')).body.status, 'uncertain');
  out = await ack(app, { deliveryId: first.deliveryId, status: 'done', note: 'db_confirmed' });
  assert.equal(out.body.status, 'done');
  assert.equal((await status(app, 'receipt-uncertain-1')).body.status, 'done');
  // 未知 msgId 只报 pending，绝不能假装 done/failed。
  out = await status(app, 'never-seen');
  assert.equal(out.status, 200);
  assert.equal(out.body.status, 'pending');
  assert.equal(out.body.known, false);
});

test('旧 delivery-fail 回执同步到送达台账，失败确定为 failed、未确认为 uncertain', async t => {
  const { app } = await boot();
  t.after(() => app.close());
  const a = await reply(app, 'receipt-fail-1');
  const b = await reply(app, 'receipt-fail-2');
  const fail = body => fetch(app.url + '/api/bridge/delivery-fail', { method: 'POST', headers, body: JSON.stringify(body) });
  assert.equal((await fail({ deliveryId: a.deliveryId, reason: 'text_not_sent' })).status, 200);
  assert.equal((await fail({ deliveryId: b.deliveryId, reason: 'text_unconfirmed' })).status, 200);
  assert.equal((await status(app, 'receipt-fail-1')).body.status, 'failed');
  assert.equal((await status(app, 'receipt-fail-2')).body.status, 'uncertain');
});

test('delivery-ack 与 message-status 只认本机桥接凭据，并校验输入', async t => {
  const { app } = await boot();
  t.after(() => app.close());
  const first = await reply(app, 'receipt-auth-1');
  for (const extra of [{ 'x-bot-token': 'wrong' }, { 'x-whale-bridge': '0' }]) {
    assert.equal((await ack(app, { deliveryId: first.deliveryId, status: 'done' }, extra)).status, 403);
    assert.equal((await status(app, 'receipt-auth-1', extra)).status, 403);
  }
  assert.equal((await ack(app, { deliveryId: first.deliveryId, status: 'sent' })).status, 400);
  assert.equal((await ack(app, { deliveryId: first.deliveryId, status: 'done', msgId: 'x'.repeat(201) })).status, 400);
  assert.equal((await ack(app, { deliveryId: 'not-a-delivery-id', status: 'done' })).status, 400);
  assert.equal((await ack(app, { deliveryId: '0'.repeat(32), status: 'done' })).status, 404);
  assert.equal((await status(app, 'receipt-auth-1')).body.status, 'pending', '无效回执不能改动台账');
  const res = await fetch(app.url + '/api/bridge/message-status', { headers });
  assert.equal(res.status, 400, '缺少 msgId 的查询应返回 400');
});

test('送达台账落盘：内核重启后仍可按 msgId 查到真实状态，且不含正文', async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'whale-receipt-ledger-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const ledgerPath = path.join(dir, 'bridge-deliveries.json');
  const first = new Gateway({ platform: 'wechat', options: { inboundToken: TOKEN }, ledgerPath });
  const id = first.issueDeliveryId('receipt-persist-1');
  assert.equal(first.messageStatusById('receipt-persist-1').status, 'pending');
  assert.equal(first.ackDelivery({ deliveryId: id, msgId: 'receipt-persist-1', status: 'done', note: 'sent' }).status, 'done');
  assert.ok(fs.existsSync(ledgerPath));
  const saved = fs.readFileSync(ledgerPath, 'utf8');
  assert.ok(!saved.includes('在吗'));
  const second = new Gateway({ platform: 'wechat', options: { inboundToken: TOKEN }, ledgerPath });
  assert.equal(second.messageStatusById('receipt-persist-1').status, 'done');
  // 新一次尝试必须回到 pending，旧回执不能覆盖新单。
  const next = second.issueDeliveryId('receipt-persist-1');
  assert.notEqual(next, id);
  assert.equal(second.messageStatusById('receipt-persist-1').status, 'pending');
  assert.equal(second.ackDelivery({ deliveryId: id, msgId: 'receipt-persist-1', status: 'failed' }).status, 'pending', '旧 deliveryId 的迟到回执不能覆盖新尝试');
  assert.equal(second.ackDelivery({ deliveryId: next, msgId: 'receipt-persist-1', status: 'failed' }).status, 'failed');
});

test('确定失败后的重投带 msg_id/note 绕过查重补答，但不重放落库和命令副作用', async t => {
  const { app } = await boot();
  t.after(() => app.close());
  const wire = (extra = {}) => fetch(app.url + '/webhook/wechat', {
    method: 'POST', headers,
    body: JSON.stringify({ chat_id: 'fixture-replay', chat_type: 'private', sender_id: 'fixture-user', sender_name: '小明', text: '在吗', msg_id: 'receipt-replay-1', ...extra }),
  }).then(r => r.json());
  const first = await wire();
  assert.equal(first.action, 'reply');
  const dup = await wire();
  assert.equal(dup.action, 'ignore');
  assert.equal(dup.reason, 'duplicate');
  const replay = await wire({ note: 'replay_confirmed_failure' });
  assert.equal(replay.action, 'reply', '确定失败后的补答不应被当成普通重复消息吞掉');
  const key = app.runtime.bot.sessionKey(app.runtime.bot.normalize({ platform: 'wechat', chatId: 'fixture-replay', chatType: 'private' }));
  const users = app.runtime.bot.store.messages(key, 20).filter(m => m.role === 'user' && m.msgId === 'receipt-replay-1');
  assert.equal(users.length, 1, '补答不能把同一条用户消息再落一次库');
  // 同 msgId 换正文仍按普通重复吞掉，不能靠改文字重复生成回复。
  const noNote = await wire({ msg_id: 'receipt-replay-2', text: '在吗？' });
  assert.equal(noNote.action, 'reply');
  const changed = await wire({ msg_id: 'receipt-replay-2', text: '在吗' });
  assert.equal(changed.action, 'ignore');
  assert.equal(changed.reason, 'duplicate');
  assert.equal(noNote.action, 'reply');
  const spoof = await fetch(app.url + '/webhook/wechat', {
    method: 'POST', headers: { 'content-type': 'application/json', 'x-bot-token': TOKEN },
    body: JSON.stringify({ chat_id: 'fixture-replay', chat_type: 'private', sender_id: 'fixture-user', text: '在吗', msg_id: 'receipt-replay-1', note: 'replay_confirmed_failure', local: false }),
  }).then(r => r.json());
  assert.equal(spoof.action, 'ignore', '非本地桥接请求不能声明补答');
});
