"""Tests for supervising the connection to rocko."""

import asyncio
from collections.abc import Generator
from datetime import timedelta
import logging
from pathlib import Path
import shutil
import tempfile
from typing import Any
from unittest.mock import MagicMock, patch

from aiohttp import web
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
import pytest_socket
from rocko_client import CannotConnectError, ConnectionClosedError
from rocko_client.version import WS_PATH

from custom_components.rocko.connection import RockoConnection, reconnect_delay
from custom_components.rocko.const import CONF_MODE, CONF_SOCKET, DOMAIN, MODE_CONNECT
from custom_components.rocko.server import RockoServerError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant

from . import run_tasks
from .conftest import MockClients


@pytest.fixture
async def spawned(
    hass: HomeAssistant,
    mock_spawn_entry: MockConfigEntry,
    mock_server: MagicMock,
    mock_clients: MockClients,
) -> MockConfigEntry:
    """An entry that runs the daemon, set up."""
    mock_spawn_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_spawn_entry.entry_id)
    await hass.async_block_till_done()
    return mock_spawn_entry


@pytest.fixture
def socket_dir() -> Generator[Path]:
    """A short private directory for a socket path (macOS caps them at 104 bytes).

    Connecting to a Unix socket is allowed too, which Home Assistant's test
    plugin blocks with every host but 127.0.0.1.
    """
    pytest_socket.socket_allow_hosts(["127.0.0.1"], allow_unix_socket=True)
    path = Path(tempfile.mkdtemp(prefix="rocko-ha-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


async def _hang(*args: Any, **kwargs: Any) -> None:
    """Never answer."""
    await asyncio.Event().wait()


def _connection(entry: MockConfigEntry) -> RockoConnection:
    return entry.runtime_data.connection


async def _tick(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await run_tasks(hass)


@pytest.mark.parametrize(
    ("attempt", "delay"),
    [(0, 0), (1, 1), (2, 2), (3, 4), (6, 32), (7, 60), (1000, 60)],
)
def test_reconnect_delay(attempt: int, delay: int) -> None:
    """Attempts double their delay from 1 s up to a minute; the first is immediate."""
    assert reconnect_delay(attempt) == delay


async def test_ping(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The connection is pinged every 10 s."""
    client = mock_clients.last
    client.ping.assert_not_awaited()
    await _tick(hass, freezer, 10)
    client.ping.assert_awaited_once()
    await _tick(hass, freezer, 10)
    assert client.ping.await_count == 2
    assert _connection(init_integration).client is client


async def test_ping_timeout_reconnects(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A ping without pong drops the connection and opens a new one."""
    caplog.set_level(logging.INFO)
    old = mock_clients.last
    old.ping.side_effect = TimeoutError
    await _tick(hass, freezer, 10)

    assert "Lost the connection to rocko: no pong within 5 s" in caplog.text
    old.close.assert_awaited_once()
    assert len(mock_clients.clients) == 2
    assert _connection(init_integration).client is mock_clients.last
    assert "Reconnected to rocko 0.1.0" in caplog.text

    # The old connection's ping timer is gone, the new one pings.
    await _tick(hass, freezer, 10)
    old.ping.assert_awaited_once()
    mock_clients.last.ping.assert_awaited_once()


async def test_ping_fails_reconnects(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A ping that fails on a closed connection reconnects."""
    mock_clients.last.ping.side_effect = ConnectionClosedError("not connected")
    await _tick(hass, freezer, 10)
    assert "Lost the connection to rocko: ping failed: not connected" in caplog.text
    assert len(mock_clients.clients) == 2


async def test_connection_closed_reconnects(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A connection the daemon closes is reopened at once."""
    mock_clients.last.closed.set_result(ConnectionClosedError("the daemon shut down"))
    await run_tasks(hass)
    assert (
        "Lost the connection to rocko: connection closed: the daemon shut down"
        in caplog.text
    )
    assert len(mock_clients.clients) == 2
    assert _connection(init_integration).client is mock_clients.last


async def test_late_failure_of_old_connection_ignored(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A ping that fails after its connection was replaced changes nothing."""
    old = mock_clients.last
    release = asyncio.Event()

    async def _slow_ping() -> None:
        await release.wait()
        raise TimeoutError

    old.ping.side_effect = _slow_ping
    await _tick(hass, freezer, 10)
    old.closed.set_result(None)
    await run_tasks(hass)
    assert len(mock_clients.clients) == 2

    caplog.clear()
    release.set()
    await run_tasks(hass)
    assert "Lost the connection" not in caplog.text
    assert _connection(init_integration).client is mock_clients.last


async def test_reconnect_backoff(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failed reconnects are retried after growing delays."""
    caplog.set_level(logging.INFO)
    mock_clients.connect_errors = [CannotConnectError("refused")] * 3
    mock_clients.last.closed.set_result(None)
    await run_tasks(hass)
    assert len(mock_clients.clients) == 2
    assert _connection(init_integration).client is None
    assert "Reconnecting to rocko in 1 s" in caplog.text

    await _tick(hass, freezer, 1)
    assert len(mock_clients.clients) == 3
    assert "Reconnecting to rocko in 2 s" in caplog.text

    await _tick(hass, freezer, 1)
    assert len(mock_clients.clients) == 3
    await _tick(hass, freezer, 1)
    assert len(mock_clients.clients) == 4
    assert "Reconnecting to rocko in 4 s" in caplog.text

    await _tick(hass, freezer, 4)
    assert len(mock_clients.clients) == 5
    assert _connection(init_integration).client is mock_clients.last

    # A success starts the delays over.
    caplog.clear()
    mock_clients.connect_errors = [CannotConnectError("refused")]
    mock_clients.last.closed.set_result(None)
    await run_tasks(hass)
    assert "Reconnecting to rocko in 1 s" in caplog.text


async def test_unload_while_waiting_to_reconnect(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Unloading cancels the next reconnect attempt."""
    mock_clients.connect_errors = [CannotConnectError("refused")]
    mock_clients.last.closed.set_result(None)
    await run_tasks(hass)
    assert len(mock_clients.clients) == 2

    assert await hass.config_entries.async_unload(init_integration.entry_id)
    await _tick(hass, freezer, 60)
    assert len(mock_clients.clients) == 2


async def test_stopped_while_reconnecting(
    hass: HomeAssistant, init_integration: MockConfigEntry, mock_clients: MockClients
) -> None:
    """A connection opened after the stop is closed again."""
    connection = _connection(init_integration)

    async def _connect_while_stopping() -> None:
        await connection.async_stop()

    mock_clients.configure = [
        lambda client: setattr(client.connect, "side_effect", _connect_while_stopping)
    ]
    mock_clients.last.closed.set_result(None)
    await run_tasks(hass)
    mock_clients.last.close.assert_awaited_once()
    assert connection.client is None


async def test_failed_while_stopping(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A reconnect that fails after the stop schedules no other."""
    connection = _connection(init_integration)

    async def _fail_while_stopping() -> None:
        await connection.async_stop()
        raise CannotConnectError("refused")

    mock_clients.configure = [
        lambda client: setattr(client.connect, "side_effect", _fail_while_stopping)
    ]
    mock_clients.last.closed.set_result(None)
    await run_tasks(hass)
    await _tick(hass, freezer, 60)
    assert len(mock_clients.clients) == 2


async def test_lost_after_stop_ignored(
    hass: HomeAssistant, init_integration: MockConfigEntry, mock_clients: MockClients
) -> None:
    """Home Assistant stopping ends the supervision."""
    client = mock_clients.last
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    client.closed.set_result(None)
    await run_tasks(hass)
    assert len(mock_clients.clients) == 1


async def test_spawned_exit_restarts(
    hass: HomeAssistant,
    spawned: MockConfigEntry,
    mock_server: MagicMock,
    mock_clients: MockClients,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A spawned daemon that exits is restarted."""
    caplog.set_level(logging.INFO)
    mock_server.exit(1)
    await run_tasks(hass)
    assert "Lost the connection to rocko: rocko exited with code 1" in caplog.text
    assert "Restarting rocko" in caplog.text
    mock_server.async_ensure_running.assert_awaited_with(restart=True)
    assert len(mock_clients.clients) == 2
    assert _connection(spawned).client is mock_clients.last


async def test_spawned_connection_closed_reconnects(
    hass: HomeAssistant,
    spawned: MockConfigEntry,
    mock_server: MagicMock,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A closed connection to a spawned daemon is reopened before it is restarted."""
    mock_clients.connect_errors = [CannotConnectError("refused")]
    mock_clients.last.closed.set_result(None)
    await run_tasks(hass)
    mock_server.async_ensure_running.assert_awaited_with(restart=False)

    await _tick(hass, freezer, 1)
    mock_server.async_ensure_running.assert_awaited_with(restart=True)
    assert _connection(spawned).client is mock_clients.last


async def test_spawned_ping_timeout_restarts(
    hass: HomeAssistant,
    spawned: MockConfigEntry,
    mock_server: MagicMock,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A spawned daemon that does not answer is restarted."""
    mock_clients.last.ping.side_effect = TimeoutError
    await _tick(hass, freezer, 10)
    mock_server.async_ensure_running.assert_awaited_with(restart=True)


async def test_spawned_restart_fails(
    hass: HomeAssistant,
    spawned: MockConfigEntry,
    mock_server: MagicMock,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A restart that fails is retried later."""
    mock_server.async_ensure_running.side_effect = [RockoServerError("exited"), "s"]
    mock_server.exit(1)
    await run_tasks(hass)
    assert _connection(spawned).client is None
    await _tick(hass, freezer, 1)
    assert _connection(spawned).client is mock_clients.last
    assert mock_clients.paths[-1] == "s"


async def test_remote_connection_closed_reconnects(
    hass: HomeAssistant,
    mock_remote_entry: MockConfigEntry,
    mock_clients: MockClients,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A remote daemon's lost connection is reopened as a socket's, with backoff."""
    mock_remote_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_remote_entry.entry_id)
    await hass.async_block_till_done()

    mock_clients.connect_errors = [CannotConnectError("refused")]
    mock_clients.last.closed.set_result(ConnectionClosedError("reset"))
    await run_tasks(hass)
    assert len(mock_clients.remote_calls) == 2
    assert _connection(mock_remote_entry).client is None

    await _tick(hass, freezer, 1)
    assert len(mock_clients.remote_calls) == 3
    assert mock_clients.remote_calls[2] == mock_clients.remote_calls[0]
    assert mock_clients.paths == []
    assert _connection(mock_remote_entry).client is mock_clients.last


@pytest.mark.parametrize("hanging", ["connect", "info"])
async def test_setup_timeout(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_clients: MockClients,
    hanging: str,
) -> None:
    """A daemon that does not greet, or answer `info`, in time makes setup retry."""
    mock_clients.configure = [
        lambda client: setattr(getattr(client, hanging), "side_effect", _hang)
    ]
    mock_config_entry.add_to_hass(hass)
    with patch("custom_components.rocko.connection.CONNECT_TIMEOUT", 0.01):
        assert not await hass.config_entries.async_setup(mock_config_entry.entry_id)
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY
    assert (
        mock_config_entry.reason
        == "Could not connect to rocko: no answer within 0.01 s"
    )
    if hanging == "info":
        mock_clients.last.close.assert_awaited_once()


async def test_reconnect_timeout(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    mock_clients: MockClients,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reconnect the daemon does not answer in time fails and is retried later."""
    caplog.set_level(logging.DEBUG)
    mock_clients.configure = [lambda client: setattr(client.info, "side_effect", _hang)]
    with patch("custom_components.rocko.connection.CONNECT_TIMEOUT", 0.01):
        mock_clients.last.closed.set_result(None)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert len(mock_clients.clients) == 2
    mock_clients.last.close.assert_awaited_once()
    assert _connection(init_integration).client is None
    assert "Reconnect attempt 1 failed: no answer within 0.01 s" in caplog.text
    assert "Reconnecting to rocko in 1 s" in caplog.text


async def test_setup_daemon_that_never_greets(
    hass: HomeAssistant, socket_dir: Path
) -> None:
    """A socket that upgrades but never sends `hello` times out, and is let go.

    The real client against a real socket: the connection the timeout gave
    up on is closed, not left open behind the retry.
    """
    disconnected = asyncio.Event()

    async def _silent(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass
        disconnected.set()
        return ws

    app = web.Application()
    app.router.add_get(WS_PATH, _silent)
    runner = web.AppRunner(app)
    await runner.setup()
    path = socket_dir / "rocko.sock"
    await web.UnixSite(runner, str(path)).start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="rocko",
        data={CONF_MODE: MODE_CONNECT, CONF_SOCKET: str(path)},
    )
    entry.add_to_hass(hass)
    try:
        with patch("custom_components.rocko.connection.CONNECT_TIMEOUT", 0.1):
            assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        async with asyncio.timeout(1):
            await disconnected.wait()
    finally:
        await runner.cleanup()
