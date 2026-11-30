import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from scripts import memory_reading_jobs as cli
from test_memory_reading import ctx


def wire(monkeypatch, ctx):
    service, reader, _, memory = ctx
    collection = reader.memories.collection
    collection.find.return_value.sort.return_value.limit.return_value = [memory]
    monkeypatch.setattr(cli, 'MemoryVersionsService', lambda *args: reader)
    db = {'memories': collection, 'records': Mock(), 'analyses': Mock()}
    return service, reader, memory, collection, db


def test_latest_status_is_readonly_owner_scoped_and_not_requested_for_legacy(monkeypatch, ctx):
    _, reader, memory, collection, db = wire(monkeypatch, ctx)
    result = cli.inspect_job(db, 'owner', 'gemini-test')
    assert result['job']['state'] == 'not_requested' and not result['database_written']
    assert result['current_tree_available'] is False
    collection.find.assert_called_once_with({'user_uid': 'owner', 'lifecycle': 'candidate'})
    collection.find.return_value.sort.return_value.limit.assert_called_once_with(1)
    collection.update_one.assert_not_called()
    assert '原本文字' not in json.dumps(result)


@pytest.mark.parametrize('retry', [False, True])
def test_explicit_single_enqueue_or_retry_revalidates_sources(monkeypatch, ctx, retry):
    _, reader, memory, collection, db = wire(monkeypatch, ctx)
    if retry: memory['reading_processing'] = {'state': 'failed', 'revision': 1, 'attempts': 1}
    jobs = Mock(); jobs.enqueue.return_value = {**memory, 'reading_processing': {'state': 'pending', 'revision': 1}}
    monkeypatch.setattr(cli, 'ReadingJobsRepository', lambda coll: jobs)
    result = cli.inspect_job(db, 'owner', 'gemini-test', memory['_id'], enqueue=not retry, retry=retry)
    assert result['database_written'] is True and result['job']['state'] == 'pending'
    jobs.enqueue.assert_called_once_with('owner', memory, retry=retry)
    assert jobs.expire.call_count == int(retry)
    assert collection.find.call_args.args[0]['_id'] == memory['_id']
    reader.get_eligible.return_value = None; jobs.reset_mock()
    with pytest.raises(ValueError, match='memory_unavailable'):
        cli.inspect_job(db, 'owner', 'gemini-test', enqueue=True)
    jobs.enqueue.assert_not_called()


def test_valid_existing_tree_not_requeued(monkeypatch, ctx):
    service, reader, memory, collection, db = wire(monkeypatch, ctx)
    service.save('owner', [memory])
    memory['reading_tree'] = collection.update_one.call_args.args[1]['$set']['reading_tree']
    jobs = Mock(); monkeypatch.setattr(cli, 'ReadingJobsRepository', lambda coll: jobs)
    result = cli.inspect_job(db, 'owner', 'gemini-test', enqueue=True)
    assert result['current_tree_available'] and not result['database_written']
    jobs.enqueue.assert_not_called()


def test_foreign_owner_rejected(monkeypatch, ctx):
    _, reader, memory, _, db = wire(monkeypatch, ctx)
    memory['user_uid'] = 'other'
    with pytest.raises(ValueError, match='memory_unavailable'):
        cli.inspect_job(db, 'owner', 'gemini-test')
    reader.get_eligible.assert_not_called()


def test_offline_and_explicit_mutation_gates(monkeypatch, capsys):
    blocked = Mock(side_effect=AssertionError('no DB'))
    monkeypatch.setattr(cli, 'get_settings', blocked)
    monkeypatch.setattr(cli, 'DatabaseConnection', blocked)
    assert cli.main([]) == 0
    assert json.loads(capsys.readouterr().out)['provider_calls'] == 0
    for args in [['--enqueue'], ['--retry'], ['--run', '--enqueue', '--retry']]:
        with pytest.raises(SystemExit): cli.main(args)
    blocked.assert_not_called()
