"""Load configuration and run interactive mint setup or diagnostics."""

from __future__ import annotations

from contextlib import AsyncExitStack
from pathlib import Path

from . import logging, terminal
from .action_retry import retry_committed_operation
from .chain import ChainGateway
from .concurrency import gather_fail_fast
from .config import AppConfig, LoadedConfig
from .errors import MintError
from .execution import MintExecutionContext, execute_mint_phase
from .fee import configured_fee_estimate
from .keep_awake import keep_awake
from .launch_timing import (
    ensure_mint_not_expired,
    is_future_phase,
)
from .network_time import refresh_utc, synchronize_utc
from .opensea import WalletOpenSeaClient
from .opensea_protocol import EligibilitySnapshot, ProtocolError, parse_collection_locator
from .phase_selection import (
    build_phase_options,
    current_unix_timestamp,
    public_only_eligibility,
    stage_name,
    stage_window,
    validate_mint_limits,
    validate_snapshot_shape,
    warn_exhausted_stages,
)
from .public_mint import (
    discover_seadrop_address,
)
from .signing import WalletSigner

CLOCK_WARNING_THRESHOLD_SECONDS = 0.2


async def execute_command(command: str) -> None:
    logging.section("Configuration")
    loaded = LoadedConfig.load()
    signer = loaded.signer
    try:
        source_label = loaded.source_path.relative_to(Path.cwd().resolve())
    except ValueError:
        source_label = Path(loaded.source_path.name)
    logging.success(f"Configuration loaded from {source_label}.")
    logging.success(f"Wallet signer loaded: {signer.identity.address}.")
    if command == "doctor":
        await run_diagnostics(loaded.app, signer)
    else:
        await run_mint(loaded.app, signer)


async def run_diagnostics(config: AppConfig, signer: WalletSigner) -> None:
    logging.section("RPC checks")
    async with ChainGateway(
        config.rpc_request_timeout_ms / 1000,
        max_connections=4,
    ) as gateway:
        chain = await logging.animate(
            "Preparing RPC endpoint",
            gateway.prepare_chain(config.rpc_url),
        )
        await logging.animate(
            "Loading RPC wallet and fee data",
            gateway.wallet_snapshot(
                chain,
                signer.identity.address,
                configured_fee_estimate(config.fees),
            ),
        )
        logging.success(f"RPC is ready on chain {chain.chain_id}.")
    logging.section("OpenSea client check")
    async with WalletOpenSeaClient(config.opensea):
        logging.success("OpenSea client configured; sign-in is checked when minting.")


async def run_mint(config: AppConfig, signer: WalletSigner) -> None:
    locator = parse_collection_locator(terminal.prompt_collection_locator())
    logging.section("Collection lookup")
    async with AsyncExitStack() as stack:
        gateway = await stack.enter_async_context(
            ChainGateway(
                config.rpc_request_timeout_ms / 1000,
                max_connections=4,
            )
        )
        client = await stack.enter_async_context(WalletOpenSeaClient(config.opensea))
        chain, _ = await logging.animate(
            "Preparing RPC endpoint and internet time",
            gather_fail_fast(
                retry_committed_operation(
                    "RPC connection",
                    lambda timeout: gateway.prepare_chain(config.rpc_url, timeout),
                    None,
                    config.opensea.attempts,
                    config.opensea.retry_interval_ms,
                ),
                synchronize_utc(),
            ),
        )
        logging.success(f"Connected to RPC chain {chain.chain_id}.")
        metadata = await logging.animate(
            "Loading the OpenSea collection",
            client.resolve_collection(locator, chain.chain_id),
        )
        logging.success(f"Loaded OpenSea collection {metadata.slug}.")
        logging.section("Wallet eligibility")
        eligibility: EligibilitySnapshot
        try:
            await logging.animate(
                "Signing in the wallet",
                client.authenticate(
                    signer,
                    signer.identity.address,
                    chain.chain_id,
                    metadata.slug,
                ),
            )
            logging.success("Wallet signed in.")
        except ProtocolError as error:
            logging.warn(f"Sign-in failed; only public stages can be selected: {error}")
            eligibility = public_only_eligibility(metadata)
        else:
            try:
                eligibility = await logging.animate(
                    "Loading this wallet's mint eligibility",
                    client.eligibility(metadata.slug, signer.identity.address),
                )
                validate_snapshot_shape(metadata, eligibility)
                logging.success("Wallet eligibility loaded.")
            except (ProtocolError, MintError) as error:
                logging.warn(
                    f"Eligibility unavailable; only public stages can be selected: {error}"
                )
                eligibility = public_only_eligibility(metadata)
        clock_error = client.minimum_clock_error_seconds()
        if abs(clock_error) >= CLOCK_WARNING_THRESHOLD_SECONDS:
            direction = "fast" if clock_error > 0 else "slow"
            logging.warn(
                f"The mint clock is at least {abs(clock_error):.1f} seconds {direction} compared "
                "with OpenSea. Synchronize this computer's clock and run the command again."
            )
        options = build_phase_options(metadata, eligibility, current_unix_timestamp())
        logging.section("Phase selection")
        warn_exhausted_stages(options)
        selected = terminal.select_phase(options)
        quantity = terminal.prompt_quantity(options[selected])
        stage = metadata.stages[selected]
        validate_mint_limits(metadata, stage, eligibility, quantity)
        phase = stage_window(stage)
        if is_future_phase(phase.starts_at):
            await refresh_utc()
        if stage.stage_type != "PUBLIC_SALE":
            ensure_mint_not_expired(phase.ends_at)
        selected_stage_name = stage_name(stage)
        logging.section("Mint preparation")
        logging.info(f"Selected {selected_stage_name}; quantity: {quantity}.")
        public_mint_target = None
        if stage.stage_type == "PUBLIC_SALE":
            public_mint_target = await logging.animate(
                "Resolving the public mint contract",
                discover_seadrop_address(
                    client,
                    gateway,
                    chain,
                    metadata,
                ),
            )
        await stack.enter_async_context(keep_awake())
        outcome = await execute_mint_phase(
            MintExecutionContext(
                config=config,
                chain=chain,
                gateway=gateway,
                client=client,
                signer=signer,
                metadata=metadata,
                eligibility=eligibility,
                selected_stage=stage,
                phase=phase,
                is_scheduled=is_future_phase(phase.starts_at),
                quantity=quantity,
                gas_limit=config.gas_limit,
                public_mint_target=public_mint_target,
            )
        )
        if outcome.receipt is None:
            raise MintError(f"Mint not confirmed; check {outcome.submission.transaction_hash}")
