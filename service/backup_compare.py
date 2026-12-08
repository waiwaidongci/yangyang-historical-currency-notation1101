"""Content-level comparison of retained backup snapshots.

The backup entry points (``compare-snapshots`` and
``inspect-snapshot --against``) compare the *ledger content* carried by two
standalone snapshots rather than their raw file bytes.  Two checks therefore
produce exactly one stable ``unchanged``/``changed`` conclusion; when the
conclusion is ``changed`` the first affected publication record or staging
draft is named.

Every comparison is persisted in the service database:

* retrying the identical comparison returns the stored conclusion and adds no
  record (the comparison key is derived from the two content digests plus the
  policy scope, or supplied explicitly);
* a per-batch current-conclusion pointer is switched atomically with the new
  record, so a failed switch leaves the previous conclusion in place;
* earlier conclusions stay queryable through ``backup-comparisons`` / the
  ``backup-comparison-history`` action.

Content policy, adjudicated by the system (see ``CONTENT_POLICIES``):

* ``published`` is the default ruling (the audit-group position): only
  effective release records (``published_record`` at the snapshot's current
  publication head) count as content.  An unactivated staging draft does not
  flip the verdict.
* ``all`` is the archive-group ruling: admitted staging drafts
  (``intake``/``packet_mutation``) count together with published records.
* ``staging`` compares staging drafts only.

Draft movements are always extracted and reported as signals even when the
active scope excludes them, so the archive room can still trace them.
"""
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
import sqlite3

from .codec import encode, payload_hash
from .errors import ServiceError
from .snapshot import integrity

VERDICT_UNCHANGED = 'unchanged'
VERDICT_CHANGED = 'changed'
VERDICT_TEXT = {VERDICT_UNCHANGED: '未变', VERDICT_CHANGED: '已变'}

SCOPE_PUBLISHED = 'published'
SCOPE_STAGING = 'staging'
SCOPE_ALL = 'all'
SCOPES = (SCOPE_PUBLISHED, SCOPE_STAGING, SCOPE_ALL)
DEFAULT_SCOPE = SCOPE_PUBLISHED

POLICY_VERSION = 'backup-content-v1'
POLICY_IDS = {
    SCOPE_PUBLISHED: 'system-effective-v1',
    SCOPE_STAGING: 'archive-staging-only-v1',
    SCOPE_ALL: 'archive-inclusive-v1',
}
CONTENT_POLICIES = {
    SCOPE_PUBLISHED: {
        'scope': SCOPE_PUBLISHED,
        'policy': POLICY_IDS[SCOPE_PUBLISHED],
        'ruling': 'effective_release_records_are_the_canonical_content',
        'system_decision': (
            'The system adopts the audit-group rule as the default: only '
            'published release records count toward the verdict; unactivated '
            'staging drafts are evidence in waiting and do not trigger change.'
        ),
        'archive_concern': 'Staging draft movements are still reported as staging_changes.',
        'audit_concern': 'Un生效的暂存稿不会触发变更。',
    },
    SCOPE_STAGING: {
        'scope': SCOPE_STAGING,
        'policy': POLICY_IDS[SCOPE_STAGING],
        'ruling': 'admitted_staging_drafts_are_content',
        'system_decision': 'Compare only staged draft mutations (档案口径).',
        'archive_concern': '暂存稿变动直接构成内容变化。',
        'audit_concern': 'Published releases are excluded from this scope.',
    },
    SCOPE_ALL: {
        'scope': SCOPE_ALL,
        'policy': POLICY_IDS[SCOPE_ALL],
        'ruling': 'published_records_and_staging_drafts_are_content',
        'system_decision': (
            'The system adopts the archive-group rule for this scope: both '
            'effective publication records and admitted staging drafts count.'
        ),
        'archive_concern': '暂存稿变动也算内容。',
        'audit_concern': 'Use scope=published for audit-grade verdicts where un生效暂存不触发变更。',
    },
}

