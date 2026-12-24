"""A late PLC response must never be taken for the answer to another request.

Runs the real snap7 client against a tiny S7 server on localhost that can hold
back one response, as happens when a network switch restarts.
"""
import socket
import struct
import threading
import time

import pytest

from custom_components.vipa_plc.plc_client import PLCClient, PLCCommunicationError

DOOR, WINDOW, LIGHT = "DB3,X1.5", "DB2,X0.0", "DB12,X6.0"


class FakePLC:
    """Minimal S7 server: connect, read DB bytes, write DB bytes."""

    def __init__(self) -> None:
        self.db = {2: bytearray(b"\xff" * 64), 3: bytearray(64), 12: bytearray(64)}
        self.delay_next = 0.0
        self.writes: list[tuple[int, int, bytes]] = []
        self.connections = 0
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._listener.close()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _recv(conn: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def _serve(self, conn: socket.socket) -> None:
        try:
            while True:
                length = struct.unpack(">H", self._recv(conn, 4)[2:])[0]
                payload = self._recv(conn, length - 4)
                if payload[1] == 0xE0:  # connection request
                    reply = bytes([6, 0xD0]) + payload[4:6] + b"\x00\x01\x00"
                elif payload[1] == 0xF0:
                    reply = b"\x02\xf0\x80" + self._s7(payload[3:])
                else:
                    return
                delay, self.delay_next = self.delay_next, 0.0
                time.sleep(delay)
                conn.sendall(struct.pack(">BBH", 3, 0, len(reply) + 4) + reply)
        except OSError:
            pass
        finally:
            conn.close()

    def _s7(self, pdu: bytes) -> bytes:
        ref, param_len = pdu[4:6], struct.unpack(">H", pdu[6:8])[0]
        param, data = pdu[10 : 10 + param_len], pdu[10 + param_len :]
        if param[0] == 0xF0:  # setup communication
            out_param, out = b"\xf0\x00\x00\x01\x00\x01\x00\xf0", b""
        else:
            transport, count, number = struct.unpack(">BHH", param[5:10])
            start = int.from_bytes(param[11:14], "big") // 8
            size = count * (2 if transport == 4 else 1)
            block = self.db[number]
            out_param = param[:2]
            if param[0] == 4:
                out = b"\xff\x04" + struct.pack(">H", size * 8) + block[start : start + size]
            else:
                value = data[4 : 4 + size]
                block[start : start + size] = value
                self.writes.append((number, start, bytes(value)))
                out = b"\xff"
        return b"\x32\x03\x00\x00" + ref + struct.pack(">HH", len(out_param), len(out)) + b"\x00\x00" + out_param + out


@pytest.fixture()
def plc():
    server = FakePLC()
    yield server
    server.close()


@pytest.fixture()
def client(plc: FakePLC):
    client = PLCClient("127.0.0.1", 0, 2, plc.port)
    client.connect()
    connection = getattr(client._client, "connection", None)
    if getattr(connection, "socket", None) is None:
        pytest.skip("needs the pure Python snap7 (3.x)")
    connection.socket.settimeout(0.2)
    yield client
    client.disconnect()


def _poll(client: PLCClient) -> dict[str, bool | None] | None:
    """One coordinator cycle; None means the entities are unavailable."""
    if not client.is_connected():
        client.connect()
    try:
        return client.read_bools([WINDOW, DOOR])
    except PLCCommunicationError:
        return None


def test_late_response_does_not_shift_values(plc: FakePLC, client: PLCClient) -> None:
    expected = {WINDOW: True, DOOR: False}
    assert _poll(client) == expected
    plc.delay_next = 0.4
    assert _poll(client) is None
    time.sleep(0.4)  # the late response has arrived by now
    assert [_poll(client) for _ in range(5)] == [expected] * 5
    assert plc.connections == 2


def test_late_response_does_not_corrupt_writes(plc: FakePLC, client: PLCClient) -> None:
    plc.delay_next = 0.4
    assert _poll(client) is None  # late answer would be DB2 = 0xFF
    time.sleep(0.4)
    client.write_bool(LIGHT, True)  # reconnects on its own
    assert plc.writes == [(12, 6, b"\x01")]
