import json
import stat
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from bson import ObjectId

from app.services.memory_display_preview import collect_inputs, generate, recheck
from scripts.preview_memory_display import main, save_report


@pytest.fixture
def sample():
    rid = str(ObjectId())
    row = {'_id': 'm1', 'user_uid': 'owner', 'revision': 1, 'lifecycle': 'candidate',
        'versions': [{'revision': 1, 'content': {'text': '目前內容', 'status': 'considering',
            'evidence': {'type': 'explicit', 'sources': [{'record_id': rid, 'quote': '原話'}]}}}]}
    reader = Mock()
    cursor = reader.memories.collection.find.return_value.sort.return_value
    cursor.limit.return_value = [row]
    reader.get_eligible_many.side_effect = lambda uid, rows: rows
    reader.get_eligible.return_value = row
    reader.capture.records.find.return_value = [{'_id': ObjectId(rid), 'user_uid': 'owner',
        'content': '完整原話', 'created_at': datetime.now(timezone.utc)}]
    return reader, row


def test_selection_reads_owned_full_sources_without_writes(sample):
    reader, row = sample
    items, expected = collect_inputs(reader, 'owner')
    assert items[0]['original_records'][0]['content'] == '完整原話'
    assert reader.memories.collection.find.call_args.args[0]['user_uid'] == 'owner'
    assert reader.capture.records.find.call_args.args[0]['deleted_at'] is None
    assert reader.memories.collection.find.return_value.sort.return_value.limit.call_args.args == (100,)
    recheck(reader, 'owner', expected)
    row['revision'] = 2
    with pytest.raises(ValueError, match='sources_changed'):
        recheck(reader, 'owner', expected)


def test_wrong_owner_rejected_before_provider(sample):
    reader, row = sample
    row['user_uid'] = 'other'
    with pytest.raises(ValueError, match='owner_mismatch'):
        collect_inputs(reader, 'owner')


@pytest.mark.parametrize('case', ['deleted', 'foreign', 'changed_quote', 'over_budget', 'ineligible'])
def test_excludes_unusable_sources(sample, case):
    reader, row = sample
    record = reader.capture.records.find.return_value[0]
    if case == 'deleted':
        reader.capture.records.find.return_value = []
    elif case == 'foreign':
        record['user_uid'] = 'other'
    elif case == 'changed_quote':
        record['content'] = 'different'
    elif case == 'over_budget':
        record['content'] = '原話' * 20000
    else:
        reader.get_eligible_many.return_value = []
        reader.get_eligible_many.side_effect = None
    assert collect_inputs(reader, 'owner') == ([], {})


@pytest.mark.parametrize('output', [
    {'items': [{'memory_id': 'other', 'display_text': '摘要'}]},
    {'items': [{'memory_id': 'm1', 'display_text': ' '}]},
    {'items': [{'memory_id': 'm1', 'display_text': 'a' * 121}]},
    {'items': [{'memory_id': 'm1', 'display_text': '摘要', 'extra': True}]},
    {'items': [{'memory_id': 'm1', 'display_text': '摘要'}] * 2},
])
def test_invalid_result_no_retry(output):
    provider = Mock()
    provider.generate.return_value = output
    with pytest.raises(ValueError):
        generate(provider, [{'memory_id': 'm1'}])
    assert provider.generate.call_count == 1


def test_one_call_preserves_id_mapping():
    provider = Mock()
    provider.generate.return_value = {'items': [{'memory_id': 'm1', 'display_text': '邀約，參加待定'}]}
    assert generate(provider, [{'memory_id': 'm1'}]) == {'m1': '邀約，參加待定'}
    assert provider.generate.call_count == 1


def test_private_report_escapes_all_content(tmp_path):
    report = {'items': [{'original_records': [{'content': '<script>alert(1)</script>'}],
        'current': {'text': '<img src=x>'}, 'display_text': '<iframe>'}]}
    paths = save_report(report, tmp_path / 'private')
    assert json.loads(paths[0].read_text()) == report
    page = paths[1].read_text()
    assert '<script>' not in page and '<img' not in page and '<iframe>' not in page
    assert '&lt;script&gt;' in page
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in paths)


def test_offline_default_no_db_or_provider(monkeypatch, capsys):
    connection = Mock()
    monkeypatch.setattr('scripts.preview_memory_display.DatabaseConnection', connection)
    assert main([]) == 0
    connection.assert_not_called()
    assert json.loads(capsys.readouterr().out)['provider_calls'] == 0


def test_generate_requires_explicit_run():
    with pytest.raises(SystemExit):
        main(['--generate'])


@pytest.mark.parametrize('mode', ['preview', 'generate', 'changed', 'provider_failed'])
def test_cli_readonly_and_failure_gates(monkeypatch, capsys, mode):
    import scripts.preview_memory_display as cli
    settings = Mock(admin_uid='owner', gemini_api_key='test', gemini_model='gemini-test')
    monkeypatch.setattr(cli, 'get_settings', lambda: settings)
    monkeypatch.setattr(cli, 'target_uid', lambda settings, requested: 'owner')
    connection = Mock()
    monkeypatch.setattr(cli, 'DatabaseConnection', lambda settings: connection)
    connection.database = {'records': Mock(), 'analyses': Mock(), 'memories': Mock()}
    monkeypatch.setattr(cli, 'MemoryVersionsService', Mock())
    monkeypatch.setattr(cli, 'collect_inputs', lambda *args: ([{'memory_id': 'm1'}], {'m1': {}}))
    check = Mock(side_effect=ValueError('sources_changed') if mode == 'changed' else None)
    monkeypatch.setattr(cli, 'recheck', check)
    generator = Mock(return_value={'m1': '摘要'})
    if mode == 'provider_failed':
        generator.side_effect = cli.GeminiError('read_timeout')
    monkeypatch.setattr(cli, 'generate', generator)
    save = Mock(return_value=('private.json', 'private.html'))
    monkeypatch.setattr(cli, 'save_report', save)
    code = main(['--run'] + ([] if mode == 'preview' else ['--generate']))
    output = json.loads(capsys.readouterr().out)
    assert output['database_written'] is False
    assert code == int(mode in {'changed', 'provider_failed'})
    assert generator.call_count == int(mode in {'generate', 'provider_failed'})
    assert save.call_count == int(mode == 'generate')
    assert check.call_count == (2 if mode == 'generate' else 0 if mode == 'preview' else 1)
    connection.close.assert_called_once()
    for collection in connection.database.values():
        assert not collection.insert_one.called and not collection.update_one.called
        assert not collection.delete_many.called


def test_topic_selection_checks_current_version_not_only_old_topic(sample):
    reader, row = sample
    row['versions'][-1]['content']['topics'] = ['旅行']
    assert len(collect_inputs(reader, 'owner', topic='旅行')[0]) == 1
    assert reader.memories.collection.find.call_args.args[0]['versions.content.topics'] == '旅行'
    row['versions'][-1]['content']['topics'] = ['心理']
    assert collect_inputs(reader, 'owner', topic='旅行') == ([], {})
