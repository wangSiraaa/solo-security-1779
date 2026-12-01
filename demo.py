#!/usr/bin/env python3
"""Runnable narrative demo for the signed segmented duty tape.

Run with:  python3 demo.py
The demo uses only the standard library and the public test sealer key.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from duty_tape.protocol import (
    artifact_records,
    build_artifact,
    dependency_pin,
    seal_artifact,
    write_tape,
)
from duty_tape.query import QueryEndpoint
from duty_tape.receiver import RecoveryTerminal
from duty_tape.sealer import TestSealer, new_revocation
from duty_tape.bulletin import (
    BulletinDesk,
    RoundPlan,
    RoundingConflict,
    build_census,
    round_matrix,
    worksheet_rows,
)

ROOT = Path(__file__).resolve().parent
EXAMPLES = ROOT / "examples"
SEALER = TestSealer()
NOW = "2026-11-27T08:00:00+00:00"


def make_terminal(path: Path) -> RecoveryTerminal:
    return RecoveryTerminal(path, sealer=SEALER, clock=lambda: NOW)


def read_example(generation_dir: str, name: str) -> str:
    return (EXAMPLES / generation_dir / name).read_text(encoding="utf-8")


def batch(generation: str, batch_id: str):
    gen = {"old": (1, 1, 1), "new": (3, 2, 7)}[generation]
    subdir = generation
    contacts = build_artifact(
        batch=batch_id,
        kind="contacts",
        generation=gen[0],
        body=read_example(subdir, "contacts.csv"),
        issued_at=NOW,
    )
    lockers = build_artifact(
        batch=batch_id,
        kind="lockers",
        generation=gen[1],
        body=read_example(subdir, "lockers.csv"),
        issued_at=NOW,
    )
    duty = build_artifact(
        batch=batch_id,
        kind="duty",
        generation=gen[2],
        body=read_example(subdir, "duty.csv"),
        issued_at=NOW,
        dependencies=[dependency_pin(lockers)],
    )
    for art in (contacts, lockers, duty):
        seal_artifact(art, SEALER)
    return contacts, lockers, duty


def feed_artifacts(root: Path, artifacts) -> None:
    for art in artifacts:
        blob = "".join(
            json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
            for record in artifact_records(art)
        ).encode("utf-8")
        result = make_terminal(root).feed_bytes(blob)
        if result["rejected"]:
            raise RuntimeError(result["rejected"])


def print_header(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def main() -> None:
    demo_root = Path(tempfile.mkdtemp(prefix="duty-tape-demo-"))
    state = demo_root / "terminal"
    print(f"demo state: {demo_root}")

    old = batch("old", "B-2026-11-20")
    new = batch("new", "B-2026-11-27")

    print_header("1. An older correct volume is already serving")
    feed_artifacts(state, old)
    q = QueryEndpoint(state)
    print("Lin Zhao old assignment:", json.dumps(q.person("Lin Zhao", "2026-11-27"), ensure_ascii=False))

    print_header("2. New tape tail fails after the independently sealed contacts table")
    contacts, lockers, duty = new
    contact_blob = "".join(
        json.dumps(r) + "\n" for r in artifact_records(contacts)
    ).encode()
    make_terminal(state).feed_bytes(contact_blob)

    # A little unverified locker prefix arrives before the read error.
    locker_prefix = artifact_records(lockers)[:2]
    prefix_blob = ("\n".join(json.dumps(r) for r in locker_prefix) + "\n").encode()
    make_terminal(state).feed_bytes(prefix_blob)
    make_terminal(state).tail_failed("simulated CRC failure at tape tail")
    make_terminal(state).clear_temporary_area()

    q = QueryEndpoint(state)
    print("Safe early rescue — abbreviation only:")
    print("  Zhou Ning =>", q.abbreviation("Zhou Ning")["abbreviation"])
    print("Old consistent duty pair still serves:")
    lin = q.person("Lin Zhao", "2026-11-27")
    print("  Lin Zhao =>", lin["abbreviation"], lin["locker_number"])
    status = make_terminal(state).status()
    print("Active generations:", {k: v["generation"] for k, v in status["active"].items()})

    print_header("3. Correct full tape is recovered and terminal can switch")
    tape_path = demo_root / "correct-volume.jsonl"
    write_tape(tape_path, [contacts, lockers, duty])
    result = make_terminal(state).feed_file(tape_path)
    assert not result["rejected"]
    chen = QueryEndpoint(state).person("Chen An", "2026-11-27")
    print("Chen An =>", chen["abbreviation"], chen["locker_number"])

    print_header("4. Another desk copies contacts; later revocation cannot erase that fact")
    copied = make_terminal(state).export_active("contacts", demo_root / "desk-2-copy")
    print("Copied to:", copied["destination"])
    rev = new_revocation(
        SEALER,
        artifact_digest=contacts["digest"],
        reason="demonstration revocation",
        issued_at=NOW,
    )
    make_terminal(state).revoke(rev)
    copy_still_exists = Path(copied["destination"]).exists()
    history = make_terminal(state).history({"table_copied", "revocation_received"})
    chain = make_terminal(state).verify_history()
    print("Copied file still exists outside local catalog:", copy_still_exists)
    print("Copy/revocation audit events:", len(history), "hash chain:", chain["valid"])

    print_header("5. Old-generation locker pin blocks the same verified new duty table")
    locked_state = demo_root / "locked-terminal"
    feed_artifacts(locked_state, old)
    old_locker_digest = old[1]["digest"]
    make_terminal(locked_state).pin_kind("lockers", old_locker_digest)
    feed_artifacts(locked_state, new)
    term = make_terminal(locked_state)
    new_duty_readiness = term.readiness_for(duty)
    print("New duty verified:", duty["artifact_id"])
    print("Ready to claim new locker numbers?", new_duty_readiness["ready"])
    print("Reason:", "; ".join(new_duty_readiness["reasons"]))
    print(
        "Query still on old generation:",
        QueryEndpoint(locked_state).person("Lin Zhao", "2026-11-27")["locker_number"],
    )

    print_header("6. Cross-batch same-name locker segment cannot satisfy this duty pin")
    mixed_state = demo_root / "mixed-batch"
    b_batch = batch("new", "B-OTHER-BATCH")
    b_lockers = b_batch[1]
    a_contacts, a_lockers, a_duty = new
    feed_artifacts(mixed_state, [b_lockers, a_contacts, a_duty])
    readiness = make_terminal(mixed_state).readiness_for(a_duty)
    print("A-duty ready with B locker segment?", readiness["ready"])
    feed_artifacts(mixed_state, [a_lockers])
    p2 = QueryEndpoint(mixed_state).person("p2", "2026-11-27")
    print("After exact A locker arrives, p2 =>", p2["locker_number"])

    demo_bulletin(demo_root, state)

    print("\nAll demo assertions/queries completed. Run `python3 -m unittest discover -s tests -v`.")


def demo_bulletin(demo_root: Path, state: Path) -> None:
    """Volunteer bulletin beside the duty lookup: consent + controlled rounding."""
    print_header("7. Volunteer bulletin: consented cells, controlled rounding, signed page")

    # Consented cells: day/A=3, day/B=1, night/A=1, night/B=3.  p9 declined
    # publication and is silently excluded.
    duty_csv = "date,shift,person_id,locker_id,is_primary\n" + "".join(
        f"2026-12-01,{shift},{pid},{lid},1\n"
        for pid, shift, lid in [
            ("p1", "day", "L1"),
            ("p3", "day", "L1"),
            ("p4", "day", "L1"),
            ("p2", "day", "L2"),
            ("p5", "night", "L1"),
            ("p6", "night", "L2"),
            ("p7", "night", "L2"),
            ("p8", "night", "L2"),
            ("p9", "night", "L2"),
        ]
    )
    contacts_csv = "person_id,name,abbr\n" + "".join(
        f"p{i},Volunteer {i},V{i}\n" for i in range(1, 10)
    )
    lockers_csv = "locker_id,locker_number\nL1,A\nL2,B\n"
    consent_csv = "person_id,consent\n" + "".join(
        f"p{i},{'no' if i == 9 else 'yes'}\n" for i in range(1, 10)
    )

    census = build_census(
        duty_csv=duty_csv,
        lockers_csv=lockers_csv,
        contacts_csv=contacts_csv,
        consent_csv=consent_csv,
        batch="B-2026-12",
    )
    print("Consented cells (p8 declined and is excluded):", dict(census.counts))
    print("Excluded:", [e["person_id"] for e in census.excluded])

    plan = RoundPlan.from_dict(
        {
            "base": 4,
            "rows": ["day", "night"],
            "columns": ["A", "B"],
            "row_targets": [4, 4],
            "column_targets": [4, 4],
            "max_error": 4,
            "min_cells": [{"row": "day", "column": "A", "min": 4}],
            "signatures": ["editor-in-chief"],
        }
    )
    worksheet = worksheet_rows(census, plan, internal=True)
    sample = worksheet[0]
    print(
        f"Internal worksheet (day/A): count {sample['count']}, "
        f"down {sample['down']}, up {sample['up']}  (never published)"
    )

    desk = BulletinDesk(state, sealer=SEALER, clock=lambda: NOW)
    outcome = desk.publish(census, plan)
    edition = desk.latest()
    print("Signed edition:", outcome["edition"], "table:", edition["values"])
    print("Page verifies:", desk.verify_page()["valid"])
    print("Public page hides exact heads/errors:",
          "true_counts" not in edition and "cell_errors" not in edition)

    # A consented re-grouping that flips the table cannot keep the agreed pin:
    # moving p1,p3 to zone B and p6,p7 to zone A yields 1,3 / 3,1.
    swapped_csv = (
        duty_csv.replace("day,p1,L1", "day,p1,L2")
        .replace("day,p3,L1", "day,p3,L2")
        .replace("night,p6,L2", "night,p6,L1")
        .replace("night,p7,L2", "night,p7,L1")
    )
    swapped = build_census(
        duty_csv=swapped_csv,
        lockers_csv=lockers_csv,
        contacts_csv=contacts_csv,
        consent_csv=consent_csv,
        batch="B-2026-12",
    )
    try:
        round_matrix(swapped, plan)
    except RoundingConflict as conflict:
        print("Swapped roster -> conflict; least error under the fixed pin:",
              conflict.detail["min_error_under_margins"],
              "vs without:", conflict.detail["min_error_without_fixed"])

    answer = desk.resolve_appeal("p1", authorized=True)
    print("Authorised appeal:", answer["explanation"])

    original = desk.edition(1)["record_digest"]
    desk.addendum(1, note="late signed clarification", signed_by="editor-late")
    print("Addendum appended; edition 1 digest unchanged:",
          desk.edition(1)["record_digest"] == original)


if __name__ == "__main__":
    main()
