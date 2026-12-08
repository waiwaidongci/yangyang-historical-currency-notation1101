"""Wire publication, operator review and online evidence retrieval."""
from . import decisions, journal, postings, semantics, withdrawals
from .. import backup_compare


def configure(db):
    journal.setup(db)
    postings.setup(db)
    withdrawals.setup(db)
    decisions.setup(db)
    backup_compare.setup(db)


def publish(db, data):
    return journal.activate(db, data, postings.materialize)


def restore(db, data):
    return journal.activate(db, data, postings.materialize, restore=True)


ACTIONS = {
    'stage-ledger-table': journal.stage,
    'activate-ledger-table': publish,
    'restore-ledger-table': restore,
    'interpret-ledger-notation': decisions.live_search,
    'capture-ledger-reading': decisions.capture,
    'reconcile-ledger-folio': semantics.reconcile_pages,
    'show-source-rejections': journal.rejection_report,
    'publication-history': journal.history,
    'browse-publication': postings.records,
    'compare-publications': postings.difference,
    'list-search-keys': postings.key_inventory,
    'flag-evidence': withdrawals.flag,
    'clear-evidence': withdrawals.clear,
    'list-withdrawals': withdrawals.changes,
    'replay-observation': decisions.replay,
    'review-observation': decisions.review,
    'observation-timeline': decisions.timeline,
    'observation-review-queue': decisions.review_queue,
    'preview-withdrawal-impact': withdrawals.impact,
    'explain-retrieval': postings.explain_retrieval,
    'compare-backup-snapshots': backup_compare.compare_action,
    'compare-backup-snapshot': backup_compare.compare_action,
    'backup-comparison-history': backup_compare.history_action,
    'backup-comparison-list': backup_compare.history_action,
    'switch-backup-comparison': backup_compare.switch_action,
    'activate-backup-comparison': backup_compare.switch_action,
}

REPLAY_ACTIONS = set()
