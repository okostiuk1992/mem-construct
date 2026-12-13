"""Report the state, the utility, and the trace tables of a store."""

import json
from typing import Any

from mem_construct.classification.domain.catalog import (
    issue_key,
)
from mem_construct.memory.domain.labels import (
    NO_SCOPE_SOURCE,
    PROVISIONAL_SCOPE_SOURCES,
    prompt_named_domain,
)
from mem_construct.memory.domain.records import (
    STATUSES,
)
from mem_construct.memory.application.store_sharing import SharingStore


# The trace command prints these tables.
TRACE_TABLES = ("tasks", "events", "outcomes", "policy", "costs")


class ReportStore(SharingStore):
    def check_integrity(self) -> list[str]:
        """Run the SQLite quick check without changing the store."""
        return [
            row[0] for row in self.db.execute("PRAGMA quick_check") if row[0] != "ok"
        ]

    def project_activity(self) -> list[dict[str, Any]]:
        """List local memory changes and team transfers in reverse chronological order."""
        return [
            dict(row)
            for row in self.db.execute("""
            SELECT created,action,memory,seq,NULL AS task FROM memory_activity
            UNION ALL SELECT created,action,memory,seq,NULL FROM team_events
            UNION ALL SELECT d.created,CASE WHEN json_array_length(e.records)>0 THEN 'delivery' ELSE 'no delivery' END,
            NULL,e.seq,e.task FROM events e LEFT JOIN lookup_dates d ON d.lookup=e.seq
            UNION ALL SELECT d.created,CASE WHEN o.success THEN 'passed' ELSE 'failed' END,
            NULL,o.seq,o.task FROM outcomes o LEFT JOIN verdict_dates d ON d.outcome=o.seq
            ORDER BY created DESC,seq DESC""")
        ]

    def timeline(self) -> list[dict[str, Any]]:
        """Attach delivered IDs and unambiguous host sessions to local activity."""
        with self.db:
            self.db.execute("BEGIN")
            events = self.project_activity()
            sources = dict(self.db.execute("SELECT id,task FROM memories"))
            sessions = dict(
                self.db.execute("""
                SELECT task,min(session) FROM host_turns GROUP BY task
                HAVING count(DISTINCT session)=1""")
            )
            lookups = {
                row["seq"]: row
                for row in self.db.execute("""
                    SELECT e.seq,e.records,json_extract(e.result,'$.scopes') AS scopes,h.session
                    FROM events e LEFT JOIN (SELECT task,turn,min(session) AS session FROM host_turns GROUP BY task,turn HAVING count(*)=1) h ON h.task=e.task AND h.turn=e.event""")
            }
            for event in events:
                task = event["task"] or sources.get(event["memory"])
                event["source_task"] = task
                event["session"] = sessions.get(task)
                if event["action"] in ("delivery", "no delivery"):
                    row = lookups[event["seq"]]
                    event["session"] = row["session"] or sessions.get(task)
                    event["delivered"] = json.loads(row["records"])
                    event["domains"] = json.loads(row["scopes"] or "[]")
            return events

    def trace_tables(self) -> dict[str, list[dict]]:
        """Return the rows of the tables that record tasks, lookups, and verdicts."""
        return {
            table: [dict(row) for row in self.db.execute("SELECT * FROM " + table)]
            for table in TRACE_TABLES
        }

    def report(self) -> dict[str, dict[str, object]]:
        """Summarize how the agents used this store, from the first task to now."""
        # One read transaction gives all counts from the same snapshot.
        with self.db:
            self.db.execute("BEGIN")
            return self._report()

    def _verdict_proposal_counts(self) -> dict[str, object]:
        """Count proposed verdicts by status, and how often the user agreed."""
        counts = dict(
            self.db.execute(
                "SELECT status,count(*) FROM proposed_outcomes GROUP BY status"
            ).fetchall()
        )
        decided = sum(counts.get(s, 0) for s in ("confirmed", "changed", "rejected"))
        return {
            "pending": counts.get("pending", 0),
            "confirmed": counts.get("confirmed", 0),
            "changed": counts.get("changed", 0),
            "rejected": counts.get("rejected", 0),
            "agreement_rate": round(counts.get("confirmed", 0) / decided, 3)
            if decided
            else None,
        }

    def _report(self) -> dict[str, dict[str, object]]:
        def count(sql: str) -> int:
            return self.db.execute(sql).fetchone()[0]

        task_rows = self.db.execute("SELECT id,labels FROM tasks").fetchall()
        task_ids = [row[0] for row in task_rows]
        labels = [json.loads(row[1]) for row in task_rows]

        domains: dict[str, int] = {}
        for label in labels:
            for scope in label.get("scopes", []):
                domains[scope] = domains.get(scope, 0) + 1

        # The hook writes host_turns, and its event ID is the turn. The agent writes
        # the other events through the recall tool of the MCP server.
        events = self.db.execute(
            # Two sessions of one MEMORY_TASK can send the same turn ID, and they
            # share one event. EXISTS counts that event once.
            """SELECT e.task,e.records,EXISTS(SELECT 1 FROM host_turns h
            WHERE h.task=e.task AND h.turn=e.event) AS hook,
            l.in_scope_records FROM events e
            LEFT JOIN lookup_coverage l ON l.task=e.task AND l.event=e.event"""
        ).fetchall()
        hook = [row for row in events if row["hook"]]
        searches = [row for row in events if not row["hook"]]
        # A lookup from a store older than lookup_coverage has no count.
        covered = [row for row in hook if row["in_scope_records"] is not None]
        in_scope = [row for row in covered if row["in_scope_records"]]
        misses = [row for row in in_scope if not json.loads(row["records"])]

        first_queries = dict(
            self.db.execute(
                """SELECT task,json_extract(result,'$.query') FROM events
                WHERE seq IN (SELECT min(seq) FROM events GROUP BY task)"""
            ).fetchall()
        )
        no_domain_tasks = [
            task
            for task, label in zip(task_ids, labels)
            if label.get("scopes") == ["unknown"]
        ]
        by_scope_source: dict[str, int] = {}
        for label in labels:
            source = label.get("scope_source") or NO_SCOPE_SOURCE
            by_scope_source[source] = by_scope_source.get(source, 0) + 1
        issue_tasks = {
            task for task in task_ids if issue_key(first_queries.get(task) or "")
        }
        # The hook asks for the issue text when the first prompt named no domain.
        issue_requests = [
            task
            for task, label in zip(task_ids, labels)
            if task in issue_tasks and not prompt_named_domain(label)
        ]
        worked = {
            row[0]
            for row in self.db.execute("SELECT task FROM task_stops WHERE worked=1")
        }
        worked_with_issue_key = (worked - self._dismissed_tasks()) & issue_tasks

        # A changed-files label confirms a provisional label in the same family.
        provisional_confirmed = dict.fromkeys(PROVISIONAL_SCOPE_SOURCES, 0)
        provisional_replaced = dict.fromkeys(PROVISIONAL_SCOPE_SOURCES, 0)
        prompt_label_disagreed = 0
        for label in labels:
            families = self._families(label["scopes"])
            if "provisional_scopes" in label:
                shared = families & self._families(label["provisional_scopes"])
                counts = provisional_confirmed if shared else provisional_replaced
                source = label["provisional_source"]
                counts[source] += 1
            changed = label.get("changed_scopes")
            if changed and not families & self._families(changed):
                prompt_label_disagreed += 1

        delivered: set[int] = set()
        for row in events:
            delivered.update(json.loads(row["records"]))

        per_task: dict[str, int] = {}
        for row in searches:
            per_task[row["task"]] = per_task.get(row["task"], 0) + 1

        statuses = dict(
            self.db.execute(
                "SELECT status,count(*) FROM memories GROUP BY status"
            ).fetchall()
        )

        active = {
            row[0]
            for row in self.db.execute("SELECT id FROM memories WHERE status='active'")
        }

        accepted = count("SELECT count(*) FROM memories WHERE proof IS NOT NULL")
        rejected = count(
            "SELECT count(*) FROM memories WHERE status='forgotten' AND previous='candidate'"
        )

        verdicts = dict(
            self.db.execute(
                "SELECT success,count(*) FROM outcomes GROUP BY success"
            ).fetchall()
        )
        aliases = dict(
            self.db.execute(
                "SELECT status,count(*) FROM alias_proposals GROUP BY status"
            ).fetchall()
        )

        return {
            "tasks": {
                "total": len(labels),
                "from_hook": count("SELECT count(DISTINCT task) FROM host_turns"),
                "prompts": count("SELECT count(*) FROM host_turns"),
                "no_domain": domains.get("unknown", 0),
                "no_domain_with_issue_key": len(
                    issue_tasks.intersection(no_domain_tasks)
                ),
                "domains_from_recall": sum(
                    1
                    for label in labels
                    if label.get("scope_source") in PROVISIONAL_SCOPE_SOURCES
                ),
                "by_scope_source": dict(sorted(by_scope_source.items())),
                "issue_requests_sent": len(issue_requests),
                "issue_requests_followed": sum(
                    1 for task in issue_requests if per_task.get(task)
                ),
                "worked_with_issue_key": len(worked_with_issue_key),
                "worked_with_issue_key_no_domain": len(
                    worked_with_issue_key.intersection(no_domain_tasks)
                ),
                "provisional_confirmed": provisional_confirmed,
                "provisional_replaced": provisional_replaced,
                "prompt_label_disagreed": prompt_label_disagreed,
                "by_domain": dict(
                    sorted(domains.items(), key=lambda item: (-item[1], item[0]))
                ),
            },
            "retrieval": {
                "hook_lookups": len(hook),
                "hook_lookups_with_records": sum(
                    1 for row in hook if json.loads(row["records"])
                ),
                "hook_lookups_counted": len(covered),
                "hook_lookups_with_in_scope_records": len(in_scope),
                "hook_misses": len(misses),
                "agent_searches": len(searches),
                "tasks_with_repeat_searches": sum(
                    1 for n in per_task.values() if n > 1
                ),
                "active_records_never_delivered": len(active - delivered),
            },
            "records": {
                "by_status": {status: statuses.get(status, 0) for status in STATUSES},
                "accepted": accepted,
                "rejected": rejected,
                "acceptance_rate": round(accepted / (accepted + rejected), 3)
                if accepted + rejected
                else None,
                "without_domain": count(
                    """SELECT count(*) FROM memories
                    WHERE status IN ('candidate','active') AND scopes='["unknown"]'"""
                ),
                "active_with_check": count(
                    """SELECT count(*) FROM checks c JOIN memories m ON m.id=c.memory
                    WHERE m.status='active'"""
                ),
            },
            "reminders": {
                "sent": count("SELECT count(*) FROM submit_reminders"),
                # The hook sends a reminder only to a task without a record, so each
                # record of such a task came after its reminder.
                "with_submission": count(
                    """SELECT count(*) FROM submit_reminders r
                    WHERE EXISTS(SELECT 1 FROM memories m WHERE m.task=r.task)"""
                ),
            },
            "verdict_proposals": self._verdict_proposal_counts(),
            "outcomes": {
                "judged": sum(verdicts.values()),
                "passed": verdicts.get(1, 0),
                "failed": verdicts.get(0, 0),
            },
            "aliases": {
                status: aliases.get(status, 0)
                for status in ("pending", "accepted", "rejected")
            },
        }

    def utility(self, days: int | None = None) -> list[dict[str, Any]]:
        """Count the judged tasks that received each record before their verdict."""
        verdicts = {
            r["task"]: (bool(r["success"]), r["steps"])
            for r in self.db.execute("SELECT task,success,steps FROM outcomes")
        }

        delivered: dict[int, set[str]] = {}
        position: dict[str, int] = {}
        for r in self.db.execute(
            """SELECT e.task,e.records, d.created >= datetime('now',?) AS recent
            FROM events e LEFT JOIN lookup_dates d ON d.lookup=e.seq ORDER BY e.task,e.seq""",
            (f"-{days or 0} days",),
        ):
            position[r["task"]] = position.get(r["task"], 0) + 1
            if days is not None and not r["recent"]:
                continue
            verdict = verdicts.get(r["task"])
            # A search after the verdict did not influence that verdict.
            if verdict and position[r["task"]] > verdict[1]:
                continue
            for memory in json.loads(r["records"]):
                delivered.setdefault(memory, set()).add(r["task"])

        result = []
        for r in self.db.execute(
            "SELECT id,kind,status,text FROM memories ORDER BY id"
        ):
            tasks = delivered.get(r["id"], set())
            passed = sum(1 for t in tasks if verdicts.get(t, (None,))[0] is True)
            failed = sum(1 for t in tasks if verdicts.get(t, (None,))[0] is False)
            result.append(
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "status": r["status"],
                    "text": r["text"][:120],
                    "tasks": len(tasks),
                    "passed": passed,
                    "failed": failed,
                    "unjudged": len(tasks) - passed - failed,
                    "pass_rate": round(passed / (passed + failed), 3)
                    if passed + failed
                    else None,
                }
            )

        return result
