"""Default offline. --run previews admin bookmarks; --run --save --request-id explicitly writes one."""
import argparse
import json
from uuid import UUID

from app.core.config import get_settings
from app.db import DatabaseConnection
from app.services.embeddings import PROFILE
from app.services.knowledge_embeddings import KnowledgeEmbeddingError
from scripts.knowledge_vector_trial import build, safe_reason


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--save', action='store_true')
    parser.add_argument('--request-id')
    parser.add_argument('--limit', type=int, default=5)
    parser.add_argument('--max-calls', type=int, default=5)
    args = parser.parse_args(argv)
    if args.save and (not args.run or not args.request_id): parser.error('--save requires --run and --request-id')
    if not 1 <= args.limit <= 5 or not 0 <= args.max_calls <= 20: parser.error('limit: 1-5; max-calls: 0-20')
    if args.request_id:
        try:
            if str(UUID(args.request_id)) != args.request_id: raise ValueError()
        except ValueError: parser.error('invalid request ID')
    report = {'profile': PROFILE, 'collection': 'knowledge_embeddings', 'automatic_retry': False}
    if not args.run:
        print(json.dumps({**report, 'mode': 'offline', 'database_accessed': False,
            'database_written': False, 'provider_call_attempts': 0})); return 0
    connection = None; repository = None; provider = None
    try:
        settings = get_settings()
        if not settings.admin_uid or not settings.mongodb_uri or (args.save and not settings.gemini_api_key):
            raise KnowledgeEmbeddingError('not_configured')
        connection = DatabaseConnection(settings); connection.open(); db = connection.database
        if db is None: raise KnowledgeEmbeddingError('database_unavailable')
        knowledge, service, repository, provider = build(db, settings, budget=args.max_calls if args.save else 0)
        if args.request_id:
            ids = [args.request_id]; more = False
        else:
            rows = knowledge.repository.page(settings.admin_uid, args.limit)
            ids = [row['request_id'] for row in rows[:args.limit]]; more = len(rows) > args.limit
        plans = []
        for rid in ids:
            try: plans.append(service.plan(settings.admin_uid, rid))
            except KnowledgeEmbeddingError as exc:
                if args.request_id or str(exc) != 'source_unavailable': raise
                plans.append({'request_id': rid, 'state': 'source_unavailable'})
        result = service.save(settings.admin_uid, args.request_id, max_calls=args.max_calls) if args.save else None
        print(json.dumps({**report, 'state': 'succeeded', 'mode': 'save' if args.save else 'readonly_preview',
            'items': plans, 'more_bookmarks_outside_preview': more,
            'planned_provider_calls_max': sum(item.get('planned_provider_calls_max', 0) for item in plans),
            'provider_call_attempts': provider.attempts, 'database_written': repository.inserted_count > 0,
            'result': result}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({**report, 'state': 'failed', 'reason': safe_reason(exc),
            'provider_call_attempts': provider.attempts if provider else 0,
            'database_written': repository.inserted_count > 0 if repository else False,
            'database_write_may_have_occurred': repository.write_attempted if repository else False}))
        return 1
    finally:
        if connection is not None: connection.close()


if __name__ == '__main__': raise SystemExit(main())
