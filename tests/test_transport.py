"""Transport authentication, retries, and request limits (SP-MLC-070)."""
import asyncio
import json

import httpx
import pytest

from makeleaps_client import MakeLeapsClient, MakeLeapsError, Document
from makeleaps_client.cli import main
from conftest import BASE, envelope, resource


def run(coro):
    return asyncio.run(coro)


def client(backend, **kwargs):
    return MakeLeapsClient('example-id', 'example-secret', transport=httpx.MockTransport(backend), **kwargs)


@pytest.mark.req('SP-MLC-010')
def test_expired_tokens_and_401_are_refreshed_once(backend, monkeypatch):
    """期限切れと 401 では token を取り直し、同時の取得でも重複を抑える。"""
    import makeleaps_client.transport as module
    now = [0.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: now[0])
    rejected = [False]
    def override(request):
        if request.url.path == '/api/' and not rejected[0]:
            rejected[0] = True
            return httpx.Response(401)
    backend.override = override
    async def scenario():
        async with client(backend) as api:
            await api.get_partner()
            assert backend.tokens == 2
            now[0] += 36001
            await asyncio.gather(api.get_partner(), api.get_partner())
            assert backend.tokens == 3
    run(scenario())


@pytest.mark.req('SP-MLC-010')
@pytest.mark.req('SP-MLC-011')
@pytest.mark.parametrize('failure', ['bad_credentials', 'repeated_401', 'transport', 'invalid_json', 'invalid_model'])
def test_failures_are_bounded_and_secrets_are_not_exposed(backend, tmp_path, monkeypatch, capsys, caplog, failure):
    """認証と通信の失敗は有限に終わり、認証情報を出力や file に残さない。"""
    import makeleaps_client.transport as module
    import logging
    caplog.set_level(logging.DEBUG)
    async def sleep(delay):
        pass
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    monkeypatch.chdir(tmp_path)
    secret = 'example-id example-secret example-token-1'
    def override(request):
        if failure == 'bad_credentials':
            return httpx.Response(400, json={'error': secret})
        if request.url.path == '/api/':
            if failure == 'repeated_401':
                return httpx.Response(401, text=secret)
            if failure == 'transport':
                raise httpx.ConnectError(secret, request=request)
            if failure == 'invalid_json':
                return httpx.Response(200, text=secret)
            return envelope({'partners': [{'url': BASE}]})
        if failure == 'invalid_model' and str(request.url) == BASE:
            return envelope({'integrations': secret})
    backend.override = override
    async def scenario():
        async with client(backend) as api:
            with pytest.raises(MakeLeapsError) as caught:
                await api.get_partner()
            import traceback
            rendered = ''.join(traceback.format_exception(caught.value))
            assert all(s not in rendered for s in secret.split())
    run(scenario())
    assert len(backend.requests) < 12
    output = capsys.readouterr()
    assert all(s not in output.out + output.err + caplog.text for s in secret.split())
    assert list(tmp_path.iterdir()) == []


@pytest.mark.req('SP-MLC-013')
@pytest.mark.parametrize('keep_failing', [False, True])
def test_retry_after_is_waited_and_retries_are_finite(backend, monkeypatch, keep_failing):
    """429 の待機時間を守って再送し、上限の応答が続けば失敗を返す。"""
    import makeleaps_client.transport as module
    waits = []
    now = [0.0]
    async def sleep(delay):
        waits.append(delay)
        now[0] += delay
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    monkeypatch.setattr(module.time, 'monotonic', lambda: now[0])
    attempts = [0]
    def override(request):
        if request.url.path == '/api/':
            attempts[0] += 1
            if keep_failing or attempts[0] == 1:
                return httpx.Response(429, headers={'Retry-After': '7'})
    backend.override = override
    async def scenario():
        async with client(backend) as api:
            if keep_failing:
                with pytest.raises(MakeLeapsError):
                    await api.get_partner()
            else:
                assert (await api.get_partner()).name == 'Example Company'
    run(scenario())
    assert waits and all(delay >= 7 for delay in waits)
    assert attempts[0] < 10


