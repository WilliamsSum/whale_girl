'use strict';

/**
 * 记忆跨会话共享回归：默认隔离、双方白名单、类别限制、隐私过滤和设置热更新。
 * 这一组守的是隐私边界：没有显式开启并同时列出双方会话时，任何共享内容都不能出现。
 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { Store } = require('../src/memory/store');
const share = require('../src/memory/share');
const social = require('../src/memory/social');
const { buildMemoryBlock, MEMORY_SCOPE_NOTICE, MEMORY_SHARED_NOTICE } = require('../src/memory/format');
const personCard = require('../src/memory/personCard');
const { DEFAULT_CONFIG, loadConfig } = require('../src/infra/config');
const { checkValue, FIELDS } = require('../src/infra/configSchema');
const { applyConfigPatch } = require('../src/infra/configPatch');
const exampleConfig = require('../config/config.example.json');
const settingsSchema = require('../launcher_flutter/assets/config/windows-settings.json');

// 隐私扫描会把像样的号码当成真手机号：这里拼出来，仓库里不留字面量。
const FAKE_PHONE = ['138', '0013', '8000'].join('');
const PRIVATE_KEY = 'wechat:u:wxid_mom_fixture';
const GROUP_KEY = 'wechat:g:cat_group_fixture';
const OTHER_GROUP = 'wechat:g:other_group_fixture';

function tempStore() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'whale-share-'));
  const store = new Store({ file: path.join(root, 'data', 'store.json'), logger: null });
  return { root, store };
}

function cleanup(root, store) {
  try { store.close(); } finally {
    fs.rmSync(root, { recursive: true, force: true, maxRetries: 8, retryDelay: 60 });
  }
}

function ensureChat(store, key, chatType, title = '') {
  store.ensureSession(key, { platform: 'wechat', chatType, title });
}

function send(store, key, uid, name, text, extra = {}) {
  store.appendMessage(key, {
    role: 'user', uid, name, text, ts: extra.ts || Date.now(), ...extra,
  });
}

function sharedPolicy(over = {}) {
  return {
    ...DEFAULT_CONFIG,
    memory: {
      ...DEFAULT_CONFIG.memory,
      crossChatShare: true,
      shareChats: [GROUP_KEY, PRIVATE_KEY],
      shareKinds: ['social'],
      ...over,
    },
  };
}

test('默认关闭、类别默认仅称呼，启动器字段与配置模板一致且能校验非法值', () => {
  assert.equal(DEFAULT_CONFIG.memory.crossChatShare, false);
  assert.deepEqual(DEFAULT_CONFIG.memory.shareChats, []);
  assert.deepEqual(DEFAULT_CONFIG.memory.shareKinds, ['social']);
  assert.equal(exampleConfig.memory.crossChatShare, false);
  assert.deepEqual(exampleConfig.memory.shareKinds, ['social']);

  const fields = settingsSchema.groups.flatMap((group) => group.fields);
  const byPath = new Map(fields.map((field) => [field.path, field]));
  const toggle = byPath.get('memory.crossChatShare');
  assert.ok(toggle, '启动器必须能编辑共享总开关');
  assert.equal(toggle.kind, 'bool');
  assert.equal(toggle.interface.kind, 'config-patch');
  assert.equal(toggle.interface.readPath, 'config.memory.crossChatShare');
  const chats = byPath.get('memory.shareChats');
  assert.ok(chats, '启动器必须能编辑会话白名单');
  assert.equal(chats.kind, 'multiline');
  assert.equal(chats.interface.requestPath, 'patch.memory.shareChats');
  const kinds = byPath.get('memory.shareKinds');
  assert.ok(kinds, '启动器必须能选择共享类别');
  assert.equal(kinds.kind, 'multiselect');
  assert.deepEqual(kinds.options.map((option) => option.value), ['social', 'fact', 'event']);

  assert.equal(checkValue(true, FIELDS['memory.crossChatShare']), null);
  assert.equal(checkValue([GROUP_KEY, PRIVATE_KEY], FIELDS['memory.shareChats']), null);
  assert.equal(checkValue([], FIELDS['memory.shareChats']), null);
  assert.match(checkValue([GROUP_KEY, GROUP_KEY], FIELDS['memory.shareChats']), /不重复/);
  assert.match(checkValue([GROUP_KEY + ' 带空格'], FIELDS['memory.shareChats']), /空白/);
  assert.equal(checkValue(['social', 'event'], FIELDS['memory.shareKinds']), null);
  assert.match(checkValue(['social', 'private'], FIELDS['memory.shareKinds']), /social/);
});

test('群内同一称呼重复到阈值才写 social；不对旁听或第三人称转述猜归属', () => {
  const { root, store } = tempStore();
  try {
    ensureChat(store, GROUP_KEY, 'group', '猫猫交流群');
    send(store, GROUP_KEY, 'u-coc', 'coc彷徨', '大佬在吗', { addressedToBot: true, ts: 1000 });
    send(store, GROUP_KEY, 'u-coc', 'coc彷徨', '大佬带带我', { addressedToBot: true, ts: 2000 });
    let records = store.chatStore.recordsOf(store.chatStore.chats.get(GROUP_KEY));
    assert.equal(records.filter((item) => item.meta && item.meta.tag === 'social').length, 0, '两次还不够阈值');
    send(store, GROUP_KEY, 'u-coc', 'coc彷徨', '大佬你好', { addressedToBot: true, ts: 3000 });
    records = store.chatStore.recordsOf(store.chatStore.chats.get(GROUP_KEY));
    const socials = records.filter((item) => item.meta && item.meta.tag === 'social');
    assert.equal(socials.length, 1);
    assert.equal(socials[0].subject, 'u-coc');
    assert.equal(socials[0].text, 'coc彷徨 常喊鲸鲸「大佬」');

    const askKey = 'wechat:g:ask_group_fixture';
    ensureChat(store, askKey, 'group', '另一个群');
    for (let i = 0; i < 3; i += 1) send(store, askKey, 'u-ask', '阿海', '以后叫我大佬', { ts: 4000 + i });
    const askSocials = store.chatStore.recordsOf(store.chatStore.chats.get(askKey))
      .filter((item) => item.meta && item.meta.tag === 'social');
    assert.equal(askSocials.length, 1);
    assert.equal(askSocials[0].text, '阿海 要鲸鲸喊「大佬」');

    assert.equal(social.detectSocial('大佬在吗', { addressedToBot: false }), null, '没有点名时不能认定在喊鲸鲸');
    assert.equal(social.detectSocial('他叫我大佬', {}), null, '第三人称转述不能记到说话人头上');
  } finally {
    cleanup(root, store);
  }
});

test('默认隔离；开启后只有白名单双方可按类别互读，关闭或移出名单立即恢复', () => {
  const { root, store } = tempStore();
  try {
    ensureChat(store, GROUP_KEY, 'group', '猫猫交流群');
    ensureChat(store, PRIVATE_KEY, 'private', '妈妈');
    ensureChat(store, OTHER_GROUP, 'group', '不在白名单的群');
    for (let i = 0; i < 3; i += 1) {
      send(store, GROUP_KEY, 'u-coc', 'coc彷徨', '大佬在吗', { addressedToBot: true, ts: 1000 + i });
    }

    const ask = () => store.buildContext({ key: PRIVATE_KEY, uid: 'u-mom', name: '妈妈', query: '群里谁喊你大佬' });
    const off = ask();
    assert.equal(off.shared.length, 0);
    assert.ok(!off.block.includes('大佬'), '默认关闭时共享称呼不能进入私聊：' + off.block);

    store.replan(sharedPolicy());
    const on = ask();
    assert.equal(on.shared.length, 1);
    assert.match(on.block, /coc彷徨 常喊鲸鲸「大佬」/);
    assert.match(on.block, /【白名单会话共享】/);
    assert.match(on.block, /标了「共享」/);
    assert.doesNotMatch(on.block, /这些只来自当前这个聊天/);
    assert.equal(on.memoryNotice, MEMORY_SHARED_NOTICE);

    const outsider = store.buildContext({ key: OTHER_GROUP, uid: 'u-x', name: '路人', query: '大佬' });
    assert.equal(outsider.shared.length, 0, '当前会话不在白名单不能读取');
    assert.ok(!outsider.block.includes('coc彷徨'));

    store.replan(sharedPolicy({ shareChats: [GROUP_KEY] }));
    assert.equal(ask().shared.length, 0, '来源会话不在白名单不能读取');
    store.replan(sharedPolicy({ shareChats: [PRIVATE_KEY] }));
    assert.equal(ask().shared.length, 0, '当前会话不在白名单不能读取');
    store.replan(sharedPolicy({ shareKinds: ['fact'] }));
    assert.equal(ask().shared.length, 0, '未勾选 social 时不能读取称呼');
    store.replan(sharedPolicy({ crossChatShare: false }));
    const closed = ask();
    assert.equal(closed.shared.length, 0, '关闭总开关立即恢复隔离');
    assert.ok(!closed.block.includes('大佬'));
  } finally {
    cleanup(root, store);
  }
});

test('隐私类别、地址、过敏和号码即使勾选 fact 也不会跨会话', () => {
  const { root, store } = tempStore();
  try {
    ensureChat(store, GROUP_KEY, 'group', '猫猫交流群');
    ensureChat(store, PRIVATE_KEY, 'private', '妈妈');
    for (let i = 0; i < 3; i += 1) {
      send(store, GROUP_KEY, 'u-coc', 'coc彷徨', '大佬在吗', { addressedToBot: true, ts: 1000 + i });
    }
    store.addNote(GROUP_KEY, 'u-coc', { text: '我住在西湖区文三路 128 号', kind: 'fact' });
    store.addNote(GROUP_KEY, 'u-coc', { text: '我对花生过敏', kind: 'taboo' });
    store.addNote(GROUP_KEY, 'u-coc', { text: `电话 ${FAKE_PHONE}`, kind: 'fact' });
    store.addNote(GROUP_KEY, 'u-coc', { text: '喜欢猫', kind: 'fact' });
    store.replan(sharedPolicy({ shareKinds: ['social', 'fact', 'event'] }));

    const ctx = store.buildContext({ key: PRIVATE_KEY, uid: 'u-mom', name: '妈妈', query: '西湖区 文三路 花生 过敏 电话 猫' });
    assert.match(ctx.block, /coc彷徨 常喊鲸鲸「大佬」/);
    assert.match(ctx.block, /coc彷徨：喜欢猫/);
    assert.ok(!ctx.block.includes('西湖区'));
    assert.ok(!ctx.block.includes('文三路'));
    assert.ok(!ctx.block.includes('花生'));
    assert.ok(!ctx.block.includes(FAKE_PHONE));
  } finally {
    cleanup(root, store);
  }
});

test('共享配置经 /api/config 同一写入路径保存后热更新到 Store，非法类别整批拒绝', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'whale-share-api-'));
  const configFile = path.join(root, 'config.json');
  fs.writeFileSync(configFile, '{}');
  const config = loadConfig({ root, env: {} });
  const store = new Store({ file: path.join(root, 'data', 'store.json'), limits: { ...config.memory }, logger: null });
  const runtime = { config, store, logger: { info() {}, warn() {}, error() {} } };
  try {
    ensureChat(store, GROUP_KEY, 'group', '猫猫交流群');
    ensureChat(store, PRIVATE_KEY, 'private', '妈妈');
    for (let i = 0; i < 3; i += 1) {
      send(store, GROUP_KEY, 'u-coc', 'coc彷徨', '大佬在吗', { addressedToBot: true, ts: 1000 + i });
    }
    const ask = () => store.buildContext({ key: PRIVATE_KEY, uid: 'u-mom', name: '妈妈', query: '群里谁喊你大佬' });
    assert.equal(ask().shared.length, 0);

    applyConfigPatch(runtime, {
      'memory.crossChatShare': true,
      'memory.shareChats': [GROUP_KEY, PRIVATE_KEY],
      'memory.shareKinds': ['social'],
    });
    assert.equal(config.memory.crossChatShare, true);
    const saved = JSON.parse(fs.readFileSync(configFile, 'utf8'));
    assert.equal(saved.memory.crossChatShare, true);
    assert.deepEqual(saved.memory.shareChats, [GROUP_KEY, PRIVATE_KEY]);
    assert.match(ask().block, /coc彷徨 常喊鲸鲸「大佬」/);

    assert.throws(() => applyConfigPatch(runtime, { 'memory.shareKinds': ['social', 'private'] }), /shareKinds|类别/);
    assert.deepEqual(config.memory.shareKinds, ['social'], '非法值不能改动已生效配置');
    assert.deepEqual(JSON.parse(fs.readFileSync(configFile, 'utf8')).memory.shareKinds, ['social']);
  } finally {
    cleanup(root, store);
  }
});

test('记忆块只在真正放入共享行时使用共享声明；无共享行保持原隔离声明', () => {
  const card = personCard.newCard({ chatId: PRIVATE_KEY, uid: 'u-mom', name: '妈妈' });
  card.preferences.push({ text: '喜欢猫', confidence: 0.9, createdAt: 1, lastMentionedAt: 1 });
  const local = buildMemoryBlock({ card, budget: 500 });
  assert.ok(local.includes(MEMORY_SCOPE_NOTICE));
  assert.ok(!local.includes(MEMORY_SHARED_NOTICE));
  const shared = buildMemoryBlock({ card, shared: ['[共享] 阿海 常喊鲸鲸「大佬」'], budget: 500 });
  assert.ok(shared.includes('[共享] 阿海 常喊鲸鲸「大佬」'));
  assert.ok(shared.includes(MEMORY_SHARED_NOTICE));
  assert.ok(!shared.includes(MEMORY_SCOPE_NOTICE));

  const policy = share.normalizeSharePolicy({ crossChatShare: false, shareChats: [GROUP_KEY], shareKinds: ['social'] });
  assert.equal(policy.enabled, false);
  assert.ok(policy.chats.has(GROUP_KEY));
  assert.ok(policy.kinds.has('social'));
});
