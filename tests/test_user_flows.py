import ast
import os
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
SOURCE = Path(os.environ.get('WHALE_TEST_ENGINE_SOURCE') or Path(__file__).resolve().parents[1] / 'bridge/engine.py')
TREE = ast.parse(SOURCE.read_text(encoding='utf-8-sig'))
CONFIG_SOURCE = SOURCE.parent / 'config.py'
CONFIG_TREE = ast.parse(CONFIG_SOURCE.read_text(encoding='utf-8-sig'))
VOICE_SOURCE = SOURCE.parent / 'voice.py'
VOICE_TREE = ast.parse(VOICE_SOURCE.read_text(encoding='utf-8-sig'))

from bridge_ast import load_function  # noqa: E402


def function(name, env):
    return load_function(name, env)

def config_function(name, env):
    node = next(n for n in ast.walk(CONFIG_TREE) if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(CONFIG_SOURCE), 'exec'), env)
    return env[name]

def voice_function(name, env):
    node = next(n for n in ast.walk(VOICE_TREE) if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(VOICE_SOURCE), 'exec'), env)
    return env[name]

class Response:
    def __init__(self, body, status=200): self.body, self.status_code = body, status
    def json(self): return self.body

class BridgeUserFlows(unittest.TestCase):
    def env(self, response=None, send_ok=True):
        sent, stickers, logs = [], [], []
        clock = types.SimpleNamespace(now=200.)
        clock.time = lambda: clock.now
        clock.sleep = lambda *_: None
        http = types.SimpleNamespace(post=lambda *a, **k: response or Response({'ok': True, 'action': 'reply', 'reply': '回答', 'bubbles': ['回答'], 'sticker': {'id': 'test'}}))
        env = dict(time=clock, me='self', START_TS=100., SKIP_OLDER_THAN=10, STALE_AFTER=4.,
            voice_reply=types.SimpleNamespace(read_settings=lambda *a: ({}, 'VOICE_CONFIG_MISSING'), choose=lambda *a, **k: False), ROOT='test', random=types.SimpleNamespace(random=lambda: .5),
            ONLY_CHATS=[], aliases=['鲸鲸'], _GROUP_SENDER_PREFIX_RE=re.compile(r'^wxid_x:\s*'),
            log=lambda *a: logs.append(a), log_throttled=lambda *a, **k: logs.append(a),
            db=types.SimpleNamespace(get_nickname=lambda s: '好友'), display_name=lambda s: '好友',
            is_system_notice=lambda *a: False, duplicate_guard=lambda *a: False,
            LOCAL_HTTP=http, token='test', bot_url='http://localhost/webhook/wechat',
            CONN_STATE={}, MOCK_NOTICED={'done': False},
            rate_guard=lambda *a: True, send_at=lambda *a: False,
            send_text=lambda text, *a, **k: sent.append(text) or send_ok,
            STICKER_TEST_ON=True, claim_and_send_sticker=lambda *a, **k: stickers.append(a))
        # 0eba2cb 之后 on_message_inner 会调用模块级 fix_garbled；单函数抽取要把它一起带上
        env['fix_garbled'] = function('fix_garbled', env)
        # 0eba2cb 之后 on_message_inner 会调用模块级 fix_garbled；单函数抽取要把它一起带上
        env['fix_garbled'] = function('fix_garbled', env)
        return env, clock, sent, stickers, logs

    def message(self, **changes):
        return dict(username='peer', sender_username='friend', type='文本', content='问题', create_time=200., local_id=1, **changes)

    def webhook_batch(self, failure):
        import guards
        from inbox import Inbox
        from msg_pipeline import split_runs, mergeable
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        box = Inbox(tmp, 'fixture')
        self.addCleanup(box.db.close)
        self.enterContext(patch.dict(guards._recent_dup, {}, clear=True))
        env, _, sent, _, _ = self.env()
        env.update(inbox=box, duplicate_guard=guards.duplicate_guard,
                   split_runs=split_runs, mergeable=mergeable,
                   batches=types.SimpleNamespace(take=lambda _: box.pending()))
        env['on_message_inner'] = function('on_message_inner', env)
        env['merge_text_batch'] = function('merge_text_batch', env)
        post = env['LOCAL_HTTP'].post = Mock(side_effect=[
            failure, Response({'ok': True, 'action': 'reply', 'reply': '回答', 'bubbles': ['回答']})])
        flush = function('flush_chat', env)
        for n in (1, 2):
            box.accept(dict(self.message(), local_id=n, content='问题%d' % n))
        flush('peer', None)
        return box, post, sent, lambda: flush('peer', None)

    def test_refused_batch_recovers_once_in_duplicate_window(self):
        import requests
        from urllib3.exceptions import MaxRetryError, NewConnectionError
        refused = requests.ConnectionError(MaxRetryError(None, '/webhook', NewConnectionError(None, 'refused')))
        with patch('inbox.time.time', return_value=1000) as now:
            box, post, sent, flush = self.webhook_batch(refused)
            self.assertEqual(box.snapshot(), {'pending': 2})
            self.assertEqual(box.db.execute('SELECT COUNT(body) FROM inbox').fetchone()[0], 2)
            flush()
            self.assertEqual(post.call_count, 1)
            now.return_value += 2
            flush()
            flush()
            self.assertEqual(post.call_count, 2)
            self.assertEqual([c.kwargs['json']['msg_id'] for c in post.call_args_list], ['peer::1|2'] * 2)
            self.assertEqual(sent, ['回答'])
            self.assertEqual(box.snapshot(), {'done': 2})
            self.assertEqual(box.db.execute('SELECT COUNT(body) FROM inbox').fetchone()[0], 0)
            # A distinct, ordinary duplicate in the same 45s window is still suppressed.
            box.accept(dict(self.message(), local_id=3, content='问题1\n问题2'))
            flush()
            self.assertEqual(post.call_count, 2)
            self.assertEqual(sent, ['回答'])

    def test_only_proven_connect_errors_requeue(self):
        import requests
        for error in [ConnectionRefusedError(), requests.ConnectTimeout()]:
            with self.subTest(error=type(error).__name__):
                box, post, sent, _ = self.webhook_batch(error)
                self.assertEqual(box.snapshot(), {'pending': 2})
                self.assertFalse(post.call_args.kwargs['allow_redirects'])
                self.assertEqual(sent, [])

    def test_unsubmitted_error_after_duplicate_guard_replays_same_id_once(self):
        import guards
        import mention
        from inbox import Inbox
        from msg_pipeline import split_runs, mergeable
        root = self.enterContext(tempfile.TemporaryDirectory())
        box = Inbox(root, 'replay-fixture')
        self.addCleanup(box.db.close)
        self.enterContext(patch.dict(guards._recent_dup, {}, clear=True))
        env, _, sent, _, _ = self.env()
        env.update(inbox=box, duplicate_guard=guards.duplicate_guard,
                   split_runs=split_runs, mergeable=mergeable,
                   batches=types.SimpleNamespace(take=lambda _: box.pending()),
                   mention=types.SimpleNamespace(analyze=Mock(side_effect=[
                       RuntimeError('before webhook'), mention.analyze('问题', [], '')])))
        env['on_message_inner'] = function('on_message_inner', env)
        flush = function('flush_chat', env)
        post = env['LOCAL_HTTP'].post = Mock(return_value=Response(
            {'ok': True, 'action': 'reply', 'reply': '回答'}))
        box.accept(self.message())
        flush('peer', None)
        post.assert_not_called()
        flush('peer', None)
        self.assertEqual(sent, ['回答'])
        self.assertEqual(post.call_args.kwargs['json']['msg_id'], 'peer::1')
        box.accept(dict(self.message(), local_id=2))
        flush('peer', None)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(box.snapshot(), {'done': 2})

    def test_preinput_failure_and_uncertain_submission_are_distinct_and_never_replayed(self):
        import send_attempt
        for status, reason, accepted, reported in (
                ('cancelled', 'foreground_timeout', False, 'foreground_timeout'),
                ('cancelled', 'foreground_changed', False, 'foreground_changed'),
                ('not_sent', 'driver_unavailable', False, 'text_not_sent'),
                ('uncertain', 'uia_composer_unverified_after_submit', True, 'text_unconfirmed')):
            with self.subTest(status=status, reason=reason):
                env, _, _, stickers, _ = self.env()
                def send(*args):
                    with send_attempt.logical_operation() as operation:
                        operation.record(status, reason)
                    return accepted
                env['send_text'] = Mock(side_effect=send)
                env['cancel_reply_sticker'] = Mock(return_value=True)
                env['_report_delivery'] = Mock()
                data = {'ok': True, 'action': 'reply', 'reply': '模拟',
                        'bubbles': ['第一条', '第二条'], 'deliveryId': 'ca' * 16,
                        'sticker': {'id': 'test'}}
                env['LOCAL_HTTP'].post = Mock(return_value=Response(data))
                function('on_message_inner', env)(self.message(), None)
                env['send_text'].assert_called_once()
                self.assertEqual(stickers, [])
                env['cancel_reply_sticker'].assert_called_once()
                env['_report_delivery'].assert_called_once_with(data['deliveryId'],
                    {'x-whale-bridge': '1', 'x-bot-token': 'test'}, reported)

    def test_unconfirmed_mention_does_not_replay_as_text_or_send_attachment(self):
        import send_attempt
        env, _, sent, stickers, _ = self.env()
        def mention(*args):
            with send_attempt.logical_operation() as operation:
                operation.record('uncertain', 'mention')
            return True
        env['send_at'] = Mock(side_effect=mention)
        env['self_mention_names'] = lambda _: ['鲸鲸']
        env['cancel_reply_sticker'] = Mock(return_value=True)
        env['_report_delivery'] = Mock()
        env['LOCAL_HTTP'].post = Mock(return_value=Response({
            'action': 'reply', 'reply': '回答', 'bubbles': ['回答', '稍后继续'], 'mention': '甲',
            'deliveryId': 'ab' * 16, 'sticker': {'id': 'demo'}, 'ok': True}))
        msg = self.message()
        msg['username'] = 'synthetic@chatroom'
        function('on_message_inner', env)(msg, None)
        env['send_at'].assert_called_once()
        self.assertEqual((sent, stickers), ([], []))
        env['_report_delivery'].assert_called_once_with('ab' * 16, {'x-whale-bridge': '1', 'x-bot-token': 'test'}, 'text_unconfirmed')

    def test_previous_uncertain_result_does_not_skip_current_reply(self):
        import send_attempt
        with send_attempt.logical_operation() as operation:
            operation.record('uncertain', 'previous_message')
        env, _, sent, stickers, _ = self.env()
        env['_report_delivery'] = Mock()
        function('on_message_inner', env)(self.message(), None)
        self.assertEqual(sent, ['回答'])
        self.assertEqual(len(stickers), 1)
        env['_report_delivery'].assert_not_called()

    def test_rate_limit_ack_is_local_private_and_never_resends_reply(self):
        import guards
        from agent_diagnostics import Flow
        self.enterContext(patch.dict(guards._reply_stamps, {}, clear=True))
        delivery_id = 'ab' * 16
        reply = Response({'ok': True, 'action': 'reply', 'reply': '回答',
                          'deliveryId': delivery_id, 'sticker': {'id': 'fixture'}})
        env, _, sent, stickers, logs = self.env()
        env.update(rate_guard=guards.rate_guard, GROUP_MAX_REPLIES_PER_MINUTE=15,
                   agent_diagnostics=types.SimpleNamespace(Flow=Flow),
                   cancel_reply_sticker=Mock(return_value=True),
                   bot_url='http://127.0.0.1:8787/webhook/wechat?ignored=1')
        env['_report_delivery'] = function('_report_delivery', env)
        env['_report_delivery_ack'] = function('_report_delivery_ack', env)
        inner = function('on_message_inner', env)
        post = env['LOCAL_HTTP'].post = Mock(side_effect=([reply, Response({'ok': True})] * 15)
                                                          + [reply, TimeoutError('private-error')])
        for n in range(16):
            inner(dict(self.message(), local_id=n, content='测试消息%d' % n), None)
        self.assertEqual(len(sent), 15)
        self.assertEqual(len(stickers), 15)
        self.assertEqual(post.call_count, 32)
        env['cancel_reply_sticker'].assert_called_once_with({'id': 'fixture'}, 'peer')
        post.assert_called_with('http://127.0.0.1:8787/api/bridge/delivery-fail',
                                json={'deliveryId': delivery_id, 'reason': 'rate_limited'},
                                headers={'x-whale-bridge': '1', 'x-bot-token': 'test'},
                                timeout=3, allow_redirects=False)
        self.assertIn('rate_limited', str(logs))
        self.assertIn('TEXT_RATE_LIMITED', str(logs))
        self.assertNotIn('private-error', str(logs))
        self.assertNotIn(delivery_id, str(logs))

    def test_rate_limit_keeps_chat_counters_independent_after_reload(self):
        import guards
        self.enterContext(patch.dict(guards._reply_stamps, {}, clear=True))
        with patch.object(guards.time, 'time', return_value=1000) as clock:
            for _ in range(5):
                self.assertTrue(guards.rate_guard('room@chatroom', 5))
            self.assertFalse(guards.rate_guard('room@chatroom', 5))
            self.assertTrue(guards.rate_guard('room@chatroom', 15))
            self.assertTrue(guards.rate_guard('other', 5))
            self.assertFalse(guards.rate_guard('room@chatroom', 5))
            clock.return_value += 60
            self.assertTrue(guards.rate_guard('room@chatroom', 5))

    def test_rate_limit_accepts_receipt_without_retry_or_chat_details(self):
        env, _, sent, _, logs = self.env()
        env['token'] = ''
        env['rate_guard'] = Mock(return_value=False)
        env['_report_delivery'] = function('_report_delivery', env)
        reply = Response({'ok': True, 'action': 'reply', 'reply': '回答', 'deliveryId': 'ab' * 16})
        post = env['LOCAL_HTTP'].post = Mock(side_effect=[reply, Response({'ok': True})])
        function('on_message_inner', env)(self.message(), None)
        self.assertEqual(sent, [])
        self.assertEqual(post.call_count, 2)
        post.assert_called_with('http://localhost/api/bridge/delivery-fail',
                                json={'deliveryId': 'ab' * 16, 'reason': 'rate_limited'},
                                headers={'x-whale-bridge': '1'}, timeout=3, allow_redirects=False)
        self.assertNotIn('ack_unavailable', str(logs))

    def test_rate_limit_old_kernel_and_invalid_receipts_do_not_post(self):
        for value in (None, '', 'A' * 32, 'a' * 31, 'b' * 33, ['ab' * 16]):
            with self.subTest(value=value):
                env, _, sent, _, logs = self.env()
                env['rate_guard'] = Mock(return_value=False)
                env['_report_delivery'] = function('_report_delivery', env)
                reply = Response({'ok': True, 'action': 'reply', 'reply': '回答', 'deliveryId': value})
                post = env['LOCAL_HTTP'].post = Mock(return_value=reply)
                function('on_message_inner', env)(self.message(), None)
                self.assertEqual(sent, [])
                self.assertEqual(post.call_count, 1)
                self.assertIn('rate_limited', str(logs))

    def test_rate_limit_receipt_refuses_nonlocal_or_credentialed_urls(self):
        env, _, _, _, logs = self.env()
        post = env['LOCAL_HTTP'].post = Mock(return_value=Response({}, 403))
        report = function('_report_delivery', env)
        for url in ('https://example.org/webhook/wechat', 'http://name@localhost:8787/webhook/wechat',
                    'http://127.0.0.1.example.org/webhook/wechat', 'file:///webhook/wechat'):
            env['bot_url'] = url
            report('ab' * 16, {'x-whale-bridge': '1'})
        post.assert_not_called()
        env['bot_url'] = 'http://localhost/webhook/wechat'
        report('ab' * 16, {'x-whale-bridge': '1'})
        self.assertEqual(post.call_count, 1)
        self.assertIn('result=failed', str(logs))

    def test_ambiguous_webhook_failure_is_never_replayed(self):
        import requests
        from http.client import RemoteDisconnected
        from desktop_pipe import DesktopPipeDisconnectedError, DesktopPipeIdentityError
        for error in [RemoteDisconnected(), ConnectionResetError(), requests.ReadTimeout(),
                      requests.ConnectionError('refused'), DesktopPipeDisconnectedError('read'),
                      DesktopPipeIdentityError('wrong server'), Response({}, 500)]:
            with self.subTest(error=type(error).__name__):
                box, post, sent, flush = self.webhook_batch(error)
                self.assertEqual(box.snapshot(), {'uncertain': 2})
                flush()
                self.assertEqual(post.call_count, 1)
                self.assertEqual(sent, [])
                # Issue #331：uncertain 保留正文供对账明确失败后重投，但不会自动重发。
                self.assertEqual(box.db.execute('SELECT COUNT(body) FROM inbox').fetchone()[0], 2)
                self.assertEqual(box.uncertain()[0]['note'], 'webhook_outcome_unknown')


    def test_garbled_gbk_text_is_restored_before_sending_preserved_case(self):
        # 0eba2cb：微信有的版本把正文按 GBK 存、却被当 Latin-1 读出来，
        # 用户看到的是「ÏÂÎçºÃÑ½」。修好以后正常文本原样返回，乱码还原成中文。
        env, _, sent, _, _ = self.env()
        fix = function('fix_garbled', env)
        raw = '下午好呀'.encode('gbk').decode('latin-1')
        self.assertEqual(fix(raw), '下午好呀')
        self.assertEqual(fix('正常的中文'), '正常的中文')
        self.assertEqual(fix(''), '')
        self.assertEqual(fix(None), None)
        self.assertEqual(fix('hello world'), 'hello world')
    def test_garbled_gbk_text_is_restored_before_sending(self):
        # 0eba2cb：微信有的版本把正文按 GBK 存、却被当 Latin-1 读出来，
        # 用户看到的是「ÏÂÎçºÃÑ½」。修好以后正常文本原样返回，乱码还原成中文。
        env, _, sent, _, _ = self.env()
        fix = function('fix_garbled', env)
        raw = '下午好呀'.encode('gbk').decode('latin-1')
        self.assertEqual(fix(raw), '下午好呀')
        self.assertEqual(fix('正常的中文'), '正常的中文')
        self.assertEqual(fix(''), '')
        self.assertEqual(fix(None), None)
        self.assertEqual(fix('hello world'), 'hello world')

    def test_own_image_is_not_sent_to_vision(self):
        env, _, sent, _, _ = self.env()
        recognized = []
        env['describe_image'] = lambda msg: recognized.append(msg) or '识别结果'
        msg = self.message(); msg['type'] = '图片'; msg['sender_username'] = 'self'
        function('on_message_inner', env)(msg, None)
        self.assertEqual(sent, []); self.assertEqual(recognized, [])


    def test_auth_failure_is_not_reported_as_successful_connection(self):
        env, _, sent, _, logs = self.env(Response({'ok': False, 'error': 'token'}, 403))
        function('on_message_inner', env)(self.message(), None)
        self.assertFalse(env['CONN_STATE']['ok']); self.assertEqual(sent, [])
        self.assertTrue(any('token' in str(row) for row in logs))

    def test_wrong_service_or_404_does_not_pass_readiness_check(self):
        clock = [100.]; responses = iter([Response({}, 404), Response({'ok': True, 'up': True}), Response({'ok': True, 'up': True, 'service': 'whale-girl'})])
        requests = []
        def get(*args, **kw): requests.append(args); return next(responses)
        env = dict(LOCAL_HTTP=types.SimpleNamespace(get=get), log=lambda *a: None)
        with patch('time.time', side_effect=lambda: clock[0]), patch('time.sleep', side_effect=lambda seconds: clock.__setitem__(0, clock[0]+seconds)):
            self.assertTrue(config_function('wait_for_server', env)('http://localhost/webhook/wechat', timeout=5))
        self.assertEqual(len(requests), 3)

    def test_long_png_segments_are_labelled_as_jpeg(self):
        class Image:
            size = (1000, 3000)
            mode = 'RGB'
            info = {}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def getextrema(self): return ((0, 255),) * 3
            def getbands(self): return ('R', 'G', 'B')
            def load(self): pass
            def crop(self, box): return self
            def convert(self, mode): return self
            def save(self, output, **kw): output.write(b'\xff\xd8\xfftest')
        calls = []
        with tempfile.TemporaryDirectory() as folder:
            image = Path(folder)/'long.png'; image.write_bytes(b'\x89PNG\r\n\x1a\n' + b'fake')
            env = dict(os=os, bot_url='http://localhost/webhook/wechat', log=lambda *a: None, log_throttled=lambda *a: None,
                _get_media=lambda: types.SimpleNamespace(download_image=lambda *a, **k: str(image)),
                LOCAL_HTTP=types.SimpleNamespace(post=lambda *a, **kw: calls.append(kw['json']) or Response({'ok':True,'text':'OCR'})))
            with patch.dict(sys.modules, {'PIL': types.SimpleNamespace(Image=types.SimpleNamespace(open=lambda *a: Image()))}):
                self.assertTrue(function('describe_image', env)({'username':'peer','local_id':1}))
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call['mime']=='image/jpeg' for call in calls))


