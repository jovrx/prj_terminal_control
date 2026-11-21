import asyncio
import json
import socket
from types import SimpleNamespace

import pytest

from terminal_agent import feishu_network as network
from terminal_agent import feishu_ws_worker as worker


def test_dns_failure_switches_to_doh_before_proxy():
    attempts = []

    async def connect(route):
        attempts.append(route)
        if route == 'direct':
            raise network.NetworkFailure('dns')
        return object()

    route, _ = asyncio.run(network.connect_with_fallback(connect, proxy=True))
    assert route == 'doh'
    assert attempts == ['direct', 'doh']


def test_transport_failure_switches_to_proxy_and_remembers_route():
    attempts = []

    async def connect(route):
        attempts.append(route)
        if route == 'direct':
            raise network.NetworkFailure('websocket')
        return object()

    route, _ = asyncio.run(network.connect_with_fallback(connect, proxy=True))
    assert route == 'proxy'
    assert attempts == ['direct', 'proxy']
    attempts.clear()
    route, _ = asyncio.run(network.connect_with_fallback(connect, proxy=True, preferred='proxy'))
    assert route == 'proxy'
    assert attempts == ['proxy']


def test_proxy_and_backup_dns_do_not_replace_a_healthy_direct_route():
    async def connect(route):
        assert route == 'direct'
        return object()

    route, _ = asyncio.run(network.connect_with_fallback(connect, proxy=True))
    assert route == 'direct'


def test_system_dns_times_out_and_doh_reuses_unexpired_address(monkeypatch):
    calls = []

    async def lookup(host):
        calls.append(host)
        return ['203.0.113.10'], 30

    async def exercise():
        loop = asyncio.get_running_loop()

        async def broken(*args, **kwargs):
            raise socket.gaierror()

        monkeypatch.setattr(loop, 'getaddrinfo', broken)
        with pytest.raises(network.NetworkFailure, match='dns'):
            await network.Addresses({}, lambda *_: None).resolve('msg-frontier.feishu.cn', 'direct')
        updates = []
        cache = network.Addresses({}, lambda *entry: updates.append(entry))
        assert await cache.resolve('msg-frontier.feishu.cn', 'doh') == ['203.0.113.10']
        assert await cache.resolve('msg-frontier.feishu.cn', 'doh') == ['203.0.113.10']
        assert len(updates) == 1

    monkeypatch.setattr(network, 'lookup_doh', lookup)
    asyncio.run(exercise())
    assert calls == ['msg-frontier.feishu.cn']


def test_sdk_uses_same_proxy_for_discovery_and_websocket(monkeypatch, capsys):
    from lark_oapi.ws import client as sdk

    calls = []
    proxy = 'http://127.0.0.1:7890'
    url = f'wss://msg-frontier.feishu.cn/ws?{sdk.DEVICE_ID}=abc&{sdk.SERVICE_ID}=42'

    async def discover(_endpoint, route, proxy_url, _addresses, _headers, _body):
        calls.append(('discovery', route, proxy_url))
        return SimpleNamespace(
            status_code=200, text=json.dumps({'code': 0, 'data': {'URL': url}}),
        )

    async def open_websocket(_url, route, proxy_url, *_):
        calls.append(('websocket', route, proxy_url))
        if route == 'direct':
            raise network.NetworkFailure('websocket')
        return object()

    def schedule(coroutine):
        coroutine.close()

    monkeypatch.setattr(worker, 'local_proxy', lambda *_: proxy)
    monkeypatch.setattr(worker, 'discover', discover)
    monkeypatch.setattr(worker, 'open_websocket', open_websocket)
    monkeypatch.setattr(sdk, 'loop', SimpleNamespace(create_task=schedule))

    async def exercise():
        client = worker.make_client(sdk, {'app_id': 'app', 'app_secret': 'secret'})
        await client._connect()
        assert client._service_id == '42'

    asyncio.run(exercise())
    assert calls == [
        ('discovery', 'direct', None), ('websocket', 'direct', None),
        ('discovery', 'proxy', proxy), ('websocket', 'proxy', proxy),
    ]
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {'network_failure': 'websocket', 'route': 'direct'},
        {'state': 'connected', 'route': 'proxy'},
    ]


def test_backend_keeps_hostname_for_tls_with_an_alternate_address(monkeypatch):
    calls = []

    async def resolve(host, route):
        calls.append((host, route))
        return ['203.0.113.10']

    destination = object()

    async def websocket_connect(url, **kwargs):
        calls.append((url, kwargs))
        return destination

    monkeypatch.setattr(network, 'websocket_connect', websocket_connect)
    url = 'wss://msg-frontier.feishu.cn/ws'
    result = asyncio.run(network.open_websocket(
        url, 'doh', None, SimpleNamespace(resolve=resolve), {}, lambda _: None,
    ))
    assert result is destination
    assert calls[0] == ('msg-frontier.feishu.cn', 'doh')
    assert calls[1][0] == url
    assert calls[1][1]['host'] == '203.0.113.10'
    assert calls[1][1]['server_hostname'] == 'msg-frontier.feishu.cn'
