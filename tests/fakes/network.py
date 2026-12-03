"""A network under httpx's own transport: real httpcore (pool, connections, its trace events), no
sockets. A test holds connections up, and sees which requests were really written."""

import asyncio
import json
import ssl
from collections.abc import Iterable

import httpcore
import httpx


class Wire(httpcore.AsyncNetworkStream):
    """One connection: an HTTP/1.1 server that answers when `answers` is set."""

    def __init__(self, net: "Network") -> None:
        self._net = net
        self._in = b""
        self._out = b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._in += buffer
        while b"\r\n\r\n" in self._in:
            head, rest = self._in.split(b"\r\n\r\n", 1)
            if head.startswith(b"CONNECT"):
                await self._net.tunnel.wait()
                self._in, self._out = rest, b"HTTP/1.1 200 OK\r\n\r\n"
                return
            length = next(
                int(line.split(b":")[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length")
            )
            if len(rest) < length:
                return
            self._in = rest[length:]
            self._net.requests.append(json.loads(rest[:length]))

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self._out:
            await self._net.answers.wait()
            usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            message = {"role": "assistant", "content": "hi"}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            body = json.dumps(
                {"id": "c", "object": "chat.completion", "model": "m", "choices": [choice]}
                | {"usage": usage, "service_tier": "default"}
            ).encode()
            head = (
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n"
            )
            self._out = head % len(body) + body
        out, self._out = self._out, b""
        return out

    async def aclose(self) -> None:
        self._net.closed += 1

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        await self._net.tls.wait()
        return self

    def get_extra_info(self, info: str) -> object:
        return None


class Network(httpcore.AsyncNetworkBackend):
    """What is held up is an event the test clears: the TCP connect, TLS, a tunnel, the answers."""

    def __init__(self) -> None:
        self.connect, self.tls, self.tunnel = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.answers = asyncio.Event()
        for open_now in (self.connect, self.tls, self.tunnel):
            open_now.set()
        self.connecting = self.closed = 0
        self.requests: list[dict[str, object]] = []  # written in full

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connecting += 1
        await self.connect.wait()
        return Wire(self)

    async def sleep(self, seconds: float) -> None:
        raise AssertionError("no retries are configured")

    def client(self, connections: int = 10, *, proxy: bool = False) -> httpx.AsyncClient:
        """An `httpx.AsyncClient` as the gateway builds it, on this network."""
        client = httpx.AsyncClient()
        self.under(client, connections, proxy=proxy)
        return client

    def under(
        self, client: httpx.AsyncClient, connections: int = 10, *, proxy: bool = False
    ) -> None:
        pool: httpcore.AsyncConnectionPool
        if proxy:
            pool = httpcore.AsyncHTTPProxy(
                "http://proxy.test:3128", max_connections=connections, network_backend=self
            )
        else:
            pool = httpcore.AsyncConnectionPool(max_connections=connections, network_backend=self)
        transport = client._transport
        assert type(transport) is httpx.AsyncHTTPTransport
        transport._pool = pool
