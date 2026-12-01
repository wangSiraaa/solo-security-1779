from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from duty_tape.bulletin import (
    BulletinDesk,
    BulletinError,
    Census,
    InternalOnly,
    RoundPlan,
    RoundingConflict,
    build_census,
    census_from_terminal,
    round_matrix,
    worksheet_rows,
)
from duty_tape.protocol import (
    build_artifact,
    dependency_pin,
    seal_artifact,
    write_tape,
)
from duty_tape.receiver import RecoveryTerminal
from duty_tape.sealer import TestSealer


NOW = "2026-12-01T08:00:00+00:00"

CONTACTS = """person_id,name,abbr
p1,Alpha,AA
p2,Bravo,BB
p3,Charlie,CC
p4,Delta,DD
"""

# p1 works day then night (primary day, zone A); p2 primary night, zone B;
# p3 primary day, zone A; p4 primary night, zone B.  Day/A=2, Night/B=2.
DUTY_TWO = """date,shift,person_id,locker_id,is_primary
2026-12-01,day,p1,L1,1
2026-12-01,night,p1,L2,0
2026-12-01,day,p3,L1,1
2026-12-01,night,p2,L2,1
2026-12-01,night,p4,L2,1
2026-12-01,day,p2,L1,0
"""

LOCKERS_TWO = """locker_id,locker_number
L1,A
L2,B
"""

CONSENT_ALL = """person_id,consent
p1,yes
p2,yes
p3,yes
p4,yes
"""


def make_census(counts, rows, columns):
    return Census(
        batch="demo",
        counts={(r, c): counts[i][j] for i, r in enumerate(rows) for j, c in enumerate(columns)},
        row_labels=list(rows),
        column_labels=list(columns),
        identities={},
        cell_of={},
        excluded=[],
        held=False,
    )


class ControlledRoundingTests(unittest.TestCase):
    """The four-cell worked example from the assignment."""

    rows = ["day", "night"]
    columns = ["A", "B"]

    def plan(self, *, max_error=4, min_left_top=4):
        return RoundPlan.from_dict(
            {
                "base": 4,
                "rows": self.rows,
                "columns": self.columns,
                "row_targets": [4, 4],
                "column_targets": [4, 4],
                "max_error": max_error,
                "min_cells": [
                    {"row": "day", "column": "A", "min": min_left_top}
                ] if min_left_top is not None else [],
                "signatures": ["editor-in-chief"],
            }
        )

    def test_original_counts_publish_four_zero_zero_four(self):
        census = make_census([[3, 1], [1, 3]], self.rows, self.columns)
        result = round_matrix(census, self.plan())
        self.assertEqual(result["values"], [[4, 0], [0, 4]])
        self.assertEqual(result["total_error"], 4)
        self.assertEqual(result["row_totals"], [4, 4])
        self.assertEqual(result["column_totals"], [4, 4])

    def test_swapped_counts_force_retreat_to_editor(self):
        # After a consented re-grouping the rows become 1,3 and 3,1.  Keeping the
        # agreed "at least 4" top-left fixed forces 12 error; the least-error
        # marginal-consistent table without that clause is only 4.
        census = make_census([[1, 3], [3, 1]], self.rows, self.columns)
        with self.assertRaises(RoundingConflict) as ctx:
            round_matrix(census, self.plan())
        detail = ctx.exception.detail
        self.assertEqual(detail["min_error_under_margins"], 12)
        self.assertEqual(detail["least_error_witness_under_fixed"], [[4, 0], [0, 4]])
        self.assertEqual(detail["min_error_without_fixed"], 4)
        self.assertEqual(detail["least_error_witness_without_fixed"], [[0, 4], [4, 0]])

    def test_tightening_budget_to_three_fails_even_on_original_counts(self):
        census = make_census([[3, 1], [1, 3]], self.rows, self.columns)
        with self.assertRaises(RoundingConflict) as ctx:
            round_matrix(census, self.plan(max_error=3))
        self.assertEqual(ctx.exception.detail["min_error_under_margins"], 4)

    def test_lexicographic_tiebreak_prefers_smaller_sequence(self):
        # Many admissible tables; the agreed order is row-major and the
        # lexicographically smaller numeric sequence wins after equal error.
        census = make_census([[2, 2], [2, 2]], self.rows, self.columns)
        plan = RoundPlan.from_dict(
            {
                "base": 4,
                "rows": self.rows,
                "columns": self.columns,
                "row_targets": [4, 4],
                "column_targets": [4, 4],
                "max_error": 8,
                "signatures": ["e"],
            }
        )
        result = round_matrix(census, plan)
        # Both [4,0/0,4] and [0,4/4,0] have error 8; smaller sequence wins.
        self.assertEqual(result["values"], [[0, 4], [4, 0]])

    def test_lower_bound_must_be_multiple_and_axes_signed(self):
        with self.assertRaises(Exception):
            RoundPlan.from_dict({"base": 4, "rows": ["d"], "columns": ["A"],
                                 "row_targets": [3], "signatures": ["e"]})


