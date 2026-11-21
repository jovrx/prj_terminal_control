"""Network fallback for Feishu's endpoint discovery and WebSocket handshake."""

import asyncio
import ipaddress
import socket
import time
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import httpx
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import InvalidHandshake, WebSocketException

ROUTES = ('direct', 'doh', 'proxy')
FAILURES = {'dns', 'endpoint', 'websocket', 'timeout', 'proxy_bypassed', 'closed'}
ROUTE_TIMEOUT = 9
DOH_SERVERS = (
    ('https://dns.alidns.com/dns-query', '223.5.5.5'),
    ('https://doh.pub/dns-query', '1.12.12.12'),
)


class NetworkFailure(Exception):
    pass


async def connect_with_fallback(connect, *, proxy, preferred='', avoid='', failed=lambda *_: None):
    routes = list(ROUTES if proxy else ROUTES[:2])
    if preferred in routes:
        routes.remove(preferred)
        routes.insert(0, preferred)
    if avoid in routes:
        routes.remove(avoid)
        routes.append(avoid)
    last = 'timeout'
    while routes:
        route = routes.pop(0)
        try:
            async with asyncio.timeout(ROUTE_TIMEOUT):
                return route, await connect(route)
        except (NetworkFailure, TimeoutError) as exc:
            last = str(exc) if isinstance(exc, NetworkFailure) else 'timeout'
            failed(route, last)
            if route == 'direct' and last != 'dns' and 'proxy' in routes:
                routes.remove('proxy')
                routes.insert(0, 'proxy')
    raise NetworkFailure(last)


def local_proxy(*urls):
    proxies = getproxies()
    value = proxies.get('https') or proxies.get('all') or proxies.get('http') or ''
    if not value:
        return None
    value = value if '://' in value else f'http://{value}'
    try:
        proxy = urlsplit(value)
        valid = proxy.scheme in {'http', 'https'} and proxy.port is not None
        local = proxy.hostname in {'127.0.0.1', 'localhost', '::1'}
    except ValueError:
        return None
    if valid and local and all(not proxy_bypass(urlsplit(url).hostname) for url in urls):
        return value
    return None


async def lookup_doh(host):
    import dns.exception
    import dns.message

    async def query(client, url, address):
        try:
            request = dns.message.make_query(host, 'A')
            origin = httpx.URL(url)
            response = await client.post(
                origin.copy_with(host=address),
                content=request.to_wire(),
                headers={
                    'Host': origin.host,
                    'Accept': 'application/dns-message',
                    'Content-Type': 'application/dns-message',
                },
                extensions={'sni_hostname': origin.host},
            )
            response.raise_for_status()
            result = dns.message.from_wire(response.content)
            if not request.is_response(result):
                return None
            chain = result.resolve_chaining()
            if chain.answer:
                ips = [record.address for record in chain.answer if hasattr(record, 'address')]
                if ips:
                    return ips, chain.minimum_ttl
        except (dns.exception.DNSException, httpx.HTTPError):
            pass
        return None

    async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
        tasks = [asyncio.create_task(query(client, *server)) for server in DOH_SERVERS]
        try:
            for completed in asyncio.as_completed(tasks):
                if result := await completed:
                    return result
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    raise NetworkFailure('dns')


class Addresses:
    def __init__(self, cache, publish):
        self.cache = cache
        self.publish = publish

    async def resolve(self, host, route):
        if route == 'doh':
            if not host.endswith('.feishu.cn'):
                raise NetworkFailure('dns')
            if host in self.cache and self.cache[host][1] > time.monotonic():
                return self.cache[host][0]
            addresses, ttl = await lookup_doh(host)
            deadline = time.monotonic() + min(ttl, 300)
            self.cache[host] = (addresses, deadline)
            self.publish(host, addresses, deadline)
            return addresses

        try:
            async with asyncio.timeout(2.5):
                records = await asyncio.get_running_loop().getaddrinfo(
                    host, 443, type=socket.SOCK_STREAM
                )
        except (TimeoutError, socket.gaierror) as exc:
            raise NetworkFailure('dns') from exc
        return list(dict.fromkeys(record[4][0] for record in records))


async def discover(url, route, proxy, addresses, headers, body):
    origin = httpx.URL(url)
    candidates = [None] if route == 'proxy' else await addresses.resolve(origin.host, route)
    async with httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=3) as client:
        for address in candidates[:2]:
            try:
                target = origin.copy_with(host=address) if address else origin
                return await client.post(
                    target, headers={**headers, 'Host': origin.netloc.decode('ascii')}, json=body,
                    extensions={'sni_hostname': origin.host},
                )
            except httpx.HTTPError:
                continue
    raise NetworkFailure('endpoint')


async def open_websocket(url, route, proxy, addresses, headers, parse_handshake):
    origin = urlsplit(url)
    if origin.scheme != 'wss' or not origin.hostname:
        raise NetworkFailure('websocket')
    candidates = [None] if route == 'proxy' else await addresses.resolve(origin.hostname, route)
    for address in candidates[:2]:
        options = {'host': address, 'server_hostname': origin.hostname} if address else {}
        try:
            return await websocket_connect(
                url, additional_headers=headers, proxy=proxy, open_timeout=3, **options,
            )
        except InvalidHandshake as exc:
            try:
                parse_handshake(exc)
            except (InvalidHandshake, ValueError, TypeError):
                continue
        except (OSError, WebSocketException):
            continue
    raise NetworkFailure('websocket')


class NetworkState:
    """Shared by one fleet, with writes serialized by its connection lock."""

    def __init__(self):
        self.route = ''
        self.route_until = 0.0
        self.dns = {}

    def remember(self, route):
        self.route = route
        self.route_until = time.monotonic() + 120

    def remember_dns(self, host, addresses, deadline):
        if not host.endswith('.feishu.cn'):
            return
        public = [str(ip) for item in addresses if (ip := ipaddress.ip_address(item)).is_global]
        if public:
            self.dns[host] = (public, deadline)

    def options(self):
        now = time.monotonic()
        self.dns = {host: entry for host, entry in self.dns.items() if entry[1] > now}
        result = {'dns': self.dns} if self.dns else {}
        if self.route_until > now:
            result['preferred'] = self.route
        return result
