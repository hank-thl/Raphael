"""Offline demo preview; verified admin-only, backed-up transactional demo reset."""
import argparse
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId, json_util
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from app.core.config import get_settings
from app.db import DatabaseConnection
from app.repositories.memory_jobs import pending_job

FIXTURE = Path(__file__).resolve().parents[2] / 'data/demo/memory_capture.json'
BACKUP_DIR = Path(__file__).resolve().parents[2] / 'data/private/demo-reset'
COLLECTIONS = ('records', 'analyses', 'memories', 'content_types', 'memory_routes',
               'memory_embeddings', 'conversations', 'knowledge_items', 'knowledge_embeddings')
MAX_DOCUMENTS = 10000
MAX_BACKUP_BYTES = 64*1024*1024
TAIPEI = ZoneInfo('Asia/Taipei')


class DemoError(ValueError):
    pass


def load_fixture(path=FIXTURE):
    if path.stat().st_size > 1024*1024: raise DemoError('fixture_limit')
    data = json.loads(path.read_text())
    rows = data.get('records')
    if not isinstance(data.get('version'), str) or not data['version']:
        raise DemoError('invalid_fixture')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 30: raise DemoError('fixture_limit')
    keys = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'key', 'day_offset', 'time', 'content'}
                or not isinstance(row['key'], str) or not row['key'] or row['key'] in keys
                or type(row['day_offset']) is not int or not -365 <= row['day_offset'] <= -1
                or not isinstance(row['time'], str)
                or not isinstance(row['content'], str) or not row['content'].strip() or len(row['content']) > 10000):
            raise DemoError('invalid_fixture')
        parsed = time.fromisoformat(row['time'])
        if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
            raise DemoError('invalid_fixture')
        keys.add(row['key'])
    return data


def seed_records(fixture, uid, anchor, *, queue=False):
    if not uid: raise DemoError('owner_required')
    first = anchor.replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    trip = next_month + timedelta(days=14)
    rows = []
    for item in fixture['records']:
        content = item['content'].format(trip_start=trip.strftime('%Y/%m/%d'),
            trip_end=(trip+timedelta(days=1)).strftime('%Y/%m/%d'))
        if len(content) > 10000: raise DemoError('fixture_limit')
        created = datetime.combine(anchor+timedelta(days=item['day_offset']),
            time.fromisoformat(item['time']), TAIPEI).astimezone(timezone.utc)
        identifier = hashlib.sha256(json.dumps(['demo-record-v1', uid, fixture['version'],
            anchor.isoformat(), item['key']], ensure_ascii=False).encode()).hexdigest()[:24]
        row = {'_id': ObjectId(identifier), 'user_uid': uid, 'content': content,
               'created_at': created, 'deleted_at': None, 'chat_mode': 'record'}
        if queue:
            row['ai_processing'] = {**pending_job(), 'updated_at': created}
        rows.append(row)
    return sorted(rows, key=lambda r: (r['created_at'], str(r['_id'])))


def resolve_owner(settings, email):
    """Read Firebase identity, never create an account or trust an email-only match."""
    if not settings.admin_uid or not settings.firebase_project_id: raise DemoError('admin_not_configured')
    from app.core.firebase import FirebaseAuthService
    service = FirebaseAuthService(settings.firebase_project_id)
    user = service.auth.get_user_by_email(email, app=service.app)
    if (user.uid != settings.admin_uid or not isinstance(user.email, str)
            or user.email.casefold() != email.casefold()): raise DemoError('owner_mismatch')
    if user.disabled: raise DemoError('account_disabled')
    return user.uid


def collect(db, uid, session=None):
    if not uid: raise DemoError('owner_required')
    collections = {}
    total = 0
    for name in COLLECTIONS:
        rows = list(db[name].find({'user_uid': uid}, session=session).limit(MAX_DOCUMENTS+1))
        total += len(rows)
        if total > MAX_DOCUMENTS: raise DemoError('document_limit')
        if any(row.get('user_uid') != uid for row in rows): raise DemoError('owner_mismatch')
        collections[name] = sorted(rows, key=lambda row: str(row['_id']))
    return {'database': db.name, 'user_uid': uid, 'collections': collections}


