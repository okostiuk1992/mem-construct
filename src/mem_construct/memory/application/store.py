"""Run the use cases of the memory context.

Store owns the transactions and the SQLite persistence of records, tasks, and lookups.
"""

import copy
import json
import sqlite3
from contextlib import closing
import re
import subprocess
import sys
import uuid
from collections.abc import Collection, Iterable, Sequence
from typing import Any, NotRequired, TypedDict, cast

from mem_construct.classification.domain.catalog import (
    classify,
    rule_labels,
    scope_text,
    tagged_scopes,
    takes_lookup_domains,
    terms,
)
from mem_construct.embedding.infrastructure.embedder import (
    embed,
)
from mem_construct.memory.domain.labels import (
    RECALL_SOURCE,
    RECALL_TAG_SOURCE,
)
from mem_construct.memory.domain.policy import RankKey, within_margin
from mem_construct.memory.domain.sources import (
    SOURCE_DELIVERY_BYTES,
    linked_source,
)
from mem_construct.workspace.infrastructure.project import worktree_in_repository
from mem_construct.workspace.infrastructure.settings import (
    FIRST_LOOKUP_MARGIN_SETTING,
    FIXED_SETTINGS,
    recall_token_budget,
    vector_min_similarity,
)
from mem_construct.memory.application.store_connection import (
    MAX_COSINE_DISTANCE,
    RECORDS,
    pack,
)
from mem_construct.memory.application.store_tasks import MODE
from mem_construct.memory.application.store_evidence import EvidenceStore


# Each lookup with candidates picks up to three records. It keeps the records within
# FIRST_LOOKUP_MARGIN of the first one. A stuck lookup uses RETRY_ACTION.
# frozen-config.json records the evidence.
MARGIN_ACTION = "recall3"
RETRY_ACTION = "retry"
SAVED_QUERY_MAX_CHARS = 2000


FIRST_LOOKUP_MARGIN = float(FIXED_SETTINGS[FIRST_LOOKUP_MARGIN_SETTING])


STOP_WORDS = frozenset(
    "a an and are as at by for from in into is it of on or that the this to with".split()
)


# These words describe a coding request but rarely identify a project contract on their own.
INSTRUCTION_WORDS = frozenset(
    "add apply current existing fix function given implement input integer original project required result rule specified supplied unchanged use value".split()
)


# The active records of each source, in part order. A delivery adds them.
SOURCE_RECORDS = """SELECT s.source,m.id,m.text,m.kind,m.scopes,m.revision,x.verified AS example
 FROM record_sources s JOIN memories m ON m.id=s.memory LEFT JOIN examples x ON x.memory=m.id
 WHERE m.status='active' ORDER BY s.part,m.id"""


# The fallback reads this many neighbors and keeps the first active record.
VECTOR_NEIGHBORS = 8


def informative_words(text: str) -> set[str]:
    """Return the words of a request that can tie it to a record, with plural and singular.

    Stop words, instruction words, file names, and one-letter words carry no evidence.
    """
    words: set[str] = set()
    for word in terms(scope_text(text)):
        if len(word) > 1 and word not in STOP_WORDS and word not in INSTRUCTION_WORDS:
            words.update((word, word[:-1] if word.endswith("s") else word + "s"))
    return words


def reference_ids(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[^\W_]+(?:[-_][^\W_]+)*", text.casefold())
        if len(word) >= 4
        and any(c.isalpha() for c in word)
        and any(c.isdigit() for c in word)
    }


class RecallResult(TypedDict):
    task: str
    event: str
    action: str
    query: str
    scopes: list[str]
    records: list[dict[str, Any]]
    mode: str
    evidence_warnings: NotRequired[dict[str, str]]
    # The delivered records whose saved check is old and has no warning.
    stale_checks: NotRequired[list[int]]
    guidance: NotRequired[str]
    omitted_note_ids: NotRequired[list[int]]
    # The cosine similarity of each record that the vector fallback delivered.
    vector_scores: NotRequired[dict[str, float]]


def delivery_cost(record: dict[str, Any]) -> int:
    """Return the bytes that one record adds to a delivered record list.

    UTF-8 bytes conservatively bound byte-tokenized text without a tokenizer download.
    Each record adds its serialized size and two bytes of list separator. The sum over a
    list equals the size of the serialized list, because the brackets take the place of
    the last separator.
    """
    return len(json.dumps(record, ensure_ascii=True).encode()) + 2


