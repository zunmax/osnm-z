"""Chain-neutral UTC launch windows and waits."""

from __future__ import annotations

from dataclasses import dataclass

from . import logging
from .chain import SINGLE_RPC_WARMUP_TIMEOUT_SECONDS, ChainGateway
from .config import ChainConfig
from .errors import MintError
from .public_mint import PublicMintBroadcastPlan
from .rpc_protocol import ChainError
from .scheduling import (
    NANOSECONDS_PER_MILLISECOND,
    NANOSECONDS_PER_SECOND,
    LaunchClock,
    utc_now_ns,
)

PRIVATE_PREPARATION_LEAD_SECONDS = 60
PRIVATE_MINIMUM_PREPARATION_SECONDS = 10
STAGE_TIME_CHECK_INTERVAL_SECONDS = 300
STAGE_TIME_CHECK_TIMEOUT_SECONDS = 10.0
STAGE_TIME_REQUEST_TIMEOUT_SECONDS = 3.0
PRIVATE_REAUTHENTICATION_LEAD_SECONDS = 20
PRIVATE_CONNECTION_PREPARATION_LEAD_SECONDS = 10
PRIVATE_CONNECTION_PREPARATION_TIMEOUT_SECONDS = 3.0
PRIVATE_CALLDATA_LEAD_MS = 1_000
PRIVATE_PREOPEN_RETRY_INTERVAL_MS = 500
PRIVATE_RATE_LIMIT_REFILL_SECONDS = 4.0
# The newest request may stay unanswered this long before the next one of the burst is sent.
PRIVATE_UNANSWERED_REQUEST_SECONDS = 1
# OpenSea can already accept a request that reaches it this long before the stage starts.
PRIVATE_OPENING_MARGIN_MS = 75
# OpenSea can keep answering for the previous stage shortly after the next one starts.
PRIVATE_STAGE_SWITCH_GRACE_SECONDS = 5
# Failed requests repeat for at least this long, even after the configured number of attempts.
PRIVATE_MINIMUM_RETRY_SECONDS = 60
PRIVATE_RETRY_AFTER_MARGIN_SECONDS = 0.03
PRIVATE_LAUNCH_REAUTHENTICATION_TIMEOUT_SECONDS = 3.0
SUBMISSION_RPC_REWARM_TIMEOUT_SECONDS = 1.0
# Without an answer in this time, the final RPC check also tries a new connection.
SUBMISSION_CONNECTION_ANSWER_SECONDS = 0.5
# A public mint needs nothing else before its broadcast, so its RPC check may run until here.
PUBLIC_CONNECTION_CHECK_END_MS = 250
NONCE_REFRESH_LEAD_SECONDS = 10
NONCE_CUTOFF_LEAD_SECONDS = 2
NONCE_RECOVERY_WINDOW_SECONDS = NONCE_REFRESH_LEAD_SECONDS - NONCE_CUTOFF_LEAD_SECONDS
FUNDING_CHECK_LEAD_SECONDS = 45
FUNDING_RECOVERY_BUDGET_SECONDS = int(sum(SINGLE_RPC_WARMUP_TIMEOUT_SECONDS))


@dataclass(frozen=True, slots=True)
class NonceRefreshWindow:
    refresh_utc_ns: int
    cutoff_utc_ns: int


def is_future_phase(starts_at_seconds: int) -> bool:
    return starts_at_seconds * NANOSECONDS_PER_SECOND > utc_now_ns()


def deadline_before(target_ns: int, lead_ns: int) -> int:
    if target_ns < 0 or target_ns > (1 << 64) - 1 or lead_ns < 0:
        raise MintError("selected stage has an invalid or incompatible time window")
    return max(0, target_ns - lead_ns)


def preparation_deadline(
    launch_utc_ns: int,
) -> int:
    """Finish private preparation before the T-2 connection check."""
    return deadline_before(
        launch_utc_ns,
        NONCE_CUTOFF_LEAD_SECONDS * NANOSECONDS_PER_SECOND,
    )


