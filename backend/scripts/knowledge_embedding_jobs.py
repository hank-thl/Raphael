"""Inspect bookmark embedding coverage; explicitly enqueue one missing/failed job."""
import argparse
import json
from uuid import UUID

from app.core.config import get_settings
from app.db import DatabaseConnection
from app.repositories.knowledge_embedding_jobs import KnowledgeEmbeddingJobs
from app.services.knowledge_embedding_worker import SAFE_ERRORS
from scripts.knowledge_vector_trial import build, safe_reason


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--request-id', type=UUID)
    parser.add_argument('--enqueue', action='store_true', help='Explicitly queue/retry this one bookmark; no provider calls here')
    args = parser.parse_args(argv)
    if args.enqueue and (not args.run or args.request_id is None):
        parser.error('--enqueue requires --run and --request-id')
    if not args.run:
        print(json.dumps({'state': 'offline', 'database_accessed': False, 'provider_calls': 0}))
        return 0
    settings = get_settings()
    if not settings.admin_uid or not settings.mongodb_uri:
        print(json.dumps({'state': 'failed', 'reason': 'owner_or_database_not_configured'})); return 1
    if args.enqueue and not settings.knowledge_user_uids:
        print(json.dumps({'state': 'failed', 'reason': 'pilot_disabled'})); return 1
    connection = DatabaseConnection(settings)
    written = False
    try:
        connection.open()
        knowledge, embeddings, _, _ = build(connection.database, settings, budget=0)
        uid = settings.admin_uid
        rows = ([knowledge.eligible_item(uid, str(args.request_id))] if args.request_id else
                knowledge.repository.page(uid, 1)[:1])
        if not rows: raise ValueError('source_unavailable')
        row = rows[0]
        plan = embeddings.plan(uid, row['request_id'])
        jobs = KnowledgeEmbeddingJobs(knowledge.repository.collection)
        complete = plan['planned_provider_calls_max'] == 0
        if args.enqueue and not complete:
            # Expiration writes are explicit here; a status GET never mutates jobs.
            written = True
            jobs.expire(uid)
            row = knowledge.eligible_item(uid, row['request_id'])
            jobs.enqueue(row, retry=True)
            row = knowledge.eligible_item(uid, row['request_id'])
        job = row.get('embedding_processing', {})
        print(json.dumps({'state': 'succeeded', 'request_id': row['request_id'],
            'knowledge_id': row['_id'], 'current_vectors_complete': complete,
            'missing_chunk_count': plan['planned_provider_calls_max'],
            'job': {**{key: job.get(key) for key in ('state', 'attempts', 'profile')},
                'error': job.get('error') if job.get('error') in SAFE_ERRORS | {'embedding_failed'} else None},
            'database_written': written, 'provider_calls': 0, 'automatic_retry': False}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({'state': 'failed', 'reason': safe_reason(exc),
            'database_written': written, 'provider_calls': 0})); return 1
    finally:
        connection.close()


if __name__ == '__main__':
    raise SystemExit(main())
