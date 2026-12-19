"""Request-local bounded validation, without recursively calling public Services."""
from bson import ObjectId
from bson.errors import InvalidId
from app.repositories.conversations import identifier as turn_id
from app.repositories.knowledge import identifier as knowledge_id
from app.schemas.answer_v3 import VERSION
from app.services.answer_provenance import parse_answer, version, conversation_snapshot, snapshot_fingerprint, record_fingerprint
from app.services.memory_capture import digest

MAX_DEPTH = 8
MAX_NODES = 40


class SourceGraph:
    def __init__(self, conversations, knowledge, reader, *, max_depth=MAX_DEPTH, max_nodes=MAX_NODES):
        self.conversations, self.knowledge_repository, self.reader = conversations, knowledge, reader
        self.max_depth, self.max_nodes = max_depth, max_nodes
        self.active, self.visited, self.complete = set(), set(), {}

    def _node(self, uid, kind, key, depth, load):
        node = (uid, kind, key)
        if depth > self.max_depth: raise ValueError('source_depth_limit')
        if node in self.active: raise ValueError('source_cycle')
        if node in self.complete:
            result, height = self.complete[node]
            if depth + height - 1 > self.max_depth: raise ValueError('source_depth_limit')
            return result, height
        self.visited.add(node)
        if len(self.visited) > self.max_nodes: raise ValueError('source_node_limit')
        self.active.add(node)
        try:
            result, height = load(depth)
            if depth + height - 1 > self.max_depth: raise ValueError('source_depth_limit')
            self.complete[node] = (result, height)
            return result, height
        except (KeyError, TypeError, AttributeError, InvalidId):
            raise ValueError('source_unavailable') from None
        finally: self.active.remove(node)

    def conversation(self, uid, row):
        return self._conversation(uid, row, 1)[0]

    def knowledge(self, uid, identifier):
        return self._knowledge(uid, identifier, 1)[0]

    def _conversation(self, uid, row, depth):
        def load(level):
            if (row.get('user_uid') != uid or row.get('state') != 'succeeded'
                    or row['_id'] != turn_id(uid, row['request_id'])): raise ValueError('source_unavailable')
            raw = row.get('record_inputs', [])
            if not isinstance(raw, list) or len(raw) > 20: raise ValueError('source_input_limit')
            if row.get('source_record_id') and row['source_record_id'] not in {r['record_id'] for r in raw}:
                raise ValueError('source_unavailable')
            for ref in raw:
                record = self.reader.capture.records.find_one({'_id': ObjectId(ref['record_id']), 'user_uid': uid, 'deleted_at': None})
                if (record is None or record.get('user_uid') != uid or record.get('deleted_at') is not None
                        or record_fingerprint(record) != ref['fingerprint']): raise ValueError('source_unavailable')
            inputs = row.get('inputs', [])
            if not isinstance(inputs, list) or len(inputs) > 50: raise ValueError('source_input_limit')
            ids = [ref['memory_id'] for ref in inputs]
            if len(set(ids)) != len(ids): raise ValueError('duplicate_source')
            memories = []
            if ids:
                rows = list(self.reader.memories.collection.find({'user_uid': uid, 'lifecycle': 'candidate', '_id': {'$in': ids}}))
                memories = self.reader.get_eligible_many(uid, rows)
            by_id = {m['_id']: m for m in memories if m.get('user_uid') == uid and m['_id'] in ids}
            for ref in inputs:
                memory = by_id.get(ref['memory_id'])
                if memory is None or digest([memory['revision'], [v['content'] for v in memory['versions']]]) != ref['fingerprint']:
                    raise ValueError('source_unavailable')
            answer = parse_answer(row['answer'], row.get('processing'))
            knowledge_inputs = row.get('knowledge_inputs', [])
            if not isinstance(knowledge_inputs, list) or len(knowledge_inputs) > 20: raise ValueError('source_input_limit')
            if version(row) != VERSION:
                if knowledge_inputs: raise ValueError('unknown_knowledge_contract')
                answer.validate_sources(list(by_id.values()))
                return {'answer': answer, 'knowledge': []}, 1
            views, seen, height = [], set(), 1
            for ref in knowledge_inputs:
                kid = ref['knowledge_id']
                if kid in seen: raise ValueError('duplicate_source')
                seen.add(kid)
                item, child_height = self._knowledge(uid, kid, level+1)
                indexes = ref['passage_indexes']
                if (item['source_fingerprint'] != ref['source_fingerprint'] or not isinstance(indexes, list)
                        or not 1 <= len(indexes) <= 10 or len(set(indexes)) != len(indexes)):
                    raise ValueError('source_unavailable')
                views.append({**item, 'passage_indexes': indexes})
                height = max(height, child_height+1)
            answer.validate_sources(list(by_id.values()), views)
            return {'answer': answer, 'knowledge': views}, height
        return self._node(uid, 'conversation', row['_id'], depth, load)

    def _knowledge(self, uid, identifier, depth):
        def load(level):
            if self.knowledge_repository is None: raise ValueError('source_unavailable')
            row = self.knowledge_repository.get_by_id(uid, identifier)
            if (row is None or row.get('user_uid') != uid or row.get('deleted_at') is not None
                    or row.get('_id') != identifier or knowledge_id(uid, row['request_id']) != identifier):
                raise ValueError('source_unavailable')
            source = self.conversations.get(uid, row['request_id'])
            if source is None: raise ValueError('source_unavailable')
            _, height = self._conversation(uid, source, level+1)
            fingerprint = snapshot_fingerprint(conversation_snapshot(source))
            if fingerprint != row['source_fingerprint'] or snapshot_fingerprint(row['snapshot']) != fingerprint:
                raise ValueError('source_unavailable')
            return row, height+1
        return self._node(uid, 'knowledge', identifier, depth, load)
