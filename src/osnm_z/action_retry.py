"""Private mint-action classification and bounded RPC preparation recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from enum import Enum

from . import logging
from .chain import SINGLE_RPC_WARMUP_TIMEOUT_SECONDS
from .errors import MintError
from .opensea_protocol import ErrorKind, ProtocolError
from .phase_selection import current_unix_timestamp
from .rpc_protocol import ChainError
from .scheduling import NANOSECONDS_PER_SECOND, utc_now_ns


class PrivateActionRetryDisposition(Enum):
    TRANSIENT = "transient"
    REAUTHENTICATE = "reauthenticate"
    PREOPEN = "preopen"
    TERMINAL = "terminal"


def private_action_retry_message(disposition: PrivateActionRetryDisposition) -> str:
    """Explain why the mint-data request is being retried."""
    return {
        PrivateActionRetryDisposition.TRANSIENT: (
            "OpenSea mint-data request failed temporarily; retrying."
        ),
        PrivateActionRetryDisposition.REAUTHENTICATE: (
            "OpenSea session needs to be refreshed; retrying the mint-data request."
        ),
        PrivateActionRetryDisposition.PREOPEN: (
            "OpenSea mint data is not available yet; retrying."
        ),
    }[disposition]


async def retry_committed_operation[T](
    label: str,
    operation: Callable[[float], Awaitable[T]],
    phase_ends_at: int | None,
    configured_attempts: int,
    retry_interval_ms: int,
    *,
    recovery_deadline_ns: int | None = None,
) -> T:
    """Use the recovery deadline when supplied; otherwise use the attempt budget.

    `operation` receives the time limit of its attempt in seconds.
    """
    attempt = 0
    last_error: ChainError | TimeoutError | None = None
    while True:
        if phase_ends_at is not None and current_unix_timestamp() >= phase_ends_at:
            raise MintError(f"{label} could not complete before the selected stage ended")
        if recovery_deadline_ns is not None and utc_now_ns() >= recovery_deadline_ns:
            if last_error is not None:
                raise last_error
            raise MintError(f"{label} did not finish before the mint-data window")
        timeout_seconds = SINGLE_RPC_WARMUP_TIMEOUT_SECONDS[
            min(attempt, len(SINGLE_RPC_WARMUP_TIMEOUT_SECONDS) - 1)
        ]
        now_seconds = utc_now_ns() / NANOSECONDS_PER_SECOND
        if phase_ends_at is not None:
            timeout_seconds = min(timeout_seconds, phase_ends_at - now_seconds)
        if recovery_deadline_ns is not None:
            timeout_seconds = min(
                timeout_seconds, recovery_deadline_ns / NANOSECONDS_PER_SECOND - now_seconds
            )
        attempt += 1
        try:
            async with asyncio.timeout(timeout_seconds):
                return await operation(timeout_seconds)
        except (ChainError, TimeoutError) as error:
            last_error = error
            if recovery_deadline_ns is None and attempt >= configured_attempts:
                raise
            if recovery_deadline_ns is not None and utc_now_ns() >= recovery_deadline_ns:
                raise
            detail = str(error) or (
                "request timed out" if isinstance(error, TimeoutError) else "RPC request failed"
            )
            logging.warn(f"{label} attempt {attempt} failed; retrying: {detail}")
            sleep_seconds = retry_interval_ms / 1_000
            if recovery_deadline_ns is not None:
                sleep_seconds = min(
                    sleep_seconds,
                    max(
                        0,
                        (recovery_deadline_ns - utc_now_ns()) / NANOSECONDS_PER_SECOND,
                    ),
                )
            await asyncio.sleep(sleep_seconds)


def classify_private_action_retry(
    error: ProtocolError,
    is_stage_switch_complete: bool,
) -> PrivateActionRetryDisposition:
    """Retry failed requests, and stage rejections until OpenSea has switched stages."""
    if error.kind in {
        ErrorKind.TRANSPORT,
        ErrorKind.RATE_LIMITED,
        ErrorKind.HTTP,
        ErrorKind.COMPATIBILITY,
    }:
        return PrivateActionRetryDisposition.TRANSIENT
    if error.kind in {
        ErrorKind.AUTHENTICATION,
        ErrorKind.AUTHENTICATION_REQUIRED,
        ErrorKind.AUTHENTICATION_SESSION_MISMATCH,
        ErrorKind.SESSION_REQUIRED,
    }:
        return PrivateActionRetryDisposition.REAUTHENTICATE
    if error.kind is ErrorKind.MINT_STAGE_NOT_OPEN:
        return PrivateActionRetryDisposition.PREOPEN
    if not is_stage_switch_complete and error.kind in {
        ErrorKind.MINT_INSUFFICIENT_FUNDS,
        ErrorKind.MINT_WALLET_INELIGIBLE,
        ErrorKind.MINT_LIMIT_EXCEEDED,
        ErrorKind.MINT_ACTION_REJECTED,
        ErrorKind.ACCOUNT_CANNOT_TRADE,
        ErrorKind.DROP_NOT_FOUND,
        ErrorKind.INVALID_PROTOCOL_VALUE,
    }:
        return PrivateActionRetryDisposition.PREOPEN
    return PrivateActionRetryDisposition.TERMINAL
