"""Synthetic crash/storage/clock regressions: no live account or outgoing sends."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from inbox import Inbox, InboxWriteError, durable_listener
from listener_db import ListenerDB
from media_status import diagnostic
from message_content import summarize
from contacts_sync import payload
from bridge_ast import load_function


def message(n=1, **kwargs):
    return dict(username='fixture-peer', shard='fixture-shard', local_id=n, sort_seq=n,
                content='fixture', create_time=1000, **kwargs)


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Inbox(self.tmp.name, 'fixture-account')
        self.addCleanup(self.box.db.close)

    def reopen(self):
        box = Inbox(self.tmp.name, 'fixture-account')
        self.addCleanup(box.db.close)
        return box

    def test_pending_survives_restart_and_is_deduplicated(self):
        self.box.accept(message())
        self.box.accept(message())
        self.assertEqual(len(self.reopen().pending()), 1)

    def test_processing_is_replayed_but_sending_is_held(self):
        a, b = self.box.accept(message(1)), self.box.accept(message(2))
        self.box.transition([a], 'processing')
        self.box.transition([b], 'sending')
        other = self.reopen()
        self.assertEqual([m['local_id'] for m in other.pending()], [1])
        self.assertEqual(other.snapshot()['uncertain'], 1)
        # Issue #331：sending 中断的正文留给对账；未确认前仍不会自动重放。
        self.assertIsNotNone(other.db.execute('SELECT body FROM inbox WHERE id=?', (b,)).fetchone()[0])
        self.assertEqual(other.uncertain()[0]['note'], 'process_interrupted')

    def test_account_isolation_and_same_local_id_different_shard(self):
        self.box.accept(message())
        msg = message(); msg['shard'] = 'other-shard'
        self.box.accept(msg)
        other = Inbox(self.tmp.name, 'other-account')
        self.addCleanup(other.db.close)
        self.assertEqual(other.pending(), [])
        self.assertEqual(len(self.box.pending()), 2)

    def test_done_deduplicates_and_erases_body(self):
        key = self.box.accept(message())
        self.box.transition([key], 'done')
        self.box.accept(message())
        self.assertEqual(self.box.pending(), [])
        self.assertIsNone(self.box.db.execute('SELECT body FROM inbox').fetchone()[0])


    def test_existing_inbox_keeps_its_pending_messages_after_upgrade(self):
        key = self.box.accept(message())
        with self.box.db:
            self.box.db.execute('DROP TABLE IF EXISTS inbox_retry')
        upgraded = self.reopen()
        self.assertEqual(upgraded.pending()[0]['_inbox_ids'], [key])
        upgraded.transition([key], 'sending')
        upgraded.transition([key], 'retry')
        self.assertEqual(upgraded.snapshot(), {'pending': 1})

    def test_write_failure_is_not_acknowledged(self):
        self.box.db.close()
        with self.assertRaises(InboxWriteError):
            self.box.accept(message())
        # Prevent closing the already closed connection from mattering (sqlite allows it).

    def test_durable_callback_retries_storage_beyond_upstream_retry_limit(self):
        base = type('Base', (), {})
        listener = durable_listener(base)()
        listener._stop = threading.Event()
        listener._stop.wait = Mock()
        callback = Mock(side_effect=[InboxWriteError('disk')] * 5 + [None])
        self.assertTrue(listener._run_callbacks([callback], message()))
        self.assertEqual(callback.call_count, 6)

    def test_shutdown_does_not_ack_a_failed_handoff(self):
        listener = durable_listener(type('Base', (), {}))()
        listener._stop = threading.Event(); listener._stop.set()
        with self.assertRaises(RuntimeError):
            listener._run_callbacks([Mock()], message())


class ContentTests(unittest.TestCase):
    def test_file_metadata_is_not_claimed_as_contents(self):
        text = summarize('<msg><appmsg><type>6</type><title><![CDATA[a&b.txt]]></title><appattach><totallen>1024</totallen><fileext>txt</fileext></appattach></appmsg></msg>')
        self.assertIn('a&b.txt', text); self.assertIn('1024', text); self.assertIn('未读取内容', text)


    def test_rejects_malformed_plain_unknown_oversized_and_entities(self):
        for text in ['plain <title>foo</title>', '<msg>', '<other><appmsg/></other>', '<msg>' + 'x'*140000 + '</msg>', '<!DOCTYPE msg [<!ENTITY x "hi">]><msg>&x;</msg>']:
            self.assertIsNone(summarize(text))


class MediaTests(unittest.TestCase):
    def test_voice_shard_collision_does_not_report_wrong_row(self):
        media = types.SimpleNamespace(list_voice_status=lambda *a, **k: [dict(local_id=1, shard='other', reason='ok'), dict(local_id=1, shard='target', reason='audio_not_downloaded')])
        self.assertIn('尚未下载', diagnostic(media, 'voice', 'fixture', 1, 'target'))
        self.assertIn('状态未知', diagnostic(media, 'voice', 'fixture', 1, 'absent'))

    def test_mid_is_diagnostic_not_download_veto(self):
        media = types.SimpleNamespace(image_status=lambda *a, **k: dict(reason='mid_only', available=False))
        self.assertEqual(diagnostic(media, 'image', 'fixture', 1, 'shard'), '只有中图缓存')

    def test_missing_api_and_diagnostic_errors_are_contained(self):
        self.assertIn('不支持', diagnostic(object(), 'image', '', 1))
        self.assertIn('读取失败', diagnostic(types.SimpleNamespace(image_status=Mock(side_effect=sqlite3.DatabaseError())), 'image', '', 1))


class ContactTests(unittest.TestCase):
    def test_partial_failure_and_successful_empty_are_distinct(self):
        db = Mock(wxid='fixture'); db.get_groups.return_value=[]
        db._contact_conn.side_effect=RuntimeError(); db.search_contact.return_value=[]
        self.assertFalse(payload(db,1)['complete'])
        conn=sqlite3.connect(':memory:'); conn.execute('CREATE TABLE contact(username,nick_name,remark,alias)')
        db._contact_conn.side_effect=None; db._contact_conn.return_value=conn
        self.assertTrue(payload(db,2)['complete'])
        self.assertEqual(db.search_contact.call_count,1)

    def test_refresh_clears_process_caches_and_forwards_manual_generation(self):
        import contacts_sync
        post=Mock(return_value=types.SimpleNamespace(status_code=200))
        names=Mock()
        env=dict(db=types.SimpleNamespace(nickname_map=names),name_cache={'a':'old'},
                 alias_cache={'a':'old'},_mention_cache=None,_contacts_refresh_request=42,
                 time=types.SimpleNamespace(time=lambda:1000),LOCAL_HTTP=types.SimpleNamespace(post=post),
                 token='fixture-token',bot_url='http://localhost/webhook/wechat',log=Mock(),safe_id=lambda x:'fixture')
        body={'account':'fixture','items':[],'complete':True}
        with patch.object(contacts_sync,'payload',return_value=body):
            load_function('contacts_sync_once',env)()
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['json']['refreshRequest'],42)
        self.assertEqual(env['name_cache'],{})
        self.assertEqual(env['alias_cache'],{})
        self.assertIsNone(env['_mention_cache'])
        names.assert_called_once_with(refresh=True)

    def test_truncation_is_partial(self):
        db=Mock(wxid='fixture'); db.get_groups.return_value=[]
        conn=sqlite3.connect(':memory:'); conn.execute('CREATE TABLE contact(username,nick_name,remark,alias)')
        conn.executemany('INSERT INTO contact VALUES (?,?,?,?)', [(str(i),'name','','') for i in range(3)])
        db._contact_conn.return_value=conn
        data=payload(db,1,limit=2)
        self.assertFalse(data['complete']); self.assertEqual(len(data['items']),2)


if __name__ == '__main__': unittest.main()
