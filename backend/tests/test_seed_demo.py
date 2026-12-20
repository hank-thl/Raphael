from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock

from bson import ObjectId, json_util
import pytest

from app.core.config import Settings
from scripts import seed_demo as cli

ANCHOR = date(2026, 12, 20)


def snapshot(uid='admin'):
    rows = {name: [{'_id': ObjectId() if name == 'records' else name+'-id',
        'user_uid': uid, 'content': 'synthetic old private content'}] for name in cli.COLLECTIONS}
    return {'database': 'demo-test', 'user_uid': uid, 'collections': rows}


def plan(*, queue=False, reset_all=True):
    data = snapshot()
    records = cli.seed_records(cli.load_fixture(), 'admin', ANCHOR, queue=queue)
    return cli.build_plan(data, records, email='demo@example.test', anchor=ANCHOR, queue=queue,
        reset_all=reset_all, project='test-project')


def test_fixture_is_fictional_chronological_and_matches_normal_record_shape():
    fixture = cli.load_fixture()
    rows = cli.seed_records(fixture, 'admin', ANCHOR)
    assert len(rows) == len(fixture['records']) and 1 <= len(rows) <= 30
    assert '虛構' in fixture['description']
    assert rows == sorted(rows, key=lambda r: r['created_at'])
    assert all(row['created_at'].tzinfo is not None and row['created_at'].date() < ANCHOR for row in rows)
    assert all(set(row) == {'_id', 'user_uid', 'content', 'created_at', 'deleted_at', 'chat_mode'} for row in rows)
    assert all(row['user_uid'] == 'admin' and row['chat_mode'] == 'record' for row in rows)
    assert '2027/01/15' in '\n'.join(row['content'] for row in rows)
    assert '2027/01/16' in '\n'.join(row['content'] for row in rows)
    assert len({row['_id'] for row in rows}) == len(rows)
    assert len(fixture['questions']) >= 5 and len(fixture['live_messages']) >= 2


def test_seed_ids_stable_by_owner_date_and_version_and_queue_is_explicit():
    fixture = cli.load_fixture()
    a = cli.seed_records(fixture, 'admin', ANCHOR)
    assert a == cli.seed_records(fixture, 'admin', ANCHOR)
    assert a[0]['_id'] != cli.seed_records(fixture, 'other', ANCHOR)[0]['_id']
    assert a[0]['_id'] != cli.seed_records(fixture, 'admin', ANCHOR+timedelta(days=1))[0]['_id']
    queued = cli.seed_records(fixture, 'admin', ANCHOR, queue=True)
    assert queued == cli.seed_records(fixture, 'admin', ANCHOR, queue=True)
    assert all(row['ai_processing']['state'] == 'pending' and row['ai_processing']['attempts'] == 0 for row in queued)
    assert all('ai_processing' not in row for row in a)


@pytest.mark.parametrize('change', ['duplicate_key', 'blank', 'large', 'future', 'wrong_type', 'empty'])
def test_invalid_fixture_rejected_without_partial_seed(tmp_path, change):
    data = cli.load_fixture()
    if change == 'duplicate_key': data['records'].append(deepcopy(data['records'][0]))
    if change == 'blank': data['records'][0]['content'] = ' '
    if change == 'large': data['records'][0]['content'] = 'a'*10001
    if change == 'future': data['records'][0]['day_offset'] = 1
    if change == 'wrong_type': data['records'][0]['day_offset'] = True
    if change == 'empty': data['records'] = []
    path = tmp_path/'fixture.json'; path.write_text(json.dumps(data))
    with pytest.raises(cli.DemoError): cli.load_fixture(path)


