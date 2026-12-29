"""Read UTC from public NTP servers and keep the launch clock on it."""

from __future__ import annotations

import asyncio
import math
import secrets
import socket
import struct
import time
from collections.abc import Sequence
from dataclasses import dataclass

from . import logging
from .scheduling import (
    NANOSECONDS_PER_MILLISECOND,
    NANOSECONDS_PER_SECOND,
    counter_ns,
    is_network_utc,
    set_utc_reference,
    utc_now_ns,
    wait_until_utc_ns,
)

NTP_SERVERS = ("time.cloudflare.com", "time.google.com", "time.apple.com", "time.windows.com")
NTP_PORT = 123
NTP_TIMEOUT_SECONDS = 1.5
RESYNCHRONIZE_INTERVAL_SECONDS = 300
# RFC 4330 asks clients to wait at least one minute between requests to a server.
MINIMUM_QUERY_INTERVAL_SECONDS = 60
SYSTEM_CLOCK_CHECK_INTERVAL_SECONDS = 10
SYSTEM_CLOCK_CHANGE_NS = 100 * NANOSECONDS_PER_MILLISECOND
COUNTER_DRIFT_PARTS_PER_MILLION = 100
# Version 4 in client mode; the server copies the random transmit field into its reply.
_NTP_REQUEST = struct.Struct("!B39x8s")
_NTP_RESPONSE = struct.Struct("!BB2xII4x8x8sQQ")
_NTP_CLIENT_HEADER = 0x23
_NTP_SERVER_MODE = 4
_NTP_UNSYNCHRONIZED = 3
_NTP_MAX_STRATUM = 15
_SECONDS_FROM_1900_TO_1970 = 2_208_988_800


@dataclass(frozen=True, slots=True)
class ClockSample:
    """UTC minus `counter_ns`, with the largest error the reply allows."""

    utc_minus_counter_ns: int
    error_ns: int


_attempted_at_counter_ns = -math.inf
_accepted_sample: ClockSample | None = None
_accepted_at_counter_ns = 0
_system_minus_perf_counter_ns = 0


class _NtpExchange(asyncio.DatagramProtocol):
    """Send one request and resolve with the first valid reply to it."""

    def __init__(self, result: asyncio.Future[ClockSample]) -> None:
        self._result = result
        self._nonce = secrets.token_bytes(8)
        self._sent_at_ns = 0

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.DatagramTransport)
        request = _NTP_REQUEST.pack(_NTP_CLIENT_HEADER, self._nonce)
        self._sent_at_ns = counter_ns()
        transport.sendto(request)

    def datagram_received(self, data: bytes, _addr: object) -> None:
        received_at_ns = counter_ns()
        sample = decode_ntp_response(data, self._nonce, self._sent_at_ns, received_at_ns)
        if sample is not None and not self._result.done():
            self._result.set_result(sample)

    def error_received(self, exc: Exception) -> None:
        if not self._result.done():
            self._result.set_exception(exc)


def decode_ntp_response(
    response: bytes, nonce: bytes, sent_at_ns: int, received_at_ns: int
) -> ClockSample | None:
    """Return a sample, or None unless a synchronized server answered this exact request."""
    if len(response) < _NTP_RESPONSE.size:
        return None
    header, stratum, root_delay, root_dispersion, origin, server_received, server_sent = (
        _NTP_RESPONSE.unpack_from(response)
    )
    if (
        header & 0b111 != _NTP_SERVER_MODE
        or header >> 6 == _NTP_UNSYNCHRONIZED
        or not 1 <= stratum <= _NTP_MAX_STRATUM
        or origin != nonce
        or not server_received
        or not server_sent
    ):
        return None
    server_received_ns = _ntp_timestamp_to_utc_ns(server_received)
    server_sent_ns = _ntp_timestamp_to_utc_ns(server_sent)
    round_trip_ns = (received_at_ns - sent_at_ns) - (server_sent_ns - server_received_ns)
    if round_trip_ns < 0 or server_sent_ns < server_received_ns:
        return None
    root_error_ns = (root_delay // 2 + root_dispersion) * NANOSECONDS_PER_SECOND >> 16
    # A reply this vague would agree with almost any other server.
    if root_error_ns >= NANOSECONDS_PER_SECOND:
        return None
    return ClockSample(
        ((server_received_ns - sent_at_ns) + (server_sent_ns - received_at_ns)) // 2,
        round_trip_ns // 2 + root_error_ns,
    )


def _ntp_timestamp_to_utc_ns(timestamp: int) -> int:
    seconds, fraction = timestamp >> 32, timestamp & 0xFFFF_FFFF
    # The 32-bit seconds counter restarts in 2036, so small values belong to the next era.
    if seconds < 1 << 31:
        seconds += 1 << 32
    return (seconds - _SECONDS_FROM_1900_TO_1970) * NANOSECONDS_PER_SECOND + (
        fraction * NANOSECONDS_PER_SECOND >> 32
    )


def select_agreed_sample(samples: Sequence[ClockSample]) -> ClockSample | None:
    """Return the most precise sample that a majority, and at least one other server, supports."""
    for candidate in sorted(samples, key=lambda sample: sample.error_ns):
        supporters = sum(
            abs(candidate.utc_minus_counter_ns - other.utc_minus_counter_ns)
            <= candidate.error_ns + other.error_ns
            for other in samples
        )
        if supporters >= 2 and supporters * 2 > len(samples):
            return candidate
    return None


async def _query_server(host: str) -> ClockSample | None:
    loop = asyncio.get_running_loop()
    result: asyncio.Future[ClockSample] = loop.create_future()
    try:
        async with asyncio.timeout(NTP_TIMEOUT_SECONDS):
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _NtpExchange(result),
                remote_addr=(host, NTP_PORT),
                family=socket.AF_INET,
            )
            try:
                return await result
            finally:
                transport.close()
    except (OSError, TimeoutError):
        return None