def delivery_bytes(records: list[dict[str, Any]]) -> int:
    """Return the size of a delivered record list, as the recall budget counts it."""
    return sum(delivery_cost(record) for record in records)


def add_fitting_parts(
    delivered: list[dict[str, Any]], parts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return the delivery with each new part that fits SOURCE_DELIVERY_BYTES, in order.

    A part that does not fit is skipped, and a smaller later part can still fit.
    """
    kept = list(delivered)
    ids = {record["id"] for record in kept}
    used = delivery_bytes(kept)
    for part in parts:
        cost = delivery_cost(part)
        if part["id"] in ids or used + cost > SOURCE_DELIVERY_BYTES:
            continue
        kept.append(part)
        ids.add(part["id"])
        used += cost
    return kept


PREVIEW_EXCLUSIONS = 5


class RecallPreview(TypedDict):
    omitted: int
    scopes: list[str]
    source: str
    ranking: list[dict[str, Any]]
    evidence_warnings: dict[str, str]
    delivery: list[dict[str, Any]]
    size: int
    budget: int
    action: str


class Store(EvidenceStore):
    def _shares_informative_word(self, query: str) -> bool:
        """Whether an informative query word occurs in an active record or its example.

        The shipped ranking rejects such a word when it is too common. The task is then
        most likely a related task that needs no memory, so the guard skips the fallback.
        """
        words = sorted(informative_words(query))
        if not words:
            return False
        match = " OR ".join('"' + w + '"' for w in words)
        row = self.db.execute(
            """SELECT 1 FROM search JOIN memories ON id=search.rowid
            WHERE search MATCH ? AND status='active' LIMIT 1""",
            (match,),
        ).fetchone()
        return row is not None

    def _vector_fallback(
        self, query_vector: list[float]
    ) -> tuple[list[dict[str, Any]], dict[str, float]]:
        """Return the nearest active record above the similarity cutoff, and its score."""
        neighbors = self.db.execute(
            """SELECT memory,distance FROM vectors WHERE embedding MATCH ? AND k=?
            AND distance <= ? ORDER BY distance""",
            (pack(query_vector), VECTOR_NEIGHBORS, MAX_COSINE_DISTANCE),
        ).fetchall()

        # A KNN query accepts one ORDER BY term. Break equal distances by record ID.
        for memory, distance in sorted(neighbors, key=lambda n: (n[1], n[0])):
            row = self.db.execute(
                RECORDS + " WHERE m.id=? AND m.status='active'", (memory,)
            ).fetchone()
            if row is None:
                continue
            similarity = 1 - distance
            if similarity < vector_min_similarity():
                break
            records = self._select([dict(row)], 1, [])
            return records, {str(memory): round(similarity, 4)} if records else {}
        return [], {}

    def _rank(
        self,
        query: str,
        scopes: Iterable[str],
        use_domains: bool,
        focused: bool = False,
        requested: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        scored = self._scored_rank(query, scopes, use_domains, focused, requested)
        return [record for _, record in scored]

    def _scored_rank(
        self,
        query: str,
        scopes: Iterable[str],
        use_domains: bool,
        focused: bool = False,
        requested: Collection[str] = (),
    ) -> list[tuple[RankKey, dict[str, Any]]]:
        """Return the ranked records, best first, each with its rank key."""
        tokens = terms(scope_text(query) if focused else query)
        references = reference_ids(query)
        tokens = [
            w for w in tokens if len(w) > 1 and (not focused or w not in STOP_WORDS)
        ][:160]

        # Include reference components even when a long request exceeds the prose limit.
        reference_terms = [w for ref in sorted(references) for w in terms(ref)]
        words = list(dict.fromkeys(reference_terms + tokens))[:80]
        wanted_words = set(words)

        # Group an English plural only when the query supplies its exact singular.
        roots = {
            w: w[:-1] if w.endswith("s") and w[:-1] in wanted_words else w
            for w in words
        }

        phrases = set(zip(tokens, tokens[1:]))
        hits = {}
        rows = {}

        if words:
            match = " OR ".join('"' + w + '"' for w in words)
            for i, r in enumerate(
                self.db.execute(
                    RECORDS
                    + """ JOIN search ON search.rowid=m.id
                       WHERE search MATCH ? AND m.status='active' ORDER BY rank,search.rowid""",
                    (match,),
                )
            ):
                hits[r["id"]] = 1 / (i + 1)
                rows[r["id"]] = r

        wanted = set(scopes) - {"unknown", "project"}
        eligible_scopes = set(requested)
        if eligible_scopes:
            eligible_scopes.update(self._families(requested))
            eligible_scopes.update(
                s for s, node in self.nodes.items() if node.get("parent") in requested
            )

        scoped = set(eligible_scopes)
        if use_domains and wanted:
            families = self._families(wanted)
            scoped.update(k for k in self.nodes if self._families([k]) & families)

        if scoped:
            for r in self.db.execute(
                RECORDS
                + """ WHERE m.status='active' AND EXISTS(
                SELECT 1 FROM json_each(m.scopes) WHERE value IN (SELECT value FROM json_each(?)))""",
                (json.dumps(sorted(scoped)),),
            ):
                rows[r["id"]] = r

        common = {}
        active_count = None
        ranked = []
        for r in rows.values():
            ids = set(json.loads(r["scopes"]))
            exact = wanted & ids
            related = self._families(wanted) & self._families(ids)
            score = hits.get(r["id"], 0)
            matched_refs = (
                references.intersection(reference_ids(r["example"]))
                if references and r["example"]
                else set()
            )

            if focused and score:
                content = [
                    w
                    for w in terms(r["text"] + " " + (r["example"] or ""))
                    if w not in STOP_WORDS and len(w) > 1
                ]
                shared = wanted_words.intersection(content)

                if (
                    not matched_refs
                    and len(words) > 2
                    and not ids & eligible_scopes
                    and not (use_domains and (exact or related))
                ):
                    informative = {roots[w] for w in shared - INSTRUCTION_WORDS}
                    if shared and not informative:
                        continue
                    if len(informative) == 1:
                        word = next(iter(informative))
                        if word not in common:
                            variants = [w for w in words if roots[w] == word]
                            n = self.db.execute(
                                """SELECT count(*) FROM search JOIN memories ON id=search.rowid
                            WHERE search MATCH ? AND status='active'""",
                                (" OR ".join('"' + w + '"' for w in variants),),
                            ).fetchone()[0]
                            if active_count is None:
                                active_count = self.db.execute(
                                    "SELECT count(*) FROM memories WHERE status='active'"
                                ).fetchone()[0]
                            common[word] = n >= 2 and n * 4 >= active_count
                        if common[word]:
                            continue

                coverage = len(shared) + len(
                    phrases.intersection(zip(content, content[1:]))
                )
                score = (coverage + score / 2) / len(words)

            if use_domains and (exact or related):
                score += 2 if exact else 0.65
            if score or ids & eligible_scopes:
                ranked.append((len(matched_refs), score, r["id"], dict(r)))

        # Identical evidence can enter the store from independent tasks.
        unique: dict[
            tuple[str, str, str, str | None], tuple[RankKey, dict[str, Any]]
        ] = {}
        for refs, score, _, record in sorted(ranked, reverse=True):
            key = (record["kind"], record["scopes"], record["text"], record["example"])
            unique.setdefault(key, ((refs, score), record))

        return list(unique.values())

    def _select(
        self,
        ranked: list[dict[str, Any]],
        count: int,
        cover: Sequence[str],
        budget_bytes: int | None = None,
    ) -> list[dict[str, Any]]:
        budget = recall_token_budget() if budget_bytes is None else budget_bytes

        def fit(order: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
            kept: list[dict[str, Any]] = []
            remaining = budget
            for record in order:
                if len(kept) >= limit:
                    break
                cost = delivery_cost(record)
                if cost <= remaining:
                    kept.append(record)
                    remaining -= cost
            return kept

        if not cover:
            return fit(ranked, count)

        candidates: list[tuple[dict[str, Any], set[str], set[str], int]] = []
        for record in ranked:
            ids = set(json.loads(record["scopes"]))
            direct = ids.intersection(cover)
            related = {
                s
                for s in cover
                if (
                    self.nodes.get(s, {}).get("parent") in ids
                    and self.nodes[s]["parent"] not in cover
                )
                or any(
                    self.nodes.get(i, {}).get("parent") == s and i not in cover
                    for i in ids
                )
            }
            if direct or related:
                candidates.append(
                    (record, direct, direct | related, delivery_cost(record))
                )

        def select_scopes(
            options: list[tuple[dict[str, Any], set[str], set[str], int]],
        ) -> tuple[list[dict[str, Any]], set[str]]:
            selected = []
            covered: set[str] = set()
            remaining = budget

            for scope in cover:
                if scope in covered:
                    continue
                choices = [
                    item
                    for item in options
                    if scope in item[2] and item[3] <= remaining
                ]
                if choices:
                    record, _, applies, cost = next(
                        (item for item in choices if scope in item[1]), choices[0]
                    )
                    selected.append(record)
                    covered.update(applies)
                    remaining -= cost

            return selected, covered

        selected, covered = select_scopes(candidates)
        if selected and len(cover) == 1:
            # One domain has no other domain to cover. Its other records fill the
            # remaining slots. The margin step of a lookup then trims them.
            rest = [item[0] for item in candidates if item[0] is not selected[0]]
            return fit(selected + rest, count)
        if selected and len(covered) < len(cover):
            # A long first rule can crowd out another domain. Try a smaller complete set.
            compact = sorted(candidates, key=lambda item: item[3] / len(item[2]))
            alternative, covered_alternative = select_scopes(compact)
            if len(covered_alternative) > len(covered):
                return alternative

        return selected or fit(ranked, count)

    def _attach_notes(self, result: RecallResult) -> None:
        """Give verified claims priority. Include only complete, current user notes."""
        records = result["records"]
        if not records:
            return
        notes = dict(
            self.db.execute(
                "SELECT memory,note FROM recall_notes WHERE memory IN (SELECT value FROM json_each(?))",
                (json.dumps([r["id"] for r in records]),),
            )
        )
        if not notes:
            return
        remaining = self._delivery_budget(records) - delivery_bytes(records)
        for record in records:
            if record["id"] in notes:
                note = notes[record["id"]]
                cost = delivery_cost({**record, "user_note": note}) - delivery_cost(
                    record
                )
                if cost <= remaining:
                    record["user_note"] = note
                    remaining -= cost
                else:
                    result.setdefault("omitted_note_ids", []).append(record["id"])

    def _delivery_budget(self, records: list[dict[str, Any]]) -> int:
        if self._record_sources([r["id"] for r in records]):
            return SOURCE_DELIVERY_BYTES
        return recall_token_budget()

    def _replay(self, result: dict[str, Any], mode: str) -> RecallResult:
        # Preserve the historical event. A retried delivery must use current verified evidence.
        refreshed = []
        for previous in result["records"]:
            if not self.db.execute(
                "SELECT 1 FROM memories WHERE id=?", (previous["id"],)
            ).fetchone():
                continue
            record = self.inspect(previous["id"])
            while record["replaced_by"] and record["status"] in (
                "superseded",
                "forgotten",
            ):
                if not self.db.execute(
                    "SELECT 1 FROM memories WHERE id=?", (record["replaced_by"],)
                ).fetchone():
                    break
                record = self.inspect(record["replaced_by"])
            if record["status"] != "active":
                continue
            current = {
                k: record[k] for k in ("id", "text", "kind", "scopes", "revision")
            }
            if "example" in previous or record["example"] is not None:
                current["example"] = record["example"]
            if current not in refreshed:
                refreshed.append(current)

        # A delivery that holds source parts had the larger budget of a source delivery.
        refreshed = self._select(
            refreshed, len(refreshed), [], self._delivery_budget(refreshed)
        )
        replay = cast(RecallResult, {**result, "mode": mode, "records": refreshed})
        self._attach_notes(replay)
        return replay

    def _lookup_scopes(
        self, labels: dict[str, Any], query: str, seq: int
    ) -> tuple[list[str], list[str], list[str]]:
        """Return the scopes, the cover scopes, and the preferred scopes of one lookup."""
        scopes = labels["scopes"]
        requested = labels.get("requested_scopes", [])
        tagged = tagged_scopes(query, self.nodes)
        if seq:
            # Use the new search terms. A follow-up can cross the initial task boundary.
            scopes = tagged or rule_labels(query, self.nodes)[1]
            requested = scopes
        cover = requested if len(requested) > 1 else []
        prefer = cover or [s for s in tagged or () if s not in ("unknown", "project")]
        return scopes, cover, prefer

    def _fallback_can_run(self, labels: dict[str, Any], query: str) -> bool:
        """Whether the vector fallback can run on the first lookup of a domain-mode task.

        It runs only when the shipped ranking finds nothing and the guard does not block it.
        This check reads the store outside the write transaction, so the query is embedded
        only when the vector search can deliver a record.
        """
        scopes, _, prefer = self._lookup_scopes(labels, query, 0)
        if self._rank(query, scopes, True, True, prefer):
            return False
        return not self._shares_informative_word(query)

    def preview_recall(self, prompt: str) -> RecallPreview:
        """Run the first lookup in an isolated copy. Discard its task and events."""
        if not prompt.strip():
            raise ValueError("Supply a sample prompt.")
        labels = classify(prompt, self.nodes)
        scratch = copy.copy(self)
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            self.db.backup(db)
            scratch.db = db
            task = uuid.uuid4().hex
            with db:
                db.execute(
                    "INSERT INTO tasks VALUES(?,?,?)", (task, json.dumps(labels), MODE)
                )

            scopes, _, prefer = scratch._lookup_scopes(labels, prompt, 0)
            ranked = scratch._scored_rank(prompt, scopes, True, True, prefer)
            if not ranked and scratch._fallback_can_run(labels, prompt):
                scratch._open_vectors()
                scratch.index_vectors()
            result = scratch.recall(task, prompt)
            scores = {r["id"]: key for key, r in ranked}
            positions = {memory: index for index, memory in enumerate(scores)}
            delivered = result["records"]
            chosen = {r["id"] for r in delivered}
            included = json.dumps(sorted(chosen | scores.keys()))
            rows = db.execute(
                """SELECT id,status,text FROM memories WHERE id IN (SELECT value FROM json_each(?))
                OR id IN (SELECT id FROM memories WHERE status IN ('active','candidate')
                    AND id NOT IN (SELECT value FROM json_each(?)) ORDER BY id DESC LIMIT ?) ORDER BY id""",
                (included, included, PREVIEW_EXCLUSIONS),
            )
            ranking: list[dict[str, Any]] = []
            for row in rows:
                key = scores.get(row["id"])
                selected = row["id"] in chosen
                if row["status"] != "active":
                    reason = "Only active memories qualify."
                elif str(row["id"]) in result.get("vector_scores", {}):
                    reason = "The vector search selected this memory."
                elif selected and not key:
                    reason = "The delivered source includes this memory."
                elif selected:
                    reason = "The memory met the ranking and delivery rules."
                elif key:
                    reason = "The selection limit, score margin, domain coverage or byte budget excluded this match."
                else:
                    reason = "The search found no distinct eligible match."
                ranking.append(
                    {**dict(row), "key": key, "reason": reason, "selected": selected}
                )
            ranking.sort(key=lambda item: positions.get(item["id"], len(positions)))
            return RecallPreview(
                omitted=db.execute("SELECT count(*) FROM memories").fetchone()[0]
                - len(ranking),
                scopes=scopes,
                source=str(labels["scope_source"]),
                ranking=ranking,
                delivery=delivered,
                evidence_warnings=result.get("evidence_warnings", {}),
                size=delivery_bytes(delivered),
                budget=scratch._delivery_budget(delivered),
                action=result["action"],
            )

    def recall(
        self, task: str, query: str, event: str | None = None, stuck: bool = False
    ) -> RecallResult:
        result = self._record_lookup(task, query, event, stuck)
        # Recompute warnings on retries. Git reads must stay outside the write transaction.
        ids = [r["id"] for r in result["records"]]
        warnings = self.evidence_warnings(ids)
        if warnings:
            result["evidence_warnings"] = warnings
        # A failed check already has a warning, so the agent does not run it again.
        stale = [
            memory
            for memory in self._stale_delivered_checks(ids)
            if str(memory) not in warnings
        ]
        if stale:
            result["stale_checks"] = stale
        return result

    def _stale_delivered_checks(self, memories: list[int]) -> list[int]:
        try:
            return [check["memory"] for check in self.stale_checks(memories)]
        except (OSError, subprocess.CalledProcessError, UnicodeError) as exc:
            # The store already counts these records as delivered, so return them.
            print(
                f"Git could not compare the saved checks ({type(exc).__name__}). "
                "The recall does not list stale checks.",
                file=sys.stderr,
            )
            return []

    def _record_lookup(
        self, task: str, query: str, event: str | None, stuck: bool
    ) -> RecallResult:
        if not query.strip():
            raise ValueError("Supply a recall query.")

        event = event or uuid.uuid4().hex
        query_vector = None

        if not stuck:
            # The vector fallback applies to the first lookup of a domain-mode task. Embed
            # outside the write transaction, and check the conditions again inside it. If
            # another process changes the records between the two checks, this lookup has
            # no query vector and delivers no fallback record.
            first = self.db.execute(
                """SELECT mode,labels FROM tasks WHERE id=? AND NOT EXISTS(
                SELECT 1 FROM events WHERE task=tasks.id)""",
                (task,),
            ).fetchone()
            if (
                first
                and first[0] == MODE
                and self._fallback_can_run(json.loads(first[1]), query)
            ):
                vectors = embed([query[:2000]])
                query_vector = vectors[0] if vectors else None

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            t = self.one("SELECT * FROM tasks WHERE id=?", (task,))
            prior = self.db.execute(
                "SELECT result FROM events WHERE task=? AND event=?", (task, event)
            ).fetchone()

            if t["mode"] != MODE:
                raise ValueError(
                    f"Task {task} uses the {t['mode']} mode, which mem-construct no longer "
                    "supports. Start a new task."
                )
            if prior:
                return self._replay(json.loads(prior[0]), t["mode"])

            labels, mode = json.loads(t["labels"]), t["mode"]
            seq = self.one("SELECT count(*) AS n FROM events WHERE task=?", (task,))[
                "n"
            ]
            size = self.one("SELECT count(*) AS n FROM memories WHERE status='active'")[
                "n"
            ]
            scopes, cover, prefer = self._lookup_scopes(labels, query, seq)
            parts = [labels["kind"], min(seq, 2), bool(stuck), min(size // 10, 5)]
            state = json.dumps(parts + [mode, bool(cover)])

            scored = self._scored_rank(query, scopes, True, True, prefer)
            candidates = [record for _, record in scored]
            if cover:
                action = "cover"
            elif stuck:
                action = RETRY_ACTION
            elif candidates:
                # A lookup sends the best ranked record and the records within the
                # margin, with no policy choice. It skips only when the shipped
                # ranking finds no record.
                action = MARGIN_ACTION
            else:
                action = "skip"

            ranked = candidates
            if action == RETRY_ACTION and not candidates:
                initial = self.db.execute(
                    "SELECT result FROM events WHERE task=? ORDER BY seq LIMIT 1",
                    (task,),
                ).fetchone()
                if initial:
                    retry_query = query + " " + json.loads(initial[0]).get("query", "")
                    ranked = self._rank(retry_query, scopes, True, True)
            if action == RETRY_ACTION and seq and ranked:
                seen = {
                    r[0]
                    for r in self.db.execute(
                        """SELECT DISTINCT value FROM events,json_each(events.records)
                    WHERE task=?""",
                        (task,),
                    )
                }
                fresh = [r for r in ranked if r["id"] not in seen]
                last = json.loads(
                    self.one(
                        "SELECT result FROM events WHERE task=? ORDER BY seq DESC LIMIT 1",
                        (task,),
                    )["result"]
                )
                if terms(last["query"]) == terms(query):
                    ranked = fresh or ranked
                elif ranked[0]["id"] in seen and fresh:
                    ranked = [ranked[0], *fresh]

            count = {MARGIN_ACTION: 3, RETRY_ACTION: 2, "cover": 1, "skip": 0}[action]
            records = self._select(ranked, count, prefer) if count else []
            if action == MARGIN_ACTION:
                keys = {record["id"]: key for key, record in scored}
                kept = within_margin(
                    [keys[r["id"]] for r in records], FIRST_LOOKUP_MARGIN
                )
                records = [records[i] for i in kept]

            vector_scores: dict[str, float] = {}
            if (
                query_vector is not None
                and not seq
                and not candidates
                and not self._shares_informative_word(query)
            ):
                # The shipped ranking found nothing. Deliver the nearest record above the cutoff.
                records, vector_scores = self._vector_fallback(query_vector)
            records = self._deliver_sources(records)

            result: RecallResult = {
                "task": task,
                "event": event,
                "action": action,
                "query": query[:SAVED_QUERY_MAX_CHARS],
                "scopes": scopes,
                "records": records,
                "mode": mode,
            }
            if vector_scores:
                result["vector_scores"] = vector_scores

            # The hook records its turn before its lookup. A later prompt of a long
            # session can change the topic, so only an agent recall relabels a task.
            from_hook = self.db.execute(
                "SELECT 1 FROM host_turns WHERE task=? AND turn=?", (task, event)
            ).fetchone()
            if seq and not from_hook and takes_lookup_domains(labels, scopes):
                # A first prompt such as an issue key names no domain. The task takes the
                # domains of the first agent recall that names them, with words or a tag.
                tagged = tagged_scopes(query, self.nodes) is not None
                source = RECALL_TAG_SOURCE if tagged else RECALL_SOURCE
                relabeled = {**labels, "scopes": scopes, "scope_source": source}
                self.db.execute(
                    "UPDATE tasks SET labels=? WHERE id=?",
                    (json.dumps(relabeled), task),
                )

            # The report separates a miss from a lookup that had no record to find.
            self.db.execute(
                "INSERT INTO lookup_coverage(task,event,in_scope_records) VALUES(?,?,?)",
                (task, event, self._count_in_scope_records(scopes)),
            )
            self.db.execute(
                "INSERT INTO events(task,event,state,action,records,result) VALUES(?,?,?,?,?,?)",
                (
                    task,
                    event,
                    state,
                    action,
                    json.dumps([r["id"] for r in records]),
                    json.dumps(result),
                ),
            )

            # Keep editable user notes out of the historical event.
            self._attach_notes(result)
            return result

    def _record_sources(self, memories: Sequence[int]) -> dict[int, str]:
        """Return the source of each record that has one."""
        found = self.db.execute(
            """SELECT memory,source FROM record_sources
            WHERE memory IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(memories)),),
        )
        return {memory: source for memory, source in found}

    def _deliver_sources(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add the other parts of each delivered source, and the parts of a linked source.

        The delivered records stay first. Then each source adds its other active parts, in
        part order, while the delivery fits SOURCE_DELIVERY_BYTES. A part that does not fit
        is skipped, and a smaller later part can still fit. Then the source that the first
        source links to, for example a later conversation that amends it, adds its parts.
        """
        placed = self._record_sources([r["id"] for r in records])
        if not placed:
            return records

        parts: dict[str, list[dict[str, Any]]] = {}
        for row in self.db.execute(SOURCE_RECORDS):
            record = dict(row)
            parts.setdefault(record.pop("source"), []).append(record)

        delivered = list(records)
        sources = list(
            dict.fromkeys(placed[r["id"]] for r in records if r["id"] in placed)
        )
        for source in sources:
            delivered = add_fitting_parts(delivered, parts.get(source, []))

        first = placed.get(records[0]["id"])
        if first is not None:
            texts = {
                source: "\n".join(record["text"] for record in pieces)
                for source, pieces in parts.items()
            }
            linked = linked_source(first, texts)
            if linked is not None:
                delivered = add_fitting_parts(delivered, parts[linked])
        return delivered

    def _count_in_scope_records(self, scopes: Sequence[str]) -> int:
        """Count the active records that the lookup can find by its scopes.

        A lookup with domains can find the records of their families. A lookup without a
        domain searches the whole store, so it can find each active record.
        """
        wanted = self._families(set(scopes) - {"unknown", "project"})
        if not wanted:
            return self.one("SELECT count(*) AS n FROM memories WHERE status='active'")[
                "n"
            ]

        in_family = wanted | {k for k in self.nodes if self._families([k]) & wanted}
        return self.db.execute(
            """SELECT count(*) FROM memories m WHERE m.status='active' AND EXISTS(
            SELECT 1 FROM json_each(m.scopes) WHERE value IN (SELECT value FROM json_each(?)))""",
            (json.dumps(sorted(in_family)),),
        ).fetchone()[0]


def open_task_store(project: str, task: str, *, vectors: bool = False) -> Store | None:
    """Open the store in the worktree of a task, or return None when it is gone.

    The MCP server and the shell of the agent can be in another worktree.
    """
    store = Store(project, vectors=vectors)
    root = store.task_worktree(task)
    if root == store.root:
        return store
    store.close()
    # Another repository can use the folder of a removed worktree.
    if worktree_in_repository(root, project) != root:
        return None
    return Store(root, vectors=vectors)
