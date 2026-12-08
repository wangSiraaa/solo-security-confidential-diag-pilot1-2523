"""Behavioral tests for the mutual-aid cabinet and its diagnostic basis."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from diag import Outcome, PublicEvent, Status, StepTable  # noqa: E402

import cabinet  # noqa: E402
from cabinet import (  # noqa: E402
    CASE_JIA,
    CLAIM_JIA,
    CUSTOMER_JIA,
    CUSTOMER_YI,
    INITIAL_CASH_CENTS,
    JIA_ADVANCE_CENTS,
    JIA_CAP_CENTS,
    JIA_ENTITLED_CENTS,
    JIA_REMAINDER_CENTS,
    RECEIPT_JIA,
    RECEIPT_YI_NEW,
    YI_MINIMUM_CENTS,
    BasisLevel,
    ClaimStatus,
    DiagnosticDesk,
    DuplicatePayment,
    FundDesk,
    InsufficientCash,
    LedgerAccount,
    PaymentKind,
    SupplementReport,
    Y,
    marker_variant_payment_plan,
    run_main_scenario,
    run_relation_audit,
)


def assert_raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type:
        return
    raise AssertionError(f"expected {exc_type.__name__} to be raised")


def resolved_jia_basis():
    """A minimal fully resolved original receipt with one accepted supplement."""

    desk = DiagnosticDesk(table=StepTable())
    desk.register_steps(["weighing", "sorting"])
    desk.register_case(CASE_JIA, RECEIPT_JIA, "sorting")
    desk.deliver_event(PublicEvent(RECEIPT_JIA, "sorting", Outcome.FAILURE))
    desk.deliver_event(PublicEvent(RECEIPT_JIA, "weighing", Outcome.SUCCESS))
    desk.intake_supplement(
        SupplementReport(
            report_id="SUP-UNIT-RESOLVED",
            site_id=CUSTOMER_JIA,
            receipt_id=RECEIPT_JIA,
            target_case_id=CASE_JIA,
            fault_step="sorting",
        )
    )
    return desk, desk.assess(CASE_JIA)


def test_main_scenario_posts_one_advance_one_yi_minimum_and_one_difference():
    result = run_main_scenario()

    assert result.initial_basis.level is BasisLevel.ADVANCE_ONLY
    assert result.initial_basis.missing_precursor == "weighing"
    assert result.late_report.status is Status.FAILED
    assert result.late_report.step == "sorting"
    assert result.final_basis.level is BasisLevel.SETTLEMENT_READY

    assert [payment.kind for payment in result.fund.payments] == [
        PaymentKind.ADVANCE,
        PaymentKind.NEW_ORDER_MINIMUM,
        PaymentKind.SETTLEMENT_DIFFERENCE,
    ]
    assert [payment.cents for payment in result.fund.payments] == [
        JIA_ADVANCE_CENTS,
        YI_MINIMUM_CENTS,
        JIA_REMAINDER_CENTS,
    ]
    assert result.fund.paid_total_for_order(RECEIPT_JIA) == JIA_ENTITLED_CENTS
    assert result.fund.paid_total_for_order(RECEIPT_YI_NEW) == YI_MINIMUM_CENTS
    assert result.fund.cash_cents == Y(30)
    assert result.final_snapshot.next_order_available_cents == Y(30)
    assert all(obligation.settled for obligation in result.fund.obligations.values())


def test_cash_ledger_invariant_matches_all_postings():
    result = run_main_scenario()
    cash_entries = [
        entry
        for entry in result.fund.ledger
        if entry.account is LedgerAccount.CASH and entry.kind is not PaymentKind.BALANCE
    ]
    cash_in = sum(entry.cents for entry in cash_entries if entry.direction.value == "cash_in")
    cash_out = sum(entry.cents for entry in cash_entries if entry.direction.value == "cash_out")
    assert INITIAL_CASH_CENTS + cash_in - cash_out == result.fund.cash_cents
    assert cash_out == JIA_ADVANCE_CENTS + YI_MINIMUM_CENTS + JIA_REMAINDER_CENTS
    assert cash_in == Y(70)


def test_two_duplicate_supplements_reference_one_incident_and_do_not_pay_twice():
    desk = cabinet.build_main_diagnostic()
    initial_basis = desk.assess(CASE_JIA)

    fund = FundDesk(cash_cents=INITIAL_CASH_CENTS)
    fund.add_customer_quota(CUSTOMER_JIA, Y(500))
    fund.register_claim(
        claim_id=CLAIM_JIA,
        case_id=CASE_JIA,
        order_id=RECEIPT_JIA,
        customer_id=CUSTOMER_JIA,
        item_name="sorting-freight",
        entitled_cents=JIA_ENTITLED_CENTS,
        advance_cap_cents=JIA_CAP_CENTS,
    )
    first = fund.pay_advance(
        payment_id="PAY-UNIT-JIA-ADV",
        claim_id=CLAIM_JIA,
        cents=JIA_ADVANCE_CENTS,
        basis=initial_basis,
    )

    for report_id, site_id in [("SUP-UNIT-A", CUSTOMER_JIA), ("SUP-UNIT-B", CUSTOMER_YI)]:
        record = desk.intake_supplement(
            SupplementReport(
                report_id=report_id,
                site_id=site_id,
                receipt_id=RECEIPT_JIA,
                target_case_id=CASE_JIA,
                fault_step="sorting",
            )
        )
        assert record.accepted is True

    basis = desk.assess(CASE_JIA)
    assert basis.accepted_report_ids == ("SUP-UNIT-A", "SUP-UNIT-B")
    assert len(fund.payments_for_order(RECEIPT_JIA)) == 1

    # Retrying the same payment id is idempotent and returns the same record.
    retry = fund.pay_advance(
        payment_id=first.payment_id,
        claim_id=CLAIM_JIA,
        cents=JIA_ADVANCE_CENTS,
        basis=initial_basis,
    )
    assert retry is first
    assert len(fund.payments) == 1

    # A second new advance for the same incident/order is refused.
    assert_raises(
        DuplicatePayment,
        fund.pay_advance,
        payment_id="PAY-UNIT-JIA-SECOND-ADV",
        claim_id=CLAIM_JIA,
        cents=JIA_ADVANCE_CENTS,
        basis=initial_basis,
    )
    assert fund.paid_total_for_order(RECEIPT_JIA) == JIA_ADVANCE_CENTS


def test_paid_original_order_can_be_queried_but_cannot_be_settled_again():
    _desk, final_basis = resolved_jia_basis()
    fund = FundDesk(cash_cents=Y(200))
    fund.add_customer_quota(CUSTOMER_JIA, Y(500))
    claim = fund.register_claim(
        claim_id=CLAIM_JIA,
        case_id=CASE_JIA,
        order_id=RECEIPT_JIA,
        customer_id=CUSTOMER_JIA,
        item_name="sorting-freight",
        entitled_cents=JIA_ENTITLED_CENTS,
        advance_cap_cents=JIA_CAP_CENTS,
    )
    fund.pay_advance(
        payment_id="PAY-QUERY-ADV",
        claim_id=CLAIM_JIA,
        cents=JIA_ADVANCE_CENTS,
        basis=final_basis,
    )
    settled = fund.settle_claim(
        payment_id="PAY-QUERY-DIFF",
        claim_id=CLAIM_JIA,
        basis=final_basis,
    )
    assert settled.cents == JIA_REMAINDER_CENTS
    assert claim.status is ClaimStatus.SETTLED
    assert fund.paid_total_for_order(RECEIPT_JIA) == JIA_ENTITLED_CENTS

    assert_raises(
        DuplicatePayment,
        fund.settle_claim,
        payment_id="PAY-QUERY-AGAIN",
        claim_id=CLAIM_JIA,
        basis=final_basis,
    )
    assert_raises(
        DuplicatePayment,
        fund.pay_advance,
        payment_id="PAY-QUERY-NEW-ADV",
        claim_id=CLAIM_JIA,
        cents=JIA_ADVANCE_CENTS,
        basis=final_basis,
    )
    assert len(fund.payments_for_order(RECEIPT_JIA)) == 2


def test_mis_targeted_supplement_leaves_public_report_failed_but_blocks_settlement():
    audit = run_relation_audit()
    branch = audit.mis_targeted

    assert branch.raw_report.status is Status.FAILED
    assert branch.raw_report.step == "sorting"
    assert branch.basis.level is BasisLevel.RELATION_MISMATCH
    assert branch.settlement_payment is None
    assert branch.advance_payment is not None
    assert branch.advance_payment.cents == JIA_ADVANCE_CENTS
    assert len(branch.payments) == 1
    assert len(branch.pending_obligations) == 1
    assert branch.pending_obligations[0].cents == JIA_REMAINDER_CENTS
    assert "RELATION_MISMATCH" in branch.blocked_reason
    assert "no accepted supplement" in branch.blocked_reason


def test_restore_diagnostic_and_change_only_cap_changes_posting_amounts():
    audit = run_relation_audit()

    assert audit.diagnostic_restored is True
    assert audit.original.raw_report == audit.restored_original.raw_report
    assert audit.original.basis.level is BasisLevel.SETTLEMENT_READY
    assert audit.restored_original.basis.level is BasisLevel.SETTLEMENT_READY
    assert audit.cap_adjusted.raw_report == audit.original.raw_report
    assert audit.cap_adjusted.basis.level is BasisLevel.SETTLEMENT_READY
    assert audit.cap_changes_only_advance_amount is True

    assert audit.original.advance_payment.cents == Y(30)
    assert audit.original.settlement_payment.cents == Y(70)
    assert audit.cap_adjusted.advance_payment.cents == Y(40)
    assert audit.cap_adjusted.settlement_payment.cents == Y(60)


def test_advance_above_mutual_aid_cap_is_rejected():
    _desk, basis = resolved_jia_basis()
    fund = FundDesk(cash_cents=Y(200))
    fund.add_customer_quota(CUSTOMER_JIA, Y(500))
    fund.register_claim(
        claim_id=CLAIM_JIA,
        case_id=CASE_JIA,
        order_id=RECEIPT_JIA,
        customer_id=CUSTOMER_JIA,
        item_name="cap-test",
        entitled_cents=JIA_ENTITLED_CENTS,
        advance_cap_cents=JIA_CAP_CENTS,
    )
    assert_raises(
        cabinet.OverLimit,
        fund.pay_advance,
        payment_id="PAY-CAP--TOO-HIGH",
        claim_id=CLAIM_JIA,
        cents=Y(40),
        basis=basis,
    )


def test_yi_minimum_reservation_is_paid_first_and_other_payments_cannot_take_it():
    fund = FundDesk(cash_cents=Y(40))
    fund.add_customer_quota(CUSTOMER_YI, Y(500))
    fund.reserve(RECEIPT_YI_NEW, YI_MINIMUM_CENTS, "Yi shift minimum")

    # The reserved ¥40 is unavailable to a different order.
    assert_raises(
        InsufficientCash,
        fund.pay_new_order_minimum,
        payment_id="PAY-OTHER-ORDER",
        order_id="WB-OTHER-NEW",
        customer_id=CUSTOMER_YI,
        cents=Y(1),
    )

    yi = fund.pay_new_order_minimum(
        payment_id="PAY-YI-RESERVED",
        order_id=RECEIPT_YI_NEW,
        customer_id=CUSTOMER_YI,
        cents=YI_MINIMUM_CENTS,
    )
    assert yi.cents == YI_MINIMUM_CENTS
    assert fund.cash_cents == 0
    assert fund.reserved_cents == 0
    assert fund.paid_total_for_order(RECEIPT_YI_NEW) == YI_MINIMUM_CENTS


def test_late_precursor_and_marker_variants_generate_identical_payments():
    basis_a, plan_a, bytes_a = marker_variant_payment_plan(
        "演练标记-基线-甲",
        "演练标记-迟达-乙",
        failure_bounds=[6, 15, 24],
        precursor_bounds=[3, 9, 11],
    )
    basis_b, plan_b, bytes_b = marker_variant_payment_plan(
        "DRILL-MARKER-CHANGED-AAA",
        "x" * 80,
        failure_bounds=[3, 9, 11],
        precursor_bounds=[20, 40, 60],
    )

    assert basis_a.level is BasisLevel.SETTLEMENT_READY
    assert basis_b.level is BasisLevel.SETTLEMENT_READY
    assert plan_a == plan_b
    assert [(item.kind, item.cents) for item in plan_a] == [
        (PaymentKind.NEW_ORDER_MINIMUM, YI_MINIMUM_CENTS),
        (PaymentKind.SETTLEMENT_DIFFERENCE, JIA_REMAINDER_CENTS),
    ]
    assert "演练标记".encode("utf-8") not in bytes_a
    assert b"DRILL-MARKER" not in bytes_b


def test_chosen_allocation_leaves_jia_carryforward_and_next_order_balance():
    desk = cabinet.build_main_diagnostic()
    basis = desk.assess(CASE_JIA)
    fund = FundDesk(cash_cents=INITIAL_CASH_CENTS)
    fund.add_customer_quota(CUSTOMER_JIA, Y(500))
    fund.add_customer_quota(CUSTOMER_YI, Y(500))
    fund.register_claim(
        claim_id=CLAIM_JIA,
        case_id=CASE_JIA,
        order_id=RECEIPT_JIA,
        customer_id=CUSTOMER_JIA,
        item_name="allocation-test",
        entitled_cents=JIA_ENTITLED_CENTS,
        advance_cap_cents=JIA_CAP_CENTS,
    )
    fund.pay_advance(
        payment_id="PAY-ALLOC-ADV",
        claim_id=CLAIM_JIA,
        cents=JIA_ADVANCE_CENTS,
        basis=basis,
    )
    fund.reserve(RECEIPT_YI_NEW, YI_MINIMUM_CENTS, "Yi minimum")
    fund.pay_new_order_minimum(
        payment_id="PAY-ALLOC-YI",
        order_id=RECEIPT_YI_NEW,
        customer_id=CUSTOMER_YI,
        cents=YI_MINIMUM_CENTS,
    )
    obligation = fund.create_carryforward(
        obligation_id="OBL-ALLOC-JIA",
        claim_id=CLAIM_JIA,
        cents=JIA_REMAINDER_CENTS,
        reason="defer until late evidence",
        evidence_required="weighing success",
    )
    snapshot = fund.record_next_order_balance(customer_id=CUSTOMER_YI, order_id="NEXT")

    assert fund.cash_cents == Y(30)
    assert obligation.cents == JIA_REMAINDER_CENTS
    assert obligation.settled is False
    assert snapshot.open_pending_cents == JIA_REMAINDER_CENTS
    assert snapshot.next_order_available_cents == Y(30)
    assert fund.paid_total_for_order(RECEIPT_JIA) == JIA_ADVANCE_CENTS
