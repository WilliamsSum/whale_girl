'use strict';

/**
 * 跨会话记忆共享的读取策略。
 *
 * 为什么不再恢复旧版 audience / 共享池：v2 已明确移除跨会话副本，
 * 所有记录只属于产生它的 chat。这里只在读取时按「当前会话和白名单来源会话」过滤，
 * 不复制、不改写记录；关闭总开关或移除白名单后，下一次读取立即回到隔离状态。
 */
const { parseBoolean } = require('../infra/configValues');
const retrieval = require('./retrieval');

/** 可共享类别：称呼/社交、非隐私事实与偏好、事件。隐私标签不在此列。 */
const SHARE_KINDS = Object.freeze(['social', 'fact', 'event']);
const DEFAULT_SHARE_KINDS = Object.freeze(['social']);
const MAX_SHARED_LINES = 6;

// 这些内容即使落在可共享类别里也不跨会话：误拒只是少提一句，误放会泄漏隐私。
const SENSITIVE_RE = /(手机号?|电话|微信|身份证|护照|银行卡|密码|住址|家庭地址|门牌|小区|楼栋|单元|住在|(?:路|街|道)\s*\d+|\d+\s*号|工资|年薪|存款|欠款|贷款|信用卡|病情|确诊|住院|抑郁|焦虑症|怀孕|分手|离婚|彩礼|生日|过敏|出生)/;
const DIGITS_RE = /(1[3-9]\d{9}|\d{17}[\dXx]|\b\d{16,19}\b)/;

function isSensitiveText(value) {
  const text = String(value == null ? '' : value);
  return SENSITIVE_RE.test(text) || DIGITS_RE.test(text);
}

function normalizeSharePolicy(input = {}) {
  const raw = input && typeof input === 'object' ? input : {};
  const chats = new Set((Array.isArray(raw.shareChats) ? raw.shareChats : [])
    .map((item) => String(item == null ? '' : item).trim())
    .filter((item) => item && item.length <= 240 && !/\s/.test(item))
    .slice(0, 100));
  const requestedKinds = Array.isArray(raw.shareKinds) ? raw.shareKinds : DEFAULT_SHARE_KINDS;
  const kinds = new Set(requestedKinds
    .map((item) => String(item == null ? '' : item).trim())
    .filter((item) => SHARE_KINDS.includes(item)));
  return {
    enabled: parseBoolean(raw.crossChatShare) === true,
    chats,
    kinds,
  };
}

/**
 * 把记录归类到 shareKinds；隐私类和旧版未分类记录返回空串，永远不共享。
 * social 写在 preference 记录的 meta.tag 里，不扩 record.KINDS，避免旧档案投影和容量规则跟着改。
 */
function categoryOf(record) {
  if (!record || record.state !== 'active') return '';
  if (record.kind === 'event') return 'event';
  if (record.kind !== 'preference' && record.kind !== 'fact') return '';
  const tag = String((record.meta && record.meta.tag) || 'fact');
  if (tag === 'social') return 'social';
  // 只放行明确的普通事实/偏好；未知标签和隐私标签宁可当作不可共享。
  if (tag === 'fact' || tag === 'preference') return 'fact';
  return '';
}

function shareable(record, policy) {
  if (!record || !record.subject || !policy || !policy.enabled) return '';
  const category = categoryOf(record);
  if (!category || !policy.kinds.has(category)) return '';
  if (isSensitiveText(record.text)) return '';
  return category;
}

function clip(textValue, max = 140) {
  const text = String(textValue == null ? '' : textValue).replace(/\s+/g, ' ').trim();
  return text.length > max ? text.slice(0, max) : text;
}

/**
 * 从白名单里其他会话取出当前会话可读的记录。
 * 当前会话本身不在白名单时直接返回空：必须双方都在名单里才能互读。
 */
function collectShared({ chatStore, currentKey = '', query = '', now = Date.now(), policy = null, limit = MAX_SHARED_LINES } = {}) {
  const key = String(currentKey || '');
  if (!chatStore || !policy || !policy.enabled || !policy.kinds.size || !policy.chats.has(key)) {
    return { items: [], lines: [] };
  }
  const qTokens = new Set(retrieval.tokens(query));
  const candidates = [];
  const seen = new Set();
  for (const sourceKey of policy.chats) {
    if (sourceKey === key) continue;
    const chat = chatStore.chats && chatStore.chats.get ? chatStore.chats.get(sourceKey) : null;
    if (!chat || chat.deleted) continue;
    let records = [];
    try { records = chatStore.recordsOf(chat) || []; } catch { continue; }
    for (const record of records) {
      const category = shareable(record, policy);
      if (!category) continue;
      const registry = chat.people && chat.people.get ? chat.people.get(String(record.subject)) : null;
      const name = clip((registry && registry.name) || '群友', 20);
      // 社交记录的文本已经带群友名，事实/事件要补上主体名，否则私聊里只剩「喜欢猫」无法对号。
      const body = category === 'social' ? clip(record.text, 140) : `${name}：${clip(record.text, 120)}`;
      if (!body || isSensitiveText(body)) continue;
      const dedupe = body.replace(/\s+/g, '');
      if (seen.has(dedupe)) continue;
      seen.add(dedupe);
      const haystack = new Set(retrieval.tokens(body));
      let matches = 0;
      for (const token of qTokens) if (haystack.has(token)) matches += 1;
      const ts = Number(record.ts) || 0;
      // 命中当前问句优先；没有明确命中的东西时，只兜底少量最近社交称呼，避免每轮把整份共享档案灌进提示词。
      candidates.push({
        record, category, body, matches, ts,
        line: `[共享] ${body}`,
        score: matches * 10 + Math.max(0, 1 - Math.max(0, Number(now) - ts) / (30 * 86400000)),
      });
    }
  }
  const matched = candidates.filter((item) => item.matches > 0).sort((a, b) => b.score - a.score || b.ts - a.ts);
  const socials = candidates.filter((item) => item.category === 'social').sort((a, b) => b.ts - a.ts).slice(0, 3);
  const picked = [];
  const pickedText = new Set();
  for (const item of [...matched, ...socials]) {
    if (picked.length >= Math.max(1, Number(limit) || MAX_SHARED_LINES)) break;
    const dedupe = item.body.replace(/\s+/g, '');
    if (pickedText.has(dedupe)) continue;
    pickedText.add(dedupe);
    picked.push(item);
  }
  return { items: picked, lines: picked.map((item) => item.line) };
}

module.exports = {
  SHARE_KINDS,
  DEFAULT_SHARE_KINDS,
  MAX_SHARED_LINES,
  SENSITIVE_RE,
  DIGITS_RE,
  isSensitiveText,
  normalizeSharePolicy,
  categoryOf,
  shareable,
  collectShared,
};
