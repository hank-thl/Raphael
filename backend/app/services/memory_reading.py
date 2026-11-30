"""Version-bound reading-tree cache; canonical revisions and embeddings are untouched."""
from datetime import datetime, timezone

from bson import ObjectId

from app.services.memory_answer import MemoryAnswerService
from app.services.memory_display_preview import recheck
from app.services.memory_tree_preview import CONTRACT_VERSION, PROMPT_VERSION, generate_tree, encode_tree_inputs, validate_trees


class MemoryReadingService:
    def __init__(self, reader, provider, model):
        self.reader, self.provider, self.model = reader, provider, model

    def inputs(self, uid, rows):
        if not uid or len(rows) > 10 or any(row.get('user_uid') != uid for row in rows):
            raise ValueError('invalid_selection')
        eligible = self.reader.get_eligible_many(uid, rows)
        if len(eligible) != len(rows):
            raise ValueError('sources_changed')
        items, expected = [], {}
        for row in eligible:
            content = row['versions'][-1]['content']
            ids = list(dict.fromkeys(s['record_id'] for s in content['evidence']['sources']))
            records = self.reader.capture.records.find({'user_uid': uid, 'deleted_at': None,
                '_id': {'$in': [ObjectId(key) for key in ids]}})
            by_id = {str(r['_id']): r for r in records if r.get('user_uid') == uid}
            if any(key not in by_id for key in ids) or any(
                s['quote'] not in by_id[s['record_id']]['content'] for s in content['evidence']['sources']):
                raise ValueError('sources_changed')
            items.append({'memory_id': row['_id'], 'revision': row['revision'], 'current': content,
                'original_records': [{'record_id': key, 'content': by_id[key]['content'],
                    'created_at': by_id[key]['created_at'].isoformat()} for key in ids]})
            expected[row['_id']] = MemoryAnswerService.dependency(row)
        if items:
            encode_tree_inputs(items)  # Preflight before any provider call.
        return items, expected

    def current(self, row):
        saved = row.get('reading_tree')
        if not isinstance(saved, dict):
            return False
        matches = (saved.get('revision') == row['revision']
            and saved.get('fingerprint') == MemoryAnswerService.dependency(row)['fingerprint']
            and saved.get('prompt_version') == PROMPT_VERSION
            and saved.get('contract_version') == CONTRACT_VERSION
            and saved.get('model') == self.model and isinstance(saved.get('tree'), dict))
        if not matches:
            return False
        try:
            validate_trees({'items': [{'memory_id': row['_id'], **saved['tree']}]},
                [{'memory_id': row['_id'], 'current': row['versions'][-1]['content']}])
            return True
        except (ValueError, TypeError, KeyError):
            return False

    def save(self, uid, rows, *, expected_snapshot=None, checkpoint=lambda: None, write_guard=None):
        checkpoint()
        if not uid or len(rows) > 10 or any(row.get('user_uid') != uid for row in rows):
            raise ValueError('invalid_selection')
        # Re-read rather than trusting an earlier preview or caller snapshot.
        fresh = [self.reader.get_eligible(uid, row['_id']) for row in rows]
        if any(row is None or row.get('user_uid') != uid or row.get('lifecycle') != 'candidate' for row in fresh):
            raise ValueError('sources_changed')
        if expected_snapshot is not None and {row['_id']: MemoryAnswerService.dependency(row) for row in fresh} != expected_snapshot:
            raise ValueError('sources_changed')
        checkpoint()
        missing = [row for row in fresh if not self.current(row)]
        result = [{'memory_id': row['_id'], 'state': 'reused'} for row in fresh if self.current(row)]
        if not missing:
            return result
        items, expected = self.inputs(uid, missing)
        recheck(self.reader, uid, expected)
        checkpoint()
        trees = generate_tree(self.provider, items)
        recheck(self.reader, uid, expected)
        checkpoint()
        for row in missing:
            recheck(self.reader, uid, expected)
            checkpoint()
            saved = {'revision': row['revision'], 'fingerprint': expected[row['_id']]['fingerprint'],
                'prompt_version': PROMPT_VERSION, 'contract_version': CONTRACT_VERSION, 'model': self.model,
                'generated_at': datetime.now(timezone.utc), 'tree': trees[row['_id']]}
            # Reject a concurrent canonical edit; never change updated_at/revision/processing.
            query = {'_id': row['_id'], 'user_uid': uid, 'lifecycle': 'candidate',
                'revision': row['revision'], 'versions': row['versions'], 'reading_tree': row.get('reading_tree')}
            if write_guard is not None:
                if len(rows) != 1:
                    raise ValueError('invalid_selection')
                query.update(write_guard())
            matched = self.reader.memories.collection.update_one(query, {'$set': {'reading_tree': saved}})
            if matched.matched_count != 1:
                raise ValueError('sources_changed')
            result.append({'memory_id': row['_id'], 'state': 'saved'})
        # Cross-collection source deletion cannot be locked by a Memory CAS.
        # Any later reader must validate sources and fingerprint before using this derived cache.
        recheck(self.reader, uid, expected)
        checkpoint()
        return result
