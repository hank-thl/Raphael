"""Explicit bookmarks of currently valid saved answers. No model calls or capture jobs."""
from app.services.answer_provenance import conversation_snapshot, snapshot_fingerprint, version
from app.schemas.answer_v3 import VERSION as V3
from app.services.source_graph import MAX_DEPTH, MAX_NODES
from app.repositories.knowledge_jobs import KnowledgeJobs
from app.services.knowledge_reading import current_tree, SAFE_ERRORS


class KnowledgeService:
    def __init__(self, repository, conversations, *, embedding_uids=frozenset()):
        self.repository, self.conversations = repository, conversations
        self.embedding_uids = frozenset(embedding_uids)
        if getattr(conversations, 'knowledge_repository', None) is None:
            conversations.knowledge_repository = repository

    def source(self, uid, request_id):
        row = self.conversations.repository.get(uid, request_id)
        if row is None or row.get('user_uid') != uid:
            raise ValueError('source_unavailable')
        if version(row) == V3:
            # Reserve a node/layer for the new bookmark itself.
            self.conversations.source_graph(max_depth=MAX_DEPTH-1, max_nodes=MAX_NODES-1).conversation(uid, row)
        else:
            public = self.conversations.public(uid, [row])
            if not public or public[0]['state'] != 'succeeded' or public[0]['answer'] is None:
                raise ValueError('source_unavailable')
        snapshot = conversation_snapshot(row)
        return snapshot, snapshot_fingerprint(snapshot)

    def status(self, uid, request_id):
        row = self.repository.get(uid, request_id)
        if row is None or row.get('deleted_at') is not None:
            return {'saved': False}
        _, fingerprint = self.source(uid, request_id)
        saved = row['source_fingerprint'] == fingerprint
        return {'saved': saved}

    def save(self, uid, request_id):
        snapshot, fingerprint = self.source(uid, request_id)
        existing = self.repository.get(uid, request_id)
        if existing and existing['source_fingerprint'] != fingerprint:
            raise ValueError('source_conflict')
        row = self.repository.save(uid, request_id, snapshot, fingerprint)
        KnowledgeJobs(self.repository.collection).enqueue(row)
        if uid in self.embedding_uids:
            from app.repositories.knowledge_embedding_jobs import KnowledgeEmbeddingJobs
            KnowledgeEmbeddingJobs(self.repository.collection).enqueue(row)
        # Fresh validation after the write. No stale answer content is returned.
        return self.status(uid, request_id)

    def remove(self, uid, request_id):
        # Allow removing a bookmark even after its source becomes invalid.
        self.repository.remove(uid, request_id)
        return {'saved': False}

    def eligible_item(self, uid, request_id):
        row = self.repository.get(uid, request_id)
        if not row or row.get('user_uid') != uid or row.get('deleted_at') is not None:
            raise ValueError('source_unavailable')
        if version(row['snapshot']) == V3:
            return self.conversations.source_graph().knowledge(uid, row['_id'])
        _, fingerprint = self.source(uid, request_id)
        if fingerprint != row['source_fingerprint']: raise ValueError('source_unavailable')
        return row

    def item(self, uid, request_id, model):
        row = self.eligible_item(uid, request_id)
        tree = current_tree(row, model)
        job = row.get('reading_processing', {})
        return {'id': row['_id'], 'request_id': row['request_id'], 'created_at': row['created_at'],
            'question': row['snapshot']['question'], 'answer': row['snapshot']['answer'],
            'processing': row['snapshot'].get('processing'), 'reading_tree': tree,
            'reading_state': 'succeeded' if tree else ('failed' if job.get('state') == 'succeeded' else job.get('state', 'not_requested')),
            'generated_at': row.get('reading_tree', {}).get('generated_at') if tree else None,
            'reading_error': job.get('error') if job.get('error') in SAFE_ERRORS else None}

    def page(self, uid, limit, cursor, model, *, topic=None, unclassified=False):
        from app.repositories.conversations import encode_cursor
        rows = self.repository.page(uid, limit, cursor)
        items = []
        for row in rows[:limit]:
            try: item = self.item(uid, row['request_id'], model)
            except ValueError: continue
            names = item['reading_tree']['topics'] if item['reading_tree'] else []
            if topic is not None and topic not in names: continue
            if unclassified and names: continue
            items.append(item)
        return {'items': items, 'next_cursor': encode_cursor(rows[limit-1]) if len(rows) > limit else None}

    def request_reading(self, uid, request_id, model):
        row = self.eligible_item(uid, request_id)
        if current_tree(row, model): return {'queued': False}
        jobs = KnowledgeJobs(self.repository.collection)
        jobs.expire(uid)
        row = self.eligible_item(uid, request_id)
        return {'queued': jobs.enqueue(row, retry=True) is not None}

    def reference(self, uid, knowledge_id, passage_index):
        row = self.conversations.source_graph().knowledge(uid, knowledge_id)
        passages = row['snapshot']['answer']['passages']
        if type(passage_index) is not int or not 0 <= passage_index < len(passages):
            raise ValueError('source_unavailable')
        passage = passages[passage_index]
        return {'knowledge_id': row['_id'], 'request_id': row['request_id'], 'passage_index': passage_index,
            'question': row['snapshot']['question'], 'text': passage['text'], 'basis': passage['basis'],
            'sources': passage['sources'], 'knowledge_sources': passage.get('knowledge_sources', [])}
