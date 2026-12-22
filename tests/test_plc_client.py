"""Tests for plc_client.py."""
from unittest.mock import MagicMock, patch

import pytest

from custom_components.vipa_plc.plc_client import (
    PLCCommunicationError,
    PLCConnectionError,
    PLCClient,
)


@pytest.fixture()
def mock_snap7_client():
    """Return a mocked snap7.client.Client."""
    with patch("custom_components.vipa_plc.plc_client.snap7.client.Client") as mock_cls:
        mock_instance = MagicMock()
        mock_cls.return_value = mock_instance
        yield mock_instance


class TestPLCClientConnect:
    def test_connect_success(self, mock_snap7_client: MagicMock) -> None:
        mock_snap7_client.get_connected.return_value = True
        client = PLCClient("10.0.0.1", 0, 2, 102)
        client.connect()
        mock_snap7_client.connect.assert_called_once_with("10.0.0.1", 0, 2, 102)

    def test_connect_raises_on_runtime_error(self, mock_snap7_client: MagicMock) -> None:
        mock_snap7_client.connect.side_effect = RuntimeError("timeout")
        client = PLCClient("10.0.0.1", 0, 2, 102)
        with pytest.raises(PLCConnectionError):
            client.connect()

    def test_connect_raises_if_not_connected_after(self, mock_snap7_client: MagicMock) -> None:
        mock_snap7_client.get_connected.return_value = False
        client = PLCClient("10.0.0.1", 0, 2, 102)
        with pytest.raises(PLCConnectionError):
            client.connect()

    def test_is_connected_false_by_default(self, mock_snap7_client: MagicMock) -> None:
        client = PLCClient("10.0.0.1", 0, 2, 102)
        assert not client.is_connected()


class TestPLCClientReadWrite:
    def test_read_bool(self, mock_snap7_client: MagicMock) -> None:
        data = bytearray([0b00000001])  # bit 0 is True
        mock_snap7_client.db_read.return_value = data
        mock_snap7_client.get_connected.return_value = True
        client = PLCClient("10.0.0.1", 0, 2, 102)
        client.connect()
        result = client.read_bool("DB2,X0.0")
        assert result is True
        mock_snap7_client.db_read.assert_called_once_with(2, 0, 1)

    def test_read_bool_raises_on_error(self, mock_snap7_client: MagicMock) -> None:
        mock_snap7_client.db_read.side_effect = RuntimeError("read error")
        mock_snap7_client.get_connected.return_value = True
        client = PLCClient("10.0.0.1", 0, 2, 102)
        client.connect()
        with pytest.raises(PLCCommunicationError):
            client.read_bool("DB2,X0.0")

    def test_write_bool(self, mock_snap7_client: MagicMock) -> None:
        data = bytearray([0b00000000])
        mock_snap7_client.db_read.return_value = data
        mock_snap7_client.get_connected.return_value = True
        client = PLCClient("10.0.0.1", 0, 2, 102)
        client.connect()
        client.write_bool("DB2,X0.0", True)
        mock_snap7_client.db_write.assert_called_once()

    def test_write_bool_raises_on_error(self, mock_snap7_client: MagicMock) -> None:
        mock_snap7_client.db_read.side_effect = RuntimeError("write error")
        mock_snap7_client.get_connected.return_value = True
        client = PLCClient("10.0.0.1", 0, 2, 102)
        client.connect()
        with pytest.raises(PLCCommunicationError):
            client.write_bool("DB2,X0.0", True)

    def test_pulse_bool(self, mock_snap7_client: MagicMock) -> None:
        data = bytearray([0b00000000])
        mock_snap7_client.db_read.return_value = data
        mock_snap7_client.get_connected.return_value = True
        client = PLCClient("10.0.0.1", 0, 2, 102)
        client.connect()
        with patch("custom_components.vipa_plc.plc_client.time.sleep") as mock_sleep:
            client.pulse_bool("DB2,X0.0", 0.1)
            mock_sleep.assert_called_once_with(0.1)
        assert mock_snap7_client.db_write.call_count == 2


class TestReadBools:
    def _client(self, mock: MagicMock) -> PLCClient:
        mock.get_connected.return_value = True
        client = PLCClient("10.0.0.1", 0, 2, 102)
        client.connect()
        return client

    def test_groups_neighbouring_bytes(self, mock_snap7_client: MagicMock) -> None:
        client = self._client(mock_snap7_client)
        blocks = {2: bytearray([0b00000001, 0, 0b10000000]), 3: bytearray([0b00100000])}
        mock_snap7_client.db_read.side_effect = lambda db, start, size: blocks[db][:size]
        result = client.read_bools({"DB2,X0.0", "DB2,X0.1", "DB2,X2.7", "DB3,X1.5"})
        assert result == {"DB2,X0.0": True, "DB2,X0.1": False, "DB2,X2.7": True, "DB3,X1.5": True}
        assert [c.args for c in mock_snap7_client.db_read.call_args_list] == [(2, 0, 3), (3, 1, 1)]

    def test_splits_far_apart_and_long_ranges(self, mock_snap7_client: MagicMock) -> None:
        client = self._client(mock_snap7_client)
        mock_snap7_client.db_read.side_effect = lambda db, start, size: bytearray(size)
        addresses = [f"DB2,X{b}.0" for b in range(0, 400, 20)] + ["DB2,X900.0"]
        assert len(client.read_bools(addresses)) == len(addresses)
        reads = [c.args for c in mock_snap7_client.db_read.call_args_list]
        assert all(size <= 200 for _, _, size in reads)
        assert reads[-1] == (2, 900, 1)

    def test_invalid_address_does_not_stop_the_rest(self, mock_snap7_client: MagicMock) -> None:
        client = self._client(mock_snap7_client)
        mock_snap7_client.db_read.return_value = bytearray([1])
        assert client.read_bools(["quatsch", "DB2,X0.0"]) == {"quatsch": None, "DB2,X0.0": True}

    def test_not_connected(self) -> None:
        with pytest.raises(PLCCommunicationError):
            PLCClient("10.0.0.1", 0, 2, 102).read_bools(["DB2,X0.0"])
