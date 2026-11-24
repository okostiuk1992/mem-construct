import asyncio
import io
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from project_memory.catalog import classify
from project_memory.cli import context, hook
from project_memory.codex import (
    named_edit_target,
    required_user_guidance,
    trace_uncached_tokens,
)
from project_memory.codex import task as codex_task
from project_memory.store import Store
from test_store import ProjectFixture


class RetrievalTests(ProjectFixture):
    def test_fixed_handoff_requires_a_unique_active_verified_phrase(self):
        claim = "Copper transit stamps contain four letters."
        first = self.s.submit("old", claim, "Owner.", ["s"], "rule")["id"]
        prompt = "Read notes.txt to identify the downstream rule."
        doc = self.root / "notes.txt"
        doc.write_text("Private request. Apply the copper transit stamp convention.")
        self.assertEqual(self.s.prompt_query(self.root, prompt, "fixed"), prompt)
        self.s.edit(first, "verify", "Checked.", example="Seven boxes use ABBA.")
        query = self.s.prompt_query(self.root, prompt, "fixed")
        self.assertIn(claim, query)
        self.assertNotIn("Private request", query)
        data = hook(
            {
                "cwd": str(self.root),
                "session_id": "handoff",
                "turn_id": "first",
                "prompt": prompt,
            },
            "fixed",
        )
        self.assertEqual(json.loads(data.splitlines()[-1])["document_rule_id"], first)
        self.assertEqual(self.s.prompt_query(self.root, prompt, "laya"), prompt)
        second = self.s.submit(
            "old", "Use the copper transit stamp after noon.", "Owner.", ["r"], "rule"
        )["id"]
        self.s.edit(second, "verify", "Checked.", example="One hour qualifies.")
        self.assertEqual(self.s.prompt_query(self.root, prompt, "fixed"), prompt)
        self.s.edit(second, "forget")
        doc.write_text("Missing RUNE782. Apply the copper transit stamp.")
        self.assertEqual(self.s.prompt_query(self.root, prompt, "fixed"), prompt)
        doc.write_text("Inspect the copper transit queue.")
        self.assertEqual(self.s.prompt_query(self.root, prompt, "fixed"), prompt)

    def test_fixed_skips_only_a_redundant_rule_from_an_unrelated_scope(self):
        def rule(text, scope):
            mid = self.s.submit("old", text, "Owner.", [scope], "rule")["id"]
            self.s.edit(mid, "verify", "Tested.", example="One parcel qualifies.")
            return mid

        primary = rule("Shipping assigns the parcel stock code.", "s")
        other = rule("Refunds require a stock code.", "r")
        query = "Use the shipping parcel stock code."
        self.s.start("specific", query, "fixed")
        self.assertEqual(
            [r["id"] for r in self.s.recall("specific", query)["records"]], [primary]
        )
        self.assertEqual(
            {r["id"] for r in self.s.recall("specific", query)["records"]},
            {primary, other},
        )
        both = "Use the shipping parcel stock code and refunds stock code."
        self.s.start("both", both, "fixed")
        self.assertEqual(
            {r["id"] for r in self.s.recall("both", both)["records"]}, {primary, other}
        )
        self.s.edit(other, "scope", scopes=["project"])
        self.s.start("general", query, "fixed")
        self.assertEqual(
            {r["id"] for r in self.s.recall("general", query)["records"]},
            {primary, other},
        )

    def test_prompt_uses_a_single_active_verified_reference_from_a_named_file(self):
        claim = "Apply the calibration contract."
        mid = self.s.submit("old", claim, "Owner.", ["r"], "rule", "PLAN-900")["id"]
        self.s.edit(mid, "verify", "Checked.", example="DOC-716: nine passes.")
        path = self.root / "notes.txt"
        request = "Read `notes.txt` and apply its rule."
        for contents in (
            "PLAN-900",
            "DOC_716",
            "DOC-716 AUX-415",
            "x" * 8192 + " DOC-716",
        ):
            path.write_text(contents)
            self.assertEqual(self.s.prompt_query(self.root, request, "fixed"), request)
        path.write_text("Private narrative. DOC-716.")
        for mode in ("fixed", "laya"):
            with self.subTest(mode=mode):
                event = {
                    "cwd": str(self.root),
                    "prompt": request,
                    "session_id": mode,
                    "turn_id": "one",
                }
                delivery = hook(event, mode)
                self.assertIn(claim, delivery)
                self.assertNotIn("Private narrative", delivery)
                self.assertEqual(
                    self.s.db.execute(
                        "SELECT json_extract(result,'$.query') FROM events WHERE task=?",
                        (mode,),
                    ).fetchone()[0],
                    request + "\nVerified example reference: doc-716",
                )
        for prompt in (
            "Read ../notes.txt",
            "Read /etc/notes.txt",
            "Read notes.txt and read extra.md",
            "Use XACT712 and read notes.txt",
        ):
            self.assertEqual(self.s.prompt_query(self.root, prompt, "fixed"), prompt)
        for mode in ("rules", "domain", "off"):
            self.assertEqual(self.s.prompt_query(self.root, request, mode), request)
        self.s.edit(mid, "forget")
        self.assertEqual(self.s.prompt_query(self.root, request, "fixed"), request)
        self.s.edit(mid, "restore")
        path.rename(self.base / "outside")
        path.symlink_to(self.base / "outside")
        self.assertEqual(self.s.prompt_query(self.root, request, "fixed"), request)

    def test_rules_only_covers_explicit_domains_on_a_followup_with_a_byte_limit(self):
        left = self.record("Follow the copper convention.", "r")
        right = self.record("Follow the nickel convention.", "s")
        self.s.start("joint", "Review a contract.", "rules")
        self.s.recall("joint", "Review a contract.")
        query = "Combine the requirements for @domain(r) and @domain(s)."
        result = self.s.recall("joint", query, "delivery")
        self.assertEqual(result["action"], "cover")
        self.assertCountEqual([r["id"] for r in result["records"]], [left, right])
        self.record("Review contract paperwork.", "r")
        single = self.s.recall("joint", "Find the copper convention for @domain(r).")
        self.assertEqual([r["id"] for r in single["records"]], [left])
        with patch.dict(os.environ, {"MEMORY_RECALL_TOKEN_BUDGET": "2"}):
            self.assertEqual(self.s.recall("joint", query)["records"], [])
            self.assertEqual(self.s.recall("joint", query, "delivery")["records"], [])

    def test_exact_confirmed_reference_beats_inferred_scope_and_survives_long_queries(
        self,
    ):
        self.record("Shipping label stock sizes and packing labels.", "s")
        claim = "Keep the calibration dial below nine."
        rule = self.s.submit("old", claim, "Calibration sheet.", ["r"], "rule")["id"]
        self.s.edit(rule, "verify", "Checked.", example="ARC-716: eight passes.")
        for mode in ("fixed", "rules", "laya", "domain"):
            with self.subTest(mode=mode):
                self.s.start(mode, "Fix the Shipping labels.", mode, ["s"])
                query = (
                    "Shipping label stock sizes and packing labels. "
                    + "detail " * 180
                    + "Use arc-716."
                )
                self.assertEqual(self.s.recall(mode, query)["records"][0]["id"], rule)
        result = self.s.recall("domain", "Check ARC-716 for @domain(s).")
        self.assertTrue(
            all(json.loads(r["scopes"]) == ["s"] for r in result["records"])
        )
        self.assertTrue(result["records"])

    def test_fixed_slots_ignore_duplicate_evidence_and_preserve_different_examples(
        self,
    ):
        claim = "Apply the folio weight convention."
        ids = []
        for task, example in (
            ("a", "Box 3 weighs 8."),
            ("b", "Box 3 weighs 8."),
            ("c", "Box 9 weighs 12."),
        ):
            self.s.start(task, claim, "fixed", ["r"])
            mid = self.s.submit(task, claim, "Owner.", ["r"], "rule")["id"]
            self.s.edit(mid, "verify", "Checked.", example=example)
            ids.append(mid)
        self.s.start("read", "Check carton weights.", "fixed")
        records = self.s.recall("read", "Apply the folio weight convention.")["records"]
        self.assertCountEqual(
            [r["example"] for r in records], ["Box 3 weighs 8.", "Box 9 weighs 12."]
        )
        self.assertTrue(all(self.s.inspect(mid)["status"] == "active" for mid in ids))

    def test_reference_matching_preserves_separators_and_uses_confirmed_examples_only(
        self,
    ):
        for task, key, proposed in (
            ("dashed", "DOC-713", "X19A"),
            ("underscored", "DOC_713", "DOC-713"),
        ):
            self.s.start(task, "Publish a policy.", "fixed")
            mid = self.s.submit(
                task, "Apply the published policy.", "Owner.", ["s"], "rule", proposed
            )["id"]
            self.s.edit(mid, "verify", "Checked.", example=key + ": 8 qualifies.")
        self.s.start("keys", "Apply a policy.", "laya")
        for key in ("DOC-713", "DOC_713"):
            result = self.s.recall("keys", "Check the policy for " + key)
            self.assertEqual(result["records"][0]["example"], key + ": 8 qualifies.")

    def begin(self, name, mode="laya", scopes=None):
        self.s.start(name, "Investigate the issue.", mode, scopes or ["unknown"])

    def ids(self, task, query, **kwargs):
        return [r["id"] for r in self.s.recall(task, query, **kwargs)["records"]]

    def test_lookup_uses_verified_example_only_and_reindexes_edits(self):
        mid = self.s.submit(
            "old", "Use compact labels.", "Contract", ["s"], "rule", "PrivateKey311"
        )["id"]
        self.begin("lookup")
        self.assertEqual(self.ids("lookup", "PrivateKey311"), [])
        self.s.edit(
            mid, "verify", "Owner confirmed.", example="CaseKey741 yields v0001."
        )
        self.assertEqual(self.ids("lookup", "CaseKey741"), [mid])
        self.assertEqual(self.ids("lookup", "PrivateKey311"), [])
        self.s.edit(
            mid, "verify", "Corrected the example.", example="CaseKey933 yields v0001."
        )
        self.assertEqual(self.ids("lookup", "CaseKey741"), [])
        self.assertEqual(self.ids("lookup", "CaseKey933"), [mid])
        self.s.edit(mid, "forget")
        self.assertEqual(self.ids("lookup", "CaseKey933"), [])
        self.s.edit(mid, "restore")
        self.assertEqual(self.ids("lookup", "CaseKey933"), [mid])

    def test_legacy_verified_examples_get_indexed_once_under_concurrent_open(self):
        mid = self.record("Format the label.", "s")
        self.s.edit(mid, "verify", "Passed.", example="LegacyProof617")
        self.s.db.execute(
            "UPDATE search SET text='Format the label.' WHERE rowid=?", (mid,)
        )
        self.s.db.execute("PRAGMA user_version=0")
        for trigger in (
            "index_new_example",
            "index_changed_example",
            "unindex_example",
        ):
            self.s.db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        self.s.db.commit()
        self.begin("legacy")

        def open_and_search(i):
            s = Store(self.root)
            try:
                return [
                    r["id"]
                    for r in s.recall("legacy", "LegacyProof617", str(i))["records"]
                ]
            finally:
                s.db.close()

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(open_and_search, range(4))), [[mid]] * 4)
        self.assertEqual(
            self.s.one("SELECT count(*) AS n FROM search WHERE rowid=?", (mid,))["n"], 1
        )

    def test_followup_can_change_domain_and_then_search_project_wide(self):
        bill = self.record("Use a short routing label.", "r")
        ship = self.record("Use a long routing label.", "s")
        general = self.record("Use the quasar convention.", "project")
        self.begin("handoff", "domain", ["r"])
        self.assertEqual(self.ids("handoff", "routing label"), [bill])
        self.assertEqual(self.ids("handoff", "@domain(s) routing label")[0], ship)
        self.assertEqual(self.ids("handoff", "quasar"), [general])
        self.assertEqual(self.ids("handoff", "@domain(s) xylophone"), [ship])

    def test_followup_can_request_both_domains_after_a_single_domain_start(self):
        a = self.record("A separate cancellation contract.", "r")
        b = self.record("Reserve a parcel slot.", "s")
        self.begin("joint", "laya", ["r"])
        self.ids("joint", "cancellation")
        self.assertEqual(
            set(self.ids("joint", "document joint contract @domain(r) @domain(s)")),
            {a, b},
        )

    def test_stuck_retry_reveals_an_alternative_without_new_scope_bias(self):
        self.record("Use the east transit entrance.", "s")
        self.record("Use the west transit entrance.", "s")
        self.begin("stuck", "domain", ["s"])
        first = self.ids("stuck", "transit entrance")
        second = self.ids("stuck", "transit entrance", stuck=True)
        self.assertTrue(second)
        self.assertTrue(set(second).isdisjoint(first))
        target = self.record("Apply the cocoa rule.", "r")
        self.assertEqual(self.ids("stuck", "cocoa", stuck=True), [target])

    def test_abstention_keeps_short_lookups_and_distinctive_terms(self):
        self.record("Poster copies use heavy stock.", "r")
        self.record("Trial copies use light stock.", "s")
        self.record("A ledger retains the supplied age for one day.", "s")
        rare = self.record("Cobalt requires a special review.", "project")
        self.begin("neutral")
        self.assertEqual(
            self.ids(
                "neutral",
                "Implement duplicate_count(copies). Preserve the supplied integer.",
            ),
            [],
        )
        self.assertTrue(self.ids("neutral", "copies"))
        self.assertEqual(self.ids("neutral", "Implement the cobalt behavior."), [rare])

    def test_tight_budget_keeps_a_complete_rule_for_each_requested_domain(self):
        self.record(
            "Packing label convention. " + "Long verified explanation. " * 20, "r"
        )
        short = self.record("Compact cancellation note.", "r")
        ship = self.record("Compact carrier note.", "s")
        self.begin("limited", "domain", ["r", "s"])
        with patch.dict(os.environ, {"MEMORY_RECALL_TOKEN_BUDGET": "760"}):
            records = self.s.recall("limited", "Packing label convention.")["records"]
        self.assertEqual({r["id"] for r in records}, {short, ship})
        self.assertLessEqual(len(json.dumps(records).encode()), 760)

    def test_common_variable_names_keep_their_singular_and_plural_evidence(self):
        self.record("A ticket has an orange border.", "r")
        self.record("Print tickets in blue ink.", "s")
        unique = self.record("The azurite marker identifies a priority ticket.", "r")
        self.begin("counts")
        self.assertEqual(
            self.ids(
                "counts", "Implement ticket_count(tickets) with an unchanged integer."
            ),
            [],
        )
        self.assertEqual(
            self.ids("counts", "Implement the azurite priority marker."), [unique]
        )

    def test_replayed_event_refreshes_a_replacement_chain_without_rewriting_history(
        self,
    ):
        first = self.record("Initial release terms.", "r")
        self.begin("retry", "domain", ["r"])
        self.assertEqual(self.ids("retry", "release", event="delivery"), [first])
        second = self.record("First correction.", "r")
        third = self.record("Second correction.", "r")
        self.s.edit(second, "verify", "Updated.", replaces=first)
        self.s.edit(
            third,
            "verify",
            "Updated again.",
            replaces=second,
            example="Case 8 yields x.",
        )
        replay = self.s.recall("retry", "release", "delivery")["records"]
        self.assertEqual(
            [(r["id"], r["example"]) for r in replay], [(third, "Case 8 yields x.")]
        )
        self.s.edit(third, "forget")
        self.assertEqual(self.ids("retry", "release", event="delivery"), [])
        events = self.s.db.execute(
            "SELECT records FROM events WHERE task='retry'"
        ).fetchall()
        self.assertEqual([json.loads(row[0]) for row in events], [[first]])

    @patch.dict(
        os.environ,
        {"MEMORY_ADAPTIVE_POLICY": "greedy", "MEMORY_ADAPTIVE_INITIAL": "fixed"},
    )
    def test_verified_outcomes_teach_a_cheaper_two_record_search(self):
        east = self.record("Transit table includes garnet.", "project")
        west = self.record("Transit table includes opal.", "project")
        for mode in ("laya", "domain"):
            actions = []
            for i in range(12):
                task = f"training-{mode}-{i}"
                self.begin(task, mode)
                self.assertEqual(self.ids(task, "unrelated"), [])
                result = self.s.recall(task, "transit table")
                actions.append(result["action"])
                delivered = {r["id"] for r in result["records"]}
                searches = 1
                if delivered != {east, west}:
                    key = "garnet" if east not in delivered else "opal"
                    delivered.update(self.ids(task, key))
                    searches += 1
                self.assertEqual(delivered, {east, west})
                # The fixture charges 60 units for each additional search.
                self.s.outcome(
                    task, True, "Both required records arrived.", 20 + 60 * searches
                )
            with self.subTest(mode=mode):
                self.assertEqual(actions[:8], ["recall1"] * 8)
                self.assertEqual(actions[8:], ["recall2"] * 4)

    def test_competing_corrections_publish_only_one_verified_example(self):
        old = self.record("The previous contract.", "s")
        candidates = [
            self.s.submit("old", claim, "Candidate revision.", ["s"], "rule", key)["id"]
            for claim, key in (("Round down.", "DownKey379"), ("Round up.", "UpKey281"))
        ]
        ready = threading.Barrier(2)

        def verify(item):
            db = Store(self.root)
            try:
                row = db.inspect(item)
                ready.wait(timeout=10)
                db.edit(
                    item,
                    "verify",
                    "Confirmed.",
                    replaces=old,
                    example=row["proposed_example"],
                )
                return True
            except ValueError:
                return False
            finally:
                db.db.close()

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(verify, candidates))
        self.assertCountEqual(outcomes, [True, False])
        winner, loser = (
            self.s.inspect(candidates[outcomes.index(ok)]) for ok in (True, False)
        )
        self.assertEqual(self.s.inspect(old)["replaced_by"], winner["id"])
        self.assertEqual((loser["status"], loser["example"]), ("candidate", None))
        self.begin("checked")
        self.assertEqual(
            self.ids("checked", winner["proposed_example"]), [winner["id"]]
        )
        self.assertEqual(self.ids("checked", loser["proposed_example"]), [])