@pytest.mark.req('SP-MLC-007')
@pytest.mark.req('SP-MLC-013')
def test_concurrent_operations_share_the_rate_limit(backend, monkeypatch):
    """同時に取るページと再送も、同じ回数の上限を守る。"""
    import makeleaps_client.transport as module
    now = [0.0]
    times = []
    async def sleep(delay):
        now[0] += delay
        # Do not use patched asyncio.sleep to yield.
    monkeypatch.setattr(module.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    def override(request):
        times.append(now[0])
    backend.override = override
    backend.archive_count = 25100
    async def scenario():
        async with client(backend) as api:
            archives = [a async for a in api.list_archives()]
            assert [a.mid for a in archives] == [f'example-archive-{i}' for i in range(25100)]
    run(scenario())
    assert now[0] >= 60
    assert all(sum(t <= stamp < t + 60 for stamp in times) <= 250 for t in times)


@pytest.fixture
def retry_clock(monkeypatch):
    import makeleaps_client.transport as module
    now = [0.0]
    waits = []
    async def sleep(delay):
        waits.append(delay)
        now[0] += delay
    monkeypatch.setattr(module.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    return now, waits


@pytest.mark.req('SP-MLC-013')
@pytest.mark.req('SP-MLC-041')
@pytest.mark.parametrize('failure', ['read_timeout', 'connection_lost', 'server_error'])
def test_create_document_does_not_repeat_requests_with_unknown_result(backend, retry_clock, failure):
    """作成の応答が途切れるか 5xx になったら、再送せず結果の確認を求める。"""
    attempts = []
    def override(request):
        if request.method == 'POST' and request.url.path.endswith('/document/'):
            attempts.append(request)
            if len(attempts) == 1:
                if failure == 'read_timeout':
                    raise httpx.ReadTimeout('synthetic read timeout', request=request)
                if failure == 'connection_lost':
                    raise httpx.RemoteProtocolError('synthetic connection loss', request=request)
                return httpx.Response(503)
            return envelope(resource('document'))
    backend.override = override
    async def scenario():
        async with client(backend) as api:
            with pytest.raises(MakeLeapsError) as caught:
                await api.create_document({'title': 'Example'})
            message = str(caught.value)
            assert 'may have been created' in message
            assert 'Check MakeLeaps before retrying' in message
    run(scenario())
    assert len(attempts) == 1
    assert retry_clock[1] == []


@pytest.mark.req('SP-MLC-013')
@pytest.mark.req('SP-MLC-041')
@pytest.mark.req('SP-MLC-040')
@pytest.mark.parametrize('failure', ['rate_limit', 'connect_error', 'connect_timeout'])
@pytest.mark.parametrize('keep_failing', [False, True])
def test_create_document_retries_only_unaccepted_requests_with_finite_attempts(backend, retry_clock, failure, keep_failing):
    """作成は 429 と接続確立の失敗だけを再送し、失敗が続けば有限回で止める。"""
    attempts = []
    def override(request):
        if request.method == 'POST' and request.url.path.endswith('/document/'):
            attempts.append(request)
            if len(attempts) == 1 or keep_failing:
                if failure == 'connect_error':
                    raise httpx.ConnectError('synthetic connection failure', request=request)
                if failure == 'connect_timeout':
                    raise httpx.ConnectTimeout('synthetic connect timeout', request=request)
                return httpx.Response(429, headers={'Retry-After': '7'})
            return envelope(resource('document'))
    backend.override = override
    async def scenario():
        async with client(backend) as api:
            if keep_failing:
                with pytest.raises(MakeLeapsError):
                    await api.create_document({'title': 'Example'})
            else:
                doc = await api.create_document({'title': 'Example'})
                assert doc.mid == 'example-document'
                assert doc.client.model_dump() == resource('client')
    run(scenario())
    assert len(attempts) == (4 if keep_failing else 2)
    assert all(json.loads(request.content) == {'title': 'Example', 'autocalculate': True} for request in attempts)
    assert retry_clock[1]
    if failure == 'rate_limit':
        assert all(delay >= 7 for delay in retry_clock[1])


@pytest.mark.req('SP-MLC-013')
@pytest.mark.req('SP-MLC-010')
@pytest.mark.parametrize('failure', ['read_timeout', 'server_error'])
def test_authentication_post_retries_transient_failures_before_creating_document(backend, retry_clock, failure):
    """認証 POST は一時的な通信の失敗と 5xx を再送し、認証後に書類を作成する。"""
    attempts = []
    def override(request):
        if request.url.path == '/user/oauth2/token/':
            attempts.append(request)
            if len(attempts) == 1:
                if failure == 'read_timeout':
                    raise httpx.ReadTimeout('synthetic token timeout', request=request)
                return httpx.Response(503)
        if request.method == 'POST' and request.url.path.endswith('/document/'):
            return envelope(resource('document'))
    backend.override = override
    async def scenario():
        async with client(backend) as api:
            assert (await api.create_document({})).mid == 'example-document'
    run(scenario())
    assert len(attempts) == 2
    assert sum(r.method == 'POST' and r.url.path.endswith('/document/') for r in backend.requests) == 1


@pytest.mark.req('SP-MLC-013')
@pytest.mark.parametrize('operation,method', [('get_document', 'GET'), ('update_document', 'PATCH'), ('delete_document', 'DELETE')])
@pytest.mark.parametrize('failure', ['read_timeout', 'server_error'])
def test_existing_document_operations_keep_retrying_transient_failures(backend, retry_clock, operation, method, failure):
    """読み取り、同じ内容の編集、削除は従来どおり通信の失敗と 5xx を再送する。"""
    attempts = []
    def override(request):
        if request.method == method and request.url.path.endswith('/document/one/'):
            attempts.append(request)
            if len(attempts) == 1:
                if failure == 'read_timeout':
                    raise httpx.ReadTimeout('synthetic read timeout', request=request)
                return httpx.Response(503)
            return httpx.Response(204) if method == 'DELETE' else envelope(resource('document'))
    backend.override = override
    async def scenario():
        async with client(backend) as api:
            args = ('one', {'title': 'Example'}) if method == 'PATCH' else ('one',)
            result = await getattr(api, operation)(*args)
            assert result is None if method == 'DELETE' else isinstance(result, Document)
    run(scenario())
    assert len(attempts) == 2


@pytest.mark.req('SP-MLC-013')
@pytest.mark.parametrize('kind', ['documents', 'archives'])
def test_bulk_pdf_retries_after_wait_and_shares_request_limit(cli_transport, capsys, tmp_path, monkeypatch, kind):
    """並行する PDF の取得でも 429 の待機と毎分の回数の上限を守る。"""
    import makeleaps_client.transport as module
    now = [0.0]
    waits = []
    times = []
    attempts = {}
    pdf_times = {}
    async def sleep(delay):
        waits.append(delay)
        now[0] += delay
    monkeypatch.setattr(module.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    cli_transport.document_count = cli_transport.archive_count = 260
    def override(request):
        times.append(now[0])
        if request.url.path.endswith('/pdf/'):
            key = request.url.path
            pdf_times.setdefault(key, []).append(now[0])
            attempts[key] = attempts.get(key, 0) + 1
            if key.endswith('-0/pdf/') and attempts[key] == 1:
                return httpx.Response(429, headers={'Retry-After': '7'})
    cli_transport.override = override
    assert main([kind, 'pdf', '--dir', str(tmp_path)]) == 0
    assert len(list(tmp_path.iterdir())) == 260
    assert len(attempts) == 260 and max(attempts.values()) == 2
    retried = next(stamps for key, stamps in pdf_times.items() if key.endswith('-0/pdf/'))
    assert retried[1] - retried[0] >= 7
    assert any(delay >= 7 for delay in waits)
    assert now[0] >= 60
    assert all(sum(t <= stamp < t + 60 for stamp in times) <= 250 for t in times)
    assert capsys.readouterr().err == ''
