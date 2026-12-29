"""Exercise real Node payloads with the production Python consumers, without WeChat."""
import ast
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_sticker_transport as sticker_tests
import voice_reply

ROOT = Path(__file__).resolve().parents[1]
NODE = os.environ.get('WHALE_TEST_NODE', 'node')
BASE_ENV = {key: value for key, value in os.environ.items()
            if not key.startswith(('WHALE_', 'XDG_'))}


def produce(payload):
    completed = subprocess.run(
        [NODE, str(ROOT / 'tests' / 'fixtures' / 'bridge-contracts.js')],
        input=json.dumps(payload), capture_output=True, text=True, encoding='utf-8',
        cwd=ROOT, timeout=20, check=True)
    return json.loads(completed.stdout)


class BridgeModuleContracts(unittest.TestCase):
    def sticker_environment(self):
        fixture = sticker_tests.BridgeContractTest()
        fixture.setUp()
        return fixture.send_environment(), fixture

    def test_node_image_jobs_pass_bridge_path_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            custom = str(root / 'custom-data')
            cases = [
                ('default', {}, None, 'data/stickers'),
                ('environment', {'WHALE_DATA_HOME': custom}, None, 'data/stickers'),
                ('backslashes', {'WHALE_DATA_HOME': custom}, None, r'data\stickers'),
                ('runtime-paths', {}, {'dataDir': custom}, 'data/stickers'),
                ('absolute', {}, None, str(root / 'absolute-stickers')),
                ('relative', {}, None, 'pictures'),
                ('parent-segment', {'WHALE_DATA_HOME': custom}, None, 'data/../pictures'),
                ('config-home', {'WHALE_CONFIG_HOME': str(root / 'config'),
                                 'XDG_DATA_HOME': str(root / 'xdg')}, None, 'data/stickers'),
            ]
            for label, environ, paths, configured in cases:
                with self.subTest(label=label), patch.dict(os.environ, dict(BASE_ENV, **environ), clear=True):
                    job = produce(dict(kind='image', root=directory, env=environ,
                                       paths=paths, dir=configured))
                    env, fixture = self.sticker_environment()
                    env['ROOT'] = directory
                    fixture.cfg['sticker'] = {'dir': configured}
                    if paths:
                        fixture.cfg['paths'] = paths
                    checked = []

                    def transport(gui, uia, hwnd, aliases, file, approved, db, canonical, **checks):
                        self.assertTrue(checks['gate']())
                        validated, _ = sticker_tests.transport.validate_path(file, approved)
                        checked.append(validated)
                        return sticker_tests.transport.result('confirmed')

                    env['guarded_sticker_send'] = transport
                    outcome = env['send_sticker'](job['path'], job['chat'], job['chatUsername'], 'g1', 'one-shot')
                    self.assertEqual(outcome['status'], 'confirmed', outcome)
                    self.assertEqual(checked, [os.path.realpath(job['path'])])

    def test_changed_sticker_directory_cancels_before_attachment(self):
        env, fixture = self.sticker_environment()
        with tempfile.TemporaryDirectory() as directory:
            env['ROOT'] = directory
            fixture.cfg['sticker'] = {'dir': 'data/stickers'}

            def transport(*args, **checks):
                self.assertTrue(checks['gate']())
                fixture.cfg['sticker']['dir'] = 'data/other'
                self.assertFalse(checks['gate']())
                return sticker_tests.transport.result('cancelled')

            env['guarded_sticker_send'] = transport
            self.assertEqual(env['send_sticker']('unused.gif', 'Peer', 'peer', 'g1', 'one-shot')['status'], 'cancelled')

    def test_node_failure_reply_skips_voice_in_bridge(self):
        replies = produce(dict(kind='reply'))
        # Execute the complete production voice decision and following text loop.
        tree = ast.parse((ROOT / 'bridge' / 'receiver_mixin.py').read_text(encoding='utf-8'))
        method = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == 'on_message_inner')
        block = next(node for node in ast.walk(method)
                     if isinstance(node, ast.If) and "data.get('commandType')" in ast.unparse(node.test))
        parent = next(node for node in ast.walk(method)
                      if isinstance(getattr(node, 'body', None), list) and block in node.body)
        index = parent.body.index(block)
        self.assertIsInstance(parent.body[index + 1], ast.For)
        run = ast.parse('def deliver():\n    pass\n').body[0]
        run.body = copy.deepcopy(parent.body[index - 1:index + 2])
        code = compile(ast.fix_missing_locations(ast.Module(body=[run], type_ignores=[])), '<bridge delivery>', 'exec')
        for label, data in replies.items():
            with self.subTest(label=label):
                voice, text = Mock(return_value=True), Mock(return_value=True)
                runtime = SimpleNamespace(send_voice_reply=voice, send_text=text,
                                          _report_delivery=Mock(return_value=True),
                                          _report_delivery_ack=Mock(return_value=True))
                policy = SimpleNamespace(read_settings=lambda _: ({'Enabled': True, 'Probability': 100}, 'VOICE_ENABLED'),
                                         choose=voice_reply.choose)
                env = dict(data=data, bubbles=data['bubbles'], content='你好', is_group=False,
                           target='Peer', username='peer', flow=None, mention='', self=runtime,
                           payload={'msg_id': 'fixture-msg'}, headers={},
                           reply_outcome=lambda state, note='': None,
                           G=SimpleNamespace(ROOT='', voice_reply=policy, random=SimpleNamespace(random=lambda: 0),
                                             log=Mock(), time=SimpleNamespace(sleep=lambda _: None)))
                exec(code, env)
                env['deliver']()
                self.assertEqual(voice.call_count, 1 if label == 'normal' else 0)
                self.assertEqual(text.call_count, 0 if label == 'normal' else 1)


if __name__ == '__main__':
    unittest.main()
