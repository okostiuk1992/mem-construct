"""Exercise the shared proposal lifecycle without model calls or server sockets."""

import threading
import time
import unittest
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mem_construct.ui.interface.handler import Handler
from mem_construct.ui.interface.requests import HTTPProblem
from mem_construct.ui.interface.server import UIServer
from mem_construct.memory.domain.records import RecordChangedError
from mem_construct.memory.domain.tasks import SummaryChangedError


class ProposalLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.server = UIServer.__new__(UIServer)
        self.server.pending_lock = threading.Lock()
        self.server.pending_summaries = {}
        self.server.pending_record_assistance = {}

    def workflow(self, kind):
        if kind == "summary":
            return (
                self.server.pending_summaries,
                self.server.keep_summary_preview,
                self.server.claim_summary,
                "task",
            )
        return (
            self.server.pending_record_assistance,
            self.server.keep_record_preview,
            self.server.claim_record_assistance,
            1,
        )

    def pending(self, kind, *, expired=False, busy=False):
        return {
            "digest": "project",
            "expires": time.monotonic() + (-10 if expired else 600),
            "busy": busy,
            **({"task": "task"} if kind == "summary" else {"memory": 1}),
        }

    def test_each_workflow_preserves_live_and_busy_proposals_at_capacity(self):
        for kind in ("summary", "record"):
            with (
                self.subTest(kind=kind),
                patch("mem_construct.ui.interface.server.CONFIRMATIONS_MAX", 2),
            ):
                proposals, keep, _, _ = self.workflow(kind)
                proposals["expired"] = self.pending(kind, expired=True)
                proposals["busy"] = self.pending(kind, expired=True, busy=True)
                token = keep(self.pending(kind))
                self.assertEqual(set(proposals), {"busy", token})
                with self.assertRaises(HTTPProblem) as caught:
                    keep(self.pending(kind))
                self.assertEqual(caught.exception.status, HTTPStatus.CONFLICT)
                self.assertEqual(set(proposals), {"busy", token})

    def test_claim_binds_project_and_subject_without_consuming_valid_token(self):
        for kind in ("summary", "record"):
            with self.subTest(kind=kind):
                _, keep, claim, subject = self.workflow(kind)
                token = keep(self.pending(kind))
                for project, wrong_subject in (
                    ("other", subject),
                    ("project", "other"),
                ):
                    with self.assertRaises(HTTPProblem) as caught:
                        with claim(token, project, wrong_subject):
                            self.fail("A different subject cannot claim this token.")
                    self.assertEqual(caught.exception.code, "proposal_expired")
                    self.assertEqual(caught.exception.recover, "regenerate")
                with claim(token, "project", subject) as pending:
                    self.assertTrue(pending["busy"])
                self.assertFalse(pending["busy"])

    def test_claim_releases_lock_and_busy_state_after_failure(self):
        for kind in ("summary", "record"):
            with self.subTest(kind=kind):
                _, keep, claim, subject = self.workflow(kind)
                token = keep(self.pending(kind))
                with self.assertRaisesRegex(RuntimeError, "Model failed"):
                    with claim(token, "project", subject) as pending:
                        self.assertTrue(
                            self.server.pending_lock.acquire(blocking=False)
                        )
                        self.server.pending_lock.release()
                        with self.assertRaises(HTTPProblem) as caught:
                            with claim(token, "project", subject):
                                self.fail("Concurrent use must fail.")
                        self.assertEqual(caught.exception.status, HTTPStatus.CONFLICT)
                        self.assertIsNone(caught.exception.recover)
                        raise RuntimeError("Model failed")
                self.assertFalse(pending["busy"])
                with claim(token, "project", subject):
                    pass

    def test_expired_inflight_run_stays_busy_until_it_finishes(self):
        for kind in ("summary", "record"):
            with self.subTest(kind=kind):
                _, keep, claim, subject = self.workflow(kind)
                token = keep(self.pending(kind))
                with claim(token, "project", subject) as pending:
                    with patch(
                        "mem_construct.ui.interface.server.time.monotonic",
                        return_value=pending["expires"] + 1,
                    ):
                        with self.assertRaises(HTTPProblem) as caught:
                            with claim(token, "project", subject):
                                self.fail("The slow run already owns this token.")
                        self.assertEqual(caught.exception.status, HTTPStatus.CONFLICT)
                        self.assertIsNone(caught.exception.recover)
                        with self.assertRaises(HTTPProblem) as wrong_project:
                            with claim(token, "other", subject):
                                self.fail(
                                    "A different project cannot claim this token."
                                )
                        self.assertEqual(
                            wrong_project.exception.status, HTTPStatus.FORBIDDEN
                        )
                with patch(
                    "mem_construct.ui.interface.server.time.monotonic",
                    return_value=pending["expires"] + 1,
                ):
                    with self.assertRaises(HTTPProblem) as expired:
                        with claim(token, "project", subject):
                            self.fail("The completed expired run needs a new proposal.")
                    self.assertEqual(expired.exception.recover, "regenerate")

    def test_expired_tokens_return_regeneration_guidance(self):
        for kind in ("summary", "record"):
            with self.subTest(kind=kind):
                proposals, keep, claim, subject = self.workflow(kind)
                token = keep(self.pending(kind))
                proposals[token]["expires"] = 0
                with self.assertRaises(HTTPProblem) as caught:
                    with claim(token, "project", subject):
                        self.fail("An expired token cannot apply a proposal.")
                self.assertEqual(caught.exception.status, HTTPStatus.FORBIDDEN)
                self.assertEqual(caught.exception.code, "proposal_expired")
                self.assertEqual(caught.exception.recover, "regenerate")

    def test_http_conflicts_are_distinct_from_transient_model_failures(self):
        for exception, status, code in (
            (SummaryChangedError("Summary changed."), 400, "summary_changed"),
            (RecordChangedError("Record changed."), 400, "record_changed"),
            (
                HTTPProblem(
                    HTTPStatus.FORBIDDEN,
                    "Expired.",
                    code="proposal_expired",
                    recover="regenerate",
                ),
                403,
                "proposal_expired",
            ),
            (RuntimeError("Model failed."), 500, None),
        ):
            with self.subTest(exception=type(exception).__name__):
                handler = SimpleNamespace(
                    guard=Mock(side_effect=exception), send_json=Mock()
                )
                Handler.dispatch(handler, "POST")
                sent_status, payload = handler.send_json.call_args.args
                self.assertEqual(sent_status, status)
                self.assertEqual(payload.get("code"), code)
                self.assertEqual(payload.get("recover"), "regenerate" if code else None)
