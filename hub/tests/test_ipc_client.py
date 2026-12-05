import asyncio
import json

import pytest

# Intentionally importing module that doesn't exist yet
from bedjet_hub.ble.ipc_client import BleProxyClient


@pytest.mark.asyncio
async def test_ipc_client_send_command(tmp_path):
    sock_path = str(tmp_path / "test_client.sock")

    # 1. Mock the UDS Server (Daemon side)
    async def mock_handler(reader, writer):
        line = await reader.readline()
        if not line:
            return
        payload = json.loads(line.decode())

        # Echo back a success response matching the req_id
        response = {"req_id": payload["req_id"], "status": "ok", "error": None}
        writer.write(json.dumps(response).encode() + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(mock_handler, path=sock_path)

    # 2. Test the Proxy Client
    client = BleProxyClient(sock_path)
    try:
        await client.connect()

        # This should send {"cmd": "set_temperature", "args": {"c": 20.0}}
        # and wait for the response matching req_id
        await client.set_temperature(20.0)

    finally:
        await client.disconnect()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_ipc_client_tracks_ble_connection_separately_from_uds(tmp_path):
    sock_path = str(tmp_path / "test_ble_conn.sock")
    ready = asyncio.Event()

    async def mock_handler(reader, writer):
        writer.write(json.dumps({"event": "connection_update", "connected": False}).encode() + b"\n")
        await writer.drain()
        await ready.wait()
        writer.write(json.dumps({"event": "connection_update", "connected": True}).encode() + b"\n")
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(mock_handler, path=sock_path)
    client = BleProxyClient(sock_path)
    try:
        await client.connect()
        await asyncio.sleep(0.05)
        assert client.is_connected is False

        ready.set()
        await asyncio.sleep(0.05)
        assert client.is_connected is True
    finally:
        await client.disconnect()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_ipc_client_disconnect_does_not_spawn_zombie_reconnect(tmp_path):
    sock_path = str(tmp_path / "c.sock")
    connections = 0
    connected_ev = asyncio.Event()

    async def mock_handler(reader, writer):
        nonlocal connections
        connections += 1
        connected_ev.set()
        await reader.readline()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(mock_handler, path=sock_path)
    client = BleProxyClient(sock_path)
    try:
        await client.connect()
        await asyncio.wait_for(connected_ev.wait(), timeout=1.0)
        assert connections == 1
        await client.disconnect()
        await asyncio.sleep(0.15)
        assert connections == 1
        assert client.is_connected is False
    finally:
        await client.disconnect()
        server.close()
        await server.wait_closed()
