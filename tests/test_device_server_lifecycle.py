# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0
"""Lifecycle of the dummy Telnet device server used by test_telnet_via_jump.

A listening socket that is closed from another thread while that thread is
blocked in accept() is NOT necessarily released on Linux: the blocked call
keeps the listener alive and it keeps accepting connections. close() must
therefore stop the server's own threads and verify that they ended, so that
no earlier test's server lingers into a later test."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from test_telnet_via_jump import DeviceServer


def _port_is_released(port: int) -> bool:
    """True when nothing listens on the port any more (SO_REUSEADDR ignores
    TIME_WAIT leftovers of closed connections, not an active listener)."""
    probe = socket.socket()
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_serves_a_connection_before_close():
    srv = DeviceServer()
    try:
        client = socket.create_connection(("127.0.0.1", srv.port), timeout=3)
        client.settimeout(3)
        assert b"Username:" in client.recv(64)
        assert _wait_until(lambda: srv.connections == 1)
        client.close()
    finally:
        srv.close()


def test_close_stops_the_accept_thread_and_releases_the_listener():
    srv = DeviceServer()
    port = srv.port
    srv.close()
    assert not srv.accept_thread.is_alive()
    assert _port_is_released(port)
    assert srv.connections == 0  # the internal wake-up is not a client


def test_closed_server_accepts_no_further_connection():
    srv = DeviceServer()
    port = srv.port
    srv.close()
    # Another listener may now own the port; a closed DeviceServer must not
    # answer, so a fresh client sees refusal or silence, never its banner.
    try:
        client = socket.create_connection(("127.0.0.1", port), timeout=1)
    except OSError:
        return
    client.settimeout(0.5)
    try:
        assert client.recv(64) == b""
    except (socket.timeout, OSError):
        pass
    finally:
        client.close()
    assert srv.connections == 0


def test_close_ends_active_handlers_and_their_connections():
    srv = DeviceServer()
    client = socket.create_connection(("127.0.0.1", srv.port), timeout=3)
    client.settimeout(3)
    assert b"Username:" in client.recv(64)
    assert _wait_until(lambda: srv.connections == 1)
    handlers = list(srv.handler_threads)
    assert len(handlers) == 1 and handlers[0].is_alive()
    srv.close()
    assert not any(t.is_alive() for t in handlers)
    assert client.recv(64) == b""  # EOF: the server side was closed
    client.close()


def test_close_is_idempotent():
    srv = DeviceServer()
    srv.close()
    srv.close()
    assert not srv.accept_thread.is_alive()


def test_close_reports_a_thread_that_does_not_stop(monkeypatch):
    release = threading.Event()

    class Stuck(DeviceServer):
        def _client(self, c):
            release.wait(10)  # ignores the socket being shut down
            c.close()

    monkeypatch.setattr(Stuck, "_JOIN_TIMEOUT_SECONDS", 0.3)
    srv = Stuck()
    client = socket.create_connection(("127.0.0.1", srv.port), timeout=3)
    assert _wait_until(lambda: srv.connections == 1)
    try:
        with pytest.raises(RuntimeError, match="did not stop"):
            srv.close()
    finally:
        release.set()
        client.close()
    srv.close()  # once the handler is released a retry completes cleanly
    assert not any(t.is_alive() for t in srv.handler_threads)
