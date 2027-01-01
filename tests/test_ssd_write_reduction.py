import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from taskmaster import handoffs, registry, remote_context, tuan_health, watch


def _run_id(seed):
    return 'dias:codex-hook:' + hashlib.sha256(seed.encode()).hexdigest()


class SsdWriteReductionTests(unittest.TestCase):
    def test_registry_prunes_old_inactive_and_enforces_cap_preserving_active_and_overridden(self):
        now = '2026-12-31T12:00:00Z'
        old_id = _run_id('old-inactive')
        recent_id = _run_id('recent-inactive')
        override_id = _run_id('old-overridden')
        active_id = _run_id('active-now')
        prev = {
            'schema': 'taskmaster.registry/v1',
            'evaluated_at': '2026-12-31T11:59:00Z',
            'max_age_seconds': 70,
            'status': 'current',
            'sessions': [
                {'run_id': old_id, 'provider': 'codex', 'session_id': 'old-inactive', 'objective': None,
                 'provenance': 'unassigned', 'first_seen_at': '2026-10-01T00:00:00Z', 'last_seen_at': '2026-10-01T00:00:00Z',
                 'active': False, 'assignments': []},
                {'run_id': recent_id, 'provider': 'codex', 'session_id': 'recent-inactive', 'objective': None,
                 'provenance': 'unassigned', 'first_seen_at': '2026-12-25T00:00:00Z', 'last_seen_at': '2026-12-25T00:00:00Z',
                 'active': False, 'assignments': []},
                {'run_id': override_id, 'provider': 'codex', 'session_id': 'old-overridden', 'objective': 'ops/one',
                 'provenance': 'operator', 'first_seen_at': '2026-10-01T00:00:00Z', 'last_seen_at': '2026-10-01T00:00:00Z',
                 'active': False, 'assignments': [{'objective': 'ops/one', 'provenance': 'operator',
                 'registered_at': '2026-10-01T00:00:00Z', 'last_seen_at': '2026-10-01T00:00:00Z', 'ended_at': None}]},
            ],
        }
        bindings = [{'run_id': active_id, 'objective': 'ops/one', 'provenance': 'detected', 'candidates': ['ops/one']}]
        feed = [{'runId': active_id, 'resume': {'provider': 'codex', 'session_id': 'active-now'}}]
        overrides = {override_id: 'ops/one'}
        out = registry.reconcile(
            prev, bindings, feed, overrides, now, 'current', 70,
            retain_days=14, max_sessions=10,
        )
        ids = {row['run_id'] for row in out['sessions']}
        self.assertNotIn(old_id, ids)
        self.assertIn(recent_id, ids)
        self.assertIn(override_id, ids)
        self.assertIn(active_id, ids)

        # Hard cap evicts oldest remaining inactive while preserving active + overridden
        capped = registry.reconcile(
            out, bindings, feed, overrides, '2026-12-31T12:01:00Z', 'current', 70,
            max_sessions=2,
        )
        cap_ids = {row['run_id'] for row in capped['sessions']}
        self.assertEqual(cap_ids, {active_id, override_id})

    def test_project_sessions_skips_duplicate_checkpoint_write_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sid = 'live-one'
            rid = _run_id(sid)
            ctx_path = root / 'context.json'
            settings = {
                'state_dir': str(root / 'state'),
                'export': str(root / 'out' / 'export.json'),
                'interval_seconds': 30,
                'context_file': str(ctx_path),
                'rules': [{'namespace': 'ops', 'id': 'one', 'workspace': str(root / 'ws'),
                           'workspace_keys': ['a' * 64], 'project_ids': []}],
                'handoffs': [],
            }
            ctx = {
                'schema': 'taskmaster.remote-context/v1',
                'observed_at': '2026-12-31T12:00:00Z',
                'max_age_seconds': 120,
                'timezone': 'America/New_York',
                'dias_status': 'current',
                'context': {'schemaVersion': 1, 'sessions': [{'runId': rid, 'workspaceKeys': ['a' * 64],
                            'projectIds': [], 'resume': {'provider': 'codex', 'session_id': sid}}],
                            'endedSessions': []},
                'notes': {},
            }
            ctx_path.write_text(json.dumps(ctx))
            watch.project_sessions(settings, '2026-12-31T12:00:00Z')
            ckpt = root / 'state' / 'session-registry.json'
            self.assertTrue(ckpt.exists())
            st1 = ckpt.stat()

            # Second tick with same live session only advances timestamps: checkpoint inode must stay untouched
            ctx['observed_at'] = '2026-12-31T12:00:30Z'
            ctx_path.write_text(json.dumps(ctx))
            watch.project_sessions(settings, '2026-12-31T12:00:30Z')
            st2 = ckpt.stat()
            self.assertEqual((st1.st_ino, st1.st_mtime_ns), (st2.st_ino, st2.st_mtime_ns))

            # Published registry.json stays updated and compact
            pub = root / 'out' / 'registry.json'
            self.assertEqual(json.loads(pub.read_text())['evaluated_at'], '2026-12-31T12:00:30Z')
            self.assertNotIn('\n  ', pub.read_text())

    def test_handoff_ledger_skips_rewrite_when_no_new_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            note = str(root / 'ws/.claude/handoff.md')
            note_bytes = b'last_updated: 2026-12-31T11:00:00Z\nsession_summary: ok\n## What Was Done\nA\n## Current State\nB\n## Next Up\nC\n## Gotchas\nNone\n'
            ctx_path = root / 'context.json'
            settings = {
                'state_dir': str(root / 'state'),
                'export': str(root / 'out/export.json'),
                'interval_seconds': 30,
                'context_file': str(ctx_path),
                'rules': [{'namespace': 'ops', 'id': 'one', 'workspace': str(root / 'ws'),
                           'workspace_keys': ['a' * 64], 'project_ids': []}],
                'handoffs': [{'objective': 'ops/one', 'provider': 'claude', 'path': note}],
            }
            ctx = {
                'schema': 'taskmaster.remote-context/v1',
                'observed_at': '2026-12-31T12:00:00Z',
                'max_age_seconds': 120,
                'timezone': 'America/New_York',
                'dias_status': 'current',
                'context': {'schemaVersion': 1, 'sessions': [], 'endedSessions': []},
                'notes': {note: {'status': 'present', 'data': base64.b64encode(note_bytes).decode()}},
            }
            ctx_path.write_text(json.dumps(ctx))
            handoffs.publish(settings, '2026-12-31T12:00:00Z')
            ledger_path = root / 'state/handoff-ledger.json'
            st1 = ledger_path.stat()
            handoffs.publish(settings, '2026-12-31T12:00:30Z')
            st2 = ledger_path.stat()
            self.assertEqual((st1.st_ino, st1.st_mtime_ns), (st2.st_ino, st2.st_mtime_ns))

    def test_remote_context_trim_ended_and_wide_max_age(self):
        snap = {
            'schema': 'taskmaster.remote-context/v1',
            'observed_at': '2026-12-31T12:00:00Z',
            'max_age_seconds': 135,
            'timezone': 'America/New_York',
            'dias_status': 'current',
            'context': {
                'schemaVersion': 1,
                'sessions': [],
                'endedSessions': [
                    {'runId': _run_id('old'), 'observedAt': '2026-11-01T00:00:00Z'},
                    {'runId': _run_id('new'), 'observedAt': '2026-12-30T00:00:00Z'},
                ],
            },
            'notes': {},
        }
        validated = remote_context.validate(snap, '2026-12-31T12:01:00Z')
        self.assertEqual(validated['max_age_seconds'], 135)
        remote_context._trim_ended_sessions(validated, 7)
        self.assertEqual(len(validated['context']['endedSessions']), 1)
        self.assertEqual(validated['context']['endedSessions'][0]['observedAt'], '2026-12-30T00:00:00Z')

    def test_tuan_health_skips_rewrite_when_hosts_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snap_path = root / 'snap.json'
            snap = {
                'schema': 'taskmaster.remote-context/v2',
                'observed_at': '2026-12-31T12:00:00Z',
                'max_age_seconds': 45,
                'timezone': 'America/New_York',
                'dias_status': 'current',
                'context': {'schemaVersion': 1, 'sessions': [], 'endedSessions': []},
                'notes': {},
                'tuan_health': None,
            }
            snap_path.write_text(json.dumps(snap))
            settings = {'export': str(root / 'out/export.json'), 'context_file': str(snap_path)}
            v1 = tuan_health.publish(settings, '2026-12-31T12:00:00Z')
            out_path = root / 'out/tuan-health.json'
            st1 = out_path.stat()
            v2 = tuan_health.publish(settings, '2026-12-31T12:00:30Z')
            st2 = out_path.stat()
            self.assertEqual((st1.st_ino, st1.st_mtime_ns), (st2.st_ino, st2.st_mtime_ns))
            self.assertEqual(v1, v2)
