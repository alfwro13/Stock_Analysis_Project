"""A restart: open subscriptions/listen streams and live log views are ended before uvicorn waits for open requests, and a client that left before its body was read is answered quietly."""
import asyncio
import http.client
import json
import logging
import socket
import threading
import time

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route

import main
import mcp_server
from api import routes
from mcp_server import limits, transport

from .helpers import MCP_KEY, RPC_HEADERS
from .test_skills import MODERN_PROTOCOL

_HOST = "127.0.0.1"


def _wait_for(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert condition()


async def _live_log(request):
    return await routes.logs_stream()


@pytest.fixture
def web_server(monkeypatch):
    """main.WebServer on a loopback port with the real /mcp endpoint, without the dashboard's own lifespan (scheduler, Yahoo)."""
    monkeypatch.setattr(main.market_pulse_write, "_shutting_down", threading.Event())
    monkeypatch.setattr(routes, "_log_streams_ending", threading.Event())
    sock = socket.socket()
    sock.bind((_HOST, 0))
    app = Starlette(routes=[Route("/mcp", mcp_server.endpoint), Route("/api/logs/stream", _live_log)], lifespan=lambda app: mcp_server.run([_HOST]))
    server = main.WebServer(uvicorn.Config(app, fd=sock.fileno(), timeout_graceful_shutdown=8, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    _wait_for(lambda: server.started)
    try:
        yield server, thread, sock.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(15)
        sock.close()


def _open_listen_stream(port):
    connection = http.client.HTTPConnection(_HOST, port, timeout=15)
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN_PROTOCOL, "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    body = {"jsonrpc": "2.0", "id": 7, "method": "subscriptions/listen", "params": {"notifications": {"toolsListChanged": True}, "_meta": meta}}
    connection.request("POST", "/mcp", json.dumps(body), {**RPC_HEADERS, "MCP-Protocol-Version": MODERN_PROTOCOL, "Mcp-Method": "subscriptions/listen"})
    return connection, connection.getresponse()


class TestListenStreams:
    def test_shutdown_ends_an_open_stream_with_its_final_result_and_does_not_wait_for_the_timeout(self, web_server):
        server, thread, port = web_server
        connection, response = _open_listen_stream(port)
        try:
            assert response.status == 200
            while b"acknowledged" not in (line := response.readline()):
                assert line
            started = time.monotonic()
            server.should_exit = True
            rest = response.read().decode()
            thread.join(10)
            assert not thread.is_alive() and time.monotonic() - started < 5
            assert main.market_pulse_write._shutting_down.is_set()
        finally:
            connection.close()
        final = json.loads([line for line in rest.splitlines() if line.startswith("data:")][-1].removeprefix("data:"))
        assert final["id"] == 7 and "result" in final

    def test_ending_the_streams_without_any_open_is_harmless(self):
        mcp_server.end_listen_streams()


class TestLiveLogView:
    def test_shutdown_ends_an_open_view_and_does_not_wait_for_the_timeout(self, web_server, monkeypatch, tmp_path):
        log_file = tmp_path / "app.log"
        log_file.write_text("before\n")
        monkeypatch.setattr(routes, "_active_log_path", lambda: log_file)
        server, thread, port = web_server
        connection = http.client.HTTPConnection(_HOST, port, timeout=15)
        try:
            connection.request("GET", "/api/logs/stream")
            response = connection.getresponse()
            assert response.status == 200 and response.readline() == b": keep-alive\n"
            started = time.monotonic()
            server.should_exit = True
            response.read()
            thread.join(10)
            assert not thread.is_alive() and time.monotonic() - started < 5
        finally:
            connection.close()


class TestClientLeftBeforeItsRequestWasRead:
    @pytest.mark.parametrize("messages", [
        [{"type": "http.disconnect"}], [{"type": "http.request", "body": b'{"jsonrpc"', "more_body": True}, {"type": "http.disconnect"}],
    ], ids=["no body", "part of the body"])
    def test_it_is_logged_as_a_client_disconnect_without_an_error_and_without_calling_the_sdk(self, mcp_client, monkeypatch, caplog, messages):
        logged, released, sent, queue = [], [], [], list(messages)

        async def sdk(scope, receive, send):
            raise AssertionError("the SDK was called")

        async def receive():
            return queue.pop(0) if queue else {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        real_release = limits.release
        monkeypatch.setattr(transport.endpoint, "active", [sdk])
        monkeypatch.setattr(transport.audit, "record", lambda *args: logged.append(args))
        monkeypatch.setattr(transport.limits, "release", lambda key: (released.append(key), real_release(key)))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/mcp", "raw_path": b"/mcp",
            "query_string": b"", "root_path": "", "client": (_HOST, 5000), "server": ("localhost", 8090),
            "headers": [(b"host", b"localhost"), (b"authorization", f"Bearer {MCP_KEY}".encode()), (b"content-type", b"application/json")],
        }
        with caplog.at_level(logging.WARNING):
            asyncio.run(main.app(scope, receive, send))
        assert sent[0]["status"] == transport.CLIENT_DISCONNECTED
        ((_, _, method, name, status, *_),) = logged
        assert (method, name, status) == (None, None, transport.CLIENT_DISCONNECTED)
        assert len(released) == 1
        assert not [r for r in caplog.records if r.exc_info]
