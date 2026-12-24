"""PLC client abstraction using python-snap7 for the VIPA PLC integration."""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

_LOGGER = logging.getLogger(__name__)

# On Home Assistant OS (and other systems without ldconfig), ctypes.util.find_library()
# cannot locate libsnap7.  python-snap7 ships the native library inside its own package
# under snap7/lib/libsnap7.so.  We call snap7.common.load_library() with the explicit
# path before anything else imports snap7, so the singleton is already initialised with
# the correct path when snap7.client is imported below.
try:
    import pathlib

    import snap7.common as _snap7_common  # noqa: PLC0415

    _snap7_dir = pathlib.Path(_snap7_common.__file__).parent
    _lib_dir = _snap7_dir / "lib"
    _candidates = (
        list(_lib_dir.glob("libsnap7.so*")) if _lib_dir.is_dir() else []
    ) + list(_snap7_dir.glob("libsnap7.so*"))

    if _candidates:
        _lib_path = str(_candidates[0])
        _LOGGER.debug("Pre-loading snap7 library from %s", _lib_path)
        _snap7_common.load_library(_lib_path)
    else:
        _LOGGER.warning(
            "No bundled libsnap7.so found in %s – relying on system library", _snap7_dir
        )
except Exception as _exc:  # noqa: BLE001
    _LOGGER.warning("snap7 pre-load failed (%s) – relying on system library", _exc)

import snap7.client
import snap7.util

from .address import S7Address, parse_address

# The C based snap7 raises RuntimeError or OSError. The pure Python snap7 (which
# pip builds on Home Assistant OS) raises S7Error, a plain Exception, for
# timeouts and protocol errors as well.
try:
    from snap7.error import S7Error as _S7Error  # type: ignore[attr-defined]
except (ImportError, AttributeError):
    _S7Error = RuntimeError  # type: ignore[assignment,misc]

# Tuple of all snap7 exception types treated as communication failures
_SNAP7_ERRORS = (RuntimeError, OSError, _S7Error)


class PLCConnectionError(Exception):
    """Raised when a PLC connection attempt fails."""


class PLCCommunicationError(Exception):
    """Raised when a read or write operation fails."""


# One S7-300 response carries at most 222 data bytes (PDU 240)
_MAX_READ_BYTES = 200
_MAX_GAP_BYTES = 32


def _group_reads(
    parsed: Iterable[tuple[str, S7Address]],
) -> Iterator[tuple[int, int, int, list[tuple[str, S7Address]]]]:
    """Group addresses into (db_number, start_byte, size, members) requests."""
    members: list[tuple[str, S7Address]] = []
    for item in sorted(parsed, key=lambda p: (p[1].db_number, p[1].byte_index)):
        if members:
            first, last, addr = members[0][1], members[-1][1], item[1]
            if (
                addr.db_number != first.db_number
                or addr.byte_index - last.byte_index > _MAX_GAP_BYTES
                or addr.byte_index - first.byte_index >= _MAX_READ_BYTES
            ):
                yield first.db_number, first.byte_index, last.byte_index - first.byte_index + 1, members
                members = []
        members.append(item)
    if members:
        first, last = members[0][1], members[-1][1]
        yield first.db_number, first.byte_index, last.byte_index - first.byte_index + 1, members


