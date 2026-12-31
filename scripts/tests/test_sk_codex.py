#!/usr/bin/env python3
"""Port Codex: estado, vínculo dos agentes e recovery; sem rede/modelo/agendamento real."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_codex_profile as profile
import sk_opencode_runner as runner
import sk_state

PARENT = '11111111-1111-1111-1111-111111111111'
CHILD = '22222222-2222-2222-2222-222222222222'
MODEL = 'gpt-6.1-sol'
EPOCH = 1800000000


def confirmed():
    return {'harness': 'codex', 'source': 'autor, teste', 'roles': {
        'orchestrator': {'model': MODEL, 'effort': 'medium'},
        'implementer': {'model': 'opencode-go/deepseek-v4.1-flash', 'effort': 'max', 'runner': 'opencode'},
        'implementer_risk': {'model': MODEL, 'effort': 'high'},
        'reviewer': {'model': MODEL, 'effort': 'high'},
        'reviewer_risk': {'model': 'opencode-go/deepseek-v4.1-flash', 'effort': 'max', 'runner': 'opencode'}}}


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.run = self.root / 'run'
        self.run.mkdir()
        self.write_state()

    def write_state(self, **extra):
        state = {'profile': confirmed(), 'orchestrator': {'harness': 'codex', 'session_id': PARENT},
                 'status': 'running', 'last_heartbeat_epoch': EPOCH - 3600,
                 'recovery': None, 'queue': [], **extra}
        (self.run / 'state.json').write_text(json.dumps(state))

    def transcript(self, sid, effort='high', source=None, turns=None):
        file = self.root / f'rollout-{sid}.jsonl'
        meta = {'id': sid, 'source': source or 'vscode'}
        records = [{'type': 'session_meta', 'payload': meta}]
        for model, e in turns or [(MODEL, effort)]:
            records.append({'type': 'turn_context', 'payload': {'model': model, 'effort': e}})
        # Output must never include prompt/response content.
        records.append({'type': 'response_item', 'payload': {'text': 'PRIVATE_PROMPT_SENTINEL'}})
        file.write_text(''.join(json.dumps(r) + '\n' for r in records))
        return file

    def source(self, parent=PARENT):
        return {'subagent': {'thread_spawn': {'parent_thread_id': parent, 'agent_path': '/root/review_1'}}}

    def arm(self, **kw):
        args = SimpleNamespace(run=str(self.run), session=PARENT, cron_id=None,
                               automation_id='heartbeat-1', **kw)
        with contextlib.redirect_stdout(io.StringIO()):
            sk_state.cmd_arm(args)
        return sk_state.load_state(self.run)

    def test_init_requires_confirmed_codex_profile_and_keeps_harness(self):
        conf = self.root / 'profile.json'
        conf.write_text(json.dumps(confirmed()))
        args = ['init', '--root', str(self.root / 'runs'), '--run-id', 'codex-test',
                '--scope', 'US-999', '--kind', 'single', '--canonical', str(self.root),
                '--harness', 'codex', '--author-confirmation', 'Confirmo (teste)', '--orchestrator-session', PARENT, '--model', MODEL, '--effort', 'medium']
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parsed = sk_state.build_parser().parse_args(args)
            parsed.func(parsed)
        # D6: a tabela só recomenda; --model efetivo diferente do perfil é aceito e gravado.
        divergent = [part for part in args]
        divergent[divergent.index('--model') + 1] = 'gpt-6-luna'
        divergent[divergent.index('--effort') + 1] = 'high'
        with contextlib.redirect_stdout(io.StringIO()) as out:
            parsed = sk_state.build_parser().parse_args(divergent + ['--profile-file', str(conf)])
            parsed.func(parsed)
        state = sk_state.load_state(Path(out.getvalue().strip()))
        self.assertEqual(state['orchestrator']['harness'], 'codex')
        self.assertEqual(
            (state['orchestrator']['model'], state['orchestrator']['effort']),
            ('gpt-6-luna', 'high'),
        )
        self.assertEqual(state['profile'], confirmed())

    def test_runner_reads_codex_confirmed_profile_without_claude_defaults(self):
        args = SimpleNamespace(run=self.run, model=None)
        self.assertEqual(runner.resolve_profile(args), ('opencode-go/deepseek-v4.1-flash', 'max'))
        state = sk_state.load_state(self.run)
        state['profile']['roles']['implementer'] = {'model': MODEL, 'effort': 'xhigh'}
        (self.run / 'state.json').write_text(json.dumps(state))
        with self.assertRaises(runner.Usage):
            runner.resolve_profile(args)
        state['orchestrator']['harness'] = 'claude'
        (self.run / 'state.json').write_text(json.dumps(state))
        with self.assertRaises(runner.Usage):
            runner.resolve_profile(args)

    def modern(self):
        p = confirmed()
        p['roles']['orchestrator_risk'] = {'model': MODEL, 'effort': 'high'}
        return p

    def roles_for_profile(self, confirmed_profile, **unit):
        self.write_state(profile=confirmed_profile, queue=[{'id': 'US-999', **unit}])
        return profile.selected_roles(self.run, 'US-999')

    def test_android_foundation_and_opus_select_both_risk_roles(self):
        for profile, label in ((confirmed(), 'legado'), (self.modern(), 'moderno')):
            for unit in (
                {'platform': 'android', 'foundation': True, 'risk': 'alto'},
                {'platform': 'android', 'foundation': True},
                {'platform': 'android', 'opus': True, 'risk': 'normal'},
                {'platform': 'android', 'opus_marker': True, 'risk': 'normal'},
            ):
                with self.subTest(profile=label, unit=unit):
                    result = self.roles_for_profile(profile, **unit)
                    self.assertEqual(result['implementation_role'], 'implementer_risk')
                    self.assertEqual(result['review_role'], 'reviewer_risk')
                    self.assertEqual(result['implementation'], {'model': MODEL, 'effort': 'high'})
                    self.assertEqual(result['review']['runner'], 'opencode')
                    self.assertEqual(result['review']['effort'], 'max')

    def test_android_high_risk_without_foundation_selects_both_risk_roles(self):
        for profile, label in ((confirmed(), 'legado'), (self.modern(), 'moderno')):
            with self.subTest(profile=label):
                result = self.roles_for_profile(profile, platform='android', risk='alto')
                self.assertEqual(result['implementation_role'], 'implementer_risk')
                self.assertEqual(result['review_role'], 'reviewer_risk')

    def test_ios_high_risk_without_opus_selects_both_risk_roles_d1(self):
        for profile, label in ((confirmed(), 'legado'), (self.modern(), 'moderno')):
            for unit in ({'risk': 'alto'}, {'platform': 'ios', 'risk': 'alto'}):
                with self.subTest(profile=label, unit=unit):
                    result = self.roles_for_profile(profile, **unit)
                    self.assertEqual(result['implementation_role'], 'implementer_risk')
                    self.assertEqual(result['review_role'], 'reviewer_risk')

    def test_ios_opus_selects_the_risk_implementer(self):
        for profile in (confirmed(), self.modern()):
            with self.subTest(profile=profile['roles'].get('orchestrator_risk') is not None):
                result = self.roles_for_profile(profile, platform='ios', opus=True, risk='normal')
                self.assertEqual(result['implementation_role'], 'implementer_risk')
                self.assertEqual(result['review_role'], 'reviewer_risk')

    def test_unknown_unit_is_a_lookup_error(self):
        with self.assertRaises(LookupError):
            profile.selected_roles(self.run, 'US-998')

    def test_default_profile_routes_normal_high_and_opus_units(self):
        p = {'harness': 'codex', 'roles': {
            **profile.DEFAULT_ROLES,
            'implementer_risk': {'model': 'opencode-go/glm-5.3', 'effort': 'high', 'runner': 'opencode'},
        }}
        sk_state.validate_profile(p)
        cases = [
            ({'risk': 'normal'}, ('orchestrator', 'implementer', 'reviewer', 'arbiter')),
            ({'risk': 'alto'}, ('orchestrator_risk', 'implementer_risk', 'reviewer_risk', 'arbiter_risk')),
            ({'risk': 'normal', 'opus': True},
             ('orchestrator_risk', 'implementer_risk', 'reviewer_risk', 'arbiter_risk')),
        ]
        for unit, roles in cases:
            with self.subTest(unit=unit):
                self.write_state(profile=p, queue=[{'id': 'US-999', **unit}])
                result = profile.selected_roles(self.run, 'US-999')
                self.assertEqual(tuple(result[f'{key}_role'] for key in
                                       ('orchestrator', 'implementation', 'review', 'arbiter')), roles)
                args = SimpleNamespace(run=self.run, model=None, unit='US-999', role=roles[1])
                spec = result['implementation']
                self.assertEqual(runner.resolve_profile(args), (spec['model'], spec['effort']))
                args.role = 'implementer' if roles[1] == 'implementer_risk' else 'implementer_risk'
                with self.assertRaises(runner.Usage):
                    runner.resolve_profile(args)

    def test_mixed_queue_checks_orchestrator_against_unit_in_same_session(self):
        p = {'harness': 'codex', 'roles': {
            role: spec for role, spec in profile.DEFAULT_ROLES.items() if not role.startswith('arbiter')
        }}
        sk_state.validate_profile(p)
        self.write_state(profile=p, queue=[
            {'id': 'US-998', 'risk': 'normal'}, {'id': 'US-999', 'risk': 'alto'},
        ])
        for selected, other in (('US-998', 'US-999'), ('US-999', 'US-998')):
            with self.subTest(unit=selected):
                roles = profile.selected_roles(self.run, selected)
                self.assertNotIn('arbiter', roles)
                spec = roles['orchestrator']
                self.transcript(PARENT, turns=[(spec['model'], spec['effort'])])
                args = {'session': PARENT, 'root': self.root}
                self.assertTrue(profile.inspect('orchestrator', self.run, unit=selected, **args)['match'])
                self.assertFalse(profile.inspect('orchestrator', self.run, unit=other, **args)['match'])

    def test_run_wide_orchestrator_matches_every_unit_of_a_mixed_queue(self):
        p = {k: v for k, v in profile.default_profile(run_wide_orchestrator=True).items()}
        p['roles'] = {r: s for r, s in p['roles'].items() if not r.startswith('arbiter')}
        sk_state.validate_profile(p)
        self.assertEqual(p['roles']['orchestrator'], p['roles']['orchestrator_risk'])
        self.write_state(profile=p, queue=[
            {'id': 'US-998', 'risk': 'normal'}, {'id': 'US-999', 'risk': 'alto', 'opus': True},
        ])
        spec = p['roles']['orchestrator_risk']
        self.transcript(PARENT, turns=[(spec['model'], spec['effort'])])
        for unit in ('US-998', 'US-999'):
            with self.subTest(unit=unit):
                result = profile.inspect('orchestrator', self.run, unit=unit,
                                         session=PARENT, root=self.root)
                self.assertTrue(result['match'])
        self.assertEqual(profile.selected_roles(self.run, 'US-998')['implementation_role'],
                         'implementer')
        self.assertEqual(profile.selected_roles(self.run, 'US-999')['implementation_role'],
                         'implementer_risk')

    def test_run_wide_orchestrator_rejects_a_different_risk_orchestrator(self):
        p = profile.default_profile(run_wide_orchestrator=True)
        p['roles']['orchestrator'] = dict(profile.DEFAULT_ROLES['orchestrator'])
        with self.assertRaises(ValueError):
            sk_state.validate_profile(p)
        p = profile.default_profile(run_wide_orchestrator=True)
        p['orchestrator_scope'] = 'unit'
        with self.assertRaises(ValueError):
            sk_state.validate_profile(p)

    def test_arbiter_is_optional_native_role_like_the_reviewer(self):
        self.write_state(queue=[{'id': 'US-999', 'risk': 'alto'}])
        self.assertNotIn('arbiter', profile.selected_roles(self.run, 'US-999'))
        with self.assertRaises(LookupError):
            profile.expected_for('arbiter', self.run)
        p = confirmed()
        p['roles']['arbiter'] = {'model': MODEL, 'effort': 'high'}
        sk_state.validate_profile(p)
        self.write_state(profile=p, queue=[{'id': 'US-999', 'risk': 'normal'}])
        self.assertEqual(profile.selected_roles(self.run, 'US-999')['arbiter'],
                         {'model': MODEL, 'effort': 'high'})
        self.transcript(CHILD, source=self.source())
        result = profile.inspect('arbiter', self.run, agent='/root/review_1', root=self.root)
        self.assertTrue(result['match'])
        self.assertEqual(result['expected'], {'model': MODEL, 'effort': 'high'})
        self.transcript(CHILD, effort='medium', source=self.source())
        self.assertFalse(profile.inspect('arbiter', self.run, session=CHILD, root=self.root)['match'])
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                profile.main(['agent', '--run', str(self.run), '--role', 'nope', '--id', CHILD])

    def test_runner_cannot_be_assigned_to_reviewer_or_unsupported_harness(self):
        for change in ('reviewer', 'harness'):
            p = confirmed()
            if change == 'reviewer':
                p['roles']['reviewer']['runner'] = 'opencode'
            else:
                p['harness'] = 'opencode'
            with self.subTest(change=change), self.assertRaises(ValueError):
                sk_state.validate_profile(p)

    def test_session_observes_actual_effort_and_only_latest_turn(self):
        self.transcript(PARENT, turns=[(MODEL, 'high'), (MODEL, 'medium')])
        result = profile.inspect('orchestrator', self.run, session=PARENT, root=self.root)
        self.assertTrue(result['match'])
        self.assertNotIn('PRIVATE_PROMPT_SENTINEL', json.dumps(result))
        self.transcript(PARENT, effort='high')
        self.assertFalse(profile.inspect('orchestrator', self.run, session=PARENT, root=self.root)['match'])
        with self.assertRaises(LookupError):
            profile.inspect('orchestrator', self.run, session=CHILD, root=self.root)

    def test_fresh_subagent_is_bound_to_parent_and_compares_every_turn(self):
        self.transcript(CHILD, source=self.source())
        result = profile.inspect('reviewer', self.run, agent='/root/review_1', root=self.root)
        self.assertTrue(result['match'])
        self.assertEqual(result['session'], CHILD)
        self.transcript(CHILD, source=self.source(parent=CHILD))
        with self.assertRaises(LookupError):
            profile.inspect('reviewer', self.run, agent='/root/review_1', root=self.root)
        self.transcript(CHILD, source=self.source(), turns=[(MODEL, 'medium'), (MODEL, 'high')])
        self.assertFalse(profile.inspect('reviewer', self.run, session=CHILD, root=self.root)['match'])
        with self.assertRaises(LookupError):
            profile.inspect('implementer', self.run, session=CHILD, root=self.root)

    def test_unrelated_incomplete_transcripts_do_not_hide_a_valid_agent(self):
        target = self.transcript(CHILD, source=self.source())
        for i, invalid in enumerate(('', '{', '[]', '{"type":"session_meta","payload":[]}')):
            (self.root / f'unrelated-{i}.jsonl').write_text(invalid)
        result = profile.inspect('reviewer', self.run, agent='/root/review_1', root=self.root)
        self.assertTrue(result['match'])
        target.write_text('')
        with self.assertRaises(LookupError):
            profile.inspect('reviewer', self.run, agent='/root/review_1', root=self.root)
        with self.assertRaises(ValueError):
            profile.inspect('reviewer', self.run, session=CHILD, root=self.root)

    def test_heartbeat_is_pinned_to_run_thread_and_never_a_claude_cron(self):
        state = self.arm()
        self.assertEqual(state['recovery']['mode'], 'heartbeat')
        self.assertEqual(state['recovery']['automation_id'], 'heartbeat-1')
        self.assertEqual(state['recovery']['poll_seconds'], 3600)
        self.assertTrue((self.run / 'runtime/sk_codex_profile.py').is_file())
        for session, cron, automation in ((CHILD, None, 'a'), (PARENT, 'c', None)):
            args = SimpleNamespace(run=str(self.run), session=session, cron_id=cron, automation_id=automation)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                sk_state.cmd_arm(args)

    def test_wrong_automation_never_queries_quota_and_manual_or_terminal_stops(self):
        self.arm()
        with patch('sk_quota.check') as check:
            result = sk_state.claim(self.run, 'wrong', EPOCH, mode='heartbeat')
            self.assertEqual(result['reason'], 'automation_mismatch')
            check.assert_not_called()
        with contextlib.redirect_stdout(io.StringIO()):
            sk_state.cmd_disarm(SimpleNamespace(run=str(self.run), reason='pausa do autor'))
        with patch('sk_quota.check') as check:
            self.assertEqual(sk_state.claim(self.run, 'heartbeat-1', EPOCH, mode='heartbeat')['action'], 'stop')
            check.assert_not_called()
        for status in ('waiting_user', 'error', 'completed', 'aborted'):
            self.write_state(status=status)
            with patch('sk_quota.check') as check:
                self.assertEqual(sk_state.claim(self.run, 'heartbeat-1', EPOCH, mode='heartbeat')['action'], 'stop')
                check.assert_not_called()

    def test_heartbeat_quota_wait_does_not_spend_attempts_and_recovery_is_bounded(self):
        self.arm()
        with patch('sk_quota.check', return_value={'action': 'wait'}):
            self.assertEqual(sk_state.claim(self.run, 'heartbeat-1', EPOCH, mode='heartbeat')['reason'], 'quota')
        self.assertEqual(sk_state.load_state(self.run)['recovery']['attempts'], 0)
        with patch('sk_quota.check', return_value={'action': 'continue'}), patch.object(sk_state, 'notify'):
            for i in range(sk_state.RECOVERY_DEFAULTS['max_attempts']):
                self.assertEqual(sk_state.claim(self.run, 'heartbeat-1', EPOCH + i * 301, mode='heartbeat')['action'], 'continue')
            result = sk_state.claim(self.run, 'heartbeat-1', EPOCH + 3 * 301, mode='heartbeat')
        self.assertEqual(result['action'], 'stop')
        state = sk_state.load_state(self.run)
        self.assertEqual(state['status'], 'error')
        self.assertEqual(state['error']['step'], 'watchdog_timeout')


if __name__ == '__main__':
    unittest.main()
