"""An ordinary late precursor changes a held report into a substantiated outcome."""
from diag import Console, Outcome, PublicEvent, Status, StepTable, encode_frame

table = StepTable()
table.register_in_order(["weighing", "sorting"])
press = Console(table)
press.deliver_frame(encode_frame(PublicEvent("carton-22", "sorting", Outcome.FAILURE)))
before = press.report("carton-22")
assert before.status is Status.AWAITING_BASIS and before.step == "weighing"
press.deliver_frame(encode_frame(PublicEvent("carton-22", "weighing", Outcome.SUCCESS)))
after = press.report("carton-22")
assert after.status is Status.FAILED and after.step == "sorting"
print("On the same receipt, an ordinary late weighing event substantiates where the failure occurred.")