def fingerprint(value):
    return hashlib.sha256(json_util.dumps(value, sort_keys=True).encode()).hexdigest()


def build_plan(snapshot, records, *, email, anchor, queue, reset_all=False, project=''):
    if any(row['user_uid'] != snapshot['user_uid'] for row in records): raise DemoError('owner_mismatch')
    payload = {'snapshot': snapshot, 'seed_records': records, 'email': email.casefold(),
               'anchor': anchor.isoformat(), 'queue_analysis': queue, 'reset_all': reset_all, 'project': project}
    return {'plan_id': fingerprint(payload), 'snapshot': snapshot, 'seed_records': records,
        'email': email.casefold(), 'anchor': anchor.isoformat(), 'queue_analysis': queue,
        'reset_all': reset_all, 'project': project,
        'delete_counts': {name: len(rows) for name, rows in snapshot['collections'].items()}}


def active_jobs(snapshot):
    now = datetime.now(timezone.utc)
    count = 0
    for name, rows in snapshot['collections'].items():
        for row in rows:
            jobs = [row.get(key, {}) for key in ('ai_processing', 'embedding_processing', 'reading_processing')]
            if name == 'conversations': jobs.append(row)
            for job in jobs:
                lease = job.get('lease_until')
                if job.get('state') == 'running' and (lease is None or lease > now): count += 1
    return count


def save_backup(plan):
    payload = json_util.dumps({'backup_version': 'demo-reset-v1', 'plan_id': plan['plan_id'],
        'snapshot': plan['snapshot'], 'seed_records': plan['seed_records']}).encode()
    if len(payload) > MAX_BACKUP_BYTES: raise DemoError('backup_size_limit')
    BACKUP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = BACKUP_DIR / f'{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid4().hex}.json'
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(payload); stream.flush(); os.fsync(stream.fileno())
    return path


def write_plan(db, plan, session, *, reset_all):
    """Only called after backup and an exact plan match, inside one transaction."""
    uid = plan['snapshot']['user_uid']
    if not reset_all and any(plan['delete_counts'].values()): raise DemoError('owner_not_empty')
    if reset_all:
        for name, rows in plan['snapshot']['collections'].items():
            if rows:
                result = db[name].delete_many({'user_uid': uid, '_id': {'$in': [r['_id'] for r in rows]}}, session=session)
                if result.deleted_count != len(rows): raise DemoError('sources_changed')
    if any(row['user_uid'] != uid for row in plan['seed_records']): raise DemoError('owner_mismatch')
    result = db['records'].insert_many(plan['seed_records'], ordered=True, session=session)
    if len(result.inserted_ids) != len(plan['seed_records']): raise DemoError('seed_incomplete')


