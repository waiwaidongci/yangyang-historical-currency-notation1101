"""Tests for the backup content comparison entry point.

Covers the ticket contract: one unique unchanged/changed verdict per pair of
checks, the first affected publication record or staging draft, queryable
history, the 12-ledger/1-second budget, idempotent retries, atomic current
switching with old-version retention, and the system-adjudicated content
policy between the archive and audit groups.
"""
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service import backup_compare, snapshot
from service.application import Application
from service.domain import workflow
from service.errors import ServiceError


def ledger_entry(index, ratio='12', ledger_name=None):
    return {
        'id': f'ledger-{index:02d}',
        'region': 'River East',
        'ledger': ledger_name or f'Old Quay {index:02d}',
        'base_unit': 'minim',
        'start_year': 1860,
        'end_year': 1885,
        'denominations': {'c': ratio, 'm': '1', 'g': '144'},
        'authority': f'Old Quay register folio {index}',
    }


class BackupComparisonTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.live = self.root / 'live.sqlite3'
        self.app = Application(self.live, workflow.configure, workflow.ACTIONS)

    def cli(self, *command, timeout=20):
        return subprocess.run(
            [sys.executable, '-m', 'service', '--db', str(self.live), *map(str, command)],
            check=False, capture_output=True, text=True, timeout=timeout)

    def build_batch(self, count=12, packet='batch-12'):
        entries = [ledger_entry(i) for i in range(1, count + 1)]
        staged, _ = self.app.dispatch('stage-ledger-table',
                                      {'packet': packet, 'source': 'twelve ledger batch', 'entries': entries})
        self.assertEqual(staged['accepted'], count)
        released, _ = self.app.dispatch('activate-ledger-table',
                                        {'packet': packet, 'expected_version': 0})
        self.assertEqual(released['record_count'], count)
        return entries, released['version']

    def snap(self, name):
        target = self.root / name
        snapshot.create(self.live, target)
        return target

    def correct_records(self, corrections, packet='corrections'):
        """Stage and publish a packet that updates the given {index: ratio}."""
        entries = [ledger_entry(index, ratio=ratio) for index, ratio in corrections.items()]
        self.app.dispatch('stage-ledger-table', {'packet': packet, 'source': 'corrected ratios',
                                                 'entries': entries})
        current = workflow_module_current_version(self.app)
        return self.app.dispatch('activate-ledger-table',
                                 {'packet': packet, 'expected_version': current})

    # -- verdict semantics -------------------------------------------------

    def test_identical_checks_return_one_unique_unchanged_conclusion(self):
        self.build_batch()
        first = self.snap('a.db')
        again = self.snap('a-copy.db')  # a fresh backup of the same committed batch
        report = backup_compare.compare_files(first, again)
        self.assertEqual(report['verdict'], 'unchanged')
        self.assertEqual(report['conclusion'], 'unchanged')
        self.assertEqual(report['verdict_text'], '未变')
        self.assertTrue(report['unchanged'])
        self.assertFalse(report['changed'])
        self.assertIsNone(report['first_affected'])
        self.assertEqual(report['differences'], [])
        # Both checks are validated standalone files with full digests.
        self.assertEqual(len(report['left']['sha256']), 64)
        self.assertEqual(len(report['right']['sha256']), 64)

    def test_published_change_names_first_affected_publication_record(self):
        self.build_batch()
        before = self.snap('before.db')
        self.correct_records({7: '9'}, packet='fix-seven')
        after = self.snap('after.db')

        report = backup_compare.compare_files(before, after, 'published')
        self.assertEqual(report['verdict'], 'changed')
        self.assertEqual(report['verdict_text'], '已变')
        target = report['first_affected']
        self.assertEqual(target['kind'], 'published_record')
        self.assertEqual(target['kind_label'], '发布记录')
        self.assertEqual(target['id'], 'ledger-07')
        self.assertEqual(target['record'], 'ledger-07')
        self.assertEqual(target['operation'], 'updated')
        self.assertEqual([c['record'] for c in report['published_changes']], ['ledger-07'])

    def test_first_affected_follows_deterministic_record_order(self):
        self.build_batch()
        before = self.snap('before.db')
        self.correct_records({9: '8', 2: '9'}, packet='fix-two-nine')
        after = self.snap('after.db')

        report = backup_compare.compare_files(before, after)
        self.assertEqual(report['verdict'], 'changed')
        self.assertEqual(report['first_affected']['id'], 'ledger-02')
        self.assertEqual([c['record'] for c in report['published_changes']],
                         ['ledger-02', 'ledger-09'])
        self.assertEqual(report['first_changed_id'], 'ledger-02')
        self.assertEqual(report['first_changed_kind'], 'published_record')

    def test_draft_only_change_is_policy_dispute_settled_by_system(self):
        self.build_batch()
        before = self.snap('before.db')
        # Archive-room movement: a new staging draft that is never activated.
        self.app.dispatch('stage-ledger-table',
                          {'packet': 'draft-thirteen', 'source': 'unpublished transcription',
                           'entries': [ledger_entry(13)]})
        after = self.snap('after.db')

        # System default ruling follows the audit group: unactivated drafts do
        # not trigger a change, but the draft movement stays visible.
        default = backup_compare.compare_files(before, after)
        self.assertEqual(default['scope'], 'published')
        self.assertEqual(default['policy'], 'system-effective-v1')
        self.assertEqual(default['verdict'], 'unchanged')
        self.assertIsNone(default['first_affected'])
        self.assertEqual([(c['packet'], c['record'], c['operation'])
                          for c in default['staging_changes']],
                         [('draft-thirteen', 'ledger-13', 'added')])
        self.assertIn('audit', json.dumps(default['content_policy'], ensure_ascii=False))

        # The archive ruling is available as an explicit scope: draft movement
        # now flips the verdict and names the staging draft first.
        inclusive = backup_compare.compare_files(before, after, 'all')
        self.assertEqual(inclusive['verdict'], 'changed')
        target = inclusive['first_affected']
        self.assertEqual(target['kind'], 'staging_draft')
        self.assertEqual(target['kind_label'], '暂存稿')
        self.assertEqual(target['packet'], 'draft-thirteen')
        self.assertEqual(target['record'], 'ledger-13')
        self.assertEqual(target['position'], 1)

        staging_only = backup_compare.compare_files(before, after, 'staging')
        self.assertEqual(staging_only['verdict'], 'changed')
        self.assertEqual(staging_only['first_affected']['kind'], 'staging_draft')

        # Boolean convenience inputs on the action entry point.
        data = {'left': str(before), 'right': str(after)}
        archived, _ = self.app.dispatch(
            'compare-backup-snapshots', {**data, 'include_drafts': True, 'batch': 'policy-all'})
        self.assertEqual(archived['verdict'], 'changed')
        audited, _ = self.app.dispatch(
            'compare-backup-snapshots', {**data, 'include_drafts': False, 'batch': 'policy-pub'})
        self.assertEqual(audited['verdict'], 'unchanged')

    # -- performance ------------------------------------------------------

    def test_twelve_ledgers_two_comparisons_return_within_one_second(self):
        self.build_batch()
        before = self.snap('perf-before.db')
        self.correct_records({12: '7'}, packet='fix-twelve')
        after = self.snap('perf-after.db')

        started = time.perf_counter()
        first = backup_compare.compare_files(before, after)
        second = backup_compare.compare_files(before, after)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 1.0, f'two comparisons took {elapsed:.3f}s')
        self.assertEqual(first['verdict'], second['verdict'], 'changed')
        self.assertEqual(first['first_affected']['id'], 'ledger-12')

    # -- persistence, idempotency and history -----------------------------

    def test_same_comparison_retry_adds_no_record_and_history_is_queryable(self):
        self.build_batch()
        before = self.snap('hist-before.db')
        self.correct_records({3: '9'}, packet='fix-three')
        after = self.snap('hist-after.db')
        data = {'left': str(before), 'right': str(after), 'scope': 'published',
                'batch': 'history-batch'}

        first, envelope_replayed = self.app.dispatch('compare-backup-snapshots', data)
        self.assertFalse(envelope_replayed)
        self.assertTrue(first['created'])
        self.assertEqual(first['verdict'], 'changed')
        key = first['comparison_id']

        with self.app.storage.connection() as db:
            count_after_first = db.execute(
                'SELECT count(*) AS c FROM backup_comparison').fetchone()['c']
        self.assertEqual(count_after_first, 1)

        second, _ = self.app.dispatch('compare-backup-snapshots', data)
        self.assertFalse(second['created'])
        self.assertTrue(second['replayed'])
        self.assertEqual(second['comparison_id'], key)
        self.assertEqual(second['verdict'], 'changed')
        with self.app.storage.connection() as db:
            count_after_retry = db.execute(
                'SELECT count(*) AS c FROM backup_comparison').fetchone()['c']
        self.assertEqual(count_after_retry, 1)

        # A second, distinct conclusion is retained alongside the first.
        same_file, _ = self.app.dispatch('compare-backup-snapshots',
                                         {**data, 'right': str(before), 'batch': 'history-batch'})
        self.assertTrue(same_file['created'])
        self.assertEqual(same_file['verdict'], 'unchanged')

        page, _ = self.app.dispatch('backup-comparison-history',
                                    {'batch': 'history-batch', 'limit': 20})
        self.assertEqual([item['verdict'] for item in page['comparisons']],
                         ['changed', 'unchanged'])  # ascending sequence order
        self.assertIsNone(page['next_after'])

        old, _ = self.app.dispatch('backup-comparison-history', {'id': key})
        self.assertEqual(old['verdict'], 'changed')
        self.assertEqual(old['conclusion']['first_affected']['id'], 'ledger-03')

        # Old conclusions survive reopening the database.
        reopened = Application(self.live, workflow.configure, workflow.ACTIONS)
        reopened_page, _ = reopened.dispatch('backup-comparison-history',
                                             {'batch': 'history-batch'})
        self.assertEqual(len(reopened_page['comparisons']), 2)
        reopened_one, _ = reopened.dispatch('backup-comparison-history', {'id': key})
        self.assertEqual(reopened_one['conclusion']['verdict_text'], '已变')

    def test_cli_retry_is_idempotent_and_history_returns_old_verdicts(self):
        self.build_batch()
        before = self.snap('cli-before.db')
        self.correct_records({1: '9'}, packet='fix-one')
        after = self.snap('cli-after.db')

        first = self.cli('compare-snapshots', before, after, '--scope', 'published',
                         '--comparison-id', 'cli-retry-key')
        self.assertEqual(first.returncode, 0, first.stderr)
        first_payload = json.loads(first.stdout)
        self.assertTrue(first_payload['created'])
        self.assertEqual(first_payload['first_affected']['id'], 'ledger-01')

        retry = self.cli('compare-snapshots', before, after, '--scope', 'published',
                         '--comparison-id', 'cli-retry-key')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        retry_payload = json.loads(retry.stdout)
        self.assertFalse(retry_payload['created'])
        self.assertTrue(retry_payload['replayed'])

        history = self.cli('backup-comparisons', '--id', 'cli-retry-key')
        self.assertEqual(history.returncode, 0, history.stderr)
        stored = json.loads(history.stdout)
        self.assertEqual(stored['verdict'], 'changed')
        self.assertEqual(stored['conclusion']['first_affected']['id'], 'ledger-01')

        listing = self.cli('backup-comparisons', '--limit', '100')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        keys = [item['comparison_key'] for item in json.loads(listing.stdout)['comparisons']]
        self.assertEqual(keys.count('cli-retry-key'), 1)

    def test_explicit_identifier_bound_to_different_checks_conflicts(self):
        self.build_batch()
        a = self.snap('conflict-a.db')
        b = self.snap('conflict-b.db')
        c = self.snap('conflict-c.db')
        self.correct_records({2: '9'}, packet='fix-two')
        c = self.snap('conflict-c2.db')
        data = {'left': str(a), 'right': str(b), 'comparison_id': 'shared-key'}
        first, _ = self.app.dispatch('compare-backup-snapshots', data)
        self.assertTrue(first['created'])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('compare-backup-snapshots', {**data, 'right': str(c)})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, 'comparison_reused')
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) AS c FROM backup_comparison WHERE comparison_key='shared-key'").fetchone()['c'], 1)

    # -- current pointer and switching -----------------------------------

    def test_switch_failure_keeps_the_previous_current_version(self):
        self.build_batch()
        a = self.snap('sw-a.db')
        same = self.snap('sw-a-copy.db')
        self.correct_records({4: '9'}, packet='fix-four')
        b = self.snap('sw-b.db')

        c1, _ = self.app.dispatch('compare-backup-snapshots',
                                  {'left': str(a), 'right': str(same), 'batch': 'switch-batch'})
        c2, _ = self.app.dispatch('compare-backup-snapshots',
                                  {'left': str(a), 'right': str(b), 'batch': 'switch-batch'})
        self.assertEqual(c1['verdict'], 'unchanged')
        self.assertEqual(c2['verdict'], 'changed')
        current, _ = self.app.dispatch('backup-comparison-history',
                                       {'batch': 'switch-batch', 'current': True})
        self.assertEqual(current['current']['comparison_id'], c2['comparison_id'])

        # Switching to an unknown conclusion is rejected and leaves the old one.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('switch-backup-comparison',
                              {'batch': 'switch-batch', 'comparison_id': 'missing-conclusion'})
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.code, 'comparison_unknown')
        current, _ = self.app.dispatch('backup-comparison-history',
                                       {'batch': 'switch-batch', 'current': True})
        self.assertEqual(current['current']['comparison_id'], c2['comparison_id'])

        # An explicit successful switch moves the pointer to the old verdict.
        switched, _ = self.app.dispatch('switch-backup-comparison',
                                        {'batch': 'switch-batch',
                                         'comparison_id': c1['comparison_id']})
        self.assertTrue(switched['switched'])
        current, _ = self.app.dispatch('backup-comparison-history',
                                       {'batch': 'switch-batch', 'current': True})
        self.assertEqual(current['current']['comparison_id'], c1['comparison_id'])
        self.assertEqual(current['current']['conclusion']['verdict'], 'unchanged')

    def test_record_and_pointer_switch_commit_or_rollback_together(self):
        self.build_batch()
        a = self.snap('tx-a.db')
        self.correct_records({5: '9'}, packet='fix-five')
        b = self.snap('tx-b.db')
        report = backup_compare.compare_files(a, b)

        # Force the pointer upsert to fail mid-transaction; the whole record
        # insert must roll back so no half-published comparison remains.
        with self.assertRaises(sqlite3.OperationalError):
            with self.app.storage.connection() as db:
                with self.app.storage.transaction(db):
                    db.execute('DROP TABLE backup_comparison_current')
                    backup_compare.persist_report(db, report, batch='rollback-batch', switch=True)

        key = backup_compare.comparison_key_for(report)
        with self.app.storage.connection() as db:
            self.assertIsNone(db.execute(
                'SELECT 1 FROM backup_comparison WHERE comparison_key=?', (key,)).fetchone())
            # The pointer table was restored by the transaction rollback.
            self.assertIsNotNone(db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' "
                "AND name='backup_comparison_current'").fetchone())

    def test_cli_switch_failure_reports_structured_error_and_keeps_current(self):
        self.build_batch()
        a = self.snap('cli-sw-a.db')
        b = self.snap('cli-sw-b.db')
        recorded = self.cli('compare-snapshots', a, b, '--comparison-id', 'cli-current-key')
        self.assertEqual(recorded.returncode, 0, recorded.stderr)

        failed = self.cli('switch-comparison', 'never-stored-key')
        self.assertEqual(failed.returncode, 2)
        error = json.loads(failed.stderr)['error']
        self.assertEqual(error['code'], 'comparison_unknown')

        current = self.cli('backup-comparisons', '--current')
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertEqual(json.loads(current.stdout)['current']['comparison_id'], 'cli-current-key')

        ok = self.cli('switch-comparison', 'cli-current-key')
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue(json.loads(ok.stdout)['switched'])

    # -- existing backup entry integration --------------------------------

    def test_inspect_snapshot_gains_against_comparison(self):
        self.build_batch()
        a = self.snap('inspect-a.db')
        self.correct_records({6: '9'}, packet='fix-six')
        b = self.snap('inspect-b.db')

        checked = self.cli('inspect-snapshot', a, '--against', b, '--scope', 'published')
        self.assertEqual(checked.returncode, 0, checked.stderr)
        payload = json.loads(checked.stdout)
        self.assertEqual(payload['verdict'], 'changed')
        self.assertEqual(payload['first_affected']['id'], 'ledger-06')
        self.assertEqual(payload['left']['sha256'] and len(payload['left']['sha256']), 64)

        # The plain verification entry keeps its original report contract.
        plain = self.cli('inspect-snapshot', a)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        report = json.loads(plain.stdout)
        self.assertTrue(report['valid'])
        self.assertEqual(report['name'], a.name)

        missing = self.cli('inspect-snapshot', a, '--against', self.root / 'missing.db')
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(json.loads(missing.stderr)['error']['code'], 'snapshot_unavailable')

    def test_comparison_works_on_databases_without_domain_tables(self):
        # The backup entry also serves arbitrary SQLite databases (e.g. the
        # escaped-table fixture from test_maintenance).
        odd_db = self.root / 'odd.db'
        Application(odd_db, lambda db: db.execute('CREATE TABLE IF NOT EXISTS "odd""name"(k)'), {})
        first = self.root / 'odd-a.db'
        second = self.root / 'odd-b.db'
        snapshot.create(odd_db, first)
        snapshot.create(odd_db, second)
        report = backup_compare.compare_files(first, second)
        self.assertEqual(report['verdict'], 'unchanged')
        # The Application registry tables plus the escaped odd-name table.
        self.assertEqual(report['left']['table_count'], 3)
        # The snapshot_report re-export is the same engine entry.
        from service.snapshot_report import compare_snapshots
        self.assertEqual(compare_snapshots(first, second)['verdict'], 'unchanged')

    def test_alias_subcommand_and_option_names_are_accepted(self):
        self.build_batch()
        a = self.snap('alias-a.db')
        b = self.snap('alias-b.db')
        result = self.cli('backup-compare', a, b, '--scope', 'all')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(json.loads(result.stdout)['verdict'], ('unchanged', 'changed'))
        against = self.cli('inspect-snapshot', a, '--compare', b)
        self.assertEqual(against.returncode, 0, against.stderr)
        history = self.cli('comparison-history', '--limit', '5')
        self.assertEqual(history.returncode, 0, history.stderr)


def workflow_module_current_version(app):
    from service.domain import journal
    with app.storage.connection() as db:
        return journal.current(db)


if __name__ == '__main__':
    unittest.main()
