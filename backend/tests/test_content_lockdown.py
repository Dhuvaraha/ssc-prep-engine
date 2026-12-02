import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.core.content_lockdown import PrivateContentLockdownMiddleware


def make_client(enabled):
    app = FastAPI()
    calls = []

    @app.get('/health')
    def health():
        return {'status': 'ok'}

    @app.get('/')
    def root():
        return {'status': 'running'}

    @app.api_route('/api/v1/{path:path}', methods=['GET', 'POST', 'PATCH', 'DELETE'])
    def private(path):
        calls.append(path)
        return {'synthetic': True}

    app.add_middleware(PrivateContentLockdownMiddleware, enabled=enabled)
    return TestClient(app), calls


@pytest.mark.parametrize('method,path', [
    ('GET', '/api/v1/learn/topics/1/package'),
    ('GET', '/api/v1/practice/questions'),
    ('GET', '/api/v1/revision/bookmarks'),
    ('GET', '/api/v1/assets/example.png'),
    ('GET', '/api/v1/backup/export'),
    ('POST', '/api/v1/mocks/start'),
    ('PATCH', '/api/v1/auth/me'),
    ('DELETE', '/api/v1/mocks/1'),
    ('GET', '/docs'), ('GET', '/openapi.json'),
])
def test_lockdown_denies_before_dispatch(method, path):
    client, calls = make_client(True)
    response = client.request(method, path, headers={'Authorization': 'Bearer synthetic'})
    assert response.status_code == 503
    assert response.headers['cache-control'] == 'private, no-store'
    assert not calls
    assert 'synthetic' not in response.text


def test_health_and_root_remain_available():
    client, _ = make_client(True)
    assert client.get('/health').json() == {'status': 'ok'}
    assert client.get('/').json() == {'status': 'running'}


def test_disabled_lockdown_passes_through():
    client, calls = make_client(False)
    assert client.get('/api/v1/practice/questions').json() == {'synthetic': True}
    assert calls == ['practice/questions']