def apply(db, client, plan, *, reset_all):
    backup, committing = None, False
    try:
        if reset_all != plan['reset_all']: raise DemoError('plan_changed')
        with client.start_session() as session:
            session.start_transaction(read_concern=ReadConcern('snapshot'), write_concern=WriteConcern('majority'))
            try:
                current = collect(db, plan['snapshot']['user_uid'], session)
                if fingerprint(current) != fingerprint(plan['snapshot']): raise DemoError('plan_changed')
                if active_jobs(current): raise DemoError('running_jobs_present')
                if not reset_all and any(plan['delete_counts'].values()): raise DemoError('owner_not_empty')
                backup = save_backup(plan)
                write_plan(db, plan, session, reset_all=reset_all)
                # Writers must be stopped. Detect intervening outside changes
                # before committing; this read intentionally excludes our session.
                if fingerprint(collect(db, plan['snapshot']['user_uid'])) != fingerprint(plan['snapshot']):
                    raise DemoError('sources_changed')
                committing = True
                session.commit_transaction()
                committing = False
            except Exception:
                if session.in_transaction: session.abort_transaction()
                raise
        return backup
    except Exception as exc:
        # Carry only safe transaction diagnostics, never driver text/documents.
        error = DemoError(str(exc) if isinstance(exc, DemoError) else 'reset_or_backup_failed')
        error.backup = str(backup) if backup else None
        error.commit_unknown = committing
        raise error from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true', help='Read Firebase identity and MongoDB for a preview')
    parser.add_argument('--email', help='Must match the configured Firebase administrator')
    parser.add_argument('--date', type=date.fromisoformat, default=datetime.now(TAIPEI).date())
    parser.add_argument('--queue-analysis', action='store_true', help='Queue normal Gemini processing after backend restart; incurs usage')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--reset-all-user-data', action='store_true', help='Explicitly clear the nine owner content collections, preserving auth/access')
    parser.add_argument('--workers-stopped', action='store_true', help='All local/cloud writers for this database and user are stopped')
    parser.add_argument('--expect-plan')
    args = parser.parse_args(argv)
    if args.apply and (not args.run or not args.email or not args.workers_stopped or not args.expect_plan):
        parser.error('--apply requires --run, --email, --workers-stopped and --expect-plan')
    if args.run and not args.email: parser.error('--run requires --email')
    connection = None
    try:
        fixture = load_fixture()
        if not args.run:
            rows = seed_records(fixture, 'offline-demo', args.date, queue=args.queue_analysis)
            print(json.dumps({'mode': 'offline_preview', 'fictional_only': True, 'seed_date': args.date.isoformat(),
                'records': [{'content': r['content'], 'created_at': r['created_at'].isoformat()} for r in rows],
                'questions': fixture['questions'], 'live_messages': fixture['live_messages'],
                'database_written': False, 'provider_calls': 0}, ensure_ascii=False, indent=2))
            return 0
        settings = get_settings()
        if not settings.mongodb_uri: raise DemoError('database_not_configured')
        uid = resolve_owner(settings, args.email)
        if args.queue_analysis and (not settings.ai_capture_enabled or uid not in settings.ai_user_uids
                or not settings.gemini_api_key or not settings.gemini_model): raise DemoError('capture_not_configured')
        connection = DatabaseConnection(settings); connection.open()
        if connection.database is None: raise DemoError('database_unavailable')
        snapshot = collect(connection.database, uid)
        records = seed_records(fixture, uid, args.date, queue=args.queue_analysis)
        plan = build_plan(snapshot, records, email=args.email, anchor=args.date, queue=args.queue_analysis,
            reset_all=args.reset_all_user_data, project=settings.firebase_project_id)
        result = {'mode': 'preview', 'target_uid': uid, 'email': args.email, 'database': snapshot['database'],
            'firebase_project': settings.firebase_project_id, 'plan_id': plan['plan_id'],
            'delete_counts': plan['delete_counts'] if args.reset_all_user_data else {},
            'existing_counts': plan['delete_counts'], 'seed_count': len(records), 'seed_date': args.date.isoformat(),
            'queue_analysis': args.queue_analysis, 'running_jobs': active_jobs(snapshot),
            'background_features': {'analysis': settings.ai_capture_enabled,
                'memory_tree': settings.memory_reading_enabled, 'memory_vectors': settings.memory_embedding_enabled},
            'preserved': ['Firebase account', 'access_users', 'user_preferences', 'indexes'],
            'database_written': False, 'provider_calls': 0}
        if args.apply:
            if args.expect_plan != plan['plan_id']: raise DemoError('plan_changed')
            backup = apply(connection.database, connection.client, plan, reset_all=args.reset_all_user_data)
            result.update(mode='applied', database_written=True, backup=str(backup), analysis_complete=False)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({'state': 'failed', 'reason': str(exc) if isinstance(exc, DemoError) else 'identity_or_storage_failed',
            'backup': getattr(exc, 'backup', None), 'commit_outcome_may_be_unknown': getattr(exc, 'commit_unknown', False),
            'provider_calls': 0}, ensure_ascii=False))
        return 1
    finally:
        if connection is not None: connection.close()


if __name__ == '__main__':
    raise SystemExit(main())
