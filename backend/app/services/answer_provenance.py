"""Version dispatch and immutable provenance shared by answers and bookmarks."""
from app.schemas.answer_v3 import VERSION, MixedAnswer
from app.schemas.memory_answer import MemoryAnswer
from app.services.memory_capture import digest


def version(row):
    return (row.get('processing') or {}).get('version')


def parse_answer(answer, processing=None):
    contract = (processing or {}).get('version')
    if contract == VERSION: return MixedAnswer.model_validate(answer)
    if contract not in (None, 'memory-answer-v1', 'memory-answer-v2'): raise ValueError('Unknown answer version')
    return MemoryAnswer.model_validate(answer)


def conversation_snapshot(row):
    snapshot = {key: row.get(key) for key in ('question', 'answer', 'processing', 'created_at',
        'inputs', 'record_inputs', 'source_record_id')}
    if version(row) == VERSION: snapshot['knowledge_inputs'] = row.get('knowledge_inputs', [])
    return snapshot


def snapshot_fingerprint(snapshot):
    return digest({**snapshot, 'created_at': snapshot['created_at'].isoformat()})


def record_fingerprint(row):
    return digest([row['content'], row['created_at'].isoformat()])


def merge_knowledge_inputs(groups):
    merged = {}
    for refs in groups:
        if not isinstance(refs, list): raise ValueError('Invalid knowledge inputs')
        for ref in refs:
            kid, fingerprint, indexes = ref['knowledge_id'], ref['source_fingerprint'], ref['passage_indexes']
            if not isinstance(indexes, list) or not indexes: raise ValueError('Invalid knowledge inputs')
            old = merged.get(kid)
            if old and old['source_fingerprint'] != fingerprint: raise ValueError('Conflicting knowledge inputs')
            values = sorted(set((old or {}).get('passage_indexes', []) + indexes))
            if any(type(i) is not int or not 0 <= i <= 9 for i in values): raise ValueError('Invalid knowledge inputs')
            merged[kid] = {'knowledge_id': kid, 'source_fingerprint': fingerprint, 'passage_indexes': values}
            if len(merged) > 20: raise ValueError('Knowledge input limit')
    return list(merged.values())
