'use strict';

const { json, readBody } = require('../util');
const { isLoopbackRequest } = require('../security');

module.exports = function register(router) {
  // 桥接心跳：让状态接口知道「桥接在不在、UIA 通不通」。没这个，服务端只能看到
  // 「我收到了消息」，根本不知道回复有没有可能发出去。
  router.post('/api/bridge/heartbeat', async (runtime, req, res) => {
    const hb = await readBody(req);
    const platform = String((hb && hb.platform) || 'wechat').toLowerCase();
    const gw = runtime.gateways.get(platform);
    if (!gw) return json(res, 404, { ok: false, error: `未知平台 ${platform}` });
    if (!gw.verifyToken(req, hb)) return json(res, 403, { ok: false, error: 'token 不对' });
    const result = gw.heartbeat(hb);
    if (runtime.contacts?.refreshRequestedAt) result.contactsRefresh = runtime.contacts.refreshRequestedAt;
    return json(res, 200, result);
  });

  router.post('/api/bridge/delivery-fail', async (runtime, req, res) => {
    const gateway = runtime.gateways.get('wechat');
    if (!isLoopbackRequest(req) || req.headers['x-whale-bridge'] !== '1' ||
        !req.headers['x-bot-token'] || !gateway?.verifyToken(req, null)) {
      return json(res, 403, { ok: false, error: '需要本机桥接凭据' });
    }
    const body = await readBody(req);
    if (!['rate_limited', 'foreground_timeout', 'foreground_changed', 'text_not_sent', 'text_unconfirmed'].includes(body?.reason)
        || typeof body.deliveryId !== 'string' ||
        !/^[a-f0-9]{32}$/.test(body.deliveryId)) {
      return json(res, 400, { ok: false, error: '回执不正确' });
    }
    if (!gateway.reportDelivery(body.deliveryId, body.reason)) {
      return json(res, 404, { ok: false, error: '回执已失效' });
    }
    return json(res, 200, { ok: true });
  });

  // 桥接发送完成后回写真实结果；done/failed/uncertain 都按 msgId 记进台账。
  router.post('/api/bridge/delivery-ack', async (runtime, req, res) => {
    const gateway = runtime.gateways.get('wechat');
    if (!isLoopbackRequest(req) || req.headers['x-whale-bridge'] !== '1' ||
        !req.headers['x-bot-token'] || !gateway?.verifyToken(req, null)) {
      return json(res, 403, { ok: false, error: '需要本机桥接凭据' });
    }
    const body = await readBody(req);
    const msgId = typeof body?.msgId === 'string' ? body.msgId : '';
    const deliveryId = body?.deliveryId === undefined ? '' : body.deliveryId;
    const note = body?.note === undefined ? '' : body.note;
    if (!['done', 'failed', 'uncertain'].includes(body?.status)
        || (deliveryId !== '' && (typeof deliveryId !== 'string' || !/^[a-f0-9]{32}$/.test(deliveryId)))
        || (msgId && (msgId.length > 200 || /[\u0000-\u001f\u007f]/.test(msgId)))
        || (note !== '' && (typeof note !== 'string' || note.length > 200))
        || (!msgId && !deliveryId)) {
      return json(res, 400, { ok: false, error: '回执不正确' });
    }
    const row = gateway.ackDelivery({ deliveryId, msgId, status: body.status, note });
    if (!row) return json(res, 404, { ok: false, error: '回执已失效' });
    return json(res, 200, { ok: true, msgId: row.msgId, status: row.status, note: row.note });
  });

  // 只读按 msgId 查询送达四态；未知单号只报 pending，不触发任何重投。
  router.get('/api/bridge/message-status', async (runtime, req, res, info) => {
    const gateway = runtime.gateways.get('wechat');
    if (!isLoopbackRequest(req) || req.headers['x-whale-bridge'] !== '1' ||
        !req.headers['x-bot-token'] || !gateway?.verifyToken(req, null)) {
      return json(res, 403, { ok: false, error: '需要本机桥接凭据' });
    }
    const msgId = info.url.searchParams.get('msgId') || '';
    if (!msgId || msgId.length > 200 || /[\u0000-\u001f\u007f]/.test(msgId)) {
      return json(res, 400, { ok: false, error: '缺少 msgId' });
    }
    return json(res, 200, { ok: true, ...gateway.messageStatusById(msgId) });
  });

  // 网关入口：POST /webhook/{platform}（当前只有 wechat）
  router.pattern(/^\/webhook\/([a-zA-Z]+)$/, async (runtime, req, res, info) => {
    const { params, method, url } = info;
    const platform = params[0].toLowerCase();
    const gateway = runtime.gateways.get(platform);
    if (!gateway) return json(res, 404, { ok: false, error: `未知平台 ${platform}` });

    if (method === 'GET') {
      if (!gateway.verifyToken(req, null)) return json(res, 403, { ok: false, error: 'token 不对' });
      const challenge = url.searchParams.get('challenge') || url.searchParams.get('echostr');
      if (challenge) {
        res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8' });
        return res.end(challenge);
      }
      return json(res, 200, gateway.status());
    }
    if (method !== 'POST') return json(res, 405, { ok: false, error: 'method not allowed' });

    const body = await readBody(req);
    if (!gateway.verifyToken(req, body)) {
      runtime.logger.warn(`[${platform}] webhook token 校验失败`);
      return json(res, 403, { ok: false, error: 'token 不对' });
    }
    if (!gateway.options.enabled) {
      return json(res, 200, { ok: true, skipped: 'adapter_disabled' });
    }
    // 本地桥接会带 x-whale-bridge: 1（或 body.local=true）。它靠 HTTP 响应拿回复，
    // 所以「没配 outboundUrl」对它是正常的，不该按「发不出去」报警。
    const isLocalBridge = String(req.headers['x-whale-bridge'] || '') === '1' || Boolean(body && body.local);
    const result = await gateway.handleInbound(body, { local: isLocalBridge });
    return json(res, 200, result);
  });
};
