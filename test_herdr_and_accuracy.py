import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import usage_telemetry as ut
from provider_router import teammates

CODEX = 'openai-codex'


class Accuracy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = ut.open_db(self.root / 'test.db')
        self.addCleanup(self.db.close)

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
