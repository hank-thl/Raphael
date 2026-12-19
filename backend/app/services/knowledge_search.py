"""Read-only standalone Atlas search of verified AI-answer spans, not a chatbot."""
import hashlib
import json
import math
from pathlib import Path
from app.services.embeddings import DIMENSIONS, PROFILE, normalize
from app.services.knowledge_embeddings import KnowledgeEmbeddingError, SPLIT_VERSION

INDEX_NAME = 'knowledge_vector_v1'
INDEX_FILE = Path(__file__).resolve().parents[2] / 'config' / 'knowledge_vector_index.json'
MAX_HITS = 30


class KnowledgeSearchError(ValueError): pass


def check_index(collection):
    indexes = list(collection.list_search_indexes(name=INDEX_NAME))
    if len(indexes) != 1 or indexes[0].get('queryable') is not True:
        raise KnowledgeSearchError('index_not_ready')
    index = indexes[0]
    canonical = lambda fields: sorted(json.dumps(field, sort_keys=True) for field in fields)
    if (index.get('type') != 'vectorSearch' or index.get('status') != 'READY'
            or canonical(index.get('latestDefinition', {}).get('fields', []))
                != canonical(json.loads(INDEX_FILE.read_text())['fields'])):
        raise KnowledgeSearchError('index_definition_mismatch')


def search_pipeline(uid, vector):
    if not isinstance(uid, str) or not uid.strip(): raise KnowledgeSearchError('owner_required')
    return [{'$vectorSearch': {'index': INDEX_NAME, 'path': 'vector', 'queryVector': list(normalize(list(vector))),
        'exact': True, 'limit': MAX_HITS, 'filter': {'user_uid': {'$eq': uid}, 'profile': {'$eq': PROFILE},
            'task': {'$eq': 'RETRIEVAL_DOCUMENT'}, 'split_version': {'$eq': SPLIT_VERSION}}}},
        {'$project': {key: 1 for key in ('_id', 'user_uid', 'request_id', 'knowledge_id', 'source_fingerprint',
            'passage_index', 'start', 'end', 'basis', 'split_version', 'text_hash', 'profile', 'task', 'model', 'dimensions')}
            | {'score': {'$meta': 'vectorSearchScore'}}}]


class KnowledgeSearchService:
    def __init__(self, collection, embeddings, embedder):
        self.collection, self.embeddings, self.embedder = collection, embeddings, embedder

    def search(self, uid, question, *, limit=5):
        if not isinstance(uid, str) or not uid.strip(): raise KnowledgeSearchError('owner_required')
        if type(limit) is not int or not 1 <= limit <= 10: raise KnowledgeSearchError('invalid_limit')
        # Index readiness must be checked by the caller before this paid query.
        result = self.embedder.query(question)
        return self.search_with_embedding(uid, question, result, limit=limit)

    def search_with_embedding(self, uid, question, result, *, limit=5):
        if not isinstance(uid, str) or not uid.strip(): raise KnowledgeSearchError('owner_required')
        if type(limit) is not int or not 1 <= limit <= 10: raise KnowledgeSearchError('invalid_limit')
        if (result.task != 'RETRIEVAL_QUERY' or result.profile != PROFILE
                or result.text_hash != hashlib.sha256(question.encode()).hexdigest()):
            raise KnowledgeSearchError('embedding_mismatch')
        hits = list(self.collection.aggregate(search_pipeline(uid, result.vector), maxTimeMS=10000))
        if len(hits) > MAX_HITS: raise KnowledgeSearchError('invalid_search_result')
        candidates = [hit for hit in hits if hit.get('user_uid') == uid and hit.get('profile') == PROFILE
            and hit.get('task') == 'RETRIEVAL_DOCUMENT' and hit.get('split_version') == SPLIT_VERSION
            and isinstance(hit.get('request_id'), str)]
        current = self.embeddings.current_many(uid, list(dict.fromkeys(h['request_id'] for h in candidates)))
        covered = [hit['_id'] for hit in candidates if hit.get('_id') in current and all(
            hit.get(k) == v for k, v in current[hit['_id']].items() if k not in {'vector', 'created_at'})]
        selected, seen, rejected = [], set(), len(hits)-len(candidates)
        # Source snapshots are fetched afresh after all cache reads.
        snapshots = {}
        for hit in candidates:
            cached = current.get(hit.get('_id'))
            if cached is None or any(hit.get(k) != v for k, v in cached.items() if k not in {'vector', 'created_at'}):
                rejected += 1; continue
            score = hit.get('score')
            if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
                raise KnowledgeSearchError('invalid_search_result')
            key = (hit['knowledge_id'], hit['passage_index'])
            if key in seen: continue
            rid = hit['request_id']
            if rid not in snapshots: snapshots[rid] = self.embeddings.snapshot(uid, rid)
            row, parts = snapshots[rid]
            valid = {m['_id']: m for m, _ in parts}
            if hit['_id'] not in valid or any(cached.get(k) != v for k, v in valid[hit['_id']].items()):
                raise KnowledgeEmbeddingError('sources_changed')
            passage = row['snapshot']['answer']['passages'][hit['passage_index']]
            selected.append({'knowledge_id': row['_id'], 'request_id': rid, 'passage_index': hit['passage_index'],
                'source_fingerprint': row['source_fingerprint'], 'score': score, 'basis': passage['basis'],
                'text': passage['text'], 'sources': passage['sources'], 'matched_start': hit['start'], 'matched_end': hit['end']})
            seen.add(key)
            if len(selected) == limit: break
        for rid, (_, parts) in snapshots.items(): self.embeddings.recheck(uid, rid, parts)
        return {'results': selected, 'covered_chunk_ids': covered, 'candidate_count': len(hits), 'rejected_count': rejected,
            'candidate_cap_reached': len(hits) == MAX_HITS, 'relevance_verified': False}
