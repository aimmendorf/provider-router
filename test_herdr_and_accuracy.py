import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import usage_telemetry as ut
from provider_router import pollers, teammates

CODEX = 'openai-codex'


class Accuracy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = ut.open_db(self.root / 'test.db')
        self.addCleanup(self.db.close)

    def test_prefer_windowsapps_over_path(self):
        exe = self.root / 'Microsoft/WindowsApps/hermes.exe'
        exe.parent.mkdir(parents=True)
        exe.touch()
        with patch.object(pollers.shutil, 'which', return_value='stale.EXE'):
            self.assertEqual(pollers.resolve_exe('hermes', [str(exe)]), 'stale.EXE')
            self.assertEqual(pollers.resolve_exe('hermes', [str(exe)], prefer_fallbacks=True), str(exe))
            self.assertEqual(pollers.resolve_exe('hermes', [], prefer_fallbacks=True), 'stale.EXE')

    @patch.dict(os.environ, PYTHONHOME='host', PYTHONPATH='imports', KEEP='ok', clear=True)
    def test_cli_environment(self):
        with patch.object(pollers.subprocess, 'run') as run:
            pollers.run_cli_json(['hermes'])
        self.assertEqual(run.call_args.kwargs.get('env'), {'KEEP': 'ok'})
        self.assertEqual(os.environ['PYTHONHOME'], 'host')

    def test_agy_timeout(self):
        with patch.object(pollers, 'run_cli_json', return_value=(-2, '', 'timeout')) as cli:
            pollers.poll_agy('agy', ut.utc_now())
        cli.assert_called_once_with(['agy', 'usage', '--json'], timeout_s=30)

    def _failed_poll(self, provider, pools, windows, failure):
        now = ut.utc_now()
        reset = ut.iso_utc(now + timedelta(hours=2))
        buckets = [dict(window=w, remaining_pct=65, reset_utc=reset) for w in windows]
        rows = [dict(provider=provider, pool=p, buckets=buckets) for p in pools]
        ut.record_live_observations(self.db, rows, {}, now - timedelta(minutes=1))
        self.db.commit()
        missing = self.root / 'missing'
        with (patch.object(pollers, 'run_cli_json', return_value=failure),
              patch('provider_router.snapshot.refresh_openrouter_free_catalog'),
              patch('provider_router.snapshot.read_local_endpoints', return_value=[]),
              patch('provider_router.snapshot.read_bifrost_gateway', return_value=None)):
            snap = ut.collect_snapshot(db_path=self.root / 'test.db', data_dir=self.root, history_db=missing,
                codex_dir=missing, hermes_dbs=[], teammates_db=missing, freepool_dir=missing, herdr_dir=missing,
                local_hosts_config=missing, providers_filter=[provider], agy_exe='agy', hermes_exe='hermes',
                no_network=False)
        self.assertCountEqual([p['pool'] for p in snap['paid']], pools)
        bridge = ut.build_bridge_snapshot(snap)['paid']
        for row in snap['paid']:
            self.assertIsNone(row['error'])
            self.assertIn(failure[2], row['note'])
            entry = bridge[row['pool']]
            self.assertEqual((entry['source'], entry['error']), ('cached', None))
            self.assertEqual({w: b['remaining_pct'] for w, b in entry['buckets'].items()}, dict.fromkeys(windows, 65))
        counts = [self.db.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
                  for t in ('poll_snapshots', 'coupling_samples', 'token_cal_samples')]
        self.assertEqual(counts, [len(pools) * len(windows), 0, 0])

    def test_agy_cached_after_timeout(self):
        self._failed_poll('agy', ['agy:Gemini Models', 'agy:Claude and GPT models'], ['weekly', '5h'],
                          (-2, '', 'timed out after 30s'))

    def test_google_cached_after_cli_failure(self):
        self._failed_poll('google', ['google-ai-ultra'], ['monthly'], (1, '', 'bootstrap failed'))

    @patch.dict(os.environ)
    def test_paid_cache_and_filters(self):
        key = 'PROVIDER_ROUTER_DISABLED_PROVIDERS'
        os.environ.pop(key, None)
        cfg = self.root / 'hosts.json'
        cfg.write_text(json.dumps(dict(disabled_providers=['Anthropic'], archived_freepool=['Groq'])))
        missing = self.root / 'missing'
        kwargs = dict(db_path=self.root / 'test.db', data_dir=self.root, local_hosts_config=cfg,
                      history_db=missing, freepool_dir=missing, teammates_db=missing, hermes_dbs=[], codex_dir=missing)
        now = ut.utc_now()
        for provider, pool, hours in [('codex', CODEX, 2), ('agy', 'agy:Gemini Models', 1),
                                      ('agy', 'agy:expired', -1), ('anthropic', 'anthropic', 1)]:
            bucket = dict(window='weekly', remaining_pct=50, reset_utc=ut.iso_utc(now + timedelta(hours=hours)))
            pe = dict(pool=pool, provider=provider, plan='Prolite' if pool == CODEX else '', buckets=[bucket])
            ut.record_live_observations(self.db, [pe], {}, now)
        self.db.commit()
        snap = ut.collect_snapshot(**kwargs, no_network=True)
        self.assertEqual([p['pool'] for p in snap['paid']], ['agy:Gemini Models', CODEX])
        self.assertTrue(all(p['source'] == 'cached' for p in snap['paid']))
        self.assertEqual(snap['paid'][1]['title'], 'Codex (Prolite)')
        self.assertEqual(snap['paid'][1]['plan'], 'prolite')
        self.assertTrue(next(p for p in snap['free'] if p['id'] == 'groq')['archived'])
        self.assertFalse((self.root / 'latest-snapshot.json').exists())
        os.environ[key] = 'agy, codex'
        self.assertEqual([p['provider'] for p in ut.collect_snapshot(**kwargs, no_network=True)['paid']], ['anthropic'])
        self.assertEqual(len(ut.collect_snapshot(**kwargs, no_network=True, disabled_providers=[])['paid']), 3)
        kwargs.update(providers_filter=['codex'], write_latest_snapshot=False)
        fallback = dict(pool=CODEX, provider='codex', title='Codex', source='unavailable', buckets=[], error=None, note=None)
        with patch('provider_router.snapshot.poll_hermes_provider', return_value=dict(pools=[fallback])) as poll, \
             patch('provider_router.snapshot.refresh_openrouter_free_catalog'), \
             patch('provider_router.snapshot.read_local_endpoints', return_value=[]):
            pe = ut.collect_snapshot(**kwargs)['paid'][0]
            self.assertEqual((pe['source'], pe['plan']), ('cached', 'prolite'))
            self.db.execute('INSERT INTO provider_cooldowns(provider,retry_after_utc,note) VALUES (?,?,?)',
                            ('codex', ut.iso_utc(now + timedelta(hours=1)), 'test'))
            self.db.commit()
            pe = ut.collect_snapshot(**kwargs)['paid'][0]
            self.assertEqual((pe['source'], pe['plan']), ('cooldown', 'prolite'))
            poll.assert_called_once()

    def test_ledger_aliases_and_eval_depth(self):
        runs = [dict(dict.fromkeys(teammates._RUN_FIELDS), provider=p, model='x', status='succeeded')
                for p in ('agy-acp', 'agy', 'local-llama-swap', 'groq-free', 'unknown-free')]
        card = self.root / 'scorecard.json'
        stamp = ut.iso_utc(ut.utc_now())
        card.write_text(json.dumps({'groq-free/x': dict(tier='A', capability_pct=75, utc=stamp,
                                                        classes={'a': dict(total=2), 'b': dict(total='4')})}))
        rows = ut.build_model_performance(self.root / 'missing', self.root, {}, run_rows=runs, scorecard_file=card)
        by = {r['provider']: r for r in rows}
        self.assertEqual(set(by), {'agy', 'local-main', 'groq', 'unknown-free'})
        self.assertEqual(by['agy']['work']['accepted'], 2)
        self.assertIsNone(by['agy']['eval_quick'])
        self.assertEqual(by['groq']['tier'], 'free')
        self.assertEqual([by['groq'][k] for k in ('eval_cases', 'eval_quick', 'eval_utc')], [6, True, stamp])

    def test_migration(self):
        for table in ('token_cal_samples', 'coupling_samples'):
            self.db.execute(f'ALTER TABLE {table} DROP COLUMN plan_tag')
        self.db.commit()
        migrated = ut.open_db(self.root / 'test.db')
        self.addCleanup(migrated.close)
        for table in ('token_cal_samples', 'coupling_samples'):
            cols = {r[1]: r[2:5] for r in migrated.execute(f'PRAGMA table_info({table})')}
            self.assertEqual(cols['plan_tag'], ('TEXT', 1, "''"))

    def test_configured_bridge(self):
        run = self.root / '.hq/runs/a'
        run.mkdir(parents=True)
        (run / 'status.json').write_text('{"phase":"building"}')
        config = self.root / 'hosts.json'
        config.write_text(json.dumps({'herdr_dir': '  $TEST_HERDR_ROOT  '}))
        with patch.dict('os.environ', PROVIDER_ROUTER_HERDR_DIR='   ', TEST_HERDR_ROOT=str(self.root)):
            snap = ut.collect_snapshot(db_path=self.root / 'snap.db', local_hosts_config=config,
                data_dir=self.root, teammates_db=self.root / 'missing', hermes_dbs=[], no_network=True,
                history_db=self.root / 'missing', codex_dir=self.root / 'missing', freepool_dir=self.root / 'missing')
        self.assertEqual(snap['herdr']['active_runs'][0]['phase'], 'building')
        self.assertEqual(ut.build_bridge_snapshot(snap)['herdr'], dict(available=True, active=1,
                         verified=0, open=0, total=1, active_projects=['unknown']))

    def test_weekly_only(self):
        pool = dict(pool=CODEX, plan='prolite', buckets=[dict(window='weekly', remaining_pct=50)])
        for window in ('5h', 'weekly'):
            self.db.execute('''INSERT INTO token_cal_samples
                (source_key, ts_utc, pool, model_hint, window, delta_pct, input_tokens,
                 output_tokens, cache_read_tokens, reasoning_tokens, total_tokens, source)
                VALUES (?, '', ?, ?, ?, 1, 10, 10, 0, 0, 20, 'test')''', (window, CODEX, window, window))
        result = ut.compute_token_calibrations(self.db, [pool], {CODEX: dict(ratio_5h_to_wk=4)})
        self.assertEqual([list(r['windows']) for r in result[CODEX]], [['weekly']])

    def test_title(self):
        row = dict(pool=CODEX, pool_title='Codex (Prolite)', model='codex-session', weekly_norm={'cap_wk_tot': 1})
        self.assertEqual(ut.build_subscription_rollups([row])[0]['title'], 'Codex (Prolite) (1 bill)')

    def test_live_plans(self):
        now = ut.utc_now()
        for i, plan in enumerate(('Plus', 'Plus', ' Prolite ', ' Prolite ')):
            buckets = [dict(window=w, remaining_pct=95-i, reset_utc='same') for w in ('5h', 'weekly')]
            pool = dict(pool=CODEX, provider='codex', plan=plan, buckets=buckets)
            totals = {(CODEX, plan.strip()): dict(input_tokens=100*i, total_tokens=100*i)}
            ut.record_live_observations(self.db, [pool], totals, now + timedelta(seconds=i))
        self.assertEqual(ut.compute_coupling_stats(self.db)[CODEX]['samples_n'], 2)
        self.assertEqual(ut.compute_coupling_stats(self.db, {CODEX: 'prolite'})[CODEX]['samples_n'], 1)
        self.assertEqual(ut.compute_coupling_stats(self.db, {CODEX: 'other'})[CODEX]['samples_n'], 2)
        rows = ut.compute_token_calibrations(self.db, [pool], {})[CODEX]
        self.assertEqual([r['model'] for r in rows], ['Prolite'])

    def test_rollouts(self):
        folder = self.root / '.codex/sessions'
        folder.mkdir(parents=True)
        lines = []
        for i in (1, 2):
            rl = dict(plan_type=' Prolite ', primary=dict(window_minutes=10080, used_percent=i))
            payload = dict(type='token_count', rate_limits=rl, info=dict(total_token_usage=dict(input_tokens=i*50)))
            lines.append(json.dumps(dict(payload=payload)))
        (folder / 'rollout-a.jsonl').write_text('\n'.join(lines))
        dirs = [self.root / 'missing', *ut.herdr_rollout_dirs(self.root)]
        ut.seed_from_codex_rollouts(self.db, dirs)
        self.assertEqual(self.db.execute('SELECT plan_tag, window FROM token_cal_samples').fetchall(),
                         [('prolite', 'weekly')])
        result = ut.poll_hermes_provider(None, 'codex', CODEX, CODEX, 'Codex', ut.utc_now(), dirs)
        self.assertEqual(result['pools'][0]['plan'], 'prolite')

    def test_paid(self):
        row = dict(provider=CODEX, requested_route=None, model='gpt-6.3-astra', status='completed',
                   usage_source='final', usage_issue=None, tokens_total=15, tokens_input=10, tokens_output=5,
                   tokens_cache_read=0, tokens_cache_write=0, tokens_reasoning=0)
        google = dict(row, provider=None, requested_route='google-ai-ultra', model='gemini-4-neon')
        reroute = dict(row, provider='bifrost-free', requested_route=CODEX)
        self.assertEqual(teammates._paid_teammate_totals([reroute]), {})
        totals = teammates._paid_teammate_totals([row, google, dict(row, usage_issue='bad'), dict(row, status='running')])
        self.assertEqual({p: t['total_tokens'] for (p, _), t in totals.items()}, {CODEX: 15, 'google-ai-ultra': 15})

    def test_review_requires_readable_order(self):
        run = self.root / '.hq/runs/a'
        run.mkdir(parents=True)
        (run / 'status.json').write_text('{"phase":"reviewing"}')
        for name, count in [('builder', 10), ('review', 20)]:
            worker = dict(thread=str(uuid4()), usage=dict(input_tokens=count, output_tokens=1))
            (run / f'{name}.json').write_text(json.dumps(worker))
        for order, expected in [(None, 11), ('{', 11), ('{"reviewer":"claude"}', 11), ('{"reviewer":"codex"}', 32)]:
            with self.subTest(order=order):
                if order is not None:
                    (run / 'order.json').write_text(order)
                totals = ut.read_herdr_state(self.root)[1]
                self.assertEqual(totals[CODEX, 'codex-herdr']['total_tokens'], expected)
        (run / 'order.json').unlink()
        self.assertEqual(ut.read_herdr_state(self.root)[1][CODEX, 'codex-herdr']['total_tokens'], 11)

    def test_recent_by_mtime_before_limit(self):
        for i in range(13):
            status = self.root / f'.hq/runs/{i:02}/status.json'
            status.parent.mkdir(parents=True)
            status.write_text('{"phase":"building"}')
            os.utime(status, (1700000000, 1700000000 - i // 2))
        recent = ut.read_herdr_state(self.root)[0]['recent_runs']
        self.assertEqual([r['run_id'] for r in recent], [f'{i ^ 1:02}' for i in range(12)])

    def test_herdr(self):
        worker = dict(thread=str(uuid4()), usage=dict(input_tokens=100, cached_input_tokens=70,
                      output_tokens=5, reasoning_output_tokens=3), notes='PRIVATE')
        for name, phase in [('a', 'building'), ('b', 'awaiting_hq'), ('c.tmp', 'open')]:
            run = self.root / '.hq/runs' / name
            run.mkdir(parents=True)
            for file, data in {'status': dict(phase=phase, error='C:/PRIVATE', findings=['PRIVATE']),
                               'baseline': dict(mode='git', source='C:/PRIVATE/repo'), 'builder': worker,
                               'review': dict(worker, thread=str(uuid4())), 'order': dict(correction=dict(reviewer='claude'))}.items():
                (run / f'{file}.json').write_text(json.dumps(data))
        summary, totals = ut.read_herdr_state(self.root)
        self.assertNotIn('PRIVATE', json.dumps(summary))
        self.assertEqual(summary['totals'], dict(total=2, active=1, verified=1, open=0))
        self.assertEqual(summary['recent_runs'][0]['display_status'], 'verified')
        self.assertEqual(summary['active_projects'], ['repo'])
        counts = totals[CODEX, 'codex-herdr']
        self.assertEqual((counts['input_tokens'], counts['total_tokens'], counts['reasoning_tokens']), (30, 105, 3))
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('reopened')):
            self.assertEqual(ut.read_herdr_state(self.root), (summary, totals))
        status = self.root / '.hq/runs/a/status.json'
        status.write_text('{')
        self.assertEqual(ut.read_herdr_state(self.root)[0], summary)
        status.write_text('{"phase":"open"}')
        self.assertEqual(ut.read_herdr_state(self.root)[0]['totals']['open'], 1)
