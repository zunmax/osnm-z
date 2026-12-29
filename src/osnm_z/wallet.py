"""Capture wallet state and enforce the mint funding requirement."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from . import logging
from .chain import SINGLE_RPC_WARMUP_TIMEOUT_SECONDS, ChainGateway
from .config import AppConfig, ChainConfig, FeesConfig
from .domain import FundingRequirement
from .errors import MintError
from .fee import configured_fee_estimate, initial_transaction_fees
from .rpc_protocol import ChainError, FeeEstimate, WalletSnapshot
from .scheduling import NANOSECONDS_PER_SECOND, utc_now_ns

WALLET_RPC_RETRY_BASE_DELAY_SECONDS = 0.1
WALLET_RPC_RETRY_MAX_DELAY_SECONDS = 0.5


def ensure_single_wallet_funding(
    config: AppConfig,
    gas_limit: int,
    mint_value: int,
    estimate: FeeEstimate,
    balance: int,
    *,
    scheduled: bool = False,
) -> None:
    fees = initial_transaction_fees(config.fees, estimate, scheduled=scheduled)
    requirement = FundingRequirement(mint_value, gas_limit, fees.max_fee_per_gas)
    shortfall = requirement.shortfall(balance)
    if shortfall:
        raise MintError(
            f"wallet is underfunded by {shortfall} wei for mint value and maximum gas",
        )


async def retry_wallet_balance(
    gateway: ChainGateway, chain: ChainConfig, wallet: str, deadline_ns: int
) -> int:
    """Refresh the funding balance within its recovery window."""
    return await _retry_wallet_read(
        "Wallet balance check",
        wallet,
        lambda timeout: gateway.balance(chain, wallet, timeout_seconds=timeout),
        deadline_ns,
    )


async def retry_wallet_launch_snapshot(
    gateway: ChainGateway,
    chain: ChainConfig,
    wallet: str,
    fees: FeesConfig,
    *,
    deadline_ns: int,
) -> WalletSnapshot:
    """Refresh balance, nonce, and fees before the submission cutoff."""
    return await _retry_wallet_read(
        "Final wallet data refresh",
        wallet,
        lambda timeout: gateway.wallet_snapshot(
            chain, wallet, configured_fee_estimate(fees), timeout
        ),
        deadline_ns,
    )


async def _retry_wallet_read[T](
    label: str,
    wallet: str,
    operation: Callable[[float], Awaitable[T]],
    deadline_ns: int,
) -> T:
    last_error: ChainError | None = None
    attempt = 0
    while (remaining := (deadline_ns - utc_now_ns()) / NANOSECONDS_PER_SECOND) > 0:
        timeout = min(
            SINGLE_RPC_WARMUP_TIMEOUT_SECONDS[
                min(attempt, len(SINGLE_RPC_WARMUP_TIMEOUT_SECONDS) - 1)
            ],
            remaining,
        )
        attempt += 1
        try:
            async with asyncio.timeout(timeout):
                return await operation(timeout)
        except TimeoutError:
            last_error = ChainError(f"{label} request timed out")
        except ChainError as error:
            last_error = error
        retry_delay = min(
            WALLET_RPC_RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 1),
            WALLET_RPC_RETRY_MAX_DELAY_SECONDS,
            (deadline_ns - utc_now_ns()) / NANOSECONDS_PER_SECOND,
        )
        if retry_delay > 0:
            logging.warn(f"{label} attempt {attempt} failed: {last_error}")
            await asyncio.sleep(retry_delay)
    raise last_error or ChainError(f"{label} recovery window elapsed for {wallet}")