class IntegrationTests(ProjectFixture):
    def test_fixed_edit_snapshot_uses_only_one_small_tracked_target(self):
        target = self.root / "entry.py"
        request = "Implement score in `./entry.py`."
        target.write_text("score = 2\n")
        self.assertIsNone(named_edit_target(self.root, request))
        subprocess.run(
            ["git", "-C", str(self.root), "add", "--", "entry.py"], check=True
        )
        target.write_text("score = 3\n")
        for other in (
            "Update entry.py and helper.py.",
            "Do not edit entry.py.",
            "Fix entry.py without reading it.",
            "Read entry.py.",
            "Fix ../entry.py.",
            "Fix entry.py.bak.",
        ):
            self.assertIsNone(named_edit_target(self.root, other))
        with patch("project_memory.codex.run", return_value={}) as runner:
            for mode in ("fixed", "rules", "laya", "domain", "off"):
                codex_task(self.root, request, mode, mode, self.base / "trace")
                self.assertEqual(
                    "score = 3" in runner.call_args.args[1], mode == "fixed"
                )
                self.assertFalse(
                    any("score = 3" in v for v in runner.call_args.kwargs["config"])
                )
        for data in (b"x" * 2049, b"\xff", b"\x00", b""):
            target.write_bytes(data)
            self.assertIsNone(named_edit_target(self.root, request))
        target.unlink()
        private = self.base / "private"
        private.write_text("Private source.")
        target.symlink_to(private)
        self.assertIsNone(named_edit_target(self.root, request))

    def test_headless_reference_uses_the_requested_working_directory(self):
        mid = self.s.submit(
            "old", "Apply the silver calibration.", "Owner.", ["s"], "rule"
        )["id"]
        self.s.edit(mid, "verify", "Checked.", example="BOX-809 gives eleven.")
        work = self.root / "nested"
        work.mkdir()
        (self.root / "notes.txt").write_text("A different reference.")
        (work / "notes.txt").write_text("Private notes about BOX-809.")
        with (
            patch.dict(os.environ, {"CODEX_HOME": str(self.base)}),
            patch("project_memory.codex.run", return_value={}) as runner,
        ):
            result = codex_task(
                work,
                "Read notes.txt and implement it.",
                "nested",
                "laya",
                self.base / "trace",
            )
        self.assertEqual(result["recalled"], [mid])
        self.assertNotIn("Private notes", runner.call_args.args[1])

    def test_headless_domain_instructions_are_identical_for_empty_and_matching_lookups(
        self,
    ):
        claim = 'The "café" ticket gets a blue label.'
        example = 'Hazel611 gives "青".\nUse the blue stock.'
        mid = self.s.submit("old", claim, "Confirmed receipt.", ["s"], "rule")["id"]
        self.s.edit(mid, "verify", "Owner confirmed.", example=example)
        policy = []
        with patch("project_memory.codex.run", return_value={}) as runner:
            for name, request, expected in (
                ("empty-77", "Preserve the integer unchanged.", []),
                ("ticket-42", "Resolve Hazel611.\nPreserve my second line.", [mid]),
            ):
                result = codex_task(
                    self.root, request, name, "domain", self.base / "trace"
                )
                self.assertEqual(result["recalled"], expected)
                call = runner.call_args
                (instructions,) = [
                    v
                    for v in call.kwargs["config"]
                    if v.startswith("developer_instructions=")
                ]
                policy.append(instructions)
                self.assertNotIn(name, instructions)
                self.assertNotIn(claim, instructions)
                self.assertNotIn(example, instructions)
                original, separator, payload = call.args[1].rpartition(
                    "\n\nProject memory:\n"
                )
                self.assertTrue(separator)
                self.assertEqual(original, request)
                records = json.loads(payload)
                self.assertEqual(records["task"], name)
                self.assertEqual(
                    records["records"],
                    [[mid, "rule", ["s"], claim, example]] if expected else [],
                )
        self.assertEqual(policy[0], policy[1])
        self.assertEqual(self.s.inspect(mid)["revision"], "unborn")

    def test_headless_modes_keep_the_request_and_only_attach_enabled_memory(self):
        request = "Check the shipping contract."
        policies = set()
        with (
            patch.dict(os.environ, {"CODEX_HOME": str(self.base)}),
            patch("project_memory.codex.run", return_value={}) as runner,
        ):
            for mode in ("off", "fixed", "rules", "laya", "domain"):
                with self.subTest(mode=mode):
                    codex_task(
                        self.root, request, "task-" + mode, mode, self.base / "trace"
                    )
                    original, _, data = runner.call_args.args[1].partition(
                        "\n\nProject memory:\n"
                    )
                    self.assertEqual(original, request)
                    if mode == "off":
                        self.assertEqual(data, "")
                    else:
                        self.assertEqual(json.loads(data)["task"], "task-" + mode)
                    config = runner.call_args.kwargs["config"]
                    instructions = [
                        v for v in config if v.startswith("developer_instructions=")
                    ]
                    self.assertEqual(len(instructions), int(mode != "off"))
                    policies.update(instructions)
                    if mode == "off":
                        self.assertFalse(config)
        self.assertEqual(len(policies), 1)

    def test_headless_supplies_only_explicit_user_guidance_and_reads_current_contents(
        self,
    ):
        base = self.base / "AGENTS.md"
        override = self.base / "AGENTS.override.md"
        directive = f"Read `{base}` before work."
        with patch.dict(os.environ, {"CODEX_HOME": str(self.base)}):
            base.write_text("First convention.")
            for text in (
                "",
                "Do not read the base file.",
                directive.replace("work.", "work if testing."),
                f"Example:\n```\n{directive}\n```",
            ):
                override.write_text(text)
                self.assertEqual(required_user_guidance(), "")
            override.write_text(directive + "\nAdditional instructions.")
            self.assertIn("First convention.", required_user_guidance())
            base.write_text("Second convention.")
            mid = self.s.submit(
                "old", "Use the nickel schedule.", "Owner.", ["s"], "rule"
            )["id"]
            self.s.edit(
                mid, "verify", "Confirmed.", example="NICKEL705 closes at nine."
            )
            with patch("project_memory.codex.run", return_value={}) as runner:
                codex_task(
                    self.root, "Sort integers.", "empty", "fixed", self.base / "trace"
                )
                self.assertNotIn("Second convention.", runner.call_args.args[1])
                for mode in ("fixed", "laya", "domain", "rules", "off"):
                    codex_task(
                        self.root, "Check NICKEL705.", mode, mode, self.base / "trace"
                    )
                    prompt = runner.call_args.args[1]
                    self.assertEqual(
                        "Second convention." in prompt, mode in ("fixed", "laya")
                    )
                    self.assertNotIn("First convention.", prompt)
                    self.assertFalse(
                        any(
                            "Second convention." in v
                            for v in runner.call_args.kwargs["config"]
                        )
                    )
            base.write_text("x" * 32769)
            self.assertEqual(required_user_guidance(), "")
            base.unlink()
            base.symlink_to(override)
            self.assertEqual(required_user_guidance(), "")

    def test_domain_hook_identifies_each_verified_rule_and_its_confirmed_reference(
        self,
    ):
        for scope in ("r", "s"):
            rule = self.s.submit(
                "old", f"Apply the {scope} schedule.", "Contract.", [scope], "rule"
            )["id"]
            self.s.edit(
                rule, "verify", "Confirmed.", example=f"{scope}614: 3 yields 4."
            )
        query = "Apply both schedules @domain(r) @domain(s)"
        payload = {
            "cwd": str(self.root),
            "session_id": "joint-hook",
            "turn_id": "first",
            "prompt": query,
        }
        message = hook(payload, "domain")
        rows = json.loads(message.splitlines()[-1])["records"]
        self.assertEqual(
            {(row[1], tuple(row[2]), row[-1]) for row in rows},
            {
                ("rule", ("r",), "r614: 3 yields 4."),
                ("rule", ("s",), "s614: 3 yields 4."),
            },
        )
        self.assertIn("completes that lookup", message)
        self.assertIn("conflicting evidence", message)
        for mode in ("laya", "fixed", "rules"):
            with self.subTest(mode=mode):
                self.s.start(mode, query, mode)
                self.assertIn(
                    "completes that lookup", context(self.s.recall(mode, "r614"))
                )

    def test_a_verified_rule_still_allows_a_lookup_for_a_different_domain(self):
        for scope, color in (("r", "red"), ("s", "blue")):
            mid = self.s.submit(
                "old", f"The label must be {color}.", "Owner contract.", [scope], "rule"
            )["id"]
            self.s.edit(
                mid, "verify", "Confirmed.", example=f"Parcel 5 gets a {color} label."
            )
        self.s.start("transfer", "Apply the label contract @domain(r)", "domain")
        first = self.s.recall("transfer", "label @domain(r)")
        self.assertIn("completes that lookup", context(first))
        second = self.s.recall(
            "transfer", "The new owner is @domain(s). Which label applies?"
        )
        self.assertEqual(
            [r["text"] for r in second["records"]], ["The label must be blue."]
        )

    def test_retried_hook_rechecks_a_legacy_delivery_before_suggesting_rule_use(self):
        mid = self.s.submit(
            "old", "A parcel needs a blue label.", "Contract.", ["s"], "rule"
        )["id"]
        self.s.edit(mid, "verify", "Confirmed.", example="Ink517 yields blue.")
        event = {
            "cwd": str(self.root),
            "session_id": "legacy",
            "turn_id": "repeat",
            "prompt": "Ink517",
        }
        hook(event, "domain")
        with self.s.db:
            self.s.db.execute(
                "UPDATE events SET result=json_remove(result, '$.mode') WHERE task='legacy'"
            )
        next_id = self.s.submit(
            "old", "A parcel needs a red label.", "Correction.", ["s"], "rule"
        )["id"]
        self.s.edit(
            next_id, "verify", "Confirmed.", replaces=mid, example="Ink517 yields red."
        )
        message = hook(event, "domain")
        self.assertIn("Ink517 yields red.", message)
        self.assertIn("completes that lookup", message)
        self.assertNotIn("blue", message)
        self.s.edit(next_id, "forget")
        self.assertNotIn("completes that lookup", hook(event, "domain"))

    def test_hook_shares_verified_memory_with_a_worktree_and_isolates_a_clone(self):
        def git(*args):
            subprocess.run(
                ["git", "-C", str(self.root), *args], check=True, capture_output=True
            )

        git("add", ".memory")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "Add fixture domains",
        )
        linked = self.base / "linked"
        clone = self.base / "clone"
        git("worktree", "add", "--detach", str(linked), "HEAD")
        git("clone", "-q", str(self.root), str(clone))
        claim = "Issue a blue receipt."
        mid = self.record(claim, "s")
        self.s.edit(mid, "verify", "Reviewed.", example="Hazel671")
        event = {"session_id": "consumer", "turn_id": "prompt", "prompt": "Hazel671"}
        with patch.dict(os.environ, {"MEMORY_TASK": "consumer"}):
            self.assertIn(claim, hook({**event, "cwd": str(linked)}, "laya"))
            self.assertNotIn(claim, hook({**event, "cwd": str(clone)}, "laya"))
            self.s.edit(mid, "forget")
            self.assertNotIn(claim, hook({**event, "cwd": str(linked)}, "laya"))
        self.assertEqual(
            self.s.one("SELECT count(*) AS n FROM events WHERE task='consumer'")["n"], 1
        )

    def test_mcp_retrieves_an_externally_verified_rule_in_a_new_task(self):
        async def exercise():
            server = StdioServerParameters(
                command=sys.executable,
                args=["-m", "project_memory.cli", "--project", str(self.root), "mcp"],
                env={key: os.environ[key] for key in ("MEMORY_STATE", "MEMORY_SOCKET")},
            )
            async with (
                stdio_client(server) as streams,
                ClientSession(*streams) as client,
            ):
                await client.initialize()
                tools = await client.list_tools()
                self.assertEqual(
                    {tool.name for tool in tools.tools}, {"recall", "submit", "inspect"}
                )

                async def call(tool, **args):
                    result = await client.call_tool(tool, args)
                    self.assertFalse(result.isError, result.content)
                    self.assertNotIn("\n ", result.content[0].text)
                    return json.loads(result.content[0].text)

                item = await call(
                    "submit",
                    task="old",
                    text="Round a positive weight upward.",
                    evidence="Fixture contract.",
                    scopes=["s"],
                    kind="rule",
                    example="Amber614: 3 yields 4.",
                )
                search = {"task": "new", "query": "Amber614"}
                empty = await call("recall", **search)
                self.assertEqual(empty["records"], [])
                self.assertNotIn("guidance", empty)
                self.s.edit(
                    item["id"],
                    "verify",
                    "Fixture owner checked the example.",
                    example="Amber614: 3 yields 4.",
                )
                response = await call("recall", **search)
                self.assertIn("completes that lookup", response["guidance"])
                records = response["records"]
                self.assertEqual(
                    [(r["id"], r["example"]) for r in records],
                    [(item["id"], "Amber614: 3 yields 4.")],
                )
                self.assertEqual(
                    (await call("inspect", memory=item["id"]))["status"], "active"
                )

        asyncio.run(exercise())

    @patch.dict(os.environ, {"MEMORY_CLASSIFIER": "laya"})
    def test_malformed_worker_replies_fall_back_to_local_classification(self):
        for reply in [
            {},
            [],
            {"classifier": "laya", "kind": "fix", "scopes": ["missing"]},
            {"classifier": "laya", "kind": "fix", "scopes": "r"},
        ]:
            with (
                self.subTest(reply=reply),
                patch("project_memory.catalog.socket.socket") as sock,
            ):
                client = sock.return_value.__enter__.return_value
                client.makefile.return_value.__enter__.return_value = io.BytesIO(
                    json.dumps(reply).encode()
                )
                result = classify("Fix the refund", self.s.nodes, "domain")
                self.assertEqual(
                    (result["classifier"], result["scopes"]), ("rules", ["r"])
                )
                self.assertIn("fallback", result)

    def test_trace_with_partial_or_failed_last_turn_cannot_credit_a_partial_cost(self):
        path = self.base / "trace"
        first = {
            "type": "turn.completed",
            "usage": {"input_tokens": 12, "cached_input_tokens": 4},
        }
        for last in ["turn.started", "turn.failed", "turn.aborted"]:
            path.write_text(json.dumps(first) + "\n" + json.dumps({"type": last}))
            with self.subTest(last=last), self.assertRaises(ValueError):
                trace_uncached_tokens(path)

    def test_check_accepts_example_after_id_and_passes_command_options_verbatim(self):
        mid = self.s.submit("old", "Round the amounts.", "Contract", ["r"], "rule")[
            "id"
        ]
        subprocess.run(
            [
                sys.executable,
                "-m",
                "project_memory.cli",
                "--project",
                str(self.root),
                "check",
                str(mid),
                "--example",
                "18 yields 17",
                "--",
                sys.executable,
                "-c",
                "import sys; assert sys.argv[1:] == ['--example'] and 18//17*17==17",
                "--example",
            ],
            check=True,
            capture_output=True,
        )
        self.assertEqual(self.s.inspect(mid)["example"], "18 yields 17")

    def test_incremental_policy_matches_a_full_replay_after_corrections(self):
        self.record("A refund deadline.", "r")
        tasks = [("task" + str(i), i % 3 != 0) for i in range(15)]
        for task, passed in tasks:
            self.s.start(task, "Fix a refund", "rules", ["r"])
            self.s.recall(task, "refund")
            self.s.recall(task, "refund deadline", stuck=True)
            self.s.outcome(task, passed, "Reviewed", 173)

        def snapshot():
            return [
                tuple(r)
                for r in self.s.db.execute("SELECT * FROM policy ORDER BY state,action")
            ]

        expected = snapshot()
        self.s.outcome("task2", False, "Corrected", 55)
        self.s.outcome("task2", True, "Restored")
        self.assertEqual(snapshot(), expected)
        self.s.recall("task2", "refund after the verdict")
        self.s.outcome("task2", True, "Usage correction", 71)
        self.assertEqual(snapshot(), expected)
        self.assertEqual(
            self.s.one("SELECT uncached FROM costs WHERE task='task2'")["uncached"], 71
        )
