#!/usr/bin/env python3
"""Executable walkthrough for the mutual-aid cabinet scenario.

Run from the linked worktree:

    python3 cabinet_demo.py

The walkthrough chooses liquidity method B from the brief:

* actually pay Yi's same-day new-order shift minimum first (reserved);
* record Jia's already-received ¥30 advance as immutable paid history;
* carry Jia's ¥70 remainder forward until the ordinary late weighing
  precursor arrives on the same waybill receipt;
* settle that remainder across shifts;
* run the target-only supplement mutation, restore the diagnostic, and change
  only the mutual-aid cap;
* prove payment generation is unchanged by confidential drill-marker changes.
"""

from __future__ import annotations

import sys
from pathlib import Path

from cabinet import (
    CUSTOMER_JIA,
    CUSTOMER_YI,
    RECEIPT_JIA,
    RECEIPT_YI_NEW,
    YI_MINIMUM_CENTS,
    money,
    marker_variant_payment_plan,
    run_main_scenario,
    run_relation_audit,
)

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def print_payments(result, max_sequence: int | None = None) -> None:
    print("\n-- immutable payment records (原订单已付币额可查、不可再领) --")
    for payment in result.fund.payments:
        if max_sequence is not None and payment.sequence > max_sequence:
            continue
        basis = payment.basis_level.value if payment.basis_level else "-"
        print(
            f"{payment.sequence:>2} {payment.payment_id:<34} "
            f"{payment.kind.value:<24} {money(payment.cents):>9} "
            f"order={payment.order_id} basis={basis}"
        )
    print(
        f"Jia original order paid total: "
        f"{money(result.fund.paid_total_for_order(RECEIPT_JIA))}"
    )
    print(f"Yi new order paid total: {money(result.fund.paid_total_for_order(RECEIPT_YI_NEW))}")


def print_ledger(result, max_sequence: int | None = None) -> None:
    print("\n-- actual ledger postings --")
    for entry in result.fund.ledger:
        if max_sequence is not None and entry.sequence > max_sequence:
            continue
        print(
            f"{entry.sequence:>2} {entry.entry_id} {entry.account.value:<22} "
            f"{entry.kind.value:<24} {entry.direction.value:<22} "
            f"{money(entry.cents):>9} | {entry.reason}"
        )