KIND_PUBLISHED = 'published_record'
KIND_STAGING = 'staging_draft'

MAX_DIFFERENCES = 500
MAX_IDENTIFIER = 128
IDENTIFIER_CHARS = set('abcdefghijklmnopqrstuvwxyz0123456789._:-')


def identifier(value, label, *, default=None):
    if value is None and default is not None:
        return default
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_IDENTIFIER:
        raise ValueError(f'{label} must be 1–{MAX_IDENTIFIER} characters')
    if any(ch not in IDENTIFIER_CHARS for ch in value) or value[0] in '.:-' or value[-1] in '.:-':
        raise ValueError(f'{label} must be a lower-case identifier of up to {MAX_IDENTIFIER} characters')
    return value


def normalize_scope(value):
    scope = value if isinstance(value, str) and value in SCOPES else DEFAULT_SCOPE
    return scope


@dataclass(frozen=True)
class SnapshotCheck:
    """The content view extracted from one standalone backup file."""

    path: Path
    sha256: str
    bytes: int
    modified_at: str
    table_count: int
    head_version: int
    published: dict[str, str]
    published_meta: dict[str, tuple]
    staging: list[dict] = field(default_factory=list)
    manifest_digest: str = ''

    def summary(self):
        return {
            'path': str(self.path),
            'name': self.path.name,
            'sha256': self.sha256,
            'bytes': self.bytes,
            'modified_at': self.modified_at,
            'table_count': self.table_count,
            'head_version': self.head_version,
        }


def _table_names(db):
    return [row[0] for row in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        'ORDER BY name LIMIT 101')]


def _head_version(db):
    head = 0
    for table in ('activation_event', 'published_record'):
        try:
            row = db.execute(f'SELECT MAX(version) FROM {table}').fetchone()
        except sqlite3.Error:
            continue
        if row and row[0] is not None:
            head = max(head, int(row[0]))
    return head


def _published_manifest(db, head):
    try:
        rows = db.execute(
            'SELECT record,payload,packet,origin FROM published_record WHERE version=?',
            (head,)).fetchall()
    except sqlite3.Error:
        return {}, {}
    manifest = {row['record']: row['payload'] for row in rows}
    meta = {row['record']: (row['packet'], row['origin']) for row in rows}
    return manifest, meta


def _staging_manifest(db):
    try:
        rows = db.execute('''
            SELECT m.packet AS packet, m.position AS position, m.record AS record,
                   m.operation AS operation, m.payload AS payload,
                   i.source AS source, i.digest AS packet_digest,
                   i.accepted AS accepted, i.rejected AS rejected
            FROM packet_mutation AS m
            JOIN intake AS i ON i.packet = m.packet
            ORDER BY m.packet, m.position
        ''').fetchall()
    except sqlite3.Error:
        return []
    items = []
    for row in rows:
        item = {
            'packet': row['packet'], 'position': int(row['position']), 'record': row['record'],
            'operation': row['operation'], 'payload': row['payload'],
            'source': row['source'], 'packet_digest': row['packet_digest'],
            'accepted': row['accepted'], 'rejected': row['rejected'],
        }
        item['digest'] = payload_hash({k: item[k] for k in ('packet', 'position', 'record', 'operation', 'payload')})
        items.append(item)
    return items


