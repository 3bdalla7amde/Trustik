from dataclasses import replace
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.runtime_settings import RuntimeEditor, projected_settings


ORIGIN = 'chrome-extension://' + 'a' * 32
SECRET = 'example-fixture-gemini-key'


def test_dashboard_saves_validated_profile_without_exposing_keys(tmp_path):
    path = tmp_path / '.env'
    path.write_bytes(f'# fixture\r\nGEMINI_API_KEY={SECRET}\r\nANALYSIS_JOB_CAPACITY=2\r\nANALYSIS_QUEUE_LIMIT=16\r\n'.encode())
    current = replace(projected_settings(path.read_text(), {}), database_path=':memory:', extension_origin=ORIGIN)
    editor = RuntimeEditor(current, path, overrides={})
    client = TestClient(create_app(current, runtime_editor=editor), base_url='http://127.0.0.1',
                        client=('127.0.0.1', 40001))
    headers = {'Origin': ORIGIN}
    endpoint = '/v1/runtime-settings'

    assert client.post(endpoint, json={}, headers={'Origin': 'https://example.test'}).status_code == 403
    assert client.post(endpoint, json={}, headers={'Origin': 'chrome-extension://' + 'b' * 32}).status_code == 403
    shown = client.post(endpoint, json={}, headers=headers)
    assert shown.status_code == 200
    assert shown.headers['Cache-Control'] == 'no-store'
    assert SECRET not in shown.text
    assert shown.json()['groups']['Provider keys'][0]['configured'] is True
    assert shown.json()['pending_restart'] is False
    assert {item['name'] for item in shown.json()['presets']} == {'Light browsing', 'Balanced', 'Busy queue'}
    revision = shown.json()['revision']
    original = path.read_bytes()

    for updates in ({'ANALYSIS_JOB_CAPACITY': 17}, {'ANALYSIS_QUEUE_LIMIT': 1},
                    {'ANALYSIS_JOB_CAPACITY': True}, {'ALLOWED_ORIGINS': '*'},
                    {'GEMINI_API_KEY': 'unexpected\nALLOWED_ORIGINS=*'}):
        assert client.post(endpoint, json={'revision': revision, 'updates': updates}, headers=headers).status_code == 422
        assert path.read_bytes() == original

    replacement = 'example-fixture-replacement-key'
    updates = {'ANALYSIS_JOB_CAPACITY': 4, 'ANALYSIS_QUEUE_LIMIT': 32, 'GEMINI_API_KEY': replacement}
    saved = client.post(endpoint, json={'revision': revision, 'updates': updates}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()['pending_restart'] is True
    assert replacement not in saved.text
    assert path.read_bytes().startswith(b'# fixture\r\n')
    configured = projected_settings(path.read_text(), {})
    assert configured.gemini_api_key == replacement
    assert (configured.job_capacity, configured.job_queue_limit) == (4, 32)
    assert client.get('/health').json()['queue']['capacity'] == 2
    assert client.post(endpoint, json={'revision': revision, 'updates': updates}, headers=headers).status_code == 409


def test_dashboard_auth_and_process_overrides(tmp_path):
    path = tmp_path / '.env'
    path.write_text('ANALYSIS_JOB_CAPACITY=2\n')
    current = Settings(database_path=':memory:', bearer_token='test-fixture-login', job_capacity=3)
    editor = RuntimeEditor(current, path, overrides={'ANALYSIS_JOB_CAPACITY': '3'})
    app = create_app(current, runtime_editor=editor)
    client = TestClient(app, base_url='http://localhost', client=('127.0.0.1', 40001))
    endpoint = '/v1/runtime-settings'
    headers = {'Authorization': 'Bearer test-fixture-login'}
    assert client.post(endpoint, json={}).status_code == 401
    assert client.post(endpoint, json={}, headers=headers | {'Host': 'example.test'}).status_code == 403
    shown = client.post(endpoint, json={}, headers=headers).json()
    field = shown['groups']['Scheduling and providers'][0]
    assert field['locked'] and field['value'] == 3
    response = client.post(endpoint, json={'revision': shown['revision'], 'updates': {'ANALYSIS_JOB_CAPACITY': 2}}, headers=headers)
    assert response.status_code == 422
    assert path.read_text() == 'ANALYSIS_JOB_CAPACITY=2\n'
    remote = TestClient(app, base_url='http://localhost', client=('192.0.2.20', 40001))
    assert remote.post(endpoint, json={}, headers=headers).status_code == 403