class FreeClauseTests(unittest.TestCase):
    def test_third_zone_with_free_clause_is_publishable(self):
        counts = [[2, 2, 0], [0, 1, 2]]
        census = make_census(counts, ["day", "night"], ["A", "B", "C"])
        base = {
            "base": 4,
            "rows": ["day", "night"],
            "columns": ["A", "B", "C"],
            "row_targets": [4, 4],
            "column_targets": [4, 4, 0],
            "max_error": 10,
            "min_cells": [{"row": "day", "column": "B", "min": 4}],
            "signatures": ["editor"],
        }
        # Without the non-fixed clause the lower bound binds and no table fits.
        with self.assertRaises(RoundingConflict):
            round_matrix(census, RoundPlan.from_dict(base))

        # With the editor's explicit non-fixed clause for that cell it publishes.
        freed = dict(base)
        freed["free_cells"] = [{"row": "day", "column": "B"}]
        result = round_matrix(census, RoundPlan.from_dict(freed))
        self.assertEqual(result["row_totals"], [4, 4])
        self.assertEqual(result["column_totals"], [4, 4, 0])


class CensusTests(unittest.TestCase):
    def test_primary_shift_zone_and_single_count(self):
        census = build_census(
            duty_csv=DUTY_TWO,
            lockers_csv=LOCKERS_TWO,
            contacts_csv=CONTACTS,
            consent_csv=CONSENT_ALL,
            batch="B",
        )
        self.assertFalse(census.held, census.reasons)
        self.assertEqual(census.counts, {("day", "A"): 2, ("night", "B"): 2})
        self.assertEqual(census.total, 4)
        # One person on both shifts still counts once.
        self.assertEqual(census.cell_of["p1"], ("day", "A"))
        self.assertEqual(census.cell_of["p2"], ("night", "B"))

    def test_declining_participant_is_excluded(self):
        consent = CONSENT_ALL.replace("p4,yes", "p4,no")
        census = build_census(
            duty_csv=DUTY_TWO,
            lockers_csv=LOCKERS_TWO,
            contacts_csv=CONTACTS,
            consent_csv=consent,
        )
        self.assertFalse(census.held)
        self.assertEqual(census.counts, {("day", "A"): 2, ("night", "B"): 1})
        self.assertEqual([e["person_id"] for e in census.excluded], ["p4"])

    def test_missing_roster_holds_edition(self):
        census = build_census(
            duty_csv=DUTY_TWO,
            lockers_csv=LOCKERS_TWO,
            contacts_csv=CONTACTS,
            consent_csv=None,
        )
        self.assertTrue(census.held)
        self.assertIn("consent", " ".join(census.reasons).lower())

    def test_roster_must_cover_every_received_participant(self):
        partial = CONSENT_ALL.replace("p4,yes\n", "")
        census = build_census(
            duty_csv=DUTY_TWO,
            lockers_csv=LOCKERS_TWO,
            contacts_csv=CONTACTS,
            consent_csv=partial,
        )
        self.assertTrue(census.held)
        self.assertTrue(any("does not cover" in r for r in census.reasons))

    def test_ambiguous_same_name_is_not_guessed(self):
        # Two different signed ids share the name "Alpha".  A duty row that
        # refers to the participant only by that name must not be silently
        # assigned to either id; the explicit id rows still resolve.
        contacts = CONTACTS + "p9,Alpha,ZA\n"
        duty = (
            "date,shift,person_id,locker_id,is_primary,name\n"
            "2026-12-01,day,p1,L1,1,\n"
            "2026-12-01,night,p1,L2,0,\n"
            "2026-12-01,day,p3,L1,1,\n"
            "2026-12-01,night,p2,L2,1,\n"
            "2026-12-01,night,p4,L2,1,\n"
            "2026-12-01,day,,L1,1,Alpha\n"
        )
        census = build_census(
            duty_csv=duty,
            lockers_csv=LOCKERS_TWO,
            contacts_csv=contacts,
            consent_csv=CONSENT_ALL,
        )
        self.assertTrue(census.held)
        self.assertTrue(any("ambiguous" in r for r in census.reasons))
        # No head count was invented for the ambiguous name.
        self.assertEqual(census.counts, {("day", "A"): 2, ("night", "B"): 2})

    def test_multi_shift_without_self_confirmation_holds(self):
        duty = """date,shift,person_id,locker_id,is_primary
2026-12-01,day,p1,L1,0
2026-12-01,night,p1,L2,0
"""
        census = build_census(
            duty_csv=duty,
            lockers_csv=LOCKERS_TWO,
            contacts_csv=CONTACTS,
            consent_csv=CONSENT_ALL,
        )
        self.assertTrue(census.held)
        self.assertTrue(any("self-confirmed" in r for r in census.reasons))

    def test_worksheet_requires_internal_seat(self):
        census = make_census([[3, 1], [1, 3]], ["day", "night"], ["A", "B"])
        plan = RoundPlan.from_dict(
            {"base": 4, "rows": ["day", "night"], "columns": ["A", "B"],
             "row_targets": [4, 4], "column_targets": [4, 4], "signatures": ["e"]}
        )
        with self.assertRaises(InternalOnly):
            worksheet_rows(census, plan)
        rows = worksheet_rows(census, plan, internal=True)
        day_a = next(r for r in rows if r["row"] == "day" and r["column"] == "A")
        self.assertEqual(day_a["count"], 3)
        self.assertEqual(day_a["down"], {"multiple": 0, "abs_error": 3})
        self.assertEqual(day_a["up"], {"multiple": 4, "abs_error": 1})


class BulletinDeskTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "terminal"
        self.sealer = TestSealer()
        self.desk = BulletinDesk(
            self.root, sealer=self.sealer, clock=lambda: NOW
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _census(self, counts):
        return make_census(counts, ["day", "night"], ["A", "B"])

    def _signed_plan(self, **overrides):
        data = {
            "base": 4,
            "rows": ["day", "night"],
            "columns": ["A", "B"],
            "row_targets": [4, 4],
            "column_targets": [4, 4],
            "max_error": 4,
            "min_cells": [{"row": "day", "column": "A", "min": 4}],
            "signatures": ["editor-in-chief"],
        }
        data.update(overrides)
        return RoundPlan.from_dict(data)

    def test_published_edition_is_retrievable_and_verified(self):
        census = self._census([[3, 1], [1, 3]])
        outcome = self.desk.publish(census, self._signed_plan())
        self.assertEqual(outcome["status"], "published")
        self.assertEqual(outcome["edition"], 1)
        published = self.desk.latest()
        self.assertEqual(published["values"], [[4, 0], [0, 4]])
        # The public page carries aggregates only, never exact heads/errors.
        self.assertNotIn("true_counts", published)
        self.assertNotIn("cell_errors", published)
        self.assertTrue(self.desk.verify_page()["valid"])

    def test_unsigned_agreement_is_held(self):
        census = self._census([[3, 1], [1, 3]])
        plan = self._signed_plan(signatures=[])
        outcome = self.desk.publish(census, plan)
        self.assertEqual(outcome["status"], "held")
        self.assertIsNone(self.desk.latest())

    def test_conflict_leaves_page_untouched(self):
        census = self._census([[1, 3], [3, 1]])
        outcome = self.desk.publish(census, self._signed_plan())
        self.assertEqual(outcome["status"], "conflict")
        self.assertIsNone(self.desk.latest())
        self.assertIn("conflict_digest", outcome["conflict"])

    def test_held_census_does_not_publish(self):
        census = self._census([[3, 1], [1, 3]])
        census.held = True
        census.reasons = ["missing whole-issue consent roster"]
        outcome = self.desk.publish(census, self._signed_plan())
        self.assertEqual(outcome["status"], "held")

    def test_authorised_appeal_and_addendum(self):
        census = self._census([[3, 1], [1, 3]])
        census.identities["p1"] = {"name": "Alpha", "abbr": "AA"}
        census.cell_of["p1"] = ("day", "A")
        self.desk.publish(census, self._signed_plan())

        with self.assertRaises(InternalOnly):
            self.desk.resolve_appeal("p1")

        answer = self.desk.resolve_appeal("p1", authorized=True)
        self.assertEqual(answer["edition"], 1)
        self.assertEqual(answer["primary_shift"], "day")
        self.assertEqual(answer["primary_zone"], "A")

        original = self.desk.edition(1)["record_digest"]
        addendum = self.desk.addendum(1, note="late clarification", signed_by="editor")
        self.assertEqual(addendum["edition"], 1)
        # The older published edition is not rewritten by the supplement.
        self.assertEqual(self.desk.edition(1)["record_digest"], original)
        self.assertEqual(len(self.desk.addenda(1)), 1)

    def test_second_edition_numbers_increment(self):
        census = self._census([[3, 1], [1, 3]])
        first = self.desk.publish(census, self._signed_plan())
        second = self.desk.publish(census, self._signed_plan(max_error=8))
        self.assertEqual(first["edition"], 1)
        self.assertEqual(second["edition"], 2)
        self.assertEqual(self.desk.verify_page()["editions"], 2)


class TerminalIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "terminal"
        self.sealer = TestSealer()

    def tearDown(self):
        self._tmp.cleanup()

    def _feed(self, contacts, lockers, duty, *, batch="B-INT", with_duty=True):
        c = build_artifact(batch=batch, kind="contacts", generation=1,
                           body=contacts, issued_at=NOW)
        l = build_artifact(batch=batch, kind="lockers", generation=1,
                           body=lockers, issued_at=NOW)
        arts = [c, l]
        if with_duty:
            d = build_artifact(batch=batch, kind="duty", generation=1,
                               body=duty, issued_at=NOW,
                               dependencies=[dependency_pin(l)])
            arts.append(d)
        for a in arts:
            seal_artifact(a, self.sealer)
        tape = Path(self._tmp.name) / "vol.jsonl"
        write_tape(tape, arts)
        RecoveryTerminal(self.root, sealer=self.sealer).feed_file(tape)
        return arts

    def test_census_uses_mounted_duty_and_excludes_non_consenting(self):
        self._feed(CONTACTS, LOCKERS_TWO, DUTY_TWO)
        consent = CONSENT_ALL.replace("p4,yes", "p4,no")
        census = census_from_terminal(self.root, consent, batch="B-INT", sealer=self.sealer)
        self.assertFalse(census.held, census.reasons)
        self.assertEqual(census.counts, {("day", "A"): 2, ("night", "B"): 1})
        self.assertEqual([e["person_id"] for e in census.excluded], ["p4"])

    def test_in_house_duty_lookup_still_uses_original_table(self):
        self._feed(CONTACTS, LOCKERS_TWO, DUTY_TWO)
        from duty_tape.query import QueryEndpoint

        # Publishing a bulletin must not alter the in-house roster/view.
        census = census_from_terminal(self.root, CONSENT_ALL, batch="B-INT", sealer=self.sealer)
        desk = BulletinDesk(self.root, sealer=self.sealer, clock=lambda: NOW)
        plan = RoundPlan.from_dict(
            {"base": 4, "rows": ["day", "night"], "columns": ["A", "B"],
             "row_targets": [4, 4], "column_targets": [4, 4], "max_error": 8,
             "signatures": ["editor"]}
        )
        # 2,2 / 2,0 true cells -> round with some error; page publish is separate.
        desk.publish(census, plan)

        endpoint = QueryEndpoint(self.root)
        roster = endpoint.duty_roster("2026-12-01")
        self.assertEqual(len(roster), 6)
        person = endpoint.person("p2", "2026-12-01")
        self.assertEqual(person["locker_number"], "B")

    def test_blocked_duty_volume_does_not_feed_bulletin(self):
        # Feed only contacts + the new duty without its pinned locker table.
        c = build_artifact(batch="B-LOCK", kind="contacts", generation=1,
                           body=CONTACTS, issued_at=NOW)
        l = build_artifact(batch="B-LOCK", kind="lockers", generation=1,
                           body=LOCKERS_TWO, issued_at=NOW)
        d = build_artifact(batch="B-LOCK", kind="duty", generation=1,
                           body=DUTY_TWO, issued_at=NOW,
                           dependencies=[dependency_pin(l)])
        for a in (c, l, d):
            seal_artifact(a, self.sealer)
        tape = Path(self._tmp.name) / "partial.jsonl"
        # Feed duty and contacts but omit the exact locker segment.
        write_tape(tape, [c, d])
        RecoveryTerminal(self.root, sealer=self.sealer).feed_file(tape)

        from duty_tape.query import QueryError

        with self.assertRaises(QueryError):
            census_from_terminal(self.root, CONSENT_ALL, batch="B-LOCK", sealer=self.sealer)


if __name__ == "__main__":
    unittest.main()