def load_check(path):
    """Validate a standalone snapshot and extract its comparison content."""
    try:
        source = Path(path).resolve(strict=True)
        if not source.is_file():
            raise ValueError('Snapshot path is not a regular file')
        with source.open('rb') as stream:
            observed = file_digest(stream, 'sha256').hexdigest()
        for suffix in ('-wal', '-journal', '-shm'):
            if Path(str(source) + suffix).exists():
                raise ValueError('A snapshot must be a standalone SQLite file without sidecars')
        stat = source.stat()
        modified = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            db.row_factory = sqlite3.Row
            if integrity(db) != ['ok']:
                raise ValueError('Snapshot failed SQLite validation')
            tables = _table_names(db)
            if len(tables) > 100:
                raise ValueError('Snapshot schema has more than 100 application tables')
            head = _head_version(db)
            published, published_meta = _published_manifest(db, head)
            staging = _staging_manifest(db)
    except (OSError, sqlite3.Error) as exc:
        raise ValueError(f'Cannot read snapshot {path}: {exc}') from exc
    manifest_digest = payload_hash({
        'policy': POLICY_VERSION, 'head': head,
        'published': published,
        'staging': [{k: item[k] for k in ('packet', 'position', 'record', 'operation', 'payload', 'digest')}
                    for item in staging],
    })
    return SnapshotCheck(path=source, sha256=observed, bytes=stat.st_size, modified_at=modified,
                         table_count=len(tables), head_version=head, published=published,
                         published_meta=published_meta, staging=staging, manifest_digest=manifest_digest)


def _target(change):
    if change is None:
        return None
    kind_label = '发布记录' if change['layer'] == KIND_PUBLISHED else '暂存稿'
    return {
        'kind': change['layer'],
        'type': change['layer'],
        'kind_label': kind_label,
        'id': change['id'],
        'record': change['record'],
        'operation': change['operation'],
        'packet': change.get('packet'),
        'position': change.get('position'),
    }


def diff_published(left, right):
    """Ordered published-record changes; order follows the record identifier."""
    changes = []
    for record in sorted(set(left.published) | set(right.published)):
        left_payload = left.published.get(record)
        right_payload = right.published.get(record)
        if left_payload is None:
            operation = 'inserted'
        elif right_payload is None:
            operation = 'withdrawn'
        elif left_payload != right_payload:
            operation = 'updated'
        else:
            continue
        packet, origin = right.published_meta.get(record) or left.published_meta.get(record) or (None, None)
        changes.append({
            'layer': KIND_PUBLISHED, 'id': record, 'record': record,
            'operation': operation, 'packet': packet, 'origin': origin, 'position': None,
        })
    return changes


def diff_staging(left, right):
    """Ordered staging-draft changes; order follows packet then entry position."""
    left_by_key = {(item['packet'], item['record']): item for item in left.staging}
    right_by_key = {(item['packet'], item['record']): item for item in right.staging}
    keys = set(left_by_key) | set(right_by_key)

    def order_key(key):
        item = right_by_key.get(key) or left_by_key.get(key)
        return item['packet'], item['position'], item['record']

    changes = []
    for key in sorted(keys, key=order_key):
        before = left_by_key.get(key)
        after = right_by_key.get(key)
        if before is None:
            operation = 'added'
            item = after
        elif after is None:
            operation = 'removed'
            item = before
        elif before['digest'] != after['digest']:
            operation = 'updated'
            item = after
        else:
            continue
        changes.append({
            'layer': KIND_STAGING,
            'id': f"{item['packet']}:{item['record']}",
            'record': item['record'],
            'operation': operation,
            'packet': item['packet'],
            'position': item['position'],
            'source': item.get('source'),
        })
    return changes


def _merge_scope_changes(scope, published_changes, staging_changes):
    if scope == SCOPE_PUBLISHED:
        return list(published_changes)
    if scope == SCOPE_STAGING:
        return list(staging_changes)
    # Archive-inclusive scope: a single deterministic coordinate order.
    # Effective publication records are listed first (record id), then draft
    # mutations by packet and submission position.
    merged = [(0, change['record'], change) for change in published_changes]
    merged += [(1, change['packet'], change['position'], change) for change in staging_changes]
    return [entry[-1] for entry in sorted(merged, key=lambda entry: entry[:-1])]


def _counts(published_changes, staging_changes, left, right):
    pub = {'inserted': 0, 'updated': 0, 'withdrawn': 0}
    for change in published_changes:
        pub[change['operation']] = pub.get(change['operation'], 0) + 1
    stage = {'added': 0, 'updated': 0, 'removed': 0}
    for change in staging_changes:
        stage[change['operation']] = stage.get(change['operation'], 0) + 1
    return {
        'published_records': {
            'total_compared': len(set(left.published) | set(right.published)),
            **pub, 'changed': len(published_changes)},
        'staging_drafts': {
            'total_compared': len({(i['packet'], i['record']) for i in left.staging}
                                  | {(i['packet'], i['record']) for i in right.staging}),
            **stage, 'changed': len(staging_changes)},
    }


