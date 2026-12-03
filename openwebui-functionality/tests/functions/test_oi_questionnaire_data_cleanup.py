import importlib.util
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

USER_DELETED = {'event': 'user.deleted', 'subject': {'type': 'user', 'id': 'user-1'}, 'data': {}}


@pytest.fixture
def cleanup(monkeypatch):
    monkeypatch.setenv('WHALE_AUTH_URL', 'http://whale.test/')
    monkeypatch.setenv('WHALE_AUTH_API_TOKEN', 'test-only')
    path = Path(__file__).parents[2] / 'functions/oi_questionnaire_data_cleanup.py'
    spec = importlib.util.spec_from_file_location('test_questionnaire_data_cleanup', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    service = SimpleNamespace(requests=[], responses=[])

    def handler(request):
        service.requests.append(request)
        result = service.responses.pop(0) if service.responses else httpx.Response(200, json={'deleted': 1})
        if isinstance(result, Exception):
            raise result
        return result

    real_client = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, 'AsyncClient',
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    sleeps = []

    async def no_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(module.asyncio, 'sleep', no_sleep)
    return SimpleNamespace(module=module, fn=module.Event(), service=service, sleeps=sleeps)


async def test_user_deletion_deletes_submissions_by_account_id(cleanup):
    await cleanup.fn.event(USER_DELETED, __event_name__='user.deleted')
    (request,) = cleanup.service.requests
    assert request.method == 'DELETE'
    assert request.url.path == '/api/v1/questionnaire/submissions'
    assert request.url.params['openWebUIUserId'] == 'user-1'
    assert request.headers['authorization'] == 'Bearer test-only'


async def test_scim_deletion_is_handled_the_same_way(cleanup):
    event = {**USER_DELETED, 'source': 'scim', 'data': {'email': 'gone@example.org'}}
    await cleanup.fn.event(event, __event_name__='user.deleted')
    (request,) = cleanup.service.requests
    assert request.url.params['openWebUIUserId'] == 'user-1'
    assert 'gone@example.org' not in str(request.url)


@pytest.mark.parametrize('name, event', [
    ('user.updated', USER_DELETED),
    ('user.role_updated', USER_DELETED),
    ('chat.deleted', {'subject': {'type': 'chat', 'id': 'chat-1'}}),
    ('user.deleted', {'subject': {'type': 'chat', 'id': 'chat-1'}}),
    ('user.deleted', {'subject': {'type': 'user', 'id': '  '}}),
    ('user.deleted', {}),
    (None, USER_DELETED),
])
async def test_other_events_are_ignored(cleanup, name, event):
    await cleanup.fn.event(event, __event_name__=name)
    assert cleanup.service.requests == []


async def test_missing_settings_keep_the_function_inactive(cleanup, monkeypatch, caplog):
    monkeypatch.delenv('WHALE_AUTH_API_TOKEN')
    await cleanup.fn.event(USER_DELETED, __event_name__='user.deleted')
    await cleanup.fn.event(USER_DELETED, __event_name__='user.deleted')
    assert cleanup.service.requests == []
    assert caplog.text.count('inactive; missing: WHALE_AUTH_API_TOKEN') == 1


async def test_invalid_service_url_is_not_called(cleanup, monkeypatch, caplog):
    monkeypatch.setenv('WHALE_AUTH_URL', 'http://user:secret@whale.test')
    assert await cleanup.fn.delete_submissions('user-1') is False
    assert cleanup.service.requests == []
    assert 'secret' not in caplog.text


async def test_connection_and_server_errors_are_retried(cleanup):
    cleanup.service.responses = [httpx.ConnectError('down'), httpx.Response(503),
                                 httpx.Response(200, json={'deleted': 2})]
    assert await cleanup.fn.delete_submissions('user-1') is True
    assert len(cleanup.service.requests) == 3
    assert cleanup.sleeps == list(cleanup.module.RETRY_DELAYS[:2])


async def test_client_errors_are_not_retried(cleanup, caplog):
    cleanup.service.responses = [httpx.Response(401)]
    assert await cleanup.fn.delete_submissions('user-1') is False
    assert len(cleanup.service.requests) == 1
    assert 'user id user-1 was not deleted (HTTP 401)' in caplog.text
    assert 'test-only' not in caplog.text


async def test_gives_up_after_all_retries(cleanup, caplog):
    cleanup.service.responses = [httpx.Response(500)] * (len(cleanup.module.RETRY_DELAYS) + 1)
    assert await cleanup.fn.delete_submissions('user-1') is False
    assert len(cleanup.service.requests) == len(cleanup.module.RETRY_DELAYS) + 1
    assert 'was not deleted (HTTP 500)' in caplog.text


async def test_no_matching_submissions_is_success(cleanup):
    cleanup.service.responses = [httpx.Response(200, json={'deleted': 0})]
    assert await cleanup.fn.delete_submissions('user-1') is True