def _is_read_due(interval_seconds: int) -> bool:
    """Return whether the last attempt to read network time is at least this old."""
    return counter_ns() - _attempted_at_counter_ns >= interval_seconds * NANOSECONDS_PER_SECOND


def _is_accepted_sample_better(sample: ClockSample) -> bool:
    """Return whether the clock in use agrees with this sample and is more precise."""
    if _accepted_sample is None:
        return False
    elapsed_ns = counter_ns() - _accepted_at_counter_ns
    accepted_error_ns = (
        _accepted_sample.error_ns + elapsed_ns * COUNTER_DRIFT_PARTS_PER_MILLION // 1_000_000
    )
    difference_ns = abs(sample.utc_minus_counter_ns - _accepted_sample.utc_minus_counter_ns)
    return (
        accepted_error_ns < sample.error_ns and difference_ns <= accepted_error_ns + sample.error_ns
    )


async def _synchronize() -> bool:
    global _accepted_at_counter_ns, _accepted_sample
    global _attempted_at_counter_ns, _system_minus_perf_counter_ns
    _attempted_at_counter_ns = counter_ns()
    answers = await asyncio.gather(*(_query_server(host) for host in NTP_SERVERS))
    sample = select_agreed_sample([answer for answer in answers if answer is not None])
    if sample is None:
        return False
    if not _is_accepted_sample_better(sample):
        _accepted_sample = sample
        _accepted_at_counter_ns = counter_ns()
        set_utc_reference(sample.utc_minus_counter_ns)
    _system_minus_perf_counter_ns = time.time_ns() - time.perf_counter_ns()
    return True


async def synchronize_utc() -> None:
    """Put the launch clock on network UTC, or warn that it follows the system clock."""
    if not await _synchronize():
        logging.warn("Internet time is unavailable; the mint will follow this computer's clock.")
        return
    error_ms = (time.time_ns() - utc_now_ns()) / NANOSECONDS_PER_MILLISECOND
    direction = "fast" if error_ms > 0 else "slow"
    logging.success(
        f"Internet time loaded; this computer's clock is {abs(error_ms):.0f} ms {direction}."
    )


async def refresh_utc() -> None:
    """Read network time again unless the last attempt was less than a minute ago."""
    if _is_read_due(MINIMUM_QUERY_INTERVAL_SECONDS):
        await _synchronize()


async def _keep_synchronized(read_lock: asyncio.Lock) -> None:
    """Read network time again regularly, and soon after a sleep or a system clock change.

    `time.perf_counter_ns` can stop during sleep, so the system clock then moves against it.
    `counter_ns` would hide that sleep, whose length the computer may measure inexactly.
    """
    while True:
        await asyncio.sleep(SYSTEM_CLOCK_CHECK_INTERVAL_SECONDS)
        changed_ns = abs(time.time_ns() - time.perf_counter_ns() - _system_minus_perf_counter_ns)
        is_urgent = changed_ns >= SYSTEM_CLOCK_CHANGE_NS or not is_network_utc()
        interval = MINIMUM_QUERY_INTERVAL_SECONDS if is_urgent else RESYNCHRONIZE_INTERVAL_SECONDS
        if _is_read_due(interval):
            async with read_lock:
                await _synchronize()


async def wait_until_utc_synchronized(target_utc_ns: int) -> None:
    """Wait for UTC with network time kept fresh, then read it a last time.

    The clock is not adjusted after this returns, so launch times stay fixed.
    """
    if utc_now_ns() >= target_utc_ns:
        return
    read_lock = asyncio.Lock()
    task = asyncio.create_task(_keep_synchronized(read_lock))
    try:
        await wait_until_utc_ns(target_utc_ns)
        # A cancelled read still counts as an attempt, so `refresh_utc` would not read again.
        async with read_lock:
            task.cancel()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await refresh_utc()