def compare_checks(left, right, scope=DEFAULT_SCOPE):
    """Return the unique verdict report for two loaded snapshot checks."""
    scope = normalize_scope(scope)
    published_changes = diff_published(left, right)
    staging_changes = diff_staging(left, right)
    active = _merge_scope_changes(scope, published_changes, staging_changes)
    verdict = VERDICT_CHANGED if active else VERDICT_UNCHANGED
    first = _target(active[0]) if active else None
    counts = _counts(published_changes, staging_changes, left, right)
    content_digest = payload_hash({
        'policy': POLICY_VERSION, 'scope': scope,
        'left_manifest': left.manifest_digest, 'right_manifest': right.manifest_digest,
        'published': [(c['record'], c['operation']) for c in published_changes],
        'staging': [(c['packet'], c['position'], c['record'], c['operation']) for c in staging_changes],
    })
    return {
        'kind': 'backup-content-comparison',
        'scope': scope,
        'policy': POLICY_IDS[scope],
        'policy_version': POLICY_VERSION,
        'content_policy': CONTENT_POLICIES[scope],
        'verdict': verdict,
        'conclusion': verdict,
        'status': verdict,
        'verdict_text': VERDICT_TEXT[verdict],
        'unchanged': verdict == VERDICT_UNCHANGED,
        'changed': verdict == VERDICT_CHANGED,
        'first_affected': first,
        'first_changed': first,
        'first_target': first,
        'first_changed_kind': first['kind'] if first else None,
        'first_changed_id': first['id'] if first else None,
        'change_count': len(active),
        'counts': counts,
        'published_changes': published_changes[:MAX_DIFFERENCES],
        'staging_changes': staging_changes[:MAX_DIFFERENCES],
        'differences': active[:MAX_DIFFERENCES],
        'differences_truncated': len(active) > MAX_DIFFERENCES,
        'left': left.summary(),
        'right': right.summary(),
        'content_digest': content_digest,
    }


def compare_files(left_path, right_path, scope=DEFAULT_SCOPE):
    """Load two snapshots and produce the verdict report (no registry writes)."""
    left = load_check(left_path)
    right = load_check(right_path)
    return compare_checks(left, right, scope)


# Obvious aliases for callers that think in terms of the backup entry point.
compare_snapshots = compare_files
compare_snapshot = compare_files
compare_backups = compare_files
compare_backup = compare_files
diff_snapshots = compare_files
compare = compare_files


def comparison_key_for(report, explicit=None):
    if explicit is not None:
        # Operator-supplied ids are used verbatim; derived keys carry a prefix
        # so the two namespaces can never collide.
        return identifier(explicit, 'comparison_id')
    return 'derived:' + payload_hash({
        'policy': POLICY_VERSION,
        'scope': report['scope'],
        'left_digest': report['left']['sha256'],
        'right_digest': report['right']['sha256'],
        'content_digest': report['content_digest'],
    })


# ---------------------------------------------------------------------------
# Verdict registry (lives in the same SQLite database as the service)
# ---------------------------------------------------------------------------

