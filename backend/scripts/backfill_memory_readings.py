"""Read-only tree backfill plan; --run --save generates one bounded batch and stores reading_tree only."""
import argparse
import json
import re

from app.core.config import get_settings
from app.db import DatabaseConnection
from app.repositories.analyses import AnalysesRepository
from app.repositories.memories import MemoriesRepository
from app.services.gemini import GeminiError, GeminiExtractor
from app.services.memory_capture import MemoryCaptureService
from app.services.memory_reading import MemoryReadingService
from app.services.memory_tree_preview import PROMPT_VERSION
from app.services.memory_versions import MemoryVersionsService
from scripts.backfill_memory_embeddings import target_uid


class CountedProvider:
    def __init__(self, provider):
        self.provider, self.attempts = provider, 0

    def generate(self, *args, **kwargs):
        if self.attempts:
            raise ValueError('call_budget_exceeded')
        self.attempts += 1
        return self.provider.generate(*args, **kwargs)


def plan(reader, service, uid, limit, after=None):
    query = {'user_uid': uid, 'lifecycle': 'candidate'}
    if after:
        query['_id'] = {'$gt': after}
    scanned = list(reader.memories.collection.find(query).sort([('_id', 1)]).limit(limit + 1))
    if any(row.get('user_uid') != uid for row in scanned):
        raise ValueError('invalid_selection')
    eligible = reader.get_eligible_many(uid, scanned[:limit])
    by_id = {row['_id']: row for row in eligible if row.get('user_uid') == uid}
    rows = [by_id[row['_id']] for row in scanned[:limit] if row['_id'] in by_id]
    missing = [row for row in rows if not service.current(row)]
    service.inputs(uid, missing)  # No model or writes, including budget validation.
    return rows, {'items': [{'memory_id': row['_id'], 'action': 'skip_source_unavailable'
        if row['_id'] not in by_id else 'reuse' if service.current(by_id[row['_id']]) else 'generate'}
        for row in scanned[:limit]], 'planned_provider_calls_max': int(bool(missing)),
        'more_memories_outside_batch': len(scanned) > limit,
        'next_after_memory_id': scanned[limit - 1]['_id'] if len(scanned) > limit else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--save', action='store_true')
    parser.add_argument('--uid', help='Defaults to admin; other accounts require existing AI/Atlas allowlists.')
    parser.add_argument('--limit', type=int, choices=range(1, 11), default=10)
    parser.add_argument('--after')
    args = parser.parse_args(argv)
    if args.save and not args.run:
        parser.error('--save requires --run')
    if args.after and not re.fullmatch('[a-f0-9]{64}', args.after):
        parser.error('invalid --after')
    if not args.run:
        print(json.dumps({'mode': 'offline', 'database_written': False, 'provider_calls': 0}))
        return 0
    connection, provider, writes_started = None, None, False
    try:
        settings = get_settings(); uid = target_uid(settings, args.uid)
        connection = DatabaseConnection(settings); connection.open(); db = connection.database
        if db is None:
            raise ValueError('database_unavailable')
        reader = MemoryVersionsService(MemoryCaptureService(db['records'], AnalysesRepository(db['analyses']), None, ''),
            MemoriesRepository(db['memories']))
        provider = CountedProvider(GeminiExtractor(settings.gemini_api_key, settings.gemini_model))
        service = MemoryReadingService(reader, provider, settings.gemini_model)
        rows, details = plan(reader, service, uid, args.limit, args.after)
        result = {'state': 'succeeded', 'mode': 'save' if args.save else 'readonly_preview',
            'target_uid': uid, 'database': settings.mongodb_database, 'prompt_version': PROMPT_VERSION,
            **details, 'provider_calls': 0, 'database_written': False, 'automatic_retry': False}
        if args.save:
            writes_started = bool(details['planned_provider_calls_max'])
            result['completed'] = service.save(uid, rows)
            result['provider_calls'] = provider.attempts
            result['database_written'] = any(row['state'] == 'saved' for row in result['completed'])
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        safe = {'sources_changed', 'invalid_selection', 'input_limit', 'database_unavailable'}
        reason = exc.reason if isinstance(exc, GeminiError) else str(exc) if str(exc) in safe else 'reading_backfill_failed'
        print(json.dumps({'state': 'failed', 'reason': reason,
            'provider_calls': provider.attempts if provider else 0,
            'database_written_may_be_partial': writes_started, 'automatic_retry': False}))
        return 1
    finally:
        if connection is not None:
            connection.close()


if __name__ == '__main__':
    raise SystemExit(main())
