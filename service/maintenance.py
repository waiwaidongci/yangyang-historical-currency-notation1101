"""Register and execute backup commands without opening the live service."""
import argparse
import sqlite3

from . import backup_compare
from .errors import ServiceError
from .snapshot import create
from .snapshot_report import inspect
from .storage import Storage

# Canonical command names plus accepted aliases for the new comparison entry.
COMMAND_ALIASES = {
    'compare-snapshot': 'compare-snapshots',
    'compare-backups': 'compare-snapshots',
    'compare-backup': 'compare-snapshots',
    'backup-compare': 'compare-snapshots',
    'diff-snapshot': 'compare-snapshots',
    'diff-snapshots': 'compare-snapshots',
    'comparison-history': 'backup-comparisons',
    'list-backup-comparisons': 'backup-comparisons',
    'activate-comparison': 'switch-comparison',
}
HANDLED_COMMANDS = {
    'snapshot', 'inspect-snapshot', 'compare-snapshots',
    'backup-comparisons', 'switch-comparison', *COMMAND_ALIASES,
}


def digest_arg(value):
    normalized = value.lower()
    if len(normalized) != 64 or any(character not in '0123456789abcdef' for character in normalized):
        raise argparse.ArgumentTypeError('Use a full 64-character SHA-256 digest')
    return normalized


def register(commands):
    backup = commands.add_parser('snapshot', help='Write a consistent SQLite backup to a new file')
    backup.add_argument('target', help='New snapshot file within an existing directory')
    verify = commands.add_parser('inspect-snapshot', help='Verify a backup and report table row counts')
    verify.add_argument('file', help='Path to a standalone snapshot')
    verify.add_argument('--sha256', type=digest_arg, help='Expected SHA-256')
    verify.add_argument('--against', '--compare', '--compare-with', '--baseline', '--reference',
                        dest='against', help='Compare this check against another snapshot and return the verdict')
    verify.add_argument('--scope', choices=backup_compare.SCOPES, default=backup_compare.DEFAULT_SCOPE,
                        help='Content policy for --against (default: published)')

    compare = commands.add_parser(
        'compare-snapshots',
        aliases=['compare-snapshot', 'compare-backups', 'compare-backup',
                 'backup-compare', 'diff-snapshot', 'diff-snapshots'],
        help='Compare the ledger content of two backup snapshots and record one unchanged/changed verdict')
    compare.add_argument('left', help='First snapshot (the earlier check)')
    compare.add_argument('right', help='Second snapshot (the later check)')
    compare.add_argument('--scope', choices=backup_compare.SCOPES, default=backup_compare.DEFAULT_SCOPE,
                         help='Content policy: published (default), staging, or all')
    compare.add_argument('--batch', default='default', help='Batch identifier for the current-conclusion pointer')
    compare.add_argument('--comparison-id', help='Operator-supplied idempotency key for this comparison')
    compare.add_argument('--no-switch', dest='switch', action='store_false',
                         help='Record the verdict without moving the batch current pointer')
    compare.set_defaults(switch=True)

    history = commands.add_parser(
        'backup-comparisons', aliases=['comparison-history', 'list-backup-comparisons'],
        help='Query stored backup comparison conclusions; old verdicts remain available')
    history.add_argument('--id', help='Return one stored comparison by comparison id or sequence')
    history.add_argument('--batch', default='default', help='Batch identifier (default: default)')
    history.add_argument('--after', type=int, default=0, help='Return sequences after this cursor')
    history.add_argument('--limit', type=int, default=20, choices=range(1, 101), metavar='1..100')
    history.add_argument('--current', action='store_true', help='Return the batch current conclusion')

    switch = commands.add_parser('switch-comparison', aliases=['activate-comparison'],
                                 help='Point a batch at an existing comparison conclusion; failure keeps the old one')
    switch.add_argument('comparison_id', help='Stored comparison id or derived key')
    switch.add_argument('--batch', default='default', help='Batch identifier (default: default)')


def _registry(args):
    # The comparison registry lives in the same SQLite file as the service, so
    # CLI and HTTP/action entry points share their conclusions.
    return Storage(args.db, backup_compare.setup)


def _run_compare(args):
    storage = _registry(args)
    report = backup_compare.compare_files(args.left, args.right, args.scope)
    with storage.connection() as db:
        with storage.transaction(db):
            return backup_compare.persist_report(
                db, report, batch=args.batch, comparison_id=args.comparison_id, switch=args.switch)


def _run_history(args):
    storage = _registry(args)
    data = {'batch': args.batch}
    if args.current:
        data['current'] = True
    elif args.id:
        data['id'] = args.id
    else:
        data.update({'after': args.after, 'limit': args.limit})
    with storage.connection() as db:
        return backup_compare.history_action(db, data)


def _run_switch(args):
    storage = _registry(args)
    with storage.connection() as db:
        with storage.transaction(db):
            return backup_compare.switch_current(db, args.batch, args.comparison_id)


def execute(args):
    args.command = COMMAND_ALIASES.get(args.command, args.command)
    try:
        if args.command == 'snapshot':
            return inspect(create(args.db, args.target))
        if args.command == 'inspect-snapshot':
            report = inspect(args.file, expected_digest=args.sha256)
            if getattr(args, 'against', None):
                # The existing verification entry gains an explicit two-check
                # comparison; the digest check above still guards the first file.
                compare_args = argparse.Namespace(
                    db=args.db, left=args.file, right=args.against,
                    scope=args.scope, batch='default', comparison_id=None, switch=True)
                return _run_compare(compare_args)
            return report
        if args.command == 'compare-snapshots':
            return _run_compare(args)
        if args.command == 'backup-comparisons':
            return _run_history(args)
        if args.command == 'switch-comparison':
            return _run_switch(args)
        raise ValueError('Unknown maintenance command')
    except ServiceError:
        raise
    except FileExistsError as exc:
        raise ServiceError(409, 'snapshot_exists', str(exc)) from exc
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ServiceError(422, 'snapshot_unavailable', str(exc)) from exc
