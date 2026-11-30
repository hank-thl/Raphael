"""Inspect one reading job; explicit --enqueue/--retry only queue it, never call Gemini here."""
import argparse
import json
import re

from app.core.config import get_settings
from app.db import DatabaseConnection
from app.repositories.analyses import AnalysesRepository
from app.repositories.memories import MemoriesRepository
from app.repositories.reading_jobs import ReadingJobsRepository
from app.services.memory_capture import MemoryCaptureService
from app.services.memory_reading import MemoryReadingService
from app.services.memory_versions import MemoryVersionsService
from scripts.backfill_memory_embeddings import target_uid


def inspect_job(db, uid, model, memory_id=None, *, enqueue=False, retry=False):
    collection = db['memories']
    query = {'user_uid': uid, 'lifecycle': 'candidate'}
    if memory_id:
        query['_id'] = memory_id
    rows = list(collection.find(query).sort([('updated_at', -1), ('_id', -1)]).limit(1))
    row = rows[0] if rows else None
    if row is None or row.get('user_uid') != uid:
        raise ValueError('memory_unavailable')
    reader = MemoryVersionsService(MemoryCaptureService(db['records'], AnalysesRepository(db['analyses']), None, ''),
        MemoriesRepository(collection))
    current = reader.get_eligible(uid, row['_id'])
    if current is None or current.get('user_uid') != uid:
        raise ValueError('memory_unavailable')
    row = current
    service = MemoryReadingService(reader, None, model)
    available, written = service.current(row), False
    if (enqueue or retry) and not available:
        jobs = ReadingJobsRepository(collection)
        if retry:
            jobs.expire(uid, row['_id'])
            row = reader.get_eligible(uid, row['_id'])
            if row is None:
                raise ValueError('memory_unavailable')
        row = jobs.enqueue(uid, row, retry=retry)
        if row is None:
            raise ValueError('job_not_queueable')
        written = True
    job = row.get('reading_processing', {})
    return {'memory_id': row['_id'], 'revision': row['revision'], 'current_tree_available': available,
        'job': {'state': job.get('state', 'not_requested'),
            **{key: job.get(key) for key in ('revision', 'prompt_version', 'attempts', 'error', 'reused')}},
        'database_written': written}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--uid')
    parser.add_argument('--memory-id')
    parser.add_argument('--run', action='store_true')
    changes = parser.add_mutually_exclusive_group()
    changes.add_argument('--enqueue', action='store_true', help='Explicitly queue one existing Memory with no reading job')
    changes.add_argument('--retry', action='store_true', help='Explicitly retry one failed current-revision job')
    args = parser.parse_args(argv)
    if (args.enqueue or args.retry) and not args.run:
        parser.error('--enqueue/--retry requires --run')
    if args.memory_id and not re.fullmatch('[a-f0-9]{64}', args.memory_id):
        parser.error('invalid memory ID')
    if not args.run:
        print(json.dumps({'mode': 'offline', 'database_written': False, 'provider_calls': 0}))
        return 0
    connection = None
    try:
        settings = get_settings(); uid = target_uid(settings, args.uid)
        connection = DatabaseConnection(settings); connection.open()
        if connection.database is None:
            raise ValueError('database_unavailable')
        result = inspect_job(connection.database, uid, settings.gemini_model, args.memory_id,
            enqueue=args.enqueue, retry=args.retry)
        print(json.dumps({'state': 'succeeded', 'target_uid': uid, 'provider_calls': 0, **result}))
        return 0
    except Exception as exc:
        safe = {'memory_unavailable', 'job_not_queueable', 'database_unavailable'}
        print(json.dumps({'state': 'failed', 'reason': str(exc) if str(exc) in safe else 'storage_unavailable',
            'provider_calls': 0, 'database_write_may_have_occurred': args.enqueue or args.retry,
            'automatic_retry': False}))
        return 1
    finally:
        if connection is not None:
            connection.close()


if __name__ == '__main__':
    raise SystemExit(main())