class VoiceKeyIsolation(unittest.TestCase):
    def resolve(self, cfg, settings):
        import json
        from urllib.parse import urlsplit
        with tempfile.TemporaryDirectory() as root:
            (Path(root)/'data').mkdir()
            (Path(root)/'data/settings.json').write_text(json.dumps(settings), encoding='utf-8')
            fn = voice_function('resolve_voice_key', dict(os=os, json=json, urlsplit=urlsplit))
            return fn(cfg, 'https://dashscope.aliyuncs.com/api/v1/asr', root)
    def test_default_asr_does_not_receive_deepseek_chat_key(self):
        self.assertEqual(self.resolve({'deepseek':{'apiKey':'chat-only'}}, {'provider':'deepseek','apiKey':'chat-only'}), '')
    def test_qwen_key_is_selected_instead_of_vision_key(self):
        self.assertEqual(self.resolve({}, {'keys':{'vision':'wrong-vision','qwen':'right-qwen'}}), 'right-qwen')
    def test_explicit_voice_key_remains_supported(self):
        self.assertEqual(self.resolve({'voice':{'apiKey':'voice-only'}}, {'apiKey':'chat-only'}), 'voice-only')
    def test_custom_endpoint_only_reuses_key_from_same_origin(self):
        cfg={'voice':{'baseUrl':'https://asr.example/api/asr'}}
        self.assertEqual(self.resolve(cfg, {'baseUrl':'https://chat.example/v1','apiKey':'other-host'}), '')
        self.assertEqual(self.resolve(cfg, {'baseUrl':'https://asr.example/v1','apiKey':'same-host'}), 'same-host')

if __name__ == '__main__': unittest.main()
