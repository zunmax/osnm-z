"""Prepare and schedule one selected public or private mint phase."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace

from eth_utils.currency import from_wei

from . import logging
from .action_retry import (
    PrivateActionRetryDisposition,
    classify_private_action_retry,
    private_action_retry_message,
    retry_committed_operation,
)
from .chain import ChainGateway
from .concurrency import gather_fail_fast
from .config import AppConfig, ChainConfig
from .domain import PhaseWindow
from .errors import MintError
from .fee import configured_fee_estimate, initial_transaction_fees
from .launch_timing import (
    NONCE_RECOVERY_WINDOW_SECONDS,
    PRIVATE_CALLDATA_LEAD_MS,
    PRIVATE_CONNECTION_PREPARATION_LEAD_SECONDS,
    PRIVATE_CONNECTION_PREPARATION_TIMEOUT_SECONDS,
    PRIVATE_LAUNCH_REAUTHENTICATION_TIMEOUT_SECONDS,
    PRIVATE_MINIMUM_PREPARATION_SECONDS,
    PRIVATE_MINIMUM_RETRY_SECONDS,
    PRIVATE_PREPARATION_LEAD_SECONDS,
    PRIVATE_RATE_LIMIT_REFILL_SECONDS,
    PRIVATE_REAUTHENTICATION_LEAD_SECONDS,
    PRIVATE_STAGE_SWITCH_GRACE_SECONDS,
    PRIVATE_UNANSWERED_REQUEST_SECONDS,
    PUBLIC_CONNECTION_CHECK_END_MS,
    STAGE_TIME_CHECK_INTERVAL_SECONDS,
    STAGE_TIME_CHECK_TIMEOUT_SECONDS,
    STAGE_TIME_REQUEST_TIMEOUT_SECONDS,
    deadline_before,
    ensure_mint_not_expired,
    funding_check_deadline,
    is_future_phase,
    next_private_action_request_ns,
    nonce_refresh_window,
    opening_request_times_ns,
    preparation_deadline,
    rewarm_submission_endpoint,
    verify_submission_connection,
)
from .network_time import wait_until_utc_synchronized
from .opensea import (
    OPENSEA_REQUEST_TIMEOUT_FRACTION,
    PRIVATE_REQUEST_BURST,
    WalletOpenSeaClient,
)
from .opensea_protocol import (
    CollectionMetadata,
    EligibilitySnapshot,
    ErrorKind,
    MintTransactionAction,
    ProtocolError,
    StageMetadata,
    effective_native_mint_price,
)
from .outcomes import TransactionExecutionResult
from .phase_selection import (
    matching_eligibility_stage,
    stage_name,
    stage_start_nanoseconds,
    stage_window,
)
from .public_mint import (
    PublicMintBroadcastPlan,
    PublicMintContext,
    PublicMintStats,
    build_public_mint_action,
    public_mint_broadcast_plan,
    resolve_public_mint_context_and_stats,
)
from .rpc_protocol import ChainError, SubmissionInputs, WalletSnapshot
from .scheduling import (
    NANOSECONDS_PER_MILLISECOND,
    NANOSECONDS_PER_SECOND,
    LaunchClock,
    is_network_utc,
    utc_now_ns,
    validate_utc_timestamp_ns,
    wait_until_utc_ns,
)
from .seadrop import mint_action_stage_index, validate_private_mint_action
from .signing import WalletSigner
from .submission import (
    SubmissionContext,
    prepare_mint_submission,
    refresh_prepared_public_mint,
    submit_prepared_mint,
)
from .wallet import (
    ensure_single_wallet_funding,
    retry_wallet_balance,
    retry_wallet_launch_snapshot,
)


@dataclass(slots=True)
class MintExecutionContext:
    config: AppConfig
    chain: ChainConfig
    gateway: ChainGateway
    client: WalletOpenSeaClient
    signer: WalletSigner
    metadata: CollectionMetadata
    eligibility: EligibilitySnapshot
    selected_stage: StageMetadata
    phase: PhaseWindow
    is_scheduled: bool
    quantity: int
    gas_limit: int
    public_mint_target: str | None
    authentication_task: asyncio.Task[None] | None = None
    mint_data_preparation_task: asyncio.Task[None] | None = None
    mint_data_request_tasks: list[asyncio.Task[MintDataAnswer]] = field(default_factory=list)
    launch_sign_in_task: asyncio.Task[bool] | None = None


@dataclass(frozen=True, slots=True)
class MintDataAnswer:
    requested_at_ns: int
    result: MintTransactionAction | ProtocolError


@dataclass(frozen=True, slots=True)
class PrivateMintLaunchSnapshot:
    inputs: SubmissionInputs
    balance: int
    expected_mint_value: int
    maximum_mint_value: int | None


@dataclass(frozen=True, slots=True)
class PublicMintLaunchSnapshot:
    action: MintTransactionAction
    inputs: SubmissionInputs
    balance: int
    public_context: PublicMintContext
    broadcast_plan: PublicMintBroadcastPlan | None


def _require_public_mint_target(context: MintExecutionContext) -> str:
    target = context.public_mint_target
    if target is None:
        raise MintError("public mint contract was not prepared")
    return target


async def execute_mint_phase(context: MintExecutionContext) -> TransactionExecutionResult:
    if context.selected_stage.stage_type != "PUBLIC_SALE":
        await _wait_for_private_preparation(context)
    try:
        return await _run_mint_launch(context)
    finally:
        background_tasks = tuple(
            task
            for task in (
                context.authentication_task,
                context.mint_data_preparation_task,
                context.launch_sign_in_task,
                *context.mint_data_request_tasks,
            )
            if task is not None
        )
        for task in background_tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)


async def _wait_for_private_preparation(context: MintExecutionContext) -> None:
    """Wait for the preparation time, following the stage if the creator moves it."""
    while context.is_scheduled:
        starts_at_ns = validate_utc_timestamp_ns(stage_start_nanoseconds(context.selected_stage))
        preparation_utc_ns = deadline_before(
            starts_at_ns, PRIVATE_PREPARATION_LEAD_SECONDS * NANOSECONDS_PER_SECOND
        )
        next_check_utc_ns = min(
            preparation_utc_ns,
            utc_now_ns() + STAGE_TIME_CHECK_INTERVAL_SECONDS * NANOSECONDS_PER_SECOND,
        )
        await logging.animate(
            f"Waiting for {stage_name(context.selected_stage)} preparation window",
            wait_until_utc_synchronized(next_check_utc_ns),
            countdown_utc_ns=starts_at_ns,
        )
        await _refresh_stage_times(context)
        if (
            next_check_utc_ns == preparation_utc_ns
            and stage_start_nanoseconds(context.selected_stage) == starts_at_ns
        ):
            return


async def _refresh_stage_times(context: MintExecutionContext) -> None:
    """Read the stage times again, keeping the earlier ones if OpenSea does not supply them."""
    stage = context.selected_stage
    remaining_seconds = (stage_start_nanoseconds(stage) - utc_now_ns()) / NANOSECONDS_PER_SECOND
    timeout_seconds = min(
        STAGE_TIME_CHECK_TIMEOUT_SECONDS, remaining_seconds - PRIVATE_MINIMUM_PREPARATION_SECONDS
    )
    if timeout_seconds <= 0:
        return
    try:
        async with asyncio.timeout(timeout_seconds):
            metadata = await context.client.collection_metadata(
                context.metadata.slug,
                min(STAGE_TIME_REQUEST_TIMEOUT_SECONDS, timeout_seconds)
                * OPENSEA_REQUEST_TIMEOUT_FRACTION,
            )
    except (ProtocolError, TimeoutError) as error:
        detail = str(error) or "request timed out"
        logging.warn(f"Opening time check failed; using the earlier time: {detail}")
        return
    current = next(
        (
            candidate
            for candidate in metadata.stages
            if candidate.start_time
            and (candidate.stage_index, candidate.stage_type, candidate.uuid)
            == (stage.stage_index, stage.stage_type, stage.uuid)
        ),
        None,
    )
    if current is None:
        logging.warn("OpenSea no longer lists the selected stage; using the earlier opening time.")
        return
    if stage_start_nanoseconds(current) != stage_start_nanoseconds(stage):
        logging.warn(f"The creator moved the opening of {stage_name(stage)}; following it.")
    # The earlier price stays, so a raised price still stops the mint.
    context.selected_stage = replace(
        stage, start_time=current.start_time, end_time=current.end_time
    )
    context.phase = stage_window(context.selected_stage)
    context.is_scheduled = is_future_phase(context.phase.starts_at)


async def _run_mint_launch(context: MintExecutionContext) -> TransactionExecutionResult:
    wallet = context.signer.identity.address
    is_public = context.selected_stage.stage_type == "PUBLIC_SALE"
    selected_stage_name = stage_name(context.selected_stage)
    stage_launch_clock = LaunchClock(stage_start_nanoseconds(context.selected_stage))
    preparation_deadline_ns = (
        preparation_deadline(stage_launch_clock.target_utc_ns)
        if context.is_scheduled and not is_public
        else None
    )
    # With little time left, finishing preparation slightly late is better than stopping the mint.
    if (
        preparation_deadline_ns is not None
        and preparation_deadline_ns - utc_now_ns()
        < PRIVATE_MINIMUM_PREPARATION_SECONDS * NANOSECONDS_PER_SECOND
    ):
        preparation_deadline_ns = None
    logging.info(f"Preparing {selected_stage_name}.")
    if is_public:
        public_mint_target = _require_public_mint_target(context)
        public_snapshot = await prepare_single_public_launch(context, wallet, public_mint_target)
        public_context_result = public_snapshot.public_context
        action = public_snapshot.action
        inputs = public_snapshot.inputs
        balance = public_snapshot.balance
        public_broadcast_plan = public_snapshot.broadcast_plan
    else:
        public_broadcast_plan = None
        if context.is_scheduled:
            context.mint_data_preparation_task = asyncio.create_task(
                prepare_private_mint_connection(context, stage_launch_clock)
            )
            context.authentication_task = asyncio.create_task(
                reauthenticate_single_until_ready(
                    context,
                    wallet,
                    stage_launch_clock,
                )
            )
        snapshot = await retry_committed_operation(
            f"Preparing {selected_stage_name}",
            lambda timeout: prepare_single_wallet_launch(context, wallet, timeout),
            context.phase.ends_at,
            context.config.opensea.attempts,
            context.config.opensea.retry_interval_ms,
            recovery_deadline_ns=preparation_deadline_ns,
        )
        inputs = snapshot.inputs
        balance = snapshot.balance
    scheduled_launch = public_broadcast_plan is not None if is_public else context.is_scheduled
    preparation = "public mint" if is_public else "wallet and RPC"
    logging.success(f"Initial {preparation} preparation complete for {selected_stage_name}.")
    shown_mint_value = action.value if is_public else snapshot.maximum_mint_value
    opensea_price = (
        context.selected_stage.native_price_wei if is_public else snapshot.maximum_mint_value
    )
    if opensea_price is None:
        logging.warn("OpenSea did not supply a mint price, so the price cannot be checked.")
    if shown_mint_value is not None:
        logging.info(f"Mint price before gas: {from_wei(shown_mint_value, 'ether'):f} native coin.")
    submission_context = SubmissionContext(
        config=context.config,
        chain=context.chain,
        gateway=context.gateway,
        signer=context.signer,
        gas_limit=context.gas_limit,
        public_broadcast_plan=public_broadcast_plan,
        expected_nft_contract=context.metadata.address,
        expected_nft_recipient=wallet,
        expected_nft_quantity=context.quantity,
        is_scheduled=scheduled_launch,
        phase_ends_at=public_context_result.config.end_time if is_public else context.phase.ends_at,
    )
    prepared = prepare_mint_submission(submission_context, action, inputs) if is_public else None
    canonical_launch_utc_ns = (
        public_context_result.config.start_time * NANOSECONDS_PER_SECOND
        if is_public
        else stage_launch_clock.target_utc_ns
    )
    launch_utc_ns = validate_utc_timestamp_ns(canonical_launch_utc_ns)
    launch_clock = LaunchClock(launch_utc_ns)
    broadcast_utc_ns = launch_utc_ns
    if public_broadcast_plan is not None:
        broadcast_utc_ns = deadline_before(
            launch_utc_ns,
            public_broadcast_plan.offset_ms * NANOSECONDS_PER_MILLISECOND,
        )
    nonce_window = nonce_refresh_window(
        launch_utc_ns,
        broadcast_utc_ns,
    )
    nonce_refresh_utc_ns = nonce_window.refresh_utc_ns
    nonce_cutoff_ns = nonce_window.cutoff_utc_ns
    funding_check_utc_ns = funding_check_deadline(launch_utc_ns, broadcast_utc_ns)
    # Data prepared after the refresh time is already fresh; refreshing it could overrun the launch.
    has_refresh_window = scheduled_launch and launch_clock.now_ns() < nonce_refresh_utc_ns
    if has_refresh_window:
        await logging.animate(
            "Waiting for the scheduled funding check",
            wait_until_utc_synchronized(funding_check_utc_ns),
            countdown_utc_ns=launch_utc_ns,
        )
        try:
            balance = await retry_wallet_balance(
                context.gateway,
                context.chain,
                wallet,
                nonce_refresh_utc_ns,
            )
        except ChainError as error:
            logging.warn(f"Balance check failed; using the earlier balance: {error}")
    mint_value = action.value if is_public else snapshot.expected_mint_value
    try:
        ensure_single_wallet_funding(
            context.config,
            context.gas_limit,
            mint_value,
            inputs.fee_estimate,
            balance,
            scheduled=scheduled_launch,
        )
    except MintError as error:
        # These fees and this price can be hours old; the final refresh reads current ones.
        if not has_refresh_window:
            raise
        logging.warn(f"{error}; checking again at the final wallet refresh.")
    if has_refresh_window:
        await logging.animate(
            "Waiting for the final wallet refresh",
            launch_clock.wait_until_lead_ns(max(0, launch_utc_ns - nonce_refresh_utc_ns)),
            countdown_utc_ns=launch_utc_ns,
        )
        now_ns = utc_now_ns()
        # A computer that slept through the opening must not send without reading current data.
        refresh_deadline_ns = (
            nonce_cutoff_ns
            if now_ns < launch_utc_ns
            else now_ns + NONCE_RECOVERY_WINDOW_SECONDS * NANOSECONDS_PER_SECOND
        )
        try:
            refreshed_wallet, refreshed_public_data = await _refresh_launch_data(
                context,
                wallet,
                public_context_result.config.end_time if is_public else None,
                refresh_deadline_ns,
            )
        except (ChainError, TimeoutError) as error:
            detail = str(error) or "request timed out"
            logging.warn(f"Final wallet refresh failed; minting with the earlier data: {detail}")
            ensure_single_wallet_funding(
                context.config,
                context.gas_limit,
                mint_value,
                inputs.fee_estimate,
                balance,
                scheduled=True,
            )
        else:
            balance = refreshed_wallet.balance
            inputs = refreshed_wallet.submission_inputs
            if refreshed_public_data is not None:
                refreshed_public_context, refreshed_stats = refreshed_public_data
                _validate_public_t10_window(public_context_result, refreshed_public_context)
                submission_context = replace(
                    submission_context, phase_ends_at=refreshed_public_context.config.end_time
                )
                action = build_public_mint_action(
                    context.metadata,
                    context.selected_stage,
                    refreshed_public_context,
                    refreshed_stats,
                    wallet,
                    context.quantity,
                )
                if shown_mint_value is not None and action.value > shown_mint_value:
                    raise MintError(
                        "the on-chain mint price is now higher than the price shown; "
                        "nothing was sent"
                    )
            if prepared is not None:
                refreshed_fees = initial_transaction_fees(
                    context.config.fees, inputs.fee_estimate, scheduled=True
                )
                prepared = refresh_prepared_public_mint(
                    submission_context,
                    prepared,
                    action,
                    inputs.pending_nonce,
                    refreshed_fees,
                )
            refreshed_mint_value = action.value if is_public else snapshot.expected_mint_value
            ensure_single_wallet_funding(
                context.config,
                context.gas_limit,
                refreshed_mint_value,
                inputs.fee_estimate,
                balance,
                scheduled=True,
            )
            logging.success("Final wallet checks complete.")
    if scheduled_launch:
        await logging.animate(
            "Waiting for the final RPC connection check",
            launch_clock.wait_until_lead_ns(max(0, launch_utc_ns - nonce_cutoff_ns)),
            countdown_utc_ns=launch_utc_ns,
        )
        await verify_submission_connection(
            context.gateway,
            context.chain,
            deadline_ns=deadline_before(
                broadcast_utc_ns,
                (PUBLIC_CONNECTION_CHECK_END_MS if is_public else PRIVATE_CALLDATA_LEAD_MS)
                * NANOSECONDS_PER_MILLISECOND,
            ),
        )
    logging.section("Mint execution")
    if is_public:
        logging.success("Public mint transaction built from on-chain settings.")
    else:
        if context.is_scheduled:
            await logging.animate(
                f"Waiting to request mint data for {selected_stage_name}",
                launch_clock.wait_until_lead_ns(
                    PRIVATE_CALLDATA_LEAD_MS * NANOSECONDS_PER_MILLISECOND
                ),
                countdown_utc_ns=launch_utc_ns,
            )
        else:
            logging.info(f"Requesting mint data for {selected_stage_name}.")
        authentication_task = context.authentication_task
        connection_task = context.mint_data_preparation_task
        if connection_task is not None and not connection_task.done():
            if not connection_task.cancelling():
                connection_task.cancel()
        if authentication_task is not None:
            if not authentication_task.done():
                if not authentication_task.cancelling():
                    authentication_task.cancel()
            elif not authentication_task.cancelled() and authentication_task.exception() is None:
                context.authentication_task = None
            # Join background preparation cleanup on exit, not before the mint-data request.
            if context.authentication_task is not None:
                logging.warn("Early sign-in unavailable; the mint request can reauthenticate.")
        action = await request_single_wallet_action_hot(context, wallet)
        validate_private_mint_action(
            action,
            context.metadata.drop_address,
            wallet,
            context.quantity,
            snapshot.maximum_mint_value,
        )
        ensure_single_wallet_funding(
            context.config,
            context.gas_limit,
            action.value,
            inputs.fee_estimate,
            balance,
            scheduled=context.is_scheduled,
        )
        prepared = prepare_mint_submission(submission_context, action, inputs)
        # OpenSea can answer just before the start, when an included mint would still revert.
        if context.is_scheduled and is_network_utc():
            await wait_until_utc_ns(launch_utc_ns)
    assert prepared is not None
    return await submit_prepared_mint(submission_context, prepared)


async def _refresh_launch_data(
    context: MintExecutionContext,
    wallet: str,
    public_ends_at: int | None,
    deadline_ns: int,
) -> tuple[WalletSnapshot, tuple[PublicMintContext, PublicMintStats] | None]:
    """Read the wallet again, and the public mint settings when `public_ends_at` is given."""
    wallet_refresh = retry_wallet_launch_snapshot(
        context.gateway,
        context.chain,
        wallet,
        context.config.fees,
        deadline_ns=deadline_ns,
    )
    connection_check = rewarm_submission_endpoint(
        context.gateway, context.chain, deadline_ns=deadline_ns
    )
    if public_ends_at is None:
        refreshed_wallet, _ = await gather_fail_fast(wallet_refresh, connection_check)
        return refreshed_wallet, None
    refreshed_wallet, refreshed_public_data, _ = await gather_fail_fast(
        wallet_refresh,
        retry_committed_operation(
            "Public mint settings refresh",
            lambda timeout: resolve_public_mint_context_and_stats(
                context.gateway,
                context.chain,
                context.metadata,
                wallet,
                _require_public_mint_target(context),
                timeout_seconds=timeout,
            ),
            public_ends_at,
            context.config.opensea.attempts,
            context.config.opensea.retry_interval_ms,
            recovery_deadline_ns=deadline_ns,
        ),
        connection_check,
    )
    return refreshed_wallet, refreshed_public_data


async def prepare_single_wallet_launch(
    context: MintExecutionContext, wallet: str, timeout_seconds: float
) -> PrivateMintLaunchSnapshot:
    stage_eligibility = matching_eligibility_stage(context.eligibility, context.selected_stage)
    native_price, price_chain = effective_native_mint_price(
        context.selected_stage, stage_eligibility
    )
    if price_chain is not None and price_chain != context.metadata.chain_identifier:
        raise MintError("OpenSea mint price is for a different chain")
    expected_mint_value = native_price * context.quantity
    if expected_mint_value > (1 << 256) - 1:
        raise MintError("selected mint quantity overflows its native value")
    wallet_snapshot = await context.gateway.wallet_snapshot(
        context.chain,
        wallet,
        configured_fee_estimate(context.config.fees),
        timeout_seconds,
    )
    return PrivateMintLaunchSnapshot(
        wallet_snapshot.submission_inputs,
        wallet_snapshot.balance,
        expected_mint_value,
        None if price_chain is None else expected_mint_value,
    )


async def prepare_single_public_launch(
    context: MintExecutionContext,
    wallet: str,
    public_mint_target: str,
) -> PublicMintLaunchSnapshot:
    """Read the authoritative public window before making any scheduling decision."""
    wallet_snapshot, public_data = await gather_fail_fast(
        retry_committed_operation(
            "Public mint wallet preparation",
            lambda timeout: context.gateway.wallet_snapshot(
                context.chain,
                wallet,
                configured_fee_estimate(context.config.fees),
                timeout,
            ),
            None,
            context.config.opensea.attempts,
            context.config.opensea.retry_interval_ms,
        ),
        retry_committed_operation(
            "Public mint settings",
            lambda timeout: resolve_public_mint_context_and_stats(
                context.gateway,
                context.chain,
                context.metadata,
                wallet,
                public_mint_target,
                timeout_seconds=timeout,
            ),
            None,
            context.config.opensea.attempts,
            context.config.opensea.retry_interval_ms,
        ),
    )
    public_context, stats = public_data
    action = build_public_mint_action(
        context.metadata,
        context.selected_stage,
        public_context,
        stats,
        wallet,
        context.quantity,
    )
    broadcast_plan = public_mint_broadcast_plan(
        public_context.config,
        context.config.scheduling.public_mint_broadcast_offset_ms,
        utc_now_ns(),
    )
    return PublicMintLaunchSnapshot(
        action,
        wallet_snapshot.submission_inputs,
        wallet_snapshot.balance,
        public_context,
        broadcast_plan,
    )


def _validate_public_t10_window(
    original: PublicMintContext,
    refreshed: PublicMintContext,
) -> None:
    if original.target.lower() != refreshed.target.lower():
        raise MintError("T-10 public mint target changed; nothing was broadcast")
    if original.config.start_time != refreshed.config.start_time:
        raise MintError("T-10 public mint start changed; nothing was broadcast")


async def request_single_wallet_action_hot(
    context: MintExecutionContext,
    wallet: str,
) -> MintTransactionAction:
    ensure_mint_not_expired(context.phase.ends_at)
    remaining = (
        None
        if context.phase.ends_at is None
        else max(0.0, context.phase.ends_at - utc_now_ns() / NANOSECONDS_PER_SECOND)
    )
    try:
        async with asyncio.timeout(remaining):
            return await _first_selected_stage_action(context, wallet)
    except TimeoutError as error:
        raise MintError("selected stage ended while requesting OpenSea mint data") from error


async def _first_selected_stage_action(
    context: MintExecutionContext, wallet: str
) -> MintTransactionAction:
    """Overlap requests around the opening, then retry singly, until one returns this stage."""
    attempt_limit = context.config.opensea.calldata_attempts
    starts_at_ns = stage_start_nanoseconds(context.selected_stage)
    stage_switch_ends_ns = (
        starts_at_ns + PRIVATE_STAGE_SWITCH_GRACE_SECONDS * NANOSECONDS_PER_SECOND
    )
    retry_until_ns = (
        max(utc_now_ns(), starts_at_ns) + PRIVATE_MINIMUM_RETRY_SECONDS * NANOSECONDS_PER_SECOND
    )
    # Overlapping requests on a wrong clock could spend the request allowance before the opening.
    send_times_ns = (
        opening_request_times_ns(starts_at_ns, utc_now_ns(), context.client.fastest_round_trip_ns)
        if is_network_utc()
        else [0]
    )
    selected_name = stage_name(context.selected_stage)
    retry_interval_ms = context.config.opensea.retry_interval_ms
    requests = context.mint_data_request_tasks
    last_error: ProtocolError | MintError
    last_error = MintError(f"OpenSea did not return mint data for {selected_name}")
    sign_in: asyncio.Task[bool] | None = None
    sign_in_ended_ns = 0
    session_renewed_ns = 0
    next_request_ns = 0
    newest_send_ns = 0
    while True:
        if send_times_ns:
            newest_send_ns = max(utc_now_ns(), send_times_ns[-1])
        for send_at_ns in send_times_ns:
            requests.append(asyncio.create_task(_request_mint_data(context, wallet, send_at_ns)))
        send_times_ns = []
        pending = {request for request in requests if not request.done()}
        unanswered_limit_ns = (
            newest_send_ns + PRIVATE_UNANSWERED_REQUEST_SECONDS * NANOSECONDS_PER_SECOND
        )
        can_overtake_newest = sign_in is None and len(requests) < min(
            attempt_limit, PRIVATE_REQUEST_BURST
        )
        await asyncio.wait(
            pending if sign_in is None else {*pending, sign_in},
            timeout=(
                max(0, unanswered_limit_ns - utc_now_ns()) / NANOSECONDS_PER_SECOND
                if can_overtake_newest
                else None
            ),
            return_when=asyncio.FIRST_COMPLETED,
        )
        ensure_mint_not_expired(context.phase.ends_at)
        answers = [request.result() for request in pending if request.done()]
        for answer in answers:
            if isinstance(answer.result, MintTransactionAction) and _is_selected_stage_action(
                context, answer.result, answer.requested_at_ns >= stage_switch_ends_ns
            ):
                for request in pending:
                    request.cancel()
                return answer.result
        if sign_in is not None and sign_in.done():
            sign_in_ended_ns = utc_now_ns()
            next_request_ns = sign_in_ended_ns
            if sign_in.result():
                session_renewed_ns = sign_in_ended_ns
            else:
                next_request_ns += retry_interval_ms * NANOSECONDS_PER_MILLISECOND
            sign_in = None
        for answer in answers:
            retry_after_seconds: float | None = None
            if isinstance(answer.result, ProtocolError):
                last_error = answer.result
                classification = classify_private_action_retry(
                    answer.result, answer.requested_at_ns >= stage_switch_ends_ns
                )
                if classification is PrivateActionRetryDisposition.TERMINAL:
                    raise answer.result
                if classification is PrivateActionRetryDisposition.REAUTHENTICATE:
                    # Requests sent before the last sign-in ended say nothing about the new session.
                    if sign_in is None and answer.requested_at_ns >= sign_in_ended_ns:
                        logging.warn(private_action_retry_message(classification))
                        sign_in = asyncio.create_task(
                            _reauthenticate_during_launch(context, wallet)
                        )
                        context.launch_sign_in_task = sign_in
                    continue
                logging.warn(private_action_retry_message(classification))
                retry_after_seconds = answer.result.retry_after_seconds
                if retry_after_seconds is None and answer.result.kind is ErrorKind.RATE_LIMITED:
                    retry_after_seconds = PRIVATE_RATE_LIMIT_REFILL_SECONDS
            else:
                logging.warn(f"OpenSea returned another stage; retrying for {selected_name}.")
            next_request_ns = max(
                next_request_ns,
                next_private_action_request_ns(
                    answer.requested_at_ns,
                    utc_now_ns(),
                    starts_at_ns,
                    retry_interval_ms,
                    retry_after_seconds,
                ),
            )
        # A request that hangs or uses the old session must not delay the next; it can still win.
        if sign_in is None and (
            requests[-1].done()
            or newest_send_ns < session_renewed_ns
            or (can_overtake_newest and utc_now_ns() >= unanswered_limit_ns)
        ):
            if len(requests) < attempt_limit or utc_now_ns() < retry_until_ns:
                send_times_ns = [next_request_ns]
            elif all(request.done() for request in requests):
                raise last_error


async def _request_mint_data(
    context: MintExecutionContext, wallet: str, send_at_ns: int
) -> MintDataAnswer:
    await wait_until_utc_ns(send_at_ns)
    ensure_mint_not_expired(context.phase.ends_at)
    requested_at_ns = utc_now_ns()
    try:
        action = await context.client.mint_transaction_action(
            context.metadata, wallet, context.quantity
        )
    except ProtocolError as error:
        return MintDataAnswer(requested_at_ns, error)
    return MintDataAnswer(requested_at_ns, action)


def _is_selected_stage_action(
    context: MintExecutionContext, action: MintTransactionAction, is_stage_switch_complete: bool
) -> bool:
    try:
        return mint_action_stage_index(action) == context.selected_stage.stage_index
    except MintError:
        # The previous stage may use mint data that this tool cannot read.
        if is_stage_switch_complete:
            raise
        return False


async def _reauthenticate_during_launch(context: MintExecutionContext, wallet: str) -> bool:
    try:
        async with asyncio.timeout(PRIVATE_LAUNCH_REAUTHENTICATION_TIMEOUT_SECONDS):
            await context.client.authenticate(
                context.signer,
                wallet,
                context.chain.chain_id,
                context.metadata.slug,
                request_timeout_seconds=PRIVATE_LAUNCH_REAUTHENTICATION_TIMEOUT_SECONDS
                * OPENSEA_REQUEST_TIMEOUT_FRACTION,
            )
    except (ProtocolError, TimeoutError):
        return False
    return True


async def prepare_private_mint_connection(
    context: MintExecutionContext,
    launch_clock: LaunchClock,
) -> None:
    """Warm the separate GraphQL origin once; failure must not prevent minting."""
    await launch_clock.wait_until_lead_ns(
        PRIVATE_CONNECTION_PREPARATION_LEAD_SECONDS * NANOSECONDS_PER_SECOND
    )
    remaining_seconds = (
        preparation_deadline(launch_clock.target_utc_ns) - launch_clock.now_ns()
    ) / NANOSECONDS_PER_SECOND
    if remaining_seconds <= 0:
        return
    timeout_seconds = min(PRIVATE_CONNECTION_PREPARATION_TIMEOUT_SECONDS, remaining_seconds)
    try:
        async with asyncio.timeout(timeout_seconds):
            await context.client.warm_mint_data_connection(
                context.metadata.slug, timeout_seconds * OPENSEA_REQUEST_TIMEOUT_FRACTION
            )
    except (ProtocolError, TimeoutError):
        # The mint request can establish its own connection if this optional check fails.
        return


async def reauthenticate_single_until_ready(
    context: MintExecutionContext,
    wallet: str,
    launch_clock: LaunchClock,
) -> None:
    """Refresh the private session between T-20 and T-2, before mint data is requested."""
    await launch_clock.wait_until_lead_ns(
        PRIVATE_REAUTHENTICATION_LEAD_SECONDS * NANOSECONDS_PER_SECOND
    )
    deadline_ns = preparation_deadline(launch_clock.target_utc_ns)
    last_error: ProtocolError | None = None
    while launch_clock.now_ns() < deadline_ns:
        remaining_seconds = (deadline_ns - launch_clock.now_ns()) / NANOSECONDS_PER_SECOND
        try:
            async with asyncio.timeout(remaining_seconds):
                await context.client.authenticate(
                    context.signer,
                    wallet,
                    context.chain.chain_id,
                    context.metadata.slug,
                )
            return
        except ProtocolError as error:
            last_error = error
            logging.warn(f"Early wallet sign-in failed. Retrying: {error}")
        except TimeoutError:
            break
        remaining_seconds = (deadline_ns - launch_clock.now_ns()) / NANOSECONDS_PER_SECOND
        if remaining_seconds <= 0:
            break
        await asyncio.sleep(
            min(context.config.opensea.retry_interval_ms / 1_000, remaining_seconds)
        )
    raise MintError("wallet sign-in did not recover before the mint-data window") from last_error