class PLCClient:
    """Thin wrapper around snap7.client.Client for VIPA / S7 PLCs."""

    def __init__(self, host: str, rack: int, slot: int, port: int = 102) -> None:
        self._host = host
        self._rack = rack
        self._slot = slot
        self._port = port
        self._client: snap7.client.Client | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Connect to the PLC.

        Raises:
            PLCConnectionError: If the connection cannot be established.
        """
        with self._lock:
            self._connect_locked()

    def _connect_locked(self) -> None:
        """Open a fresh connection; the caller holds the lock."""
        _LOGGER.debug(
            "Connecting to PLC at %s:%d (rack=%d, slot=%d)",
            self._host,
            self._port,
            self._rack,
            self._slot,
        )
        self._drop_connection()  # the PLC only offers a few connections
        client = snap7.client.Client()
        try:
            client.connect(self._host, self._rack, self._slot, self._port)
        except _SNAP7_ERRORS as exc:
            raise PLCConnectionError(
                f"Cannot connect to PLC at {self._host}:{self._port}: {exc}"
            ) from exc

        if not client.get_connected():
            raise PLCConnectionError(
                f"Connection to PLC at {self._host}:{self._port} reported success "
                "but client is not connected"
            )

        self._client = client
        _LOGGER.debug("Connected to PLC at %s:%d", self._host, self._port)

    def disconnect(self) -> None:
        """Disconnect from the PLC."""
        with self._lock:
            self._drop_connection()
        _LOGGER.debug("Disconnected from PLC at %s:%d", self._host, self._port)

    def is_connected(self) -> bool:
        """Return True if the client currently has an active connection."""
        client = self._client
        if client is None:
            return False
        try:
            return bool(client.get_connected())
        except _SNAP7_ERRORS:
            return False

    # ------------------------------------------------------------------
    # Read / write helpers
    # ------------------------------------------------------------------

    def _resolve(self, address: str) -> S7Address:
        """Parse and return an S7Address, raising PLCCommunicationError on failure."""
        return parse_address(address)

    def _drop_connection(self) -> None:
        """Close the connection so is_connected() returns False; the caller holds the lock."""
        client, self._client = self._client, None
        if client is not None:
            try:
                client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def _read_block(self, db_number: int, start: int, size: int) -> bytearray:
        """Read bytes; the caller holds the lock and handles errors."""
        data = self._client.db_read(db_number, start, size)
        if len(data) != size:
            raise PLCCommunicationError(f"expected {size} bytes, got {len(data)}")
        return data

    @contextmanager
    def _exchange(self, action: str) -> Iterator[None]:
        """Drop the connection if a request fails for any reason.

        S7 answers arrive in order. After a failed request the answer may still
        be on its way and would be taken for the answer to the next request, so
        door contacts would show the bits of other data. Only a new connection
        is safe.
        """
        try:
            yield
        except Exception as exc:
            self._drop_connection()
            raise PLCCommunicationError(f"{action} failed: {exc}") from exc

    def read_bool(self, address: str) -> bool:
        """Read a single boolean bit from the PLC.

        Args:
            address: S7 address string e.g. ``DB2,X0.0``.

        Returns:
            Boolean value of the bit.

        Raises:
            PLCCommunicationError: On communication failure.
        """
        addr = self._resolve(address)
        _LOGGER.debug("Reading bit %s", addr)
        with self._lock:
            if self._client is None:
                raise PLCCommunicationError(f"Read failed for {addr}: not connected")
            with self._exchange(f"Read of {addr}"):
                data = self._read_block(addr.db_number, addr.byte_index, 1)
        value = bool(data[0] >> addr.bit_index & 1)
        _LOGGER.debug("Read %s = %s", addr, value)
        return value

    def read_bools(self, addresses: Iterable[str]) -> dict[str, bool | None]:
        """Read many bits with as few PLC requests as possible.

        Neighbouring bytes of a data block are fetched together. The lock is
        released between requests so switching commands are not held up.
        An invalid address yields None.

        Raises:
            PLCCommunicationError: If a request fails; the connection is then closed.
        """
        result: dict[str, bool | None] = {}
        parsed: list[tuple[str, S7Address]] = []
        for address in addresses:
            try:
                parsed.append((address, self._resolve(address)))
            except ValueError as exc:
                _LOGGER.warning("Skipping invalid address: %s", exc)
                result[address] = None

        for db_number, start, size, members in _group_reads(parsed):
            with self._lock:
                if self._client is None:
                    raise PLCCommunicationError("Read failed: not connected")
                with self._exchange(f"Read of DB{db_number} bytes {start}-{start + size - 1}"):
                    data = self._read_block(db_number, start, size)
            for address, addr in members:
                result[address] = bool(data[addr.byte_index - start] >> addr.bit_index & 1)
        return result

    def write_bool(self, address: str, value: bool) -> None:
        """Write a single boolean bit to the PLC, reconnecting first if necessary.

        Args:
            address: S7 address string e.g. ``DB12,X6.0``.
            value: Boolean value to write.

        Raises:
            PLCCommunicationError: On communication failure.
        """
        addr = self._resolve(address)
        _LOGGER.debug("Writing bit %s = %s", addr, value)
        with self._lock:
            if self._client is None:
                try:
                    self._connect_locked()
                except PLCConnectionError as exc:
                    raise PLCCommunicationError(f"Write of {addr} failed: {exc}") from exc
            with self._exchange(f"Write of {addr}"):
                data = self._read_block(addr.db_number, addr.byte_index, 1)
                snap7.util.set_bool(data, 0, addr.bit_index, value)
                self._client.db_write(addr.db_number, addr.byte_index, data)
        _LOGGER.debug("Wrote %s = %s", addr, value)

    def pulse_bool(self, address: str, duration: float) -> None:
        """Write True, wait *duration* seconds, then write False.

        The reset to False is performed in a ``finally`` block so the PLC bit
        is always cleared, even when an exception occurs during the sleep.

        Args:
            address: S7 address string.
            duration: How long (seconds) to hold the bit high (max 10.0).

        Raises:
            PLCCommunicationError: On communication failure.
        """
        duration = min(duration, 10.0)  # safety cap
        _LOGGER.debug("Pulsing bit %s for %.2f s", address, duration)
        self.write_bool(address, True)
        try:
            time.sleep(duration)
        finally:
            try:
                self.write_bool(address, False)
            except PLCCommunicationError:
                _LOGGER.error(
                    "Failed to reset bit %s after pulse – bit may be stuck HIGH!", address
                )
                raise
        _LOGGER.debug("Pulse complete for %s", address)
