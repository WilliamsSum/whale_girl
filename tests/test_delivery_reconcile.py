# -*- coding: utf-8 -*-
"""Issue #331 桥接侧回归：inbox 单号/原因续列、对账补答与 delivery-ack 回写。"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from inbox import Inbox, RETRY_DELAYS  # noqa: E402
from bridge_ast import load_function  # noqa: E402


def message(n=1, **kwargs):
    return dict(username='fixture-peer', shard='fixture-shard', local_id=n, sort_seq=n,
                content='fixture', create_time=1000, **kwargs)


def response(status=200, body=None):
    return types.SimpleNamespace(status_code=status, json=lambda: body or {})


class InboxReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Inbox(self.tmp.name, 'fixture-account')
        self.addCleanup(self.box.db.close)

    def reopen(self):
        box = Inbox(self.tmp.name, 'fixture-account')
        self.addCleanup(box.db.close)
        return box

    def test_pending_carries_msg_id_and_empty_note(self):
        self.box.accept(message())
        msg = self.box.pending()[0]
        self.assertEqual(msg['msg_id'], 'fixture-peer:fixture-shard:1')
        self.assertEqual(msg['note'], '')

    def test_uncertain_keeps_body_and_lists_msg_id_note_for_reconcile(self):
        key = self.box.accept(message())
        self.box.transition([key], 'processing')
        self.box.transition([key], 'sending')
        self.box.transition([key], 'uncertain', 'text_unconfirmed')
        self.assertEqual(self.box.snapshot(), {'uncertain': 1})
        self.assertEqual(self.box.pending(), [])
        row = self.box.uncertain()[0]
        self.assertEqual((row['id'], row['msg_id'], row['note']),
                         (key, 'fixture-peer:fixture-shard:1', 'text_unconfirmed'))
        self.assertNotIn('body', row)
        self.assertIsNotNone(self.box.db.execute('SELECT body FROM inbox WHERE id=?', (key,)).fetchone()[0])
        # 重启后 uncertain 仍保留正文与原因，不会被再次自动发送。
        again = self.reopen()
        self.assertEqual(again.pending(), [])
        self.assertEqual(again.uncertain()[0]['note'], 'text_unconfirmed')
        self.assertIsNotNone(again.db.execute('SELECT body FROM inbox WHERE id=?', (key,)).fetchone()[0])

    def test_requeue_for_replay_only_moves_uncertain_rows_and_is_bounded(self):
        key = self.box.accept(message())
        self.box.transition([key], 'sending')
        self.assertEqual(self.box.requeue_for_replay([key]), [], '非 uncertain 不能重投')
        self.box.transition([key], 'uncertain', 'text_unconfirmed')
        self.assertEqual(self.box.requeue_for_replay([key]), [key])
        replayed = self.box.pending()[0]
        self.assertEqual(replayed['msg_id'], 'fixture-peer:fixture-shard:1')
        self.assertEqual(replayed['note'], 'replay_confirmed_failure')
        self.assertEqual(replayed['content'], 'fixture', '重投正文必须仍然存在')
        # 每次再失败都重新进入 uncertain；达到重试上限后过期并清除正文。
        for _ in range(len(RETRY_DELAYS) + 2):
            if self.box.db.execute('SELECT state FROM inbox WHERE id=?', (key,)).fetchone()[0] == 'expired':
                break
            self.box.transition([key], 'sending')
            self.box.transition([key], 'uncertain', 'text_not_sent')
            with patch('inbox.time.time', return_value=10**10):
                self.box.requeue_for_replay([key])
        row = self.box.db.execute('SELECT state,body FROM inbox WHERE id=?', (key,)).fetchone()
        self.assertEqual(row[0], 'expired')
        self.assertIsNone(row[1])

    def test_done_and_prune_clear_retained_uncertain_body(self):
        key = self.box.accept(message(1))
        self.box.transition([key], 'sending')
        self.box.transition([key], 'uncertain', 'text_unconfirmed')
        self.box.transition([key], 'done')
        self.assertIsNone(self.box.db.execute('SELECT body FROM inbox WHERE id=?', (key,)).fetchone()[0])
        key2 = self.box.accept(message(2))
        self.box.transition([key2], 'sending')
        self.box.transition([key2], 'uncertain', 'text_unconfirmed')
        with patch('inbox.time.time', return_value=10**10):
            self.box.prune(retention=1)
        self.assertIsNone(self.box.db.execute('SELECT body FROM inbox WHERE id=?', (key2,)).fetchone())

    def test_old_database_is_migrated_and_keeps_computed_msg_id(self):
        name = hashlib.sha256(b'legacy-account').hexdigest()[:24] + '.sqlite'
        path = os.path.join(self.tmp.name, name)
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE inbox (id TEXT PRIMARY KEY, body TEXT, state TEXT, at REAL)')
        db.execute('INSERT INTO inbox VALUES (?,?,?,?)',
                   ('legacy-key', json.dumps(message(9)), 'pending', 1.0))
        db.commit()
        db.close()
        box = Inbox(self.tmp.name, 'legacy-account')
        self.addCleanup(box.db.close)
        msg = box.pending()[0]
        self.assertEqual(msg['msg_id'], 'fixture-peer:fixture-shard:9')
        self.assertEqual(msg['note'], '')


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Inbox(self.tmp.name, 'fixture-account')
        self.addCleanup(self.box.db.close)
        self.env = {'inbox': self.box, 'bot_url': 'http://127.0.0.1:8787/webhook/wechat?ignored=1',
                    'token': 'fixture-token', 'log': lambda *a, **k: None,
                    'log_throttled': lambda *a, **k: None}
        self.reconcile = load_function('reconcile_uncertain', self.env)

    def uncertain(self, n, note='text_unconfirmed'):
        key = self.box.accept(message(n))
        self.box.transition([key], 'sending')
        self.box.transition([key], 'uncertain', note)
        return key

    def test_only_confirmed_failed_is_requeued_done_is_closed_others_stay(self):
        done = self.uncertain(1)
        failed = self.uncertain(2)
        unknown = self.uncertain(3)
        requests = []
        statuses = iter(['done', 'failed', 'uncertain'])

        def get(url, **kwargs):
            requests.append((url, kwargs))
            return response(200, {'ok': True, 'status': next(statuses)})

        self.env['LOCAL_HTTP'] = types.SimpleNamespace(get=Mock(side_effect=get), post=Mock())
        summary = self.reconcile()
        self.assertEqual(summary, {'checked': 3, 'done': 1, 'failed': 1, 'kept': 1})
        self.assertEqual(requests[0][0],
                         'http://127.0.0.1:8787/api/bridge/message-status?msgId=fixture-peer%3Afixture-shard%3A1')
        self.assertEqual(requests[0][1], {'headers': {'x-whale-bridge': '1', 'x-bot-token': 'fixture-token'},
                                          'timeout': 3, 'allow_redirects': False})
        self.assertEqual(self.box.db.execute('SELECT state,body FROM inbox WHERE id=?', (done,)).fetchone(), ('done', None))
        state, body = self.box.db.execute('SELECT state,body FROM inbox WHERE id=?', (failed,)).fetchone()
        self.assertEqual(state, 'pending')
        self.assertIsNotNone(body)
        self.assertEqual(self.box.pending()[0]['note'], 'replay_confirmed_failure')
        self.assertEqual(self.box.db.execute('SELECT state FROM inbox WHERE id=?', (unknown,)).fetchone()[0], 'uncertain')
        self.env['LOCAL_HTTP'].post.assert_not_called()

    def test_unknown_or_failed_query_never_replays(self):
        key = self.uncertain(1)
        for result in (types.SimpleNamespace(status_code=503), response(200, {'ok': True, 'status': 'pending'}),
                       response(200, {'ok': True, 'status': 'unknown'})):
            self.env['LOCAL_HTTP'] = types.SimpleNamespace(get=Mock(return_value=result), post=Mock())
            summary = self.reconcile()
            self.assertEqual(summary['failed'], 0)
            self.assertEqual(self.box.db.execute('SELECT state FROM inbox WHERE id=?', (key,)).fetchone()[0], 'uncertain')
        self.env['LOCAL_HTTP'] = types.SimpleNamespace(get=Mock(side_effect=TimeoutError('private')), post=Mock())
        self.assertEqual(self.reconcile()['checked'], 1)
        self.assertEqual(self.box.db.execute('SELECT state FROM inbox WHERE id=?', (key,)).fetchone()[0], 'uncertain')

    def test_non_loopback_kernel_url_is_refused(self):
        self.uncertain(1)
        self.env['bot_url'] = 'https://example.org/webhook/wechat'
        get = Mock()
        self.env['LOCAL_HTTP'] = types.SimpleNamespace(get=get, post=Mock())
        self.assertEqual(self.reconcile()['checked'], 0)
        get.assert_not_called()


class DeliveryAckTests(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.env = {'bot_url': 'http://127.0.0.1:8787/webhook/wechat?ignored=1', 'token': 'fixture-token',
                    'log': lambda *a: self.logs.append(a), 'log_throttled': lambda *a, **k: self.logs.append(a)}
        self.ack = load_function('_report_delivery_ack', self.env)

    def test_done_ack_posts_fixed_fields_to_loopback_only(self):
        post = Mock(return_value=response(200, {'ok': True}))
        self.env['LOCAL_HTTP'] = types.SimpleNamespace(post=post, get=Mock())
        headers = {'x-whale-bridge': '1', 'x-bot-token': 'fixture-token'}
        self.assertTrue(self.ack('ab' * 16, 'fixture-peer:fixture-shard:1', 'done', 'sent', headers))
        post.assert_called_once_with('http://127.0.0.1:8787/api/bridge/delivery-ack',
                                     json={'deliveryId': 'ab' * 16, 'msgId': 'fixture-peer:fixture-shard:1',
                                           'status': 'done', 'note': 'sent'},
                                     headers=headers, timeout=3, allow_redirects=False)

    def test_invalid_or_nonlocal_ack_is_not_sent(self):
        post = Mock(return_value=response(200, {}))
        self.env['LOCAL_HTTP'] = types.SimpleNamespace(post=post, get=Mock())
        self.assertFalse(self.ack('not-an-id', 'm', 'done'))
        self.assertFalse(self.ack('ab' * 16, 'm', 'pending'))
        self.assertFalse(self.ack('ab' * 16, '', 'done'))
        self.env['bot_url'] = 'https://example.org/webhook/wechat'
        self.assertFalse(self.ack('ab' * 16, 'm', 'done'))
        post.assert_not_called()
        self.env['bot_url'] = 'http://localhost/webhook/wechat'
        self.env['LOCAL_HTTP'] = types.SimpleNamespace(post=Mock(return_value=response(503)), get=Mock())
        self.assertFalse(self.ack('ab' * 16, 'm', 'done'))
        self.assertIn('ack_unavailable', str(self.logs))


class ReceiverFlowTests(unittest.TestCase):
    def setUp(self):
        from test_user_flows import BridgeUserFlows
        self.env, _, _, _, self.logs = BridgeUserFlows().env()
        import guards
        from inbox import Inbox
        from msg_pipeline import split_runs, mergeable
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.box = Inbox(tmp, 'fixture')
        self.addCleanup(self.box.db.close)
        self.enterContext(patch.dict(guards._recent_dup, {}, clear=True))
        self.env.update(inbox=self.box, duplicate_guard=guards.duplicate_guard, split_runs=split_runs,
                        mergeable=mergeable, batches=types.SimpleNamespace(take=lambda _: self.box.pending()))
        self.env['_report_delivery_ack'] = load_function('_report_delivery_ack', self.env)
        self.env['on_message_inner'] = load_function('on_message_inner', self.env)
        self.env['merge_text_batch'] = load_function('merge_text_batch', self.env)
        self.flush = load_function('flush_chat', self.env)

    def message(self, **kw):
        return dict(username='peer', sender_username='friend', type='文本', content='问题',
                    create_time=200., local_id=1, **kw)

    def test_successful_reply_acks_done_with_msg_id(self):
        from test_user_flows import Response
        delivery = 'ab' * 16
        self.env['LOCAL_HTTP'].post = Mock(side_effect=[
            Response({'ok': True, 'action': 'reply', 'reply': '回答', 'bubbles': ['回答'], 'deliveryId': delivery}),
            Response({'ok': True})])
        self.box.accept(self.message())
        self.flush('peer', None)
        self.assertEqual(self.box.snapshot(), {'done': 1})
        post = self.env['LOCAL_HTTP'].post
        self.assertEqual(post.call_args_list[0].kwargs['json']['msg_id'], 'peer::1')
        self.assertEqual(post.call_args_list[1].args[0], 'http://localhost/api/bridge/delivery-ack')
        self.assertEqual(post.call_args_list[1].kwargs['json'],
                         {'deliveryId': delivery, 'msgId': 'peer::1', 'status': 'done', 'note': 'sent'})
        self.assertEqual(post.call_args_list[1].kwargs['headers'],
                         {'x-whale-bridge': '1', 'x-bot-token': 'test'})

    def test_unconfirmed_reply_keeps_inbox_uncertain_with_reason(self):
        import send_attempt
        from test_user_flows import Response
        delivery = 'cd' * 16
        def send(*args):
            with send_attempt.logical_operation() as operation:
                operation.record('uncertain', 'uia_composer_unverified_after_submit')
            return True
        self.env['send_text'] = Mock(side_effect=send)
        self.env['_report_delivery'] = Mock(return_value=None)
        self.env['LOCAL_HTTP'].post = Mock(side_effect=[
            Response({'ok': True, 'action': 'reply', 'reply': '回答', 'bubbles': ['回答'], 'deliveryId': delivery}),
            Response({'ok': True})])
        self.box.accept(self.message())
        self.flush('peer', None)
        self.assertEqual(self.box.snapshot(), {'uncertain': 1})
        self.assertEqual(self.box.uncertain()[0]['note'], 'text_unconfirmed')
        self.env['_report_delivery'].assert_called_once_with(delivery,
            {'x-whale-bridge': '1', 'x-bot-token': 'test'}, 'text_unconfirmed')
        # 只有 webhook 调用一次；uncertain 不会被自动重发。
        self.assertEqual(self.env['LOCAL_HTTP'].post.call_count, 1)


if __name__ == '__main__':
    unittest.main()
