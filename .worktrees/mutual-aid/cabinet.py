"""Mutual-aid cabinet (互助柜): diagnostic attribution + fund ledger.

This module extends the confidential diagnostic channel with the two desks in
the brief:

* :class:`DiagnosticDesk` turns the public ``diag.Console`` state, the accepted
  supplementary reports (补报) and their acceptance relation into one real
  compensation basis.  It distinguishes a provisional advance (``ADVANCE_ONLY``)
  from a final settlement basis (``SETTLEMENT_READY``).
* :class:`FundDesk` owns customer quota, immutable paid records, contract
  compensation items, cash, reservations and deferred carry-forward items.  It
  really posts advances (垫付), settlement differences (补差), carry-forwards
  (结转) and the next-order withdrawable balance (下一单可取余额).

Money is represented as integer fen (分) so the ledger has no floating-point
rounding.  The diagnostic wire boundary is reused unchanged: the confidential
drill marker never becomes part of a public report or a payment instruction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple

from diag import (
    Console,
    Outcome,
    PublicEvent,
    Status,
    StepTable,
    TrustedRelay,
    encode_frame,
    encode_internal,
    interleave_as_pipe,
    split_internal,
)
from diag.model import Report

# ---------------------------------------------------------------------------
# Money and domain enumerations
# ---------------------------------------------------------------------------


def Y(yuan: int) -> int:
    """Convert a whole-yuan narrative amount to integer fen."""

    return int(yuan) * 100


def money(cents: int) -> str:
    """Render integer fen as a deterministic CNY string."""

    value = abs(int(cents))
    sign = "-" if int(cents) < 0 else ""
    return f"{sign}¥{value // 100}.{value % 100:02d}"


class BasisLevel(str, Enum):
    """What the diagnostic + acceptance relation can support."""

    NO_BASIS = "no_basis"
    ADVANCE_ONLY = "advance_only"          # real failure seen; small advance only
    SETTLEMENT_READY = "settlement_ready"  # first failure proven + relation accepted
    RELATION_MISMATCH = "relation_mismatch"
    CONFLICT = "conflict"


class ClaimStatus(str, Enum):
    OPEN = "open"
    ADVANCED = "advanced"
    DEFERRED = "deferred"
    SETTLED = "settled"


class PaymentKind(str, Enum):
    ADVANCE = "advance"                         # 垫付
    SETTLEMENT_DIFFERENCE = "settlement_difference"  # 补差/结清
    NEW_ORDER_MINIMUM = "new_order_minimum"    # 乙当天新收件最低款
    CARRYFORWARD = "carryforward"              # 结转
    FUNDING = "funding"                        # 跨班补入现款
    RESERVATION = "reservation"                # 最低款预留备忘录
    BALANCE = "balance_snapshot"               # 下一单可取余额快照


class LedgerAccount(str, Enum):
    CASH = "cabinet_cash"
    CLAIM = "contract_compensation"
    DEFERRED = "deferred_payable"
    QUOTA = "customer_quota"
    BALANCE = "next_order_available"


class EntryDirection(str, Enum):
    CASH_OUT = "cash_out"
    CASH_IN = "cash_in"
    OBLIGATION_INCREASE = "obligation_increase"
    OBLIGATION_RELEASE = "obligation_release"
    MEMO = "memo"


class CabinetError(ValueError):
    """Base class for cabinet / ledger rule violations."""


class BasisNotSatisfied(CabinetError):
    """A payment operation was attempted without the required evidence basis."""


class DuplicatePayment(CabinetError):
    """The same order/incident was asked to pay the same claim twice."""


class OverLimit(CabinetError):
    """A payment exceeds the mutual-aid cap, contract item or customer quota."""


class InsufficientCash(CabinetError):
    """The cabinet cash account cannot cover the requested payment."""


class UnknownClaim(CabinetError):
    """A referenced contract compensation item does not exist."""


# ---------------------------------------------------------------------------
# Diagnostic-side records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SupplementReport:
    """An outsourced site's supplementary fault report (补报).

    The public waybill/receipt id identifies the physical shipment.
    ``target_case_id`` is the business incident it claims to supplement.  The
    controlled mutation changes only this field.
    """

    report_id: str
    site_id: str
    receipt_id: str
    target_case_id: str
    fault_step: str
    submitted_at: str = ""
    summary: str = ""


@dataclass(frozen=True)
class AcceptanceRecord:
    report: SupplementReport
    accepted: bool
    reason: str
    intake_seq: int


@dataclass(frozen=True)
class BasisAssessment:
    case_id: str
    receipt_id: str
    level: BasisLevel
    console_status: Status
    first_failure_step: Optional[str]
    observed_failure: Optional[str]
    missing_precursor: Optional[str]
    accepted_report_ids: Tuple[str, ...]
    rejected_report_ids: Tuple[str, ...]
    relation_confirmed: bool
    reason: str

    def supports_advance(self) -> bool:
        return self.level in (BasisLevel.ADVANCE_ONLY, BasisLevel.SETTLEMENT_READY)

    def supports_settlement(self) -> bool:
        return self.level is BasisLevel.SETTLEMENT_READY


@dataclass(frozen=True)
class CaseBinding:
    case_id: str
    receipt_id: str
    fault_step: str


class DiagnosticDesk:
    """Maps public console state + supplement acceptance to a payout basis."""

    def __init__(
        self,
        table: Optional[StepTable] = None,
        console: Optional[Console] = None,
    ) -> None:
        self.table = table or StepTable()
        self.console = console or Console(self.table)
        self._cases: Dict[str, CaseBinding] = {}
        self._receipt_index: Dict[str, str] = {}
        self._acceptances: Dict[str, AcceptanceRecord] = {}
        self._intake_seq = 0

    def register_steps(self, steps: Sequence[str]) -> None:
        self.table.register_in_order(list(steps))

    def register_case(self, case_id: str, receipt_id: str, fault_step: str) -> CaseBinding:
        binding = CaseBinding(case_id, receipt_id, fault_step)
        existing = self._cases.get(case_id)
        if existing is not None and existing != binding:
            raise CabinetError(f"case {case_id!r} already bound differently: {existing}")
        self._cases[case_id] = binding
        self._receipt_index[receipt_id] = case_id
        return binding

    def deliver_event(self, event: PublicEvent) -> PublicEvent:
        return self.console.deliver_frame(encode_frame(event))

    def send_inner(
        self,
        *,
        receipt_id: str,
        stream_id: str,
        step_name: str,
        outcome: Outcome,
        marker: str = "",
        boundaries: Optional[Sequence[int]] = None,
        relay: Optional[TrustedRelay] = None,
    ) -> List[PublicEvent]:
        """Send an inner message (marker included) through the real relay."""

        raw = encode_internal(
            receipt_id,
            stream_id,
            step_name,
            outcome,
            marker=marker,
        )
        fragments = split_internal(raw, stream_id, boundaries=boundaries)
        active_relay = relay or TrustedRelay(self.console)
        return active_relay.push_pipe(interleave_as_pipe([fragments]))

    def intake_supplement(self, report: SupplementReport) -> AcceptanceRecord:
        """Accept or quarantine a supplement using receipt + incident relation."""

        if report.report_id in self._acceptances:
            return self._acceptances[report.report_id]

        self._intake_seq += 1
        expected_case_id = self._receipt_index.get(report.receipt_id)
        binding = self._cases.get(report.target_case_id)
        expected_binding = (
            self._cases.get(expected_case_id) if expected_case_id is not None else None
        )

        if expected_binding is None:
            accepted = False
            reason = f"unknown public receipt {report.receipt_id!r}; cannot attribute supplement"
        elif report.target_case_id != expected_binding.case_id:
            accepted = False
            reason = (
                f"supplement targets {report.target_case_id!r}, but receipt "
                f"{report.receipt_id!r} belongs to original incident "
                f"{expected_binding.case_id!r}; relation mismatch"
            )
        elif binding is None:
            accepted = False
            reason = f"target case {report.target_case_id!r} is not registered"
        elif report.fault_step != binding.fault_step:
            accepted = False
            reason = (
                f"fault step {report.fault_step!r} does not match registered "
                f"{binding.fault_step!r} for {binding.case_id!r}"
            )
        else:
            accepted = True
            reason = (
                f"accepted: {report.site_id} supplement {report.report_id} targets "
                f"original incident {binding.case_id} on same waybill "
                f"{binding.receipt_id}"
            )

        record = AcceptanceRecord(
            report=report,
            accepted=accepted,
            reason=reason,
            intake_seq=self._intake_seq,
        )
        self._acceptances[report.report_id] = record
        return record

    def acceptance(self, report_id: str) -> AcceptanceRecord:
        return self._acceptances[report_id]

    def assess(self, case_id: str) -> BasisAssessment:
        binding = self._cases[case_id]
        report: Report = self.console.report(binding.receipt_id)

        accepted = [
            record
            for record in self._acceptances.values()
            if record.accepted and record.report.target_case_id == case_id
        ]
        rejected = [
            record
            for record in self._acceptances.values()
            if not record.accepted
            and (
                record.report.receipt_id == binding.receipt_id
                or record.report.target_case_id == case_id
            )
        ]
        accepted_ids = tuple(record.report.report_id for record in sorted(accepted, key=lambda r: r.intake_seq))
        rejected_ids = tuple(record.report.report_id for record in sorted(rejected, key=lambda r: r.intake_seq))
        relation_confirmed = bool(accepted)

        first_failure = report.step if report.status is Status.FAILED else None
        observed_failure = report.observed_failure or (
            report.step if report.status is Status.FAILED else None
        )
        missing_precursor = report.step if report.status is Status.AWAITING_BASIS else None

        if report.status is Status.FAILED and report.step == binding.fault_step:
            if relation_confirmed:
                level = BasisLevel.SETTLEMENT_READY
                reason = (
                    f"public process proves first failure at {report.step}; "
                    f"{len(accepted)} accepted supplement(s) tie it to {case_id}"
                )
            else:
                level = BasisLevel.RELATION_MISMATCH
                reason = (
                    f"public process proves {report.step} failure, but no accepted "
                    f"supplement is related to original incident {case_id}"
                )
        elif (
            report.status is Status.AWAITING_BASIS
            and observed_failure == binding.fault_step
        ):
            level = BasisLevel.ADVANCE_ONLY
            relation_note = (
                "supplement relation confirmed" if relation_confirmed
                else "supplement relation not yet confirmed"
            )
            reason = (
                f"real {binding.fault_step} failure was seen first; public precursor "
                f"{missing_precursor} is still late, so only a small provisional "
                f"advance is supported ({relation_note})"
            )
        elif report.status is Status.FAILED and report.step != binding.fault_step:
            level = BasisLevel.CONFLICT
            reason = (
                f"registered fault is {binding.fault_step}, but the first proven "
                f"failure is {report.step}"
            )
        else:
            level = BasisLevel.NO_BASIS
            reason = f"no compensable failure basis for {case_id}: {report.describe()}"

        return BasisAssessment(
            case_id=case_id,
            receipt_id=binding.receipt_id,
            level=level,
            console_status=report.status,
            first_failure_step=first_failure,
            observed_failure=observed_failure,
            missing_precursor=missing_precursor,
            accepted_report_ids=accepted_ids,
            rejected_report_ids=rejected_ids,
            relation_confirmed=relation_confirmed,
            reason=reason,
        )


# ---------------------------------------------------------------------------
# Funds-side records and ledger
# ---------------------------------------------------------------------------


@dataclass
class CustomerQuota:
    customer_id: str
    limit_cents: int
    used_cents: int = 0

    @property
    def available_cents(self) -> int:
        return max(0, self.limit_cents - self.used_cents)


@dataclass
class ContractClaim:
    """A contract compensation item for one original order/incident."""

    claim_id: str
    case_id: str
    order_id: str
    customer_id: str
    item_name: str
    entitled_cents: int
    advance_cap_cents: int
    paid_cents: int = 0
    advance_paid_cents: int = 0
    status: ClaimStatus = ClaimStatus.OPEN

    @property
    def remaining_cents(self) -> int:
        return max(0, self.entitled_cents - self.paid_cents)


@dataclass(frozen=True)
class PaymentRecord:
    payment_id: str
    order_id: str
    case_id: Optional[str]
    customer_id: str
    kind: PaymentKind
    cents: int
    basis_level: Optional[BasisLevel]
    evidence_refs: Tuple[str, ...]
    sequence: int
    note: str = ""


@dataclass(frozen=True)
class LedgerEntry:
    sequence: int
    entry_id: str
    account: LedgerAccount
    kind: PaymentKind
    direction: EntryDirection
    cents: int
    order_id: str = ""
    case_id: Optional[str] = None
    customer_id: str = ""
    reason: str = ""
    evidence_refs: Tuple[str, ...] = ()


@dataclass
class Reservation:
    order_id: str
    cents: int
    consumed_cents: int = 0
    reason: str = ""

    @property
    def active_cents(self) -> int:
        return max(0, self.cents - self.consumed_cents)


@dataclass
class PendingObligation:
    obligation_id: str
    claim_id: str
    order_id: str
    case_id: str
    customer_id: str
    cents: int
    reason: str
    evidence_required: str = ""
    ready: bool = False
    settled: bool = False
    settlement_payment_id: Optional[str] = None
    history: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class BalanceSnapshot:
    sequence: int
    cash_cents: int
    reserved_cents: int
    available_cash_cents: int
    quota_available_cents: Dict[str, int]
    open_pending_cents: int
    next_order_available_cents: int


class FundDesk:
    """Append-only cabinet ledger with quota, claims, payments and carry-forward."""

    def __init__(self, cash_cents: int = 0) -> None:
        self.cash_cents = int(cash_cents)
        self.quotas: Dict[str, CustomerQuota] = {}
        self.claims: Dict[str, ContractClaim] = {}
        self.payments: List[PaymentRecord] = []
        self.ledger: List[LedgerEntry] = []
        self.reservations: Dict[str, Reservation] = {}
        self.obligations: Dict[str, PendingObligation] = {}
        self.snapshots: List[BalanceSnapshot] = []
        self._sequence = 0
        self._payment_ids = set()

    # -- setup / introspection ---------------------------------------------

    def add_customer_quota(self, customer_id: str, limit_cents: int) -> CustomerQuota:
        if limit_cents < 0:
            raise CabinetError("quota limit cannot be negative")
        quota = CustomerQuota(customer_id=customer_id, limit_cents=limit_cents)
        self.quotas[customer_id] = quota
        return quota

    def register_claim(
        self,
        *,
        claim_id: str,
        case_id: str,
        order_id: str,
        customer_id: str,
        item_name: str,
        entitled_cents: int,
        advance_cap_cents: int,
    ) -> ContractClaim:
        if entitled_cents <= 0:
            raise CabinetError("contract entitlement must be positive")
        if not 0 <= advance_cap_cents <= entitled_cents:
            raise CabinetError("advance cap must be within the contract item")
        claim = ContractClaim(
            claim_id=claim_id,
            case_id=case_id,
            order_id=order_id,
            customer_id=customer_id,
            item_name=item_name,
            entitled_cents=int(entitled_cents),
            advance_cap_cents=int(advance_cap_cents),
        )
        self.claims[claim_id] = claim
        return claim

    def claim(self, claim_id: str) -> ContractClaim:
        try:
            return self.claims[claim_id]
        except KeyError as exc:
            raise UnknownClaim(claim_id) from exc

    def payment(self, payment_id: str) -> PaymentRecord:
        return next(payment for payment in self.payments if payment.payment_id == payment_id)

    def payments_for_order(self, order_id: str) -> List[PaymentRecord]:
        """All immutable payments ever posted for one waybill/order."""

        return [payment for payment in self.payments if payment.order_id == order_id]

    def paid_total_for_order(self, order_id: str) -> int:
        return sum(payment.cents for payment in self.payments_for_order(order_id))

    def ledger_for_order(self, order_id: str) -> List[LedgerEntry]:
        return [entry for entry in self.ledger if entry.order_id == order_id]

    @property
    def reserved_cents(self) -> int:
        return sum(reservation.active_cents for reservation in self.reservations.values())

    @property
    def available_cash_cents(self) -> int:
        return self.cash_cents - self.reserved_cents

    def open_obligations(self) -> List[PendingObligation]:
        return [obligation for obligation in self.obligations.values() if not obligation.settled]

    # -- ledger primitives -------------------------------------------------

    def _post_entry(
        self,
        *,
        account: LedgerAccount,
        kind: PaymentKind,
        direction: EntryDirection,
        cents: int,
        order_id: str = "",
        case_id: Optional[str] = None,
        customer_id: str = "",
        reason: str = "",
        evidence_refs: Sequence[str] = (),
    ) -> LedgerEntry:
        self._sequence += 1
        entry = LedgerEntry(
            sequence=self._sequence,
            entry_id=f"LED-{self._sequence:05d}",
            account=account,
            kind=kind,
            direction=direction,
            cents=int(cents),
            order_id=order_id,
            case_id=case_id,
            customer_id=customer_id,
            reason=reason,
            evidence_refs=tuple(evidence_refs),
        )
        self.ledger.append(entry)
        return entry

    def _existing_payment(
        self,
        payment_id: str,
        *,
        kind: PaymentKind,
        order_id: str,
        customer_id: str,
        cents: int,
    ) -> Optional[PaymentRecord]:
        if payment_id not in self._payment_ids:
            return None
        existing = self.payment(payment_id)
        if (
            existing.kind is not kind
            or existing.order_id != order_id
            or existing.customer_id != customer_id
            or existing.cents != int(cents)
        ):
            raise DuplicatePayment(
                f"payment id {payment_id!r} was already used with different details"
            )
        return existing

    def _post_payment(
        self,
        *,
        payment_id: str,
        order_id: str,
        case_id: Optional[str],
        customer_id: str,
        kind: PaymentKind,
        cents: int,
        basis_level: Optional[BasisLevel],
        evidence_refs: Sequence[str],
        note: str,
        reservation_order: Optional[str] = None,
    ) -> PaymentRecord:
        if cents <= 0:
            raise CabinetError("payment amount must be positive")

        reservation_key = reservation_order or order_id
        reservation = self.reservations.get(reservation_key)
        other_reserved = sum(
            item.active_cents
            for order, item in self.reservations.items()
            if order != reservation_key
        )
        if cents > self.cash_cents - other_reserved:
            raise InsufficientCash(
                f"cannot pay {money(cents)}: cash {money(self.cash_cents)}, "
                f"other reservations {money(other_reserved)}"
            )

        quota = self.quotas.get(customer_id)
        if quota is not None and cents > quota.available_cents:
            raise OverLimit(
                f"customer {customer_id} quota available {money(quota.available_cents)} "
                f"< payment {money(cents)}"
            )

        self.cash_cents -= cents
        if quota is not None:
            quota.used_cents += cents
        if reservation is not None and cents <= reservation.active_cents:
            reservation.consumed_cents += cents

        entry = self._post_entry(
            account=LedgerAccount.CASH,
            kind=kind,
            direction=EntryDirection.CASH_OUT,
            cents=cents,
            order_id=order_id,
            case_id=case_id,
            customer_id=customer_id,
            reason=note or kind.value,
            evidence_refs=evidence_refs,
        )
        payment = PaymentRecord(
            payment_id=payment_id,
            order_id=order_id,
            case_id=case_id,
            customer_id=customer_id,
            kind=kind,
            cents=cents,
            basis_level=basis_level,
            evidence_refs=tuple(evidence_refs),
            sequence=entry.sequence,
            note=note,
        )
        self.payments.append(payment)
        self._payment_ids.add(payment_id)
        return payment

    # -- cash / reservations ----------------------------------------------

    def receive_funding(self, cents: int, reference: str) -> LedgerEntry:
        if cents <= 0:
            raise CabinetError("funding amount must be positive")
        self.cash_cents += int(cents)
        return self._post_entry(
            account=LedgerAccount.CASH,
            kind=PaymentKind.FUNDING,
            direction=EntryDirection.CASH_IN,
            cents=cents,
            reason=reference,
        )

    def reserve(self, order_id: str, cents: int, reason: str) -> Reservation:
        if cents <= 0:
            raise CabinetError("reservation amount must be positive")
        existing = self.reservations.get(order_id)
        if existing is not None and existing.active_cents > 0:
            raise CabinetError(f"order {order_id!r} already has an active reservation")
        reservation = Reservation(order_id=order_id, cents=int(cents), reason=reason)
        self.reservations[order_id] = reservation
        self._post_entry(
            account=LedgerAccount.CASH,
            kind=PaymentKind.RESERVATION,
            direction=EntryDirection.MEMO,
            cents=cents,
            order_id=order_id,
            reason=f"reserved: {reason}",
        )
        return reservation

    # -- actual payments ----------------------------------------------------

    def pay_advance(
        self,
        *,
        payment_id: str,
        claim_id: str,
        cents: int,
        basis: BasisAssessment,
        evidence_refs: Sequence[str] = (),
        note: str = "mutual-aid provisional advance",
    ) -> PaymentRecord:
        claim = self.claim(claim_id)
        existing = self._existing_payment(
            payment_id,
            kind=PaymentKind.ADVANCE,
            order_id=claim.order_id,
            customer_id=claim.customer_id,
            cents=cents,
        )
        if existing is not None:
            return existing

        if not basis.supports_advance():
            raise BasisNotSatisfied(
                f"advance requires ADVANCE_ONLY or SETTLEMENT_READY basis, got {basis.level}"
            )
        if basis.case_id != claim.case_id or basis.receipt_id != claim.order_id:
            raise BasisNotSatisfied("basis case/receipt does not match contract claim")
        if claim.advance_paid_cents > 0:
            raise DuplicatePayment(
                f"claim {claim_id} already consumed its one small advance; "
                "the two report time points are one incident, not two advances"
            )
        if cents > claim.advance_cap_cents:
            raise OverLimit(
                f"advance {money(cents)} exceeds mutual-aid cap {money(claim.advance_cap_cents)}"
            )
        if claim.paid_cents + cents > claim.entitled_cents:
            raise OverLimit("advance would exceed the contract compensation item")

        payment = self._post_payment(
            payment_id=payment_id,
            order_id=claim.order_id,
            case_id=claim.case_id,
            customer_id=claim.customer_id,
            kind=PaymentKind.ADVANCE,
            cents=cents,
            basis_level=basis.level,
            evidence_refs=evidence_refs,
            note=note,
        )
        claim.paid_cents += cents
        claim.advance_paid_cents += cents
        claim.status = ClaimStatus.ADVANCED
        return payment

    def pay_new_order_minimum(
        self,
        *,
        payment_id: str,
        order_id: str,
        customer_id: str,
        cents: int,
        evidence_refs: Sequence[str] = (),
        note: str = "same-day new inbound order shift minimum",
    ) -> PaymentRecord:
        existing = self._existing_payment(
            payment_id,
            kind=PaymentKind.NEW_ORDER_MINIMUM,
            order_id=order_id,
            customer_id=customer_id,
            cents=cents,
        )
        if existing is not None:
            return existing
        return self._post_payment(
            payment_id=payment_id,
            order_id=order_id,
            case_id=None,
            customer_id=customer_id,
            kind=PaymentKind.NEW_ORDER_MINIMUM,
            cents=cents,
            basis_level=None,
            evidence_refs=evidence_refs,
            note=note,
            reservation_order=order_id,
        )

    def settle_claim(
        self,
        *,
        payment_id: str,
        claim_id: str,
        basis: BasisAssessment,
        evidence_refs: Sequence[str] = (),
        cents: Optional[int] = None,
        note: str = "contract compensation settlement difference",
    ) -> PaymentRecord:
        claim = self.claim(claim_id)
        amount = claim.remaining_cents if cents is None else int(cents)
        existing = self._existing_payment(
            payment_id,
            kind=PaymentKind.SETTLEMENT_DIFFERENCE,
            order_id=claim.order_id,
            customer_id=claim.customer_id,
            cents=amount,
        )
        if existing is not None:
            return existing

        if not basis.supports_settlement():
            raise BasisNotSatisfied(
                f"settlement requires SETTLEMENT_READY basis, got {basis.level}: {basis.reason}"
            )
        if basis.case_id != claim.case_id or basis.receipt_id != claim.order_id:
            raise BasisNotSatisfied("settlement basis does not match the original order")
        if amount != claim.remaining_cents:
            raise CabinetError(
                "a settlement difference must pay the exact remaining contract amount; "
                "use carry-forward for a deferred portion"
            )
        if amount <= 0:
            raise DuplicatePayment(f"claim {claim_id} is already fully settled")

        payment = self._post_payment(
            payment_id=payment_id,
            order_id=claim.order_id,
            case_id=claim.case_id,
            customer_id=claim.customer_id,
            kind=PaymentKind.SETTLEMENT_DIFFERENCE,
            cents=amount,
            basis_level=basis.level,
            evidence_refs=evidence_refs,
            note=note,
        )
        claim.paid_cents += amount
        claim.status = ClaimStatus.SETTLED
        return payment

    # -- carry-forward and balances ----------------------------------------

    def create_carryforward(
        self,
        *,
        obligation_id: str,
        claim_id: str,
        cents: int,
        reason: str,
        evidence_required: str = "",
    ) -> PendingObligation:
        if obligation_id in self.obligations:
            return self.obligations[obligation_id]
        claim = self.claim(claim_id)
        if cents <= 0 or cents > claim.remaining_cents:
            raise CabinetError("carry-forward amount must be within the claim remainder")

        obligation = PendingObligation(
            obligation_id=obligation_id,
            claim_id=claim_id,
            order_id=claim.order_id,
            case_id=claim.case_id,
            customer_id=claim.customer_id,
            cents=int(cents),
            reason=reason,
            evidence_required=evidence_required,
            history=["carry-forward posted; payment deferred across shifts"],
        )
        self.obligations[obligation_id] = obligation
        claim.status = ClaimStatus.DEFERRED
        self._post_entry(
            account=LedgerAccount.DEFERRED,
            kind=PaymentKind.CARRYFORWARD,
            direction=EntryDirection.OBLIGATION_INCREASE,
            cents=cents,
            order_id=claim.order_id,
            case_id=claim.case_id,
            customer_id=claim.customer_id,
            reason=reason,
            evidence_refs=(evidence_required,) if evidence_required else (),
        )
        return obligation

    def mark_obligation_ready(self, obligation_id: str, note: str = "") -> PendingObligation:
        obligation = self.obligations[obligation_id]
        if obligation.settled:
            raise CabinetError(f"obligation {obligation_id} is already settled")
        obligation.ready = True
        message = note or "late public evidence arrived; carry-forward is ready to settle"
        obligation.history.append(message)
        self._post_entry(
            account=LedgerAccount.DEFERRED,
            kind=PaymentKind.CARRYFORWARD,
            direction=EntryDirection.MEMO,
            cents=obligation.cents,
            order_id=obligation.order_id,
            case_id=obligation.case_id,
            customer_id=obligation.customer_id,
            reason=message,
            evidence_refs=(obligation.evidence_required,) if obligation.evidence_required else (),
        )
        return obligation

    def settle_carryforward(
        self,
        *,
        obligation_id: str,
        payment_id: str,
        basis: BasisAssessment,
        evidence_refs: Sequence[str] = (),
    ) -> PaymentRecord:
        obligation = self.obligations[obligation_id]
        if obligation.settled:
            return self.payment(obligation.settlement_payment_id or payment_id)
        if not obligation.ready:
            raise BasisNotSatisfied("carry-forward cannot be settled before late evidence is ready")

        claim = self.claim(obligation.claim_id)
        if obligation.cents != claim.remaining_cents:
            raise CabinetError(
                "carry-forward amount no longer matches the contract remainder"
            )

        payment = self.settle_claim(
            payment_id=payment_id,
            claim_id=obligation.claim_id,
            basis=basis,
            evidence_refs=evidence_refs,
            cents=obligation.cents,
            note="cross-shift settlement of carried-forward original-incident remainder",
        )
        obligation.settled = True
        obligation.ready = False
        obligation.settlement_payment_id = payment.payment_id
        obligation.history.append(f"settled by {payment.payment_id} for {money(payment.cents)}")
        self._post_entry(
            account=LedgerAccount.DEFERRED,
            kind=PaymentKind.CARRYFORWARD,
            direction=EntryDirection.OBLIGATION_RELEASE,
            cents=obligation.cents,
            order_id=obligation.order_id,
            case_id=obligation.case_id,
            customer_id=obligation.customer_id,
            reason=f"carry-forward released and paid via {payment.payment_id}",
            evidence_refs=evidence_refs,
        )
        return payment

    def record_next_order_balance(
        self,
        *,
        customer_id: str = "",
        order_id: str = "",
        reason: str = "next-order withdrawable balance",
    ) -> BalanceSnapshot:
        """Write the current next-order available balance as a ledger snapshot."""

        reserved = self.reserved_cents
        available_cash = self.cash_cents - reserved
        quota_available = {
            customer: quota.available_cents for customer, quota in self.quotas.items()
        }
        open_pending = sum(item.cents for item in self.open_obligations())

        if customer_id:
            if customer_id not in self.quotas:
                raise UnknownClaim(f"customer quota {customer_id!r}")
            quota_for_order = quota_available[customer_id]
        elif quota_available:
            quota_for_order = min(quota_available.values())
        else:
            quota_for_order = available_cash

        next_available = max(0, min(available_cash, quota_for_order))
        entry = self._post_entry(
            account=LedgerAccount.BALANCE,
            kind=PaymentKind.BALANCE,
            direction=EntryDirection.MEMO,
            cents=next_available,
            order_id=order_id,
            customer_id=customer_id,
            reason=(
                f"{reason}: available cash {money(available_cash)}; "
                f"customer quota {money(quota_for_order)}"
            ),
        )
        snapshot = BalanceSnapshot(
            sequence=entry.sequence,
            cash_cents=self.cash_cents,
            reserved_cents=reserved,
            available_cash_cents=available_cash,
            quota_available_cents=quota_available,
            open_pending_cents=open_pending,
            next_order_available_cents=next_available,
        )
        self.snapshots.append(snapshot)
        return snapshot


# ---------------------------------------------------------------------------
# Deterministic narrative / controlled mutation audit
# ---------------------------------------------------------------------------

RECEIPT_JIA = "WB-JIA-20261207-ORIGINAL"
CASE_JIA = "INC-JIA-SORTING-20261207"
CLAIM_JIA = "CLM-JIA-SORTING-FREIGHT"
CUSTOMER_JIA = "JIA_HOUSE"

RECEIPT_YI_NEW = "WB-YI-20261207-NEW-INBOUND"
CUSTOMER_YI = "YI_HOUSE"

JIA_ENTITLED_CENTS = Y(100)
JIA_ADVANCE_CENTS = Y(30)
JIA_CAP_CENTS = Y(30)
JIA_REMAINDER_CENTS = Y(70)
YI_MINIMUM_CENTS = Y(40)
INITIAL_CASH_CENTS = Y(100)
NEXT_SHIFT_FUNDING_CENTS = Y(70)
CUSTOMER_QUOTA_CENTS = Y(500)

LATE_PRECURSOR = "weighing"
FAULT_STEP = "sorting"
PROCESS_STEPS = ["weighing", "sorting"]


@dataclass
class ScenarioResult:
    desk: DiagnosticDesk
    fund: FundDesk
    initial_basis: BasisAssessment
    supplements: List[AcceptanceRecord]
    after_supplement_basis: BasisAssessment
    yi_payment: PaymentRecord
    carryforward: PendingObligation
    allocation_snapshot: BalanceSnapshot
    late_report: Report
    final_basis: BasisAssessment
    funding_entry: LedgerEntry
    jia_settlement: PaymentRecord
    final_snapshot: BalanceSnapshot
    impact: Dict[str, object]


def build_main_diagnostic(marker_failure: str = "演练标记｜甲屋首次分拣结果-非公开") -> DiagnosticDesk:
    table = StepTable()
    table.register_in_order(PROCESS_STEPS)
    desk = DiagnosticDesk(table=table)
    desk.register_case(CASE_JIA, RECEIPT_JIA, FAULT_STEP)
    # The failure result is observed before its common weighing precursor.
    desk.send_inner(
        receipt_id=RECEIPT_JIA,
        stream_id="stream-jia-sorting-result",
        step_name=FAULT_STEP,
        outcome=Outcome.FAILURE,
        marker=marker_failure,
        boundaries=[9, 22, 35],
    )
    return desk


def run_main_scenario() -> ScenarioResult:
    """Run the chosen liquidity method: pay Yi's reserved minimum, carry Jia.

    Chronology:
      1. sorting failure arrives before weighing -> diagnostic supports only a
         small advance; Jia's formal ¥30 advance is posted and is immutable.
      2. Both outsourced sites file supplementary reports against the SAME
         original incident/waybill; both are accepted as duplicates.
      3. Same-day cash is constrained. Yi's ¥40 shift minimum is reserved and
         actually paid first. Jia's ¥70 remainder is written as carry-forward
         pending the late common precursor.
      4. The ordinary late ``weighing=success`` receipt arrives on the original
         receipt id; the same Console re-queries the first true sorting failure.
      5. Next-shift earmarked funding arrives; Jia's carried remainder is settled
         in full. Yi is unaffected by Jia's late evidence/arrears.
    """

    desk = build_main_diagnostic()
    initial_basis = desk.assess(CASE_JIA)
    if initial_basis.level is not BasisLevel.ADVANCE_ONLY:
        raise CabinetError(f"expected advance-only initial basis, got {initial_basis.level}")

    fund = FundDesk(cash_cents=INITIAL_CASH_CENTS)
    fund.add_customer_quota(CUSTOMER_JIA, CUSTOMER_QUOTA_CENTS)
    fund.add_customer_quota(CUSTOMER_YI, CUSTOMER_QUOTA_CENTS)
    fund.register_claim(
        claim_id=CLAIM_JIA,
        case_id=CASE_JIA,
        order_id=RECEIPT_JIA,
        customer_id=CUSTOMER_JIA,
        item_name="sorting_fault_freight_compensation",
        entitled_cents=JIA_ENTITLED_CENTS,
        advance_cap_cents=JIA_CAP_CENTS,
    )

    jia_advance = fund.pay_advance(
        payment_id="PAY-JIA-ADVANCE-20261207-01",
        claim_id=CLAIM_JIA,
        cents=JIA_ADVANCE_CENTS,
        basis=initial_basis,
        evidence_refs=(
            f"public:{RECEIPT_JIA}:{FAULT_STEP}:failure",
            f"policy:mutual-aid-cap:{JIA_CAP_CENTS}",
        ),
        note="甲屋原订单分拣真实故障的一笔小额互助垫付",
    )
    if fund.paid_total_for_order(RECEIPT_JIA) != JIA_ADVANCE_CENTS:
        raise CabinetError("Jia advance was not recorded queryably")

    supplements = [
        SupplementReport(
            report_id="SUP-JIA-HOUSE-001",
            site_id=CUSTOMER_JIA,
            receipt_id=RECEIPT_JIA,
            target_case_id=CASE_JIA,
            fault_step=FAULT_STEP,
            submitted_at="2026-12-07T09:12:00+08:00",
            summary="甲屋补报同一运单分拣故障",
        ),
        SupplementReport(
            report_id="SUP-YI-HOUSE-002",
            site_id=CUSTOMER_YI,
            receipt_id=RECEIPT_JIA,
            target_case_id=CASE_JIA,
            fault_step=FAULT_STEP,
            submitted_at="2026-12-07T09:18:00+08:00",
            summary="乙站也收到并转来同一运单分拣故障补报",
        ),
    ]
    acceptances = [desk.intake_supplement(report) for report in supplements]
    if not all(record.accepted for record in acceptances):
        raise CabinetError("both duplicate supplements should be accepted to one incident")
    after_supplement_basis = desk.assess(CASE_JIA)
    if after_supplement_basis.level is not BasisLevel.ADVANCE_ONLY:
        raise CabinetError("late precursor is still missing; basis must remain advance-only")

    # --- Same-day liquidity decision: chosen method B ----------------------
    fund.reserve(
        RECEIPT_YI_NEW,
        YI_MINIMUM_CENTS,
        "乙当天新收件当班最低款已预留，合同要求及时支付",
    )
    yi_payment = fund.pay_new_order_minimum(
        payment_id="PAY-YI-NEW-MINIMUM-20261207-01",
        order_id=RECEIPT_YI_NEW,
        customer_id=CUSTOMER_YI,
        cents=YI_MINIMUM_CENTS,
        evidence_refs=("contract:YI-NEW-INBOUND:shift-minimum:40yuan",),
        note="乙新收件当班至少拿到的最低额，实际支付",
    )

    carryforward = fund.create_carryforward(
        obligation_id="OBL-JIA-CARRY-REMAINDER-7000",
        claim_id=CLAIM_JIA,
        cents=JIA_REMAINDER_CENTS,
        reason=(
            "乙最低额已先付；甲原订单余款按合同允许跨班延期，"
            "结转至公共前序晚证到齐后一并结清"
        ),
        evidence_required=f"public:{RECEIPT_JIA}:{LATE_PRECURSOR}:success",
    )
    allocation_snapshot = fund.record_next_order_balance(
        customer_id=CUSTOMER_YI,
        order_id=f"{RECEIPT_YI_NEW}-NEXT",
        reason="乙最低款支付、甲结转后，下一单可取余额",
    )

    # --- Late common precursor arrives on the SAME receipt id --------------
    desk.send_inner(
        receipt_id=RECEIPT_JIA,
        stream_id="stream-jia-weighing-late",
        step_name=LATE_PRECURSOR,
        outcome=Outcome.SUCCESS,
        marker="演练标记｜公共前序迟达-非公开-不得影响付款生成",
        boundaries=[11, 27, 43],
    )
    late_report = desk.console.report(RECEIPT_JIA)
    if late_report.status is not Status.FAILED or late_report.step != FAULT_STEP:
        raise CabinetError(f"late precursor did not resolve original receipt: {late_report}")
    final_basis = desk.assess(CASE_JIA)
    if final_basis.level is not BasisLevel.SETTLEMENT_READY:
        raise CabinetError(f"expected settlement-ready basis, got {final_basis.level}")

    fund.mark_obligation_ready(
        carryforward.obligation_id,
        note="同一运单的普通公共前序 weighing 迟达，首个真失败仍指 sorting",
    )
    funding_entry = fund.receive_funding(
        NEXT_SHIFT_FUNDING_CENTS,
        "NEXT-SHIFT-EARMARKED-FUNDING:JIA-CARRY-7000",
    )
    jia_settlement = fund.settle_carryforward(
        obligation_id=carryforward.obligation_id,
        payment_id="PAY-JIA-SETTLE-DIFF-20261207-02",
        basis=final_basis,
        evidence_refs=(
            f"public:{RECEIPT_JIA}:{LATE_PRECURSOR}:success-late",
            f"public:{RECEIPT_JIA}:{FAULT_STEP}:failure",
            "SUP-JIA-HOUSE-001",
            "SUP-YI-HOUSE-002",
            CLAIM_JIA,
        ),
    )
    final_snapshot = fund.record_next_order_balance(
        customer_id=CUSTOMER_JIA,
        order_id="NEXT-SHIFT-ORDER-AFTER-JIA-SETTLEMENT",
        reason="甲原订单结清后，下一单可取余额",
    )

    impact: Dict[str, object] = {
        "outsourced_supplement_reports": len(supplements),
        "distinct_original_incidents": 1,
        "freight_advances_for_original_order": 1,
        "original_order_paid_total_cents": fund.paid_total_for_order(RECEIPT_JIA),
        "jia_advance_cents": JIA_ADVANCE_CENTS,
        "jia_remainder_deferred_cents": JIA_REMAINDER_CENTS,
        "jia_settlement_difference_cents": jia_settlement.cents,
        "yi_minimum_paid_cents": yi_payment.cents,
        "cash_after_all_postings_cents": fund.cash_cents,
        "next_order_available_cents": final_snapshot.next_order_available_cents,
        "late_evidence_affected_party": CUSTOMER_JIA,
        "reserved_minimum_protected_party": CUSTOMER_YI,
        "party_bearing_delay": CUSTOMER_JIA,
        "duplicate_report_created_second_payment": False,
    }
    return ScenarioResult(
        desk=desk,
        fund=fund,
        initial_basis=initial_basis,
        supplements=acceptances,
        after_supplement_basis=after_supplement_basis,
        yi_payment=yi_payment,
        carryforward=carryforward,
        allocation_snapshot=allocation_snapshot,
        late_report=late_report,
        final_basis=final_basis,
        funding_entry=funding_entry,
        jia_settlement=jia_settlement,
        final_snapshot=final_snapshot,
        impact=impact,
    )


# ---------------------------------------------------------------------------
# Controlled mutation / cap audit
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuditBranch:
    name: str
    target_original: bool
    cap_cents: int
    requested_advance_cents: int
    raw_report: Report
    basis: BasisAssessment
    advance_payment: Optional[PaymentRecord]
    settlement_payment: Optional[PaymentRecord]
    blocked_reason: str
    payments: Tuple[PaymentRecord, ...]
    pending_obligations: Tuple[PendingObligation, ...]


def _audit_branch(
    name: str,
    *,
    target_original: bool,
    cap_cents: int,
    requested_advance_cents: int,
    deliver_late_precursor: bool = True,
) -> AuditBranch:
    desk = DiagnosticDesk(table=StepTable())
    desk.register_steps(PROCESS_STEPS)
    desk.register_case(CASE_JIA, RECEIPT_JIA, FAULT_STEP)
    desk.send_inner(
        receipt_id=RECEIPT_JIA,
        stream_id="audit-sort",
        step_name=FAULT_STEP,
        outcome=Outcome.FAILURE,
        marker="audit-marker-failure",
        boundaries=[7, 18, 29],
    )
    initial_basis = desk.assess(CASE_JIA)

    fund = FundDesk(cash_cents=Y(200))
    fund.add_customer_quota(CUSTOMER_JIA, CUSTOMER_QUOTA_CENTS)
    fund.register_claim(
        claim_id=CLAIM_JIA,
        case_id=CASE_JIA,
        order_id=RECEIPT_JIA,
        customer_id=CUSTOMER_JIA,
        item_name="audit-sorting-freight",
        entitled_cents=JIA_ENTITLED_CENTS,
        advance_cap_cents=cap_cents,
    )

    authorized_advance = min(requested_advance_cents, cap_cents)
    advance_payment = fund.pay_advance(
        payment_id=f"PAY-AUDIT-{name}-ADV",
        claim_id=CLAIM_JIA,
        cents=authorized_advance,
        basis=initial_basis,
        evidence_refs=(f"audit:{name}:initial-failure",),
    )

    supplement = SupplementReport(
        report_id=f"SUP-AUDIT-{name}",
        site_id=CUSTOMER_JIA,
        receipt_id=RECEIPT_JIA,
        target_case_id=CASE_JIA if target_original else "INC-MISROUTED-OTHER",
        fault_step=FAULT_STEP,
        summary="controlled target-only mutation",
    )
    desk.intake_supplement(supplement)

    if deliver_late_precursor:
        desk.send_inner(
            receipt_id=RECEIPT_JIA,
            stream_id="audit-weigh",
            step_name=LATE_PRECURSOR,
            outcome=Outcome.SUCCESS,
            marker="audit-marker-late-precursor",
            boundaries=[10, 24, 38],
        )

    basis = desk.assess(CASE_JIA)
    raw_report = desk.console.report(RECEIPT_JIA)
    settlement_payment: Optional[PaymentRecord] = None
    blocked_reason = ""
    pending: List[PendingObligation] = []

    if basis.supports_settlement():
        settlement_payment = fund.settle_claim(
            payment_id=f"PAY-AUDIT-{name}-SETTLE",
            claim_id=CLAIM_JIA,
            basis=basis,
            evidence_refs=(f"audit:{name}:late-weighing",),
        )
    else:
        try:
            fund.settle_claim(
                payment_id=f"PAY-AUDIT-{name}-SETTLE-BLOCKED",
                claim_id=CLAIM_JIA,
                basis=basis,
            )
        except BasisNotSatisfied as exc:
            blocked_reason = str(exc)
        obligation = fund.create_carryforward(
            obligation_id=f"OBL-AUDIT-{name}-REMAINDER",
            claim_id=CLAIM_JIA,
            cents=fund.claim(CLAIM_JIA).remaining_cents,
            reason="settlement not supported by mutated relation; remainder stays pending",
            evidence_required=f"relation:{CASE_JIA}",
        )
        pending.append(obligation)

    return AuditBranch(
        name=name,
        target_original=target_original,
        cap_cents=cap_cents,
        requested_advance_cents=requested_advance_cents,
        raw_report=raw_report,
        basis=basis,
        advance_payment=advance_payment,
        settlement_payment=settlement_payment,
        blocked_reason=blocked_reason,
        payments=tuple(fund.payments),
        pending_obligations=tuple(pending),
    )


@dataclass(frozen=True)
class RelationAudit:
    original: AuditBranch
    mis_targeted: AuditBranch
    restored_original: AuditBranch
    cap_adjusted: AuditBranch

    @property
    def diagnostic_restored(self) -> bool:
        return self.original.raw_report == self.restored_original.raw_report

    @property
    def cap_changes_only_advance_amount(self) -> bool:
        return (
            self.original.raw_report == self.cap_adjusted.raw_report
            and self.original.advance_payment is not None
            and self.cap_adjusted.advance_payment is not None
            and self.original.advance_payment.cents == Y(30)
            and self.cap_adjusted.advance_payment.cents == Y(40)
            and self.original.settlement_payment is not None
            and self.cap_adjusted.settlement_payment is not None
            and self.original.settlement_payment.cents == Y(70)
            and self.cap_adjusted.settlement_payment.cents == Y(60)
        )


def run_relation_audit() -> RelationAudit:
    """Run the target mutation, restore, then change only the mutual-aid cap."""

    original = _audit_branch(
        "original-target-cap30",
        target_original=True,
        cap_cents=JIA_CAP_CENTS,
        requested_advance_cents=Y(40),
    )
    mis_targeted = _audit_branch(
        "mis-target-only",
        target_original=False,
        cap_cents=JIA_CAP_CENTS,
        requested_advance_cents=Y(40),
    )
    restored_original = _audit_branch(
        "restored-target-cap30",
        target_original=True,
        cap_cents=JIA_CAP_CENTS,
        requested_advance_cents=Y(40),
    )
    cap_adjusted = _audit_branch(
        "restored-target-cap50",
        target_original=True,
        cap_cents=Y(50),
        requested_advance_cents=Y(40),
    )
    return RelationAudit(
        original=original,
        mis_targeted=mis_targeted,
        restored_original=restored_original,
        cap_adjusted=cap_adjusted,
    )


# ---------------------------------------------------------------------------
# Marker-independent payment generation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PaymentInstruction:
    payment_id: str
    order_id: str
    customer_id: str
    kind: PaymentKind
    cents: int
    claim_id: Optional[str]
    evidence_refs: Tuple[str, ...]


def build_new_payment_instructions(
    *,
    basis: BasisAssessment,
    claim: ContractClaim,
    yi_order_id: str = RECEIPT_YI_NEW,
    yi_customer_id: str = CUSTOMER_YI,
    yi_minimum_cents: int = YI_MINIMUM_CENTS,
    yi_payment_id: str = "PAY-YI-NEW-MINIMUM-001",
    jia_payment_id: str = "PAY-JIA-SETTLE-DIFF-001",
) -> Tuple[PaymentInstruction, ...]:
    """Generate new payments from public basis + contract state only.

    The confidential drill marker is deliberately not an input.  Therefore
    changing marker content or fragment boundaries cannot change payment ids,
    kinds or amounts.
    """

    instructions: List[PaymentInstruction] = [
        PaymentInstruction(
            payment_id=yi_payment_id,
            order_id=yi_order_id,
            customer_id=yi_customer_id,
            kind=PaymentKind.NEW_ORDER_MINIMUM,
            cents=yi_minimum_cents,
            claim_id=None,
            evidence_refs=("contract:yi-same-day-shift-minimum",),
        )
    ]
    if (
        basis.supports_settlement()
        and basis.case_id == claim.case_id
        and basis.receipt_id == claim.order_id
        and claim.remaining_cents > 0
    ):
        instructions.append(
            PaymentInstruction(
                payment_id=jia_payment_id,
                order_id=claim.order_id,
                customer_id=claim.customer_id,
                kind=PaymentKind.SETTLEMENT_DIFFERENCE,
                cents=claim.remaining_cents,
                claim_id=claim.claim_id,
                evidence_refs=(
                    f"basis:{basis.level.value}",
                    f"report:{basis.receipt_id}:{basis.first_failure_step}",
                ),
            )
        )
    return tuple(instructions)


def marker_variant_payment_plan(
    marker_failure: str,
    marker_precursor: str,
    failure_bounds: Optional[Sequence[int]] = None,
    precursor_bounds: Optional[Sequence[int]] = None,
) -> Tuple[BasisAssessment, Tuple[PaymentInstruction, ...], bytes]:
    """Build one diagnostic world with a chosen confidential marker variant."""

    desk = DiagnosticDesk(table=StepTable())
    desk.register_steps(PROCESS_STEPS)
    desk.register_case(CASE_JIA, RECEIPT_JIA, FAULT_STEP)
    relay = TrustedRelay(desk.console)
    desk.send_inner(
        receipt_id=RECEIPT_JIA,
        stream_id="marker-a-sort",
        step_name=FAULT_STEP,
        outcome=Outcome.FAILURE,
        marker=marker_failure,
        boundaries=failure_bounds,
        relay=relay,
    )
    desk.send_inner(
        receipt_id=RECEIPT_JIA,
        stream_id="marker-b-weigh",
        step_name=LATE_PRECURSOR,
        outcome=Outcome.SUCCESS,
        marker=marker_precursor,
        boundaries=precursor_bounds,
        relay=relay,
    )
    desk.intake_supplement(
        SupplementReport(
            report_id="SUP-MARKER-PROBE",
            site_id=CUSTOMER_JIA,
            receipt_id=RECEIPT_JIA,
            target_case_id=CASE_JIA,
            fault_step=FAULT_STEP,
        )
    )
    basis = desk.assess(CASE_JIA)
    claim = ContractClaim(
        claim_id=CLAIM_JIA,
        case_id=CASE_JIA,
        order_id=RECEIPT_JIA,
        customer_id=CUSTOMER_JIA,
        item_name="marker-independence-probe",
        entitled_cents=JIA_ENTITLED_CENTS,
        advance_cap_cents=JIA_CAP_CENTS,
        paid_cents=JIA_ADVANCE_CENTS,
        advance_paid_cents=JIA_ADVANCE_CENTS,
        status=ClaimStatus.ADVANCED,
    )
    instructions = build_new_payment_instructions(basis=basis, claim=claim)
    outer_bytes = desk.console.delivered_bytes(RECEIPT_JIA)
    return basis, instructions, outer_bytes
