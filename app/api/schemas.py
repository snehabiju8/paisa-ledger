"""Request and response shapes. All amounts are integer paise."""

from datetime import datetime
from typing import Annotated

from fastapi import Path
from pydantic import BaseModel, ConfigDict, Field

from app.auth import MAX_ID

MAX_AMOUNT = 10**12  # ₹1000 crore per transfer; keeps balances far from bigint overflow

PathId = Annotated[int, Path(ge=1, le=MAX_ID)]
# strict: 10.5, "1000" and true are rejected instead of being converted.
Amount = Annotated[int, Field(strict=True, gt=0, le=MAX_AMOUNT)]
Id = Annotated[int, Field(strict=True, ge=1, le=MAX_ID)]
# Postgres text cannot hold NUL, so refuse it here rather than fail in the database.
NO_NUL = r"^[^\x00]*$"


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UserCreate(Request):
    name: str = Field(max_length=200, pattern=r"^[^\x00]*[^\x00\s][^\x00]*$")
    email: str = Field(max_length=254, pattern=r"^[^@\s\x00]+@[^@\s\x00]+\.[^@\s\x00]+$")
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$")


class WalletCreate(Request):
    label: str = Field(max_length=50, pattern=r"^[^\x00]*[^\x00\s][^\x00]*$")


class AmountRequest(Request):
    amount_paise: Amount
    note: str | None = Field(default=None, max_length=280, pattern=NO_NUL)


class TransferCreate(AmountRequest):
    from_wallet_id: Id
    to_wallet_id: Id


class ReasonRequest(Request):
    reason: str | None = Field(default=None, max_length=280, pattern=NO_NUL)


class AskRequest(Request):
    question: str = Field(max_length=500, pattern=r"^[^\x00]*[^\x00\s][^\x00]*$")


class RuleUpdate(Request):
    enabled: bool | None = Field(default=None, strict=True)
    params: dict | None = None


class RuleOut(BaseModel):
    code: str
    description: str
    action: str
    enabled: bool
    params: dict
    updated_at: datetime


class FlagOut(BaseModel):
    rule_code: str
    action: str
    details: dict
    explanation: str | None
    llm_label: str | None


class UserOut(BaseModel):
    id: int
    name: str
    email: str
    phone: str
    kyc_status: str


class WalletOut(BaseModel):
    id: int
    label: str
    currency: str
    balance_paise: int
    status: str


class BalanceOut(BaseModel):
    wallet_id: int
    currency: str
    balance_paise: int


class TransferOut(BaseModel):
    id: int
    type: str
    status: str
    amount_paise: int
    from_wallet_id: int
    to_wallet_id: int
    note: str | None
    parent_transfer_id: int | None
    reverses_transfer_id: int | None
    created_at: datetime
    posted_at: datetime | None

    @classmethod
    def from_row(cls, row: dict) -> "TransferOut":
        return cls(
            id=row["id"],
            type=row["type"],
            status=row["status"],
            amount_paise=row["amount"],
            from_wallet_id=row["from_account_id"],
            to_wallet_id=row["to_account_id"],
            note=row["note"],
            parent_transfer_id=row["parent_transfer_id"],
            reverses_transfer_id=row["reverses_transfer_id"],
            created_at=row["created_at"],
            posted_at=row["posted_at"],
        )


class WithdrawalOut(TransferOut):
    fee: TransferOut | None = None


class HeldTransferOut(TransferOut):
    flags: list[FlagOut]


class HeldTransfersOut(BaseModel):
    transfers: list[HeldTransferOut]


class MismatchOut(BaseModel):
    id: int
    check_name: str
    entity_type: str
    entity_id: int | None
    expected: int
    actual: int
    details: dict
    explained_by_mismatch_id: int | None


class ReconRunOut(BaseModel):
    id: int
    triggered_by: str
    status: str
    started_at: datetime
    finished_at: datetime
    finding_count: int
    problem_count: int
    error: str | None
    mismatches: list[MismatchOut]


class StatementLine(BaseModel):
    entry_id: int
    transfer_id: int
    type: str
    status: str
    direction: str
    amount_paise: int
    counterparty_wallet_id: int
    note: str | None
    created_at: datetime


class StatementOut(BaseModel):
    wallet_id: int
    limit: int
    offset: int
    entries: list[StatementLine]
    next_offset: int | None
    next_cursor: str | None


class TransferHistoryLine(BaseModel):
    entry_id: int
    transfer_id: int
    type: str
    status: str
    direction: str
    amount_paise: int
    counterparty_wallet_id: int
    note: str | None
    created_at: datetime


class TransferHistoryOut(BaseModel):
    wallet_id: int
    limit: int
    offset: int
    entries: list[TransferHistoryLine]
    next_offset: int | None
