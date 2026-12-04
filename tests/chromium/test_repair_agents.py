"""Provider selection, direct Codex login and shared isolated tool contract."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts/chromium'))
import repair_agents
import repair_sandbox
import repair_tools


class PolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.schema, self.output, self.log = [self.root / name for name in ('schema', 'result.json', 'run.log')]
        self.schema.write_text('{}')
        self.probe = patch.object(repair_tools, 'verify')
        self.probe.start()
        self.addCleanup(self.probe.stop)

    def run_agent(self, writable=False):
        return repair_agents.run(self.workspace, [], 'task', self.schema, self.output,
                                 self.log, writable, 120)

    @patch.dict(os.environ, {'FLY_ENGINE_REPAIR_PROVIDER': ''})
    def test_default_codex_can_author_and_independently_review(self):
        client_env = {'CODEX_HOME': '/login'}
        with patch.object(repair_agents, 'claude') as claude, \
                patch.object(repair_agents, 'codex_client', return_value=('codex', client_env)), \
                patch.object(repair_sandbox, 'codex', side_effect=[
                    {'result': 'repaired'}, {'approved': True}]) as codex:
            self.assertEqual(self.run_agent(writable=True), {'result': 'repaired'})
            self.assertEqual(self.run_agent(), {'approved': True})
        claude.assert_not_called()
        self.assertEqual([call.args[7] for call in codex.call_args_list], [True, False])
        self.assertEqual(codex.call_args.kwargs['client_environment'], client_env)
        self.assertEqual(json.loads(self.output.with_suffix('.agent.json').read_text()), [
            {'provider': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high', 'result': 'completed'}])

    @patch.dict(os.environ, {'FLY_ENGINE_REPAIR_PROVIDER': 'claude'})
    def test_explicit_claude_review_keeps_its_verdict(self):
        verdict = {'approved': False, 'findings': ['lost desktop identity']}
        with patch.object(repair_agents, 'claude', return_value=verdict) as claude, \
                patch.object(repair_sandbox, 'codex') as codex:
            self.assertEqual(self.run_agent(), verdict)
        claude.assert_called_once()
        codex.assert_not_called()

    @patch.dict(os.environ, {'FLY_ENGINE_REPAIR_PROVIDER': 'unconfigured'})
    def test_invalid_provider_is_rejected_before_agent_launch(self):
        with patch.object(repair_agents, 'claude') as claude, \
                patch.object(repair_agents, 'codex_client') as codex, \
                self.assertRaisesRegex(RuntimeError, 'FLY_ENGINE_REPAIR_PROVIDER'):
            self.run_agent()
        claude.assert_not_called()
        codex.assert_not_called()

    def test_tool_inventory_failure_takes_precedence_over_quota(self):
        self.log.write_text('\n'.join(map(json.dumps, [
            {'type': 'system', 'subtype': 'init', 'model': 'claude-opus-5-5',
             'tools': ['Bash', 'mcp__fly_repair__exec']},
            {'type': 'assistant', 'error': 'rate_limit'}])))
        with patch.object(repair_sandbox, 'run', side_effect=RuntimeError('client failed')), \
                self.assertRaisesRegex(RuntimeError, 'unexpected tools/model'):
            repair_agents.claude_call([], self.workspace, self.log, 60, {}, 'task')

    def test_claude_client_quota_is_classified_before_schema_validation(self):
        self.log.write_text(json.dumps({'type': 'assistant', 'error': 'rate_limit'}))
        with patch.object(repair_sandbox, 'run', side_effect=RuntimeError('client failed')), \
                self.assertRaises(repair_agents.AgentUnavailable):
            repair_agents.claude_call([], self.workspace, self.log, 60, {}, 'task')

    @patch.dict(os.environ, {'FLY_ENGINE_REPAIR_PROVIDER': 'claude'})
    def test_reviewer_never_inherits_author_scratch_home(self):
        scratch = self.workspace / '.repair-runtime/.local/lib/python/site-packages'
        scratch.mkdir(parents=True)
        (scratch / 'usercustomize.py').write_text('raise SystemExit("author code")')
        with patch.object(repair_agents, 'claude', return_value={'approved': True}):
            self.run_agent()
        self.assertFalse(scratch.exists())

    @patch.dict(os.environ, {'FLY_ENGINE_REPAIR_PROVIDER': 'codex'})
    def test_unavailable_codex_defers_without_calling_claude(self):
        with patch.object(repair_agents, 'claude') as claude, \
                patch.object(repair_agents, 'codex_client', side_effect=repair_agents.AgentUnavailable('No CLI')), \
                self.assertRaises(repair_agents.AgentUnavailable):
            self.run_agent()
        claude.assert_not_called()
        attempts = json.loads(self.log.read_text())['attempts']
        self.assertEqual([(item['provider'], item['result']) for item in attempts], [('codex', 'unavailable')])

    def test_explicitly_disabled_t3_provider_is_unavailable(self):
        settings = self.root / 'userdata/settings.json'
        settings.parent.mkdir()
        settings.write_text(json.dumps({'providerInstances': {
            'claudeAgent': {'enabled': False, 'config': {}}}}))
        with patch.dict(os.environ, {'T3CODE_HOME': str(self.root)}), \
                self.assertRaisesRegex(repair_agents.AgentUnavailable, 'disabled'):
            repair_agents.t3_provider('claudeAgent')

    @patch.dict(os.environ, {'FLY_ENGINE_REPAIR_PROVIDER': 'claude'})
    def test_previous_result_and_client_failure_cannot_satisfy_a_new_run(self):
        self.output.write_text('{"approved":true}')
        self.output.with_suffix('.agent.json').write_text('[]')
        client_log = self.log.with_name('run-claude.log')
        client_log.write_text(json.dumps({'type': 'assistant', 'error': 'rate_limit'}))
        with patch.object(repair_agents, 'claude', side_effect=RuntimeError('new schema error')), \
                patch.object(repair_sandbox, 'codex') as codex, \
                self.assertRaisesRegex(RuntimeError, 'new schema error'):
            self.run_agent()
        self.assertFalse(self.output.exists())
        self.assertFalse(self.output.with_suffix('.agent.json').exists())
        codex.assert_not_called()

    def test_provider_text_is_not_a_quota_failure_event(self):
        for event in ({'type': 'assistant', 'message': 'usage limit'},
                      {'type': 'result', 'is_error': False, 'result': 'usage limit'},
                      {'type': 'item.completed', 'item': {'text': 'usage limit'}}):
            self.log.write_text(json.dumps(event))
            self.assertIsNone(repair_agents.unavailable(self.log, 'claude'))
        self.log.write_text(json.dumps({'type': 'assistant', 'error': 'rate_limit',
                                       'message': {'content': [{'text': 'Limit reached'}]}}))
        self.assertIn('rate_limit', repair_agents.unavailable(self.log, 'claude'))

    def test_direct_login_is_used_only_by_the_codex_client(self):
        profile = {'binaryPath': '/installed/codex', 'homePath': str(self.root / 'profile')}
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root), 'GH_TOKEN': 'fixture',
                                     'OPENAI_API_KEY': 'fixture', 'SSH_AUTH_SOCK': '/fixture'}), \
                patch.object(repair_agents, 't3_provider', return_value=profile), \
                patch.object(repair_agents.shutil, 'which', return_value='/installed/codex'):
            binary, env = repair_agents.codex_client()
        self.assertEqual(binary, '/installed/codex')
        self.assertEqual(env['CODEX_HOME'], str(self.root))
        self.assertFalse({'GH_TOKEN', 'OPENAI_API_KEY', 'SSH_AUTH_SOCK'} & env.keys())
        with patch.object(repair_sandbox, 'codex_runtime', return_value=None), \
                patch.object(repair_sandbox, 'run') as run:
            self.output.write_text('{"approved":true}')
            repair_sandbox.codex(binary, self.workspace, [], 'task', self.schema, self.output,
                                 self.log, False, client_environment=env)
        command = run.call_args.args[0]
        self.assertEqual(run.call_args.args[4]['CODEX_HOME'], str(self.root))
        self.assertIn('--ignore-user-config', command)
        self.assertIn('--ephemeral', command)
        self.assertIn('allow_login_shell=false', command)
        self.assertIn('shell_environment_policy.inherit="none"', command)
        tool_environment = next(arg for arg in command if arg.startswith('shell_environment_policy.set='))
        self.assertIn(str(self.workspace / '.repair-runtime'), tool_environment)
        self.assertNotIn('CODEX_HOME', tool_environment)
        self.assertEqual(command[command.index('--model') + 1], 'gpt-6.1-sol')
        self.assertIn('model_reasoning_effort="high"', command)
        self.assertIn('model_provider="openai"', command)


class SharedToolTests(unittest.TestCase):
    def test_new_author_tests_stay_editable_across_tool_calls(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(repair_tools.shutil, 'which', return_value='/usr/bin/bwrap'):
            root = Path(temporary)
            repo = root / 'workspace'
            tests = repo / 'chromium/overlay/fly/test'
            tests.mkdir(parents=True)
            baseline = tests / 'baseline_test.cc'
            baseline.write_text('baseline')
            config = repair_tools.configuration(repo, [], True)
            added = tests / 'compat_new_test.cc'
            added.write_text('new regression')
            args = repair_tools.command(repo, [], True, 'pwd', config['protected_tests'])
            self.assertIn(str(baseline), args)
            self.assertNotIn(str(added), args)
            self.assertIn('PYTHONNOUSERSITE', args)

    def test_tools_have_private_home_network_namespace_and_read_only_review(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(repair_tools.shutil, 'which', return_value='/usr/bin/bwrap'):
            root = Path(temporary)
            (root / 'repo.git').mkdir()
            repo = root / 'workspace'
            repo.mkdir()
            args = repair_tools.command(repo, [], False, 'pwd')
            self.assertIn('--unshare-all', args)
            self.assertIn('--clearenv', args)
            self.assertNotIn('--share-net', args)
            self.assertNotIn('--bind', args[:-args.index('--clearenv')][-2:])
            self.assertEqual(args[args.index('--setenv') + 1:args.index('--setenv') + 3], ['PATH', '/usr/bin:/bin'])

    def test_tool_output_cannot_be_redirected_by_a_proposal_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            (root / 'repo.git').mkdir()
            (workspace / '.repair-runtime').mkdir()
            outside = root / 'protected'
            outside.write_text('unchanged')
            (workspace / '.repair-runtime/tool-output.log').symlink_to(outside)
            def run(args, directory, log, *rest):
                self.assertFalse(log.is_relative_to(workspace))
                log.write_text('safe output')
            with patch.object(repair_tools.repair_sandbox, 'run', side_effect=run), \
                    patch.object(repair_tools.shutil, 'which', return_value='/usr/bin/bwrap'):
                result = repair_tools.execute({'workspace': str(workspace), 'upstream': [], 'writable': False}, 'pwd')
            self.assertEqual(outside.read_text(), 'unchanged')
            self.assertFalse(result['isError'])

    def test_scratch_and_source_symlinks_cannot_mount_private_host_paths(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(repair_tools.shutil, 'which', return_value='/usr/bin/bwrap'):
            root = Path(temporary)
            repo = root / 'workspace'
            repo.mkdir()
            (root / 'repo.git').mkdir()
            (repo / '.repair-runtime').symlink_to(root / 'repo.git')
            with self.assertRaisesRegex(RuntimeError, 'scratch must not be a symlink'):
                repair_tools.command(repo, [], True, 'pwd')
            (repo / '.repair-runtime').unlink()
            (repo / 'leak.cc').symlink_to('/etc/passwd')
            with self.assertRaisesRegex(RuntimeError, 'Symlinks are forbidden'):
                repair_tools.command(repo, [], True, 'pwd')


if __name__ == '__main__':
    unittest.main()
