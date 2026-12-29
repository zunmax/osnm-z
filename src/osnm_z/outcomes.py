"""Submission and confirmation outcome for one mint transaction."""

from __future__ import annotations

from dataclasses import dataclass

from .rpc_protocol import RawTransactionSubmission, TransactionReceipt


@dataclass(frozen=True, slots=True)
class TransactionExecutionResult:
    """One submitted transaction and its successful receipt, or None while unconfirmed."""

    submission: RawTransactionSubmission
    receipt: TransactionReceipt | None