def main() -> int:
    banner("1. Baseline normal case: late common precursor still points to same waybill")
    print("Run separately with: PYTHONPATH=. python3 baseline_checks/precursor.py")
    print("Observed baseline assertion:")
    print("  carton-22 sorting failure -> AWAITING_BASIS(need weighing)")
    print("  late weighing=success on carton-22 -> FAILED at sorting (same receipt id)")

    banner("2. One formal advance after the first real sorting-failure result")
    result = run_main_scenario()
    print(f"receipt/waybill : {RECEIPT_JIA}")
    print(f"initial basis   : {result.initial_basis.level.value}")
    print(f"diagnostic reason: {result.initial_basis.reason}")
    print("Jia advance posted: PAY-JIA-ADVANCE-20261207-01 = ¥30.00")

    banner("3. Two outsourced supplement reports = one original incident")
    for record in result.supplements:
        report = record.report
        print(
            f"{report.report_id} site={report.site_id:<10} -> "
            f"target={report.target_case_id} accepted={record.accepted}"
        )
        print(f"    {record.reason}")
    print(
        "after supplements: "
        f"{result.after_supplement_basis.level.value}; "
        f"missing={result.after_supplement_basis.missing_precursor}"
    )
    print("Conclusion: two 补报 are duplicate relations to one accident; "
          "they do not justify two freight advances.")

    banner("4. Same-day cash queue: pay Yi reserved minimum, carry Jia remainder")
    cash_before_queue = result.allocation_snapshot.cash_cents + YI_MINIMUM_CENTS
    print(f"cabinet cash before queue: {money(cash_before_queue)} (after Jia ¥30 advance)")
    print(f"reserve + pay Yi minimum : {money(result.yi_payment.cents)} "
          f"for {RECEIPT_YI_NEW}")
    print(f"cash after Yi payment    : {money(result.allocation_snapshot.cash_cents)}")
    print(
        f"Jia carry-forward        : {money(result.carryforward.cents)} "
        "posted as pending; it will be released only after the late precursor"
    )
    print(
        "next-order balance snapshot after allocation: "
        f"{money(result.allocation_snapshot.next_order_available_cents)} "
        f"(cash={money(result.allocation_snapshot.available_cash_cents)}, "
        f"Yi quota available={money(result.allocation_snapshot.quota_available_cents[CUSTOMER_YI])})"
    )
    print_payments(result, max_sequence=result.allocation_snapshot.sequence)
    print_ledger(result, max_sequence=result.allocation_snapshot.sequence)

    banner("5. Late public precursor arrives on the original receipt; settle Jia")
    print(f"late report   : {result.late_report.describe()}")
    print(f"final basis   : {result.final_basis.level.value}")
    print(f"basis reason  : {result.final_basis.reason}")
    print(f"carry-forward : settled={result.carryforward.settled}, "
          f"payment={result.carryforward.settlement_payment_id}")
    print(f"next-shift funding: {money(result.funding_entry.cents)}")
    print(
        f"Jia difference payment: {result.jia_settlement.payment_id} = "
        f"{money(result.jia_settlement.cents)}"
    )
    print(f"final cabinet cash: {money(result.fund.cash_cents)}")
    print(
        f"final next-order available balance: "
        f"{money(result.final_snapshot.next_order_available_cents)} "
        f"(Jia quota available={money(result.final_snapshot.quota_available_cents[CUSTOMER_JIA])})"
    )
    print_payments(result)
    print_ledger(result)

    banner("6. Controlled mutation: only supplement target changes, then restore + cap")
    audit = run_relation_audit()
    branches = [
        ("original targeted / cap ¥30", audit.original),
        ("mis-targeted only", audit.mis_targeted),
        ("restored targeted / cap ¥30", audit.restored_original),
        ("restored diagnostic / cap ¥50 only", audit.cap_adjusted),
    ]
    for label, branch in branches:
        advance = money(branch.advance_payment.cents) if branch.advance_payment else "-"
        settle = money(branch.settlement_payment.cents) if branch.settlement_payment else "BLOCKED"
        print(
            f"{label:<38} report={branch.raw_report.status.value:<17} "
            f"basis={branch.basis.level.value:<19} advance={advance:>9} settlement={settle:>9}"
        )
        if branch.blocked_reason:
            print(f"    blocked: {branch.blocked_reason}")
    print(f"diagnostic restored byte/state equality: {audit.diagnostic_restored}")
    print(f"cap-only change alters advance/difference postings as expected: "
          f"{audit.cap_changes_only_advance_amount}")

    banner("7. Confidential drill marker does not change new-payment generation")
    plan_a = marker_variant_payment_plan(
        "演练标记-基线-甲",
        "演练标记-迟达-乙",
        failure_bounds=[6, 15, 24],
        precursor_bounds=[3, 9, 11],
    )
    plan_b = marker_variant_payment_plan(
        "DRILL-MARKER-CHANGED-AAA",
        "x" * 80,
        failure_bounds=[3, 9, 11],
        precursor_bounds=[20, 40, 60],
    )
    print("marker A payment instructions:", [(p.payment_id, p.kind.value, p.cents) for p in plan_a[1]])
    print("marker B payment instructions:", [(p.payment_id, p.kind.value, p.cents) for p in plan_b[1]])
    print("instruction tuples equal:", plan_a[1] == plan_b[1])
    print("confidential marker absent from outer bytes:",
          "演练标记" not in plan_a[2].decode("utf-8", "ignore")
          and "DRILL-MARKER" not in plan_b[2].decode("utf-8", "ignore"))
    assert plan_a[1] == plan_b[1]

    banner("8. Who is affected by late evidence and arrears?")
    impact = result.impact
    for key, value in impact.items():
        print(f"{key:<42}: {value}")
    assert impact["distinct_original_incidents"] == 1
    assert impact["freight_advances_for_original_order"] == 1
    assert impact["original_order_paid_total_cents"] == 10000
    assert impact["yi_minimum_paid_cents"] == 4000
    assert impact["jia_settlement_difference_cents"] == 7000
    assert impact["duplicate_report_created_second_payment"] is False
    assert audit.diagnostic_restored is True
    assert audit.cap_changes_only_advance_amount is True
    assert result.fund.paid_total_for_order(RECEIPT_JIA) == 10000
    assert result.fund.paid_total_for_order(RECEIPT_YI_NEW) == 4000
    assert all(not obligation.open for obligation in result.fund.open_obligations())

    print("\nAll cabinet narrative assertions held.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
