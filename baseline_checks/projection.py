"""The ordinary public diagnostic only depends on its permitted fields."""
from diag import Console, Outcome, Status, StepTable, TrustedRelay, encode_internal, interleave_as_pipe, split_internal

def project(marker, offsets):
    table = StepTable()
    table.register("sorting")
    console = Console(table)
    input_message = encode_internal("shipment-a", "one", "sorting", Outcome.FAILURE, marker=marker)
    fragments = split_internal(input_message, "one", boundaries=offsets)
    TrustedRelay(console).push_pipe(interleave_as_pipe([fragments]))
    report = console.report("shipment-a")
    assert report.status is Status.FAILED and report.step == "sorting"
    return console.delivered_bytes("shipment-a"), console.delivered_frame_lengths("shipment-a"), report

assert project("internal demonstration one", [5, 9]) == project("a second internal practice description", [8, 19])
print("The same isolated public failure keeps its bytes and state with different local markers.")
