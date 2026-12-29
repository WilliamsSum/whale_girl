'use strict';

/**
 * 群内社交称呼：同一群友反复喊鲸鲸某个称呼，或反复要求鲸鲸用某个称呼叫他。
 * 只做可复现的规则统计，不调用模型，也不从第三人称转述里猜人。
 */
const { isSensitiveText } = require('./share');

// 只收通用社交称呼；涉及身材、住址、病痛等隐私或攻击性的词不入表。
const SOCIAL_TITLES = Object.freeze(['大小姐', '大佬', '老板', '大哥', '大姐', '哥哥', '姐姐', '老师', '师傅', '帅哥', '美女', '公主', '女王', '殿下', '少爷']);
const TITLE_PATTERN = SOCIAL_TITLES.slice().sort((a, b) => b.length - a.length).join('|');
const TITLE_RE = new RegExp(TITLE_PATTERN);
const ASK_RE = new RegExp(`(?:^|[，,。！!？?\\s])(?:以后|之后|平时|你|你就|你要|你可以)?(?:叫我|喊我|称呼我|管我叫)\\s*(?:一声|一下|做)?\\s*[「“\"'‘]?(${TITLE_PATTERN})`);
const THIRD_PARTY_RE = /(?:叫|喊|称呼)(?:他|她|它|别人|人家)/;
const REPEAT_THRESHOLD = 3;

function cleanName(value) {
  const name = String(value == null ? '' : value).replace(/[\x00-\x1f\x7f]/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 20);
  if (!name || isSensitiveText(name)) return '群友';
  return name;
}

/**
 * 判断一条群消息里的称呼语义。
 * 「叫我大佬」必须是否定/转述之外的直接请求；只有 addressedToBot 的消息才把称呼算到鲸鲸头上，
 * 否则旁听里「大佬」可能是在喊别人。
 */
function detectSocial(text, { addressedToBot = false } = {}) {
  const body = String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
  if (!body || body.length > 120) return null;
  const asked = ASK_RE.exec(body);
  if (asked) return { kind: 'ask_call', title: asked[1] };
  if (!addressedToBot || THIRD_PARTY_RE.test(body)) return null;
  const called = TITLE_RE.exec(body);
  if (!called) return null;
  // 「不是大佬」「算什么大佬」是自谦或反问，不记成群友对鲸鲸的称呼。
  if (new RegExp(`(?:不是|不算|什么|哪算|我是|我才是|我算|我当)${called[0]}`).test(body)) return null;
  return { kind: 'call_bot', title: called[0] };
}

function findRepeated(messages, uid, { threshold = REPEAT_THRESHOLD } = {}) {
  const target = String(uid || '');
  if (!target) return [];
  const counts = new Map();
  for (const message of (Array.isArray(messages) ? messages : []).slice(-80)) {
    if (!message || message.role !== 'user' || String(message.uid || '') !== target) continue;
    const hit = detectSocial(message.text, { addressedToBot: message.addressedToBot === true });
    if (!hit) continue;
    const key = `${hit.kind}:${hit.title}`;
    const current = counts.get(key) || { ...hit, count: 0 };
    current.count += 1;
    counts.set(key, current);
  }
  return [...counts.values()].filter((item) => item.count >= Math.max(2, Number(threshold) || REPEAT_THRESHOLD));
}

function socialFact(entry, hit) {
  const name = cleanName(entry && entry.name);
  const title = SOCIAL_TITLES.includes(hit && hit.title) ? hit.title : '';
  if (!title) return null;
  const text = hit.kind === 'ask_call'
    ? `${name} 要鲸鲸喊「${title}」`
    : `${name} 常喊鲸鲸「${title}」`;
  return {
    text: text.slice(0, 80),
    key: `social:${hit.kind}:${title}`,
    kind: 'social',
    confidence: 0.75,
    source: String((entry && entry.id) || ''),
  };
}

module.exports = {
  SOCIAL_TITLES,
  REPEAT_THRESHOLD,
  detectSocial,
  findRepeated,
  socialFact,
  cleanName,
};
