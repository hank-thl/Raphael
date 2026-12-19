from types import SimpleNamespace
from app.core.security import get_current_user
from app.main import app
from test_knowledge import api
from test_records import context as record_context, login_as


def test_reference_api_checks_verified_account_and_never_generates(api):
    client, _, service = api
    path = '/knowledge/sources/'+'a'*64+'/0'
    assert client.get(path).status_code == 401
    login_as(client)
    service.reference.return_value = {'knowledge_id': 'a'*64, 'passage_index': 0, 'text': '原回答'}
    response = client.get(path, headers={'X-Raphael-Account': 'user-a'})
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    service.reference.assert_called_once_with('user-a', 'a'*64, 0)
    assert client.get(path, headers={'X-Raphael-Account': 'other'}).status_code == 409
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(uid='user-b')
    assert client.get(path).status_code == 403
    assert service.reference.call_count == 1


def test_invalid_reference_never_exposes_source_payload(api):
    client, _, service = api; login_as(client)
    assert client.get('/knowledge/sources/wrong/0').status_code == 404
    assert client.get('/knowledge/sources/'+'a'*64+'/10').status_code == 404
    service.reference.assert_not_called()
    service.reference.side_effect = ValueError('sensitive internal detail')
    response = client.get('/knowledge/sources/'+'a'*64+'/0')
    assert response.status_code == 404 and 'sensitive' not in response.text
