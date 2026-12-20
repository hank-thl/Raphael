"""SDK initialization races only; no credentials, network or verification changes."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import sleep
from unittest.mock import Mock

import firebase_admin
from firebase_admin import credentials
import pytest

from app.core.firebase import FirebaseAuthService


def test_concurrent_cold_requests_initialize_one_shared_app(monkeypatch):
    apps = {}
    def get_app(name):
        if name not in apps: raise ValueError('not initialized')
        return apps[name]
    def initialize(credential, options, *, name):
        sleep(0.02)  # Expose the previously unguarded get/initialize interval.
        if name in apps: raise ValueError('already initialized')
        assert options == {'projectId': 'unit-project'}
        apps[name] = object()
        return apps[name]
    initializer = Mock(side_effect=initialize)
    credential = Mock()
    factory = Mock(return_value=credential)
    monkeypatch.setattr(firebase_admin, 'get_app', get_app)
    monkeypatch.setattr(firebase_admin, 'initialize_app', initializer)
    monkeypatch.setattr(credentials, 'ApplicationDefault', factory)
    barrier = Barrier(8)
    def request(_):
        barrier.wait(timeout=3)
        return FirebaseAuthService('unit-project').app
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(request, range(8)))
    assert all(app is results[0] for app in results)
    initializer.assert_called_once(); factory.assert_called_once(); credential.get_credential.assert_called_once()


def test_existing_app_does_not_reload_credentials(monkeypatch):
    app = object(); factory = Mock()
    monkeypatch.setattr(firebase_admin, 'get_app', lambda name: app)
    monkeypatch.setattr(credentials, 'ApplicationDefault', factory)
    assert FirebaseAuthService('unit-project').app is app
    factory.assert_not_called()


def test_real_credential_failure_propagates_and_releases_initialization_lock(monkeypatch):
    monkeypatch.setattr(firebase_admin, 'get_app', Mock(side_effect=ValueError('not initialized')))
    initializer = Mock(return_value=object()); credential = Mock()
    credential.get_credential.side_effect = ValueError('invalid credential')
    monkeypatch.setattr(firebase_admin, 'initialize_app', initializer)
    monkeypatch.setattr(credentials, 'ApplicationDefault', lambda: credential)
    with pytest.raises(ValueError, match='invalid credential'): FirebaseAuthService('unit-project')
    initializer.assert_not_called()
    credential.get_credential.side_effect = None
    assert FirebaseAuthService('unit-project').app is initializer.return_value
    initializer.assert_called_once()