def test_offline_default_reads_no_identity_or_database(monkeypatch, capsys):
    monkeypatch.setattr(cli, 'get_settings', lambda: pytest.fail('No settings needed'))
    monkeypatch.setattr(cli, 'resolve_owner', lambda *a: pytest.fail('No Firebase'))
    monkeypatch.setattr(cli, 'DatabaseConnection', lambda *a: pytest.fail('No database'))
    assert cli.main(['--date', ANCHOR.isoformat()]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['mode'] == 'offline_preview' and out['provider_calls'] == 0 and not out['database_written']


@pytest.mark.parametrize('args', [['--apply'], ['--run'], ['--run', '--email', 'demo@example.test', '--apply']])
def test_write_guard_requires_explicit_owner_plan_and_stopped_writers(args):
    with pytest.raises(SystemExit): cli.main(args)


@pytest.mark.parametrize('change', ['uid', 'email', 'disabled'])
def test_firebase_read_only_identity_must_match_configured_admin(monkeypatch, change):
    from app.core import firebase
    user = SimpleNamespace(uid='admin', email='demo@example.test', disabled=False)
    if change == 'uid': user.uid = 'other'
    if change == 'email': user.email = 'other@example.test'
    if change == 'disabled': user.disabled = True
    service = Mock(); service.auth.get_user_by_email.return_value = user
    monkeypatch.setattr(firebase, 'FirebaseAuthService', lambda *a: service)
    with pytest.raises(cli.DemoError):
        cli.resolve_owner(Settings(admin_uid='admin', firebase_project_id='test'), 'demo@example.test')
    service.auth.create_user.assert_not_called(); service.ensure_account.assert_not_called()


def test_correct_email_resolves_owner_without_creating_or_changing_auth(monkeypatch):
    from app.core import firebase
    service = Mock(); service.auth.get_user_by_email.return_value = SimpleNamespace(
        uid='admin', email='demo@example.test', disabled=False)
    monkeypatch.setattr(firebase, 'FirebaseAuthService', lambda *a: service)
    assert cli.resolve_owner(Settings(admin_uid='admin', firebase_project_id='test'), 'Demo@example.test') == 'admin'
    service.auth.get_user_by_email.assert_called_once_with('Demo@example.test', app=service.app)
    service.ensure_account.assert_not_called()


def test_plan_changes_for_scope_seed_date_queue_project_and_data():
    p = plan()
    def rebuild(**kw):
        args = dict(email=p['email'], anchor=ANCHOR, queue=False, reset_all=True, project='test-project')
        args.update(kw)
        return cli.build_plan(p['snapshot'], p['seed_records'], **args)['plan_id']
    assert rebuild() == p['plan_id']
    for changes in ({'queue': True}, {'reset_all': False}, {'anchor': ANCHOR+timedelta(days=1)}, {'project': 'other'}):
        assert rebuild(**changes) != p['plan_id']
    p['snapshot']['collections']['knowledge_items'][0]['content'] = 'changed'
    assert rebuild() != p['plan_id']


def test_backup_is_bson_roundtrippable_private_and_contains_all_owner_content(tmp_path, monkeypatch):
    p = plan(); monkeypatch.setattr(cli, 'BACKUP_DIR', tmp_path/'private')
    path = cli.save_backup(p)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    saved = json_util.loads(path.read_bytes(), json_options=json_util.JSONOptions(tz_aware=True))
    assert saved['snapshot'] == p['snapshot'] and saved['seed_records'] == p['seed_records']
    assert saved['plan_id'] == p['plan_id']
    assert 'access_users' not in saved['snapshot']['collections']
    monkeypatch.setattr(cli, 'MAX_BACKUP_BYTES', 1)
    with pytest.raises(cli.DemoError, match='backup_size_limit'): cli.save_backup(p)


def test_all_deletes_bind_uid_and_exact_snapshot_ids_and_preserve_access():
    p = plan(); db = {name: Mock() for name in cli.COLLECTIONS}; session = Mock()
    for name, rows in p['snapshot']['collections'].items(): db[name].delete_many.return_value.deleted_count = len(rows)
    db['records'].insert_many.return_value.inserted_ids = [r['_id'] for r in p['seed_records']]
    cli.write_plan(db, p, session, reset_all=True)
    for name, rows in p['snapshot']['collections'].items():
        db[name].delete_many.assert_called_once_with({'user_uid': 'admin', '_id': {'$in': [r['_id'] for r in rows]}}, session=session)
    assert 'access_users' not in db and 'user_preferences' not in db
    assert db['records'].insert_many.call_args.kwargs['session'] is session


def test_nonempty_owner_without_reset_flag_never_deletes_or_inserts():
    db = {name: Mock() for name in cli.COLLECTIONS}
    with pytest.raises(cli.DemoError, match='owner_not_empty'): cli.write_plan(db, plan(), Mock(), reset_all=False)
    assert all(not collection.mock_calls for collection in db.values())


def transaction(monkeypatch, p):
    db = Mock(); client = Mock(); session = MagicMock()
    client.start_session.return_value.__enter__ = Mock(return_value=session)
    client.start_session.return_value.__exit__ = Mock(return_value=False)
    session.in_transaction = True
    monkeypatch.setattr(cli, 'collect', Mock(return_value=deepcopy(p['snapshot'])))
    monkeypatch.setattr(cli, 'write_plan', Mock())
    monkeypatch.setattr(cli, 'save_backup', Mock(return_value=Path('/private/tmp/demo-test-backup.json')))
    return db, client, session


def test_backup_precedes_first_mutation_and_transaction_commits_once(monkeypatch):
    p = plan(); db, client, session = transaction(monkeypatch, p)
    ordered = Mock(); ordered.attach_mock(cli.save_backup, 'backup'); ordered.attach_mock(cli.write_plan, 'write')
    cli.apply(db, client, p, reset_all=True)
    assert [call[0] for call in ordered.mock_calls] == ['backup', 'write']
    session.commit_transaction.assert_called_once(); session.abort_transaction.assert_not_called()


@pytest.mark.parametrize('failure', ['changed_before', 'changed_after', 'backup', 'write', 'running', 'scope'])
def test_reset_failure_aborts_without_commit_or_retry(monkeypatch, failure):
    p = plan(); db, client, session = transaction(monkeypatch, p)
    altered = deepcopy(p['snapshot']); altered['collections']['records'][0]['content'] = 'new write'
    reset = True
    if failure == 'changed_before': cli.collect.return_value = altered
    if failure == 'changed_after': cli.collect.side_effect = [p['snapshot'], altered]
    if failure == 'backup': cli.save_backup.side_effect = OSError('private-path')
    if failure == 'write': cli.write_plan.side_effect = RuntimeError('mongodb://private-password')
    if failure == 'running':
        cli.collect.return_value['collections']['records'][0]['ai_processing'] = {
            'state': 'running', 'lease_until': datetime.now(timezone.utc)+timedelta(minutes=5)}
        p['snapshot'] = deepcopy(cli.collect.return_value)
    if failure == 'scope': reset = False
    with pytest.raises(cli.DemoError) as error: cli.apply(db, client, p, reset_all=reset)
    assert 'private' not in str(error.value)
    session.commit_transaction.assert_not_called()
    if failure != 'scope': session.abort_transaction.assert_called_once()
    if failure in {'changed_before', 'backup', 'running', 'scope'}: cli.write_plan.assert_not_called()


def test_uncertain_commit_reports_backup_without_blind_retry(monkeypatch):
    p = plan(); db, client, session = transaction(monkeypatch, p)
    session.commit_transaction.side_effect = RuntimeError('private network error')
    with pytest.raises(cli.DemoError) as error: cli.apply(db, client, p, reset_all=True)
    assert error.value.commit_unknown and error.value.backup
    session.commit_transaction.assert_called_once()


def test_collection_scope_and_total_limit_fail_closed():
    db = Mock(name='database'); db.name = 'test'
    def collection(name):
        c = Mock(); c.find.return_value.limit.return_value = [{'_id': name, 'user_uid': 'other'}]
        return c
    db.__getitem__ = Mock(side_effect=collection)
    with pytest.raises(cli.DemoError, match='owner_mismatch'): cli.collect(db, 'admin')


def test_real_preview_prints_only_counts_and_fictional_plan_not_private_documents(monkeypatch, capsys):
    p = plan(); settings = Settings(admin_uid='admin', firebase_project_id='test-project', mongodb_uri='test')
    connection = Mock(database=Mock())
    monkeypatch.setattr(cli, 'get_settings', lambda: settings)
    monkeypatch.setattr(cli, 'resolve_owner', lambda *a: 'admin')
    monkeypatch.setattr(cli, 'DatabaseConnection', lambda *a: connection)
    monkeypatch.setattr(cli, 'collect', lambda *a: deepcopy(p['snapshot']))
    assert cli.main(['--run', '--email', 'demo@example.test', '--date', ANCHOR.isoformat(), '--reset-all-user-data']) == 0
    text = capsys.readouterr().out
    out = json.loads(text)
    assert 'synthetic old private content' not in text
    assert out['mode'] == 'preview' and out['seed_count'] == len(p['seed_records']) and out['provider_calls'] == 0
    assert not out['database_written'] and out['delete_counts']['knowledge_items'] == 1
    connection.client.start_session.assert_not_called()
    connection.close.assert_called_once()