def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS backup_comparison(
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        comparison_key TEXT NOT NULL UNIQUE,
        batch TEXT NOT NULL,
        scope TEXT NOT NULL,
        policy TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK(verdict IN ('unchanged','changed')),
        first_kind TEXT,
        first_id TEXT,
        left_path TEXT NOT NULL,
        right_path TEXT NOT NULL,
        left_digest TEXT NOT NULL,
        right_digest TEXT NOT NULL,
        content_digest TEXT NOT NULL,
        change_count INTEGER NOT NULL,
        result_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE INDEX IF NOT EXISTS backup_comparison_batch_seq
        ON backup_comparison(batch, sequence)''')
    db.execute('''CREATE TABLE IF NOT EXISTS backup_comparison_current(
        batch TEXT PRIMARY KEY,
        comparison_key TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        switched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(comparison_key) REFERENCES backup_comparison(comparison_key)
    )''')


def _stored_result(row):
    return json.loads(row['result_json'])


def switch_current(db, batch, comparison_key):
    batch = identifier(batch, 'batch', default='default')
    key = identifier(comparison_key, 'comparison_id')
    row = db.execute(
        'SELECT sequence,comparison_key FROM backup_comparison WHERE comparison_key=?',
        (key,)).fetchone()
    if row is None:
        raise ServiceError(404, 'comparison_unknown',
                           f'No stored backup comparison matches {key}')
    # The pointer switch is its own atomic upsert; any failure rolls the
    # transaction back and leaves the previous batch conclusion in place.
    db.execute('''INSERT INTO backup_comparison_current(batch,comparison_key,sequence)
        VALUES(?,?,?)
        ON CONFLICT(batch) DO UPDATE SET
            comparison_key=excluded.comparison_key,
            sequence=excluded.sequence,
            switched_at=CURRENT_TIMESTAMP''',
               (batch, key, row['sequence']))
    return {'batch': batch, 'comparison_id': key, 'sequence': row['sequence'], 'switched': True}


def persist_report(db, report, *, batch='default', comparison_id=None, switch=True):
    """Insert a verdict unless the same comparison already exists.

    A retry returns the stored conclusion with ``created=False`` and never adds
    a row.  A new verdict is inserted and, when ``switch`` is true, becomes the
    batch's current conclusion in the same transaction.
    """
    batch = identifier(batch, 'batch', default='default')
    key = comparison_key_for(report, comparison_id)
    existing = db.execute(
        'SELECT * FROM backup_comparison WHERE comparison_key=?', (key,)).fetchone()
    if existing is not None:
        binding = (existing['left_digest'], existing['right_digest'], existing['scope'])
        current_binding = (report['left']['sha256'], report['right']['sha256'], report['scope'])
        if binding != current_binding:
            raise ServiceError(409, 'comparison_reused',
                               'Comparison identifier is already bound to different checks or scope')
        stored = _stored_result(existing)
        stored.update({
            'comparison_id': key, 'sequence': existing['sequence'],
            'batch': batch, 'created': False, 'replayed': True,
        })
        current = db.execute(
            'SELECT comparison_key FROM backup_comparison_current WHERE batch=?', (batch,)).fetchone()
        stored['current'] = {'batch': batch,
                             'comparison_id': current['comparison_key'] if current else None}
        return stored

    cursor = db.execute('''INSERT INTO backup_comparison(
            comparison_key,batch,scope,policy,verdict,first_kind,first_id,
            left_path,right_path,left_digest,right_digest,content_digest,
            change_count,result_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (key, batch, report['scope'], report['policy'], report['verdict'],
         report['first_changed_kind'], report['first_changed_id'],
         report['left']['path'], report['right']['path'],
         report['left']['sha256'], report['right']['sha256'],
         report['content_digest'], report['change_count'], encode(report)))
    sequence = cursor.lastrowid
    current_view = None
    if switch:
        current_view = switch_current(db, batch, key)
    result = dict(report)
    result.update({
        'comparison_id': key, 'sequence': sequence, 'batch': batch,
        'created': True, 'replayed': False, 'current': current_view or {'batch': batch, 'comparison_id': None},
    })
    return result


def _paths_from_data(data):
    left = next((data[name] for name in ('left', 'first', 'left_path', 'left_snapshot')
                 if isinstance(data.get(name), str) and data[name].strip()), None)
    right = next((data[name] for name in ('right', 'second', 'right_path', 'right_snapshot')
                  if isinstance(data.get(name), str) and data[name].strip()), None)
    if not left or not right:
        raise ValueError('compare requires two snapshot paths: left/first and right/second')
    return left.strip(), right.strip()


def _scope_from_data(data):
    if data.get('scope') is not None or data.get('content_scope') is not None:
        return normalize_scope(data.get('scope') if data.get('scope') is not None
                               else data.get('content_scope'))
    for name in ('include_drafts', 'include_staging'):
        value = data.get(name)
        if isinstance(value, bool):
            return SCOPE_ALL if value else SCOPE_PUBLISHED
    return DEFAULT_SCOPE


def compare_action(db, data):
    """Domain/HTTP action: compare two snapshot paths and record the verdict."""
    left, right = _paths_from_data(data)
    scope = _scope_from_data(data)
    report = compare_files(left, right, scope)
    batch = data.get('batch') or 'default'
    comparison_id = data.get('comparison_id') or data.get('comparison_key') or data.get('id') or data.get('key')
    switch = data.get('switch', data.get('activate', True))
    if not isinstance(switch, bool):
        raise ValueError('switch must be a boolean')
    return persist_report(db, report, batch=batch, comparison_id=comparison_id, switch=switch)


def history_action(db, data):
    """Query stored conclusions: one by id, the batch current, or a page."""
    batch = identifier(data.get('batch'), 'batch', default='default')
    if data.get('current'):
        row = db.execute('''SELECT c.batch AS batch,c.comparison_key AS comparison_key,
                c.sequence AS sequence,c.switched_at AS switched_at,
                r.result_json AS result_json,r.created_at AS created_at
            FROM backup_comparison_current AS c
            JOIN backup_comparison AS r ON r.comparison_key=c.comparison_key
            WHERE c.batch=?''', (batch,)).fetchone()
        if row is None:
            return {'batch': batch, 'current': None}
        return {'batch': batch, 'current': {
            'comparison_id': row['comparison_key'], 'sequence': row['sequence'],
            'switched_at': row['switched_at'], 'recorded_at': row['created_at'],
            'conclusion': json.loads(row['result_json'])}}
    wanted = data.get('id') or data.get('comparison_id') or data.get('comparison_key')
    if wanted is not None:
        key = identifier(wanted, 'comparison_id')
        row = db.execute('SELECT * FROM backup_comparison WHERE comparison_key=?', (key,)).fetchone()
        if row is None and key.isdigit():
            row = db.execute('SELECT * FROM backup_comparison WHERE sequence=?', (int(key),)).fetchone()
        if row is None:
            raise ServiceError(404, 'comparison_unknown', f'No stored backup comparison matches {key}')
        return {'comparison_id': row['comparison_key'], 'sequence': row['sequence'],
                'batch': row['batch'], 'scope': row['scope'], 'verdict': row['verdict'],
                'verdict_text': VERDICT_TEXT[row['verdict']],
                'created_at': row['created_at'], 'conclusion': _stored_result(row)}
    after = data.get('after', 0)
    if type(after) is not int or not 0 <= after < (1 << 63):
        raise ValueError('after must be a non-negative integer sequence')
    limit = data.get('limit', 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be an integer from 1 to 100')
    rows = db.execute('''SELECT sequence,comparison_key,batch,scope,policy,verdict,
            first_kind,first_id,left_path,right_path,left_digest,right_digest,
            change_count,created_at
        FROM backup_comparison WHERE batch=? AND sequence>?
        ORDER BY sequence LIMIT ?''', (batch, after, limit + 1)).fetchall()
    page = [dict(row, verdict_text=VERDICT_TEXT[row['verdict']]) for row in rows[:limit]]
    return {'batch': batch, 'comparisons': page,
            'next_after': page[-1]['sequence'] if len(rows) > limit else None}


def switch_action(db, data):
    batch = identifier(data.get('batch'), 'batch', default='default')
    key = data.get('comparison_id') or data.get('comparison_key') or data.get('id')
    if not key:
        raise ValueError('switch-backup-comparison requires comparison_id')
    return switch_current(db, batch, key)