def opening_request_times_ns(starts_at_ns: int, now_ns: int, round_trip_ns: int) -> list[int]:
    """Return when to send overlapping mint-data requests; missed times become one request now.

    The later three reach OpenSea around the opening, where it may accept or refuse each one.
    """
    calldata_lead_ns = PRIVATE_CALLDATA_LEAD_MS * NANOSECONDS_PER_MILLISECOND
    opening_lead_ns = min(
        round_trip_ns // 2 + PRIVATE_OPENING_MARGIN_MS * NANOSECONDS_PER_MILLISECOND,
        calldata_lead_ns // 2,
    )
    leads_ns = (calldata_lead_ns, opening_lead_ns, opening_lead_ns // 2, 0)
    return sorted({max(now_ns, starts_at_ns - lead_ns) for lead_ns in leads_ns})


def next_private_action_request_ns(
    requested_at_ns: int,
    now_ns: int,
    starts_at_ns: int,
    retry_interval_ms: int,
    retry_after_seconds: float | None,
) -> int:
    """Return when to request mint data again, including one request exactly at opening."""
    if retry_after_seconds is not None:
        wait_seconds = retry_after_seconds + PRIVATE_RETRY_AFTER_MARGIN_SECONDS
        return requested_at_ns + int(wait_seconds * NANOSECONDS_PER_SECOND)
    if now_ns < starts_at_ns:
        interval_ms = max(retry_interval_ms, PRIVATE_PREOPEN_RETRY_INTERVAL_MS)
        return min(starts_at_ns, now_ns + interval_ms * NANOSECONDS_PER_MILLISECOND)
    if requested_at_ns < starts_at_ns:
        return now_ns
    return now_ns + retry_interval_ms * NANOSECONDS_PER_MILLISECOND


def funding_check_deadline(launch_utc_ns: int, broadcast_utc_ns: int) -> int:
    """Reserve the full recovery budget before the funding decision."""
    return min(
        deadline_before(
            launch_utc_ns,
            FUNDING_CHECK_LEAD_SECONDS * NANOSECONDS_PER_SECOND,
        ),
        deadline_before(
            broadcast_utc_ns,
            FUNDING_RECOVERY_BUDGET_SECONDS * NANOSECONDS_PER_SECOND,
        ),
    )


def nonce_refresh_window(launch_utc_ns: int, broadcast_utc_ns: int) -> NonceRefreshWindow:
    """Finish nonce recovery before T-2 or an earlier public broadcast."""
    cutoff_utc_ns = min(
        deadline_before(
            launch_utc_ns,
            NONCE_CUTOFF_LEAD_SECONDS * NANOSECONDS_PER_SECOND,
        ),
        broadcast_utc_ns,
    )
    refresh_utc_ns = min(
        deadline_before(
            launch_utc_ns,
            NONCE_REFRESH_LEAD_SECONDS * NANOSECONDS_PER_SECOND,
        ),
        deadline_before(
            cutoff_utc_ns,
            NONCE_RECOVERY_WINDOW_SECONDS * NANOSECONDS_PER_SECOND,
        ),
    )
    return NonceRefreshWindow(refresh_utc_ns, cutoff_utc_ns)


async def rewarm_submission_endpoint(
    gateway: ChainGateway, chain: ChainConfig, *, deadline_ns: int
) -> None:
    """Check the RPC connection within the remaining preparation window."""
    timeout_seconds = min(
        SUBMISSION_RPC_REWARM_TIMEOUT_SECONDS,
        (deadline_ns - utc_now_ns()) / NANOSECONDS_PER_SECOND,
    )
    if timeout_seconds <= 0:
        return
    try:
        await gateway.warm_submission_endpoint(chain, timeout_seconds=timeout_seconds)
    except ChainError as error:
        logging.warn(f"Final RPC check failed; submission will still use this endpoint: {error}")


async def verify_submission_connection(
    gateway: ChainGateway, chain: ChainConfig, *, deadline_ns: int
) -> None:
    """Check the RPC connection for the send, while no other request runs."""
    remaining_seconds = (deadline_ns - utc_now_ns()) / NANOSECONDS_PER_SECOND
    if remaining_seconds <= 0:
        return
    try:
        await gateway.verify_submission_connection(
            chain,
            answer_seconds=SUBMISSION_CONNECTION_ANSWER_SECONDS,
            timeout_seconds=remaining_seconds,
        )
    except ChainError as error:
        logging.warn(f"Final RPC check failed; submission will still use this endpoint: {error}")


async def wait_for_public_broadcast(public_plan: PublicMintBroadcastPlan) -> None:
    """Wait for the configured public broadcast time."""
    await LaunchClock(public_plan.starts_at_ns).wait_until_lead_ns(
        public_plan.offset_ms * NANOSECONDS_PER_MILLISECOND
    )


def ensure_mint_not_expired(phase_ends_at: int | None) -> None:
    """Stop setup, calldata requests, or submission once the selected phase ends."""
    if phase_ends_at is not None and utc_now_ns() >= phase_ends_at * NANOSECONDS_PER_SECOND:
        raise MintError("selected stage has ended")
