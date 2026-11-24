"""Persist project experience and adapt the published MemCon bandit for coding tasks."""

import array
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from .policy import choose_adaptive_action

from .catalog import (
    EMBED_BATCH,
    EMBEDDER_ID,
    EMBEDDING_DIM,
    KINDS as KIND_WORDS,
    catalog,
    classify,
    label_words,
    overlapping_domain,
    read_catalog,
    embed,
    rule_labels,
    scope_ids,
    scope_text,
    tagged_scopes,
    terms,
)

ACTIONS = {
    "recall1": 0.5,
    "recall2": 0.5,
    "recall3": 0.5,
    "procedure": 0.3,
    "retry": 0.1,
    "consolidate": 0.0,
    "forget": -0.1,
    "skip": -0.2,
    "cover": 0.5,
}
MODES = ("off", "fixed", "rules", "laya", "domain")
# A pitfall records a verified failure cause, for example a helper that a fresh checkout leaves unchanged.
KINDS = ("fact", "procedure", "decision", "fix", "rule", "pitfall")
STOP_WORDS = frozenset(
    "a an and are as at by for from in into is it of on or that the this to with".split()
)
# These words describe a coding request but rarely identify a project contract on their own.
INSTRUCTION_WORDS = frozenset(
    "add apply current existing fix function given implement input integer original project required result rule specified supplied unchanged use value".split()
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, labels TEXT NOT NULL, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
 text TEXT NOT NULL, evidence TEXT NOT NULL, revision TEXT NOT NULL, scopes TEXT NOT NULL,
 kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'candidate', pinned INTEGER NOT NULL DEFAULT 0,
 previous TEXT, replaced_by INTEGER REFERENCES memories(id), proof TEXT, UNIQUE(task,text));
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id), event TEXT NOT NULL,
 state TEXT NOT NULL, action TEXT NOT NULL, records TEXT NOT NULL, result TEXT NOT NULL, UNIQUE(task,event));
CREATE TABLE IF NOT EXISTS outcomes(seq INTEGER PRIMARY KEY, task TEXT UNIQUE REFERENCES tasks(id),
 success INTEGER NOT NULL, evidence TEXT NOT NULL, steps INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS policy(state TEXT, action TEXT, q REAL, PRIMARY KEY(state,action));
CREATE TABLE IF NOT EXISTS examples(memory INTEGER PRIMARY KEY REFERENCES memories(id), proposed TEXT, verified TEXT);
CREATE TABLE IF NOT EXISTS costs(task TEXT PRIMARY KEY REFERENCES tasks(id), uncached INTEGER NOT NULL CHECK(uncached>=0));
CREATE TABLE IF NOT EXISTS checks(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 command TEXT NOT NULL, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS host_turns(task TEXT REFERENCES tasks(id),session TEXT,turn TEXT,transcript TEXT,
 PRIMARY KEY(session,turn));
CREATE TABLE IF NOT EXISTS proposed_checks(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 command TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alias_proposals(id INTEGER PRIMARY KEY, task TEXT REFERENCES tasks(id),
 domain TEXT NOT NULL, alias TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', UNIQUE(domain,alias));
CREATE INDEX IF NOT EXISTS events_task_seq ON events(task,seq);
CREATE INDEX IF NOT EXISTS events_state ON events(state);
CREATE TRIGGER IF NOT EXISTS index_new_example AFTER INSERT ON examples WHEN new.verified IS NOT NULL BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=new.memory)||char(10)||new.verified WHERE rowid=new.memory;
END;
CREATE TRIGGER IF NOT EXISTS index_changed_example AFTER UPDATE OF verified ON examples BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=new.memory)||coalesce(char(10)||new.verified,'') WHERE rowid=new.memory;
END;
CREATE TRIGGER IF NOT EXISTS unindex_example AFTER DELETE ON examples BEGIN
 UPDATE search SET text=(SELECT text FROM memories WHERE id=old.memory) WHERE rowid=old.memory;
END;
"""
RECORDS = """SELECT m.id,m.text,m.kind,m.scopes,m.revision,x.verified AS example
 FROM memories m LEFT JOIN examples x ON x.memory=m.id"""
# The vector index is derived from active records. sources holds the digest of the text
# that each vector encodes, so a changed example or embedder triggers a new vector.
VECTOR_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS vector_model(id INTEGER PRIMARY KEY CHECK(id=1), model TEXT NOT NULL)",
    f"""CREATE VIRTUAL TABLE IF NOT EXISTS vectors USING vec0(memory INTEGER PRIMARY KEY,
 embedding float[{EMBEDDING_DIM}] distance_metric=cosine)""",
    """CREATE TABLE IF NOT EXISTS vector_sources(memory INTEGER PRIMARY KEY REFERENCES memories(id),
 digest TEXT NOT NULL)""",
)
# Phase 2 tuned this similarity on the dev split for the selected embedder.
VECTOR_MIN_SIMILARITY = 0.35
# The fallback reads this many neighbors and keeps the first active record.
VECTOR_NEIGHBORS = 8


def retrieval_setting() -> str:
    value = os.getenv("MEMORY_RETRIEVAL", "lexical")
    if value not in ("lexical", "hybrid"):
        raise ValueError("MEMORY_RETRIEVAL must be lexical or hybrid.")
    return value


def initial_skip_setting() -> bool:
    """Whether the learned first lookup may skip when the shipped ranking finds a record.

    With "empty", the default, the first lookup skips only when the ranking finds no
    record. In the 100-task run, each skip that had a candidate had the expected record
    first. "learned" lets the policy skip, as before.
    """
    value = os.getenv("MEMORY_INITIAL_SKIP", "empty")
    if value not in ("learned", "empty"):
        raise ValueError("MEMORY_INITIAL_SKIP must be learned or empty.")
    return value == "learned"


def learned_wording_setting() -> bool:
    """Whether the ranking also matches the wording of earlier verified tasks.

    With "on", a task that passed teaches its first query to the record that a follow-up
    search found, or to the single record of the vector fallback. The default is "off".
    """
    value = os.getenv("MEMORY_LEARNED_WORDING", "off")
    if value not in ("off", "on"):
        raise ValueError("MEMORY_LEARNED_WORDING must be off or on.")
    return value == "on"


def domain_proposals_setting() -> bool:
    """Whether the hook asks the agent to propose aliases when no domain matched.

    A proposal changes no retrieval until the user accepts it. The default is "off".
    """
    value = os.getenv("MEMORY_DOMAIN_PROPOSALS", "off")
    if value not in ("off", "on"):
        raise ValueError("MEMORY_DOMAIN_PROPOSALS must be off or on.")
    return value == "on"


# A proposed check is an argument list. The user reads it before it runs.
CHECK_MAX_PARTS, CHECK_MAX_CHARS = 32, 2000


def checked_command(command: object) -> list[str]:
    """Validate a proposed check command. It runs without a shell."""
    if (
        not isinstance(command, list)
        or not 1 <= len(command) <= CHECK_MAX_PARTS
        or not all(isinstance(part, str) and part for part in command)
        # A control character can hide part of the command on the screen of the user.
        or not all(part.isprintable() for part in command)
        or sum(len(part) for part in command) > CHECK_MAX_CHARS
    ):
        raise ValueError(
            f"Give the check as 1 to {CHECK_MAX_PARTS} non-empty, printable arguments "
            f"of at most {CHECK_MAX_CHARS} characters in total."
        )
    return list(command)


# prompt_query adds these lines to a prompt. The rest is the words of the user.
PROMPT_SUFFIXES = ("\nMatching verified rule: ", "\nVerified example reference: ")
# An alias is a short phrase that a task uses for a domain.
ALIAS_MAX_WORDS, ALIAS_MAX_CHARS, ALIASES_PER_PROPOSAL = 3, 40, 3
# Words that occur in tasks of every domain. An alias of only these words labels any task.
GENERIC_ALIAS_WORDS = frozenset(
    terms(" ".join(KIND_WORDS.values()))
    + """a an and or the for to of in on at by with from into is are be this that it
    code bug error issue task change update test tests file files function class module
    project service data value values new old""".split()
)


def wording_words(text: str) -> set[str]:
    """Return the words of a request that a record can learn: no stop or instruction words."""
    return {
        w
        for w in terms(scope_text(text))
        if len(w) > 1 and w not in STOP_WORDS and w not in INSTRUCTION_WORDS
    }


def vector_guard_setting() -> bool:
    value = os.getenv("MEMORY_VECTOR_GUARD", "off")
    if value not in ("off", "on"):
        raise ValueError("MEMORY_VECTOR_GUARD must be off or on.")
    return value == "on"


def informative_words(text: str) -> set[str]:
    """Return the words of a request that can tie it to a record, with plural and singular.

    Stop words, instruction words, file names, and one-letter words carry no evidence.
    """
    words: set[str] = set()
    for word in terms(scope_text(text)):
        if len(word) > 1 and word not in STOP_WORDS and word not in INSTRUCTION_WORDS:
            words.update((word, word[:-1] if word.endswith("s") else word + "s"))
    return words


def vector_min_similarity() -> float:
    value = float(os.getenv("MEMORY_VECTOR_MIN_SIMILARITY", str(VECTOR_MIN_SIMILARITY)))
    if not 0 <= value <= 1:
        raise ValueError("MEMORY_VECTOR_MIN_SIMILARITY must be between 0 and 1.")
    return value


def vector_text(record) -> str:
    """Return the text that a record's vector encodes: the claim and its verified example."""
    return record["text"] + ("\n" + record["example"] if record["example"] else "")


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def pack(vector: list[float]) -> bytes:
    """Store a unit-length float32 vector. Float16 embedders return norms near 1."""
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return array.array("f", (x / norm for x in vector)).tobytes()


def git(cwd, *args):
    return subprocess.check_output(
        ["git", "-C", str(cwd), *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


def reference_ids(text):
    return {
        word
        for word in re.findall(r"[^\W_]+(?:[-_][^\W_]+)*", text.casefold())
        if len(word) >= 4
        and any(c.isalpha() for c in word)
        and any(c.isdigit() for c in word)
    }


def read_small_text(path, limit):
    """Read a complete regular file without following its final symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
                return ""
            data = os.read(fd, limit + 1)
            return data.decode("utf-8") if len(data) == info.st_size else ""
        finally:
            os.close(fd)
    except (OSError, UnicodeError):
        return ""


class RecallResult(TypedDict):
    task: str
    event: str
    action: str
    query: str
    scopes: list[str]
    records: list[dict[str, Any]]
    mode: str
    document_rule_id: NotRequired[int]
    guidance: NotRequired[str]
    # The cosine similarity of each record that the vector fallback delivered.
    vector_scores: NotRequired[dict[str, float]]


def store_folder(cwd: str | Path = ".", state: str | Path | None = None) -> Path:
    """Return the store folder of a repository. Linked worktrees share one folder."""
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    digest = hashlib.sha256(os.fsencode(Path(common).resolve())).hexdigest()
    base = Path(
        state
        or os.getenv("MEMORY_STATE")
        or Path.home() / ".local/state/project-memory"
    )
    return base / digest


def atomic(path: Path, content: str) -> None:
    """Replace the file in one step. A replaced file keeps its permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(content)
    if path.exists():
        os.chmod(f.name, stat.S_IMODE(path.stat().st_mode))
    os.replace(f.name, path)


# The repository settings file is next to the store, so every worktree reads the same
# values. A process environment variable overrides the value in the file.
SETTINGS_FILE = "settings.json"
PROFILE_SETTINGS = (
    "MEMORY_CATALOG",
    "MEMORY_CLASSIFIER",
    "MEMORY_RECALL_TOKEN_BUDGET",
    "MEMORY_ADAPTIVE_POLICY",
    "MEMORY_ADAPTIVE_INITIAL",
    "MEMORY_RETRIEVAL",
    "MEMORY_VECTOR_MIN_SIMILARITY",
    "MEMORY_VECTOR_GUARD",
    "MEMORY_INITIAL_SKIP",
    "MEMORY_LEARNED_WORDING",
    "MEMORY_DOMAIN_PROPOSALS",
    "MEMORY_SOCKET",
)
# Machine paths, not profile values. A new profile keeps them from the current file.
MACHINE_SETTINGS = ("MEMORY_CATALOG", "MEMORY_SOCKET")
PROFILES: dict[str, dict[str, str]] = {
    "default": {},
    # The leader of the live comparisons: harness-filenames+minilm-l6-guarded.
    "guarded": {
        "MEMORY_CLASSIFIER": "rules-modules",
        "MEMORY_RETRIEVAL": "hybrid",
        "MEMORY_VECTOR_GUARD": "on",
        "MEMORY_DOMAIN_PROPOSALS": "on",
    },
}


class RepositorySettings(TypedDict):
    profile: str
    settings: dict[str, str]


def read_settings(folder: Path) -> RepositorySettings | None:
    path = folder / SETTINGS_FILE
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("profile"), str)
        or not isinstance(data.get("settings"), dict)
    ):
        raise ValueError(f"{path} is not a version 1 settings file.")
    settings = data["settings"]
    for key, value in settings.items():
        if key not in PROFILE_SETTINGS or not isinstance(value, str):
            raise ValueError(f"{path} has an unsupported setting: {key}.")
    return RepositorySettings(profile=data["profile"], settings=settings)


def settings_text(profile: str, settings: dict[str, str]) -> str:
    data = {
        "version": 1,
        "profile": profile,
        "settings": dict(sorted(settings.items())),
    }
    return json.dumps(data, indent=2) + "\n"


def apply_settings(
    cwd: str | Path = ".", state: str | Path | None = None
) -> dict[str, str]:
    """Put the repository settings into the process environment, and return the values set.

    A value that the caller set in the environment stays. A process reads the file once,
    so a running MCP server sees a changed file only in a new Codex session.
    """
    found = read_settings(store_folder(cwd, state))
    applied = {}
    for key, value in (found["settings"] if found else {}).items():
        if key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied


class Store:
    def __init__(self, cwd=".", state=None):
        self.root = Path(git(cwd, "rev-parse", "--show-toplevel"))
        folder = store_folder(cwd, state)
        self.folder = folder
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            folder / "store.sqlite3", timeout=15, isolation_level="IMMEDIATE"
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                    # Apply the same indexing trigger to verified examples from older stores.
                    self.db.execute(
                        "UPDATE examples SET verified=verified WHERE verified IS NOT NULL"
                    )
                    self.db.execute("PRAGMA user_version=1")
        self.nodes = catalog(self.root)
        self.retrieval = retrieval_setting()
        if self.retrieval == "hybrid":
            self._open_vectors()
            self.index_vectors()

    def _open_vectors(self):
        try:
            # The vectors extra is optional. A lexical store never loads it.
            import sqlite_vec
        except ImportError as exc:
            raise RuntimeError(
                "Install the vectors extra to use MEMORY_RETRIEVAL=hybrid."
            ) from exc
        if not hasattr(self.db, "enable_load_extension"):
            raise RuntimeError(
                "This Python cannot load SQLite extensions. Use a build that can, such as Homebrew Python."
            )
        self.db.enable_load_extension(True)
        try:
            sqlite_vec.load(self.db)
        finally:
            self.db.enable_load_extension(False)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for statement in VECTOR_SCHEMA:
                self.db.execute(statement)
            row = self.db.execute("SELECT model FROM vector_model").fetchone()
            if row is None or row[0] != EMBEDDER_ID:
                # Vectors from another embedder are not comparable. Index again.
                for (memory,) in self.db.execute(
                    "SELECT memory FROM vectors"
                ).fetchall():
                    self._drop_vector(memory)
                self.db.execute(
                    "INSERT OR REPLACE INTO vector_model(id,model) VALUES(1,?)",
                    (EMBEDDER_ID,),
                )

    def _drop_vector(self, memory):
        self.db.execute("DELETE FROM vectors WHERE memory=?", (memory,))
        self.db.execute("DELETE FROM vector_sources WHERE memory=?", (memory,))

    def _put_vector(self, memory, text, vector):
        """Write the vector inside the caller's transaction if the record still has this text."""
        row = self.db.execute(
            RECORDS + " WHERE m.id=? AND m.status='active'", (memory,)
        ).fetchone()
        if row is None or vector_text(row) != text:
            return False
        self._drop_vector(memory)
        self.db.execute(
            "INSERT INTO vectors(memory,embedding) VALUES(?,?)", (memory, pack(vector))
        )
        self.db.execute(
            "INSERT INTO vector_sources(memory,digest) VALUES(?,?)",
            (memory, text_digest(text)),
        )
        return True

    def index_vectors(self):
        """Index active records that lack a current vector. Drop vectors of other records.

        Embedding runs outside the write transactions. A missing worker leaves the remaining
        records for the next open, and a repeated call writes nothing new.
        """
        sources = dict(
            self.db.execute("SELECT memory,digest FROM vector_sources").fetchall()
        )
        active = {
            r["id"]: vector_text(r)
            for r in self.db.execute(RECORDS + " WHERE m.status='active'")
        }
        stale = [m for m in sources if m not in active]
        stale += [
            m
            for (m,) in self.db.execute("SELECT memory FROM vectors").fetchall()
            if m not in sources and m not in stale
        ]
        if stale:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                for memory in stale:
                    self._drop_vector(memory)
        missing = [
            (memory, text)
            for memory, text in sorted(active.items())
            if sources.get(memory) != text_digest(text)
        ]
        for start in range(0, len(missing), EMBED_BATCH):
            batch = missing[start : start + EMBED_BATCH]
            vectors = embed([text for _, text in batch])
            if vectors is None:
                return
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                for (memory, text), vector in zip(batch, vectors):
                    self._put_vector(memory, text, vector)

    def _shares_informative_word(self, query):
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

    def _vector_fallback(self, query_vector):
        """Return the nearest active record above the similarity cutoff, and its score."""
        neighbors = self.db.execute(
            """SELECT memory,distance FROM vectors WHERE embedding MATCH ? AND k=?
            ORDER BY distance""",
            (pack(query_vector), VECTOR_NEIGHBORS),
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

    def one(self, sql, args=()):
        row = self.db.execute(sql, args).fetchone()
        if row is None:
            raise ValueError("Record does not exist.")
        return dict(row)

    def catalog_path(self) -> Path:
        return self.root / os.environ.get("MEMORY_CATALOG", ".memory/domains.json")

    def alias_conflict(self, domain: str, words: frozenset[str]) -> str | None:
        """Return why an alias cannot name the domain, or None."""
        if words <= GENERIC_ALIAS_WORDS:
            return "it holds only generic words"
        if words in label_words(self.nodes[domain]):
            return "the domain already has it"
        other = overlapping_domain(self.nodes, domain, words)
        return f"it overlaps domain {other}" if other else None

    def recent_prompts(self, limit: int) -> list[str]:
        """Return the first prompt of each recent task, newest first."""
        # Only the hook writes host_turns, and its event ID is the turn. An MCP search
        # can come first, and its query is the wording of the agent.
        rows = self.db.execute(
            """SELECT e.result FROM events e JOIN (
                SELECT e2.task, min(e2.seq) AS seq FROM events e2
                JOIN host_turns h ON h.task=e2.task AND h.turn=e2.event GROUP BY e2.task
            ) f ON e.seq=f.seq ORDER BY e.seq DESC LIMIT ?""",
            (limit,),
        )
        prompts = []
        for (result,) in rows:
            query = json.loads(result).get("query")
            if isinstance(query, str) and query.strip():
                # The hook can add a matching rule or an example reference to the query.
                for suffix in PROMPT_SUFFIXES:
                    query = query.split(suffix)[0]
                prompts.append(query)
        return prompts

    def propose_aliases(self, task: str, domain: str, aliases: list[str]) -> dict:
        """Record aliases for a catalog domain. They change no retrieval until accepted."""
        if domain not in self.nodes:
            raise ValueError("Select a domain ID from the catalog.")
        if not 1 <= len(aliases) <= ALIASES_PER_PROPOSAL:
            raise ValueError(f"Propose 1 to {ALIASES_PER_PROPOSAL} aliases.")
        phrases = []
        for alias in aliases:
            # Store the words that the rules compare, so case and punctuation do not
            # make a second proposal.
            words = terms(alias)
            if not 1 <= len(words) <= ALIAS_MAX_WORDS or len(alias) > ALIAS_MAX_CHARS:
                raise ValueError(
                    f"Use aliases of 1 to {ALIAS_MAX_WORDS} words and at most "
                    f"{ALIAS_MAX_CHARS} characters."
                )
            phrases.append(" ".join(words))
        pending, skipped = [], []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if (
                self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task,)).fetchone()
                is None
            ):
                raise ValueError("Use the task ID from the prompt hook.")
            for phrase in dict.fromkeys(phrases):
                reason = self.alias_conflict(domain, frozenset(phrase.split()))
                row = self.db.execute(
                    "SELECT status FROM alias_proposals WHERE domain=? AND alias=?",
                    (domain, phrase),
                ).fetchone()
                if row is not None:
                    reason = f"it is already {row[0]}"
                if reason:
                    skipped.append({"alias": phrase, "reason": reason})
                    continue
                self.db.execute(
                    "INSERT INTO alias_proposals(task,domain,alias) VALUES(?,?,?)",
                    (task, domain, phrase),
                )
                pending.append(phrase)
        return {"domain": domain, "pending": pending, "skipped": skipped}

    def alias_proposals(self, status: str = "pending") -> list[dict]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT id,task,domain,alias,status FROM alias_proposals WHERE status=? ORDER BY id",
                (status,),
            )
        ]

    def decide_alias(self, proposal: int, accept: bool) -> dict:
        """Accept a proposal into the catalog file in effect, or reject it.

        The write lock of the store serializes decisions, so two accepts cannot lose
        an alias. A catalog in the repository changes in this worktree only. Commit it
        to share the alias. A retry finds the alias in the catalog and writes nothing.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.one("SELECT * FROM alias_proposals WHERE id=?", (proposal,))
            if row is None or row["status"] != "pending":
                raise ValueError("Select a pending alias proposal.")
            if accept:
                path = self.catalog_path()
                if not path.is_file():
                    raise ValueError(f"The catalog {path} does not exist.")
                self.nodes = read_catalog(path)
                old = path.read_text()
                data = json.loads(old)
                node = next(
                    (d for d in data["domains"] if d["id"] == row["domain"]), None
                )
                if node is None:
                    raise ValueError(f"The catalog has no domain {row['domain']}.")
                aliases = node.setdefault("aliases", [])
                if row["alias"] not in aliases:
                    reason = self.alias_conflict(
                        row["domain"], frozenset(row["alias"].split())
                    )
                    if reason:
                        raise ValueError(f"Reject this proposal: {reason}.")
                    aliases.append(row["alias"])
                    atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                    try:
                        self.nodes = read_catalog(path)
                    except ValueError:
                        atomic(path, old)
                        raise
            status = "accepted" if accept else "rejected"
            self.db.execute(
                "UPDATE alias_proposals SET status=? WHERE id=?", (status, proposal)
            )
        return {**row, "status": status}

    def inspect(self, memory):
        record = self.one(
            """SELECT m.*, x.proposed AS proposed_example, x.verified AS example,
            c.command AS proposed_check FROM memories m
            LEFT JOIN examples x ON x.memory=m.id
            LEFT JOIN proposed_checks c ON c.memory=m.id WHERE m.id=?""",
            (memory,),
        )
        if record and record["proposed_check"]:
            record["proposed_check"] = json.loads(record["proposed_check"])
        return record

    def candidates(self) -> list[dict]:
        """Return the records that wait for review, oldest first."""
        ids = [
            row[0]
            for row in self.db.execute(
                "SELECT id FROM memories WHERE status='candidate' ORDER BY id"
            )
        ]
        return [self.inspect(memory) for memory in ids]

    def start(self, task, prompt, mode="domain", scopes=None):
        if mode not in MODES or not task or not prompt.strip():
            raise ValueError("Supply a task, prompt, and supported mode.")
        row = self.db.execute("SELECT labels FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            labels = classify(prompt, self.nodes, mode, scopes)
            with self.db:
                self.db.execute(
                    "INSERT OR IGNORE INTO tasks VALUES(?,?,?)",
                    (task, json.dumps(labels), mode),
                )
        return json.loads(
            self.one("SELECT labels FROM tasks WHERE id=?", (task,))["labels"]
        )

    def submit(
        self,
        task,
        text,
        evidence,
        scopes=None,
        kind="fact",
        example=None,
        check: list[str] | None = None,
    ):
        """Record a candidate. A proposed check is stored, and only the user runs it."""
        if (
            not text.strip()
            or not evidence.strip()
            or len(text) > 2000
            or len(evidence) > 4000
        ):
            raise ValueError("Provide a short memory and supporting evidence.")
        if kind not in KINDS:
            raise ValueError("Invalid memory kind.")
        if example is not None and (not example.strip() or len(example) > 320):
            raise ValueError("Use a concrete example of at most 320 characters.")
        command = checked_command(check) if check is not None else None
        labels = json.loads(
            self.one("SELECT labels FROM tasks WHERE id=?", (task,))["labels"]
        )
        ids = scope_ids(self.nodes, labels["scopes"] if scopes is None else scopes)
        revision = self.head()
        with self.db:
            cur = self.db.execute(
                """INSERT OR IGNORE INTO memories(task,text,evidence,revision,scopes,kind)
               VALUES(?,?,?,?,?,?)""",
                (task, text.strip(), evidence, revision, json.dumps(ids), kind),
            )
            if cur.rowcount:
                self.db.execute(
                    "INSERT INTO search(rowid,text) VALUES(?,?)",
                    (cur.lastrowid, text.strip()),
                )
                if example is not None:
                    self.db.execute(
                        "INSERT INTO examples(memory,proposed) VALUES(?,?)",
                        (cur.lastrowid, example.strip()),
                    )
            row = self.one(
                "SELECT id,status FROM memories WHERE task=? AND text=?",
                (task, text.strip()),
            )
            if command is not None and row["status"] == "candidate":
                # A retry can add a check that the first call left out. It keeps an
                # existing check, and the reply shows the check that the store holds.
                self.db.execute(
                    "INSERT OR IGNORE INTO proposed_checks(memory,command) VALUES(?,?)",
                    (row["id"], json.dumps(command)),
                )
            if command is not None:
                stored = self.db.execute(
                    "SELECT command FROM proposed_checks WHERE memory=?", (row["id"],)
                ).fetchone()
                row["proposed_check"] = json.loads(stored[0]) if stored else None
            return row

    def edit(
        self,
        memory,
        operation,
        proof="",
        replaces=None,
        scopes=None,
        example=None,
        expect: str | None = None,
    ):
        """Change a record. With expect, refuse when another process changed its status."""
        indexed = None
        if self.retrieval == "hybrid" and operation in ("verify", "restore"):
            # Embed outside the write transaction. The record can only become active here.
            before = self.inspect(memory)
            if example is not None and example.strip():
                before = {**before, "example": example.strip()}
            text = vector_text(before)
            vectors = embed([text])
            indexed = (text, vectors[0]) if vectors else None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.inspect(memory)
            if expect is not None and (row is None or row["status"] != expect):
                raise ValueError(f"The record is no longer {expect}.")
            if operation == "verify":
                if example is not None:
                    if not example.strip() or len(example) > 320:
                        raise ValueError(
                            "Use a verified example of at most 320 characters."
                        )
                    self.db.execute(
                        """INSERT INTO examples(memory,verified) VALUES(?,?)
                        ON CONFLICT(memory) DO UPDATE SET verified=excluded.verified""",
                        (memory, example.strip()),
                    )
                elif row["kind"] == "rule" and row["example"] is None:
                    raise ValueError(
                        "Confirm a concrete example when verifying a business rule."
                    )
                if not proof.strip() or row["status"] not in ("candidate", "active"):
                    raise ValueError(
                        "Verification needs evidence and an eligible record."
                    )
                if replaces is not None:
                    old = self.inspect(replaces)
                    if replaces == memory or old["status"] != "active":
                        raise ValueError(
                            "Select a different active record to supersede."
                        )
                    self.db.execute(
                        "UPDATE memories SET status='superseded',replaced_by=? WHERE id=?",
                        (memory, replaces),
                    )
                self.db.execute(
                    "UPDATE memories SET status='active',proof=? WHERE id=?",
                    (proof, memory),
                )
            elif operation == "scope":
                self.db.execute(
                    "UPDATE memories SET scopes=? WHERE id=?",
                    (json.dumps(scope_ids(self.nodes, scopes)), memory),
                )
            elif operation in ("pin", "unpin"):
                self.db.execute(
                    "UPDATE memories SET pinned=? WHERE id=?",
                    (operation == "pin", memory),
                )
            elif operation == "forget" and row["status"] in ("active", "candidate"):
                self.db.execute(
                    "UPDATE memories SET previous=status,status='forgotten' WHERE id=?",
                    (memory,),
                )
            elif operation == "restore" and row["status"] == "forgotten":
                self.db.execute(
                    "UPDATE memories SET status=previous,previous=NULL WHERE id=?",
                    (memory,),
                )
            else:
                raise ValueError("Invalid operation for this record.")
            if self.retrieval == "hybrid":
                if replaces is not None and operation == "verify":
                    self._drop_vector(replaces)
                if operation == "forget":
                    self._drop_vector(memory)
                elif indexed is not None:
                    self._put_vector(memory, *indexed)
            return self.inspect(memory)

    def prompt_query(self, cwd, prompt, mode):
        if mode not in ("fixed", "laya") or reference_ids(prompt):
            return prompt
        files = re.findall(
            r"\b(?:read|reference in)\s+`?(?:\./)?([\w-]+\.(?:md|txt))`?(?=[\s,;:]|\.(?:\s|$)|$)",
            prompt,
            re.I,
        )
        if len(set(files)) != 1:
            return prompt
        document = read_small_text(Path(cwd) / files[0], 8192)
        keys = reference_ids(document)
        if len(keys) == 1:
            key = next(iter(keys))
            hits = self.db.execute(
                """SELECT verified FROM search JOIN memories ON id=search.rowid
                JOIN examples ON memory=id WHERE search MATCH ? AND status='active'
                AND verified IS NOT NULL""",
                ('"' + " ".join(terms(key)) + '"',),
            )
            if any(key in reference_ids(row[0]) for row in hits):
                return prompt + PROMPT_SUFFIXES[1] + key
        elif mode == "fixed" and not keys and re.search(r"\brules?\b", prompt, re.I):
            words = terms(document)[:128]
            phrases = set()
            for a, b, c in zip(words, words[1:], words[2:]):
                if any(
                    len(w) <= 2 or w in STOP_WORDS or w in INSTRUCTION_WORDS
                    for w in (a, b, c)
                ):
                    continue
                endings = {c}
                if c.isascii() and c.isalpha() and not c.endswith(("ss", "us", "is")):
                    endings.add(c[:-1] if c.endswith("s") else c + "s")
                phrases.update(f'"{a} {b} {last}"' for last in endings)
            if phrases:
                matches = self.db.execute(
                    """SELECT memories.text FROM search JOIN memories ON id=search.rowid
                    JOIN examples ON memory=id WHERE search MATCH ? AND status='active'
                    AND kind='rule' AND verified IS NOT NULL LIMIT 2""",
                    (" OR ".join(sorted(phrases)),),
                ).fetchall()
                if len(matches) == 1:
                    return prompt + PROMPT_SUFFIXES[0] + matches[0][0]
        return prompt

    def _learned_words(self) -> dict[int, set[str]]:
        """Return the words that verified tasks taught each record.

        The events and the outcomes are the only source, so a corrected verdict also
        corrects the words. Only the events before the verdict count.
        """
        events: dict[str, list] = {}
        for r in self.db.execute(
            """SELECT o.task,o.steps,e.records,e.result FROM outcomes o
            JOIN events e ON e.task=o.task WHERE o.success=1 ORDER BY o.task,e.seq"""
        ):
            rows = events.setdefault(r["task"], [])
            if len(rows) < r["steps"]:
                rows.append((json.loads(r["records"]), json.loads(r["result"])))
        learned: dict[int, set[str]] = {}
        for rows in events.values():
            if not rows:
                continue
            first_ids, first = rows[0]
            credited = None
            for ids, _ in rows[1:]:
                fresh = [m for m in ids if m not in first_ids]
                if fresh:
                    # The first new record of a follow-up search is the one the task found.
                    credited = fresh[0]
                    break
            if credited is None and len(rows) == 1 and len(first_ids) == 1:
                if first.get("vector_scores"):
                    credited = first_ids[0]
            if credited is not None:
                learned.setdefault(credited, set()).update(
                    wording_words(first.get("query", ""))
                )
        return learned

    def _rank(self, query, scopes, use_domains, procedure, focused=False, requested=()):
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
        learned = self._learned_words() if focused and learned_wording_setting() else {}
        taught = [m for m, ws in learned.items() if ws & wanted_words]
        if taught:
            for r in self.db.execute(
                RECORDS
                + """ WHERE m.status='active' AND m.id IN (SELECT value FROM json_each(?))""",
                (json.dumps(taught),),
            ):
                rows.setdefault(r["id"], r)

        def parents(ids):
            return {self.nodes.get(k, {}).get("parent") or k for k in ids}

        wanted = set(scopes) - {"unknown", "project"}
        eligible_scopes = set(requested)
        if eligible_scopes:
            eligible_scopes.update(parents(requested))
            eligible_scopes.update(
                s for s, node in self.nodes.items() if node.get("parent") in requested
            )
        scoped = set(eligible_scopes)
        if use_domains and wanted:
            families = parents(wanted)
            scoped.update(k for k in self.nodes if parents([k]) & families)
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
            related = parents(wanted) & parents(ids)
            score = hits.get(r["id"], 0)
            matched_refs = (
                references.intersection(reference_ids(r["example"]))
                if references and r["example"]
                else set()
            )
            if focused and (score or r["id"] in taught):
                content = [
                    w
                    for w in terms(r["text"] + " " + (r["example"] or ""))
                    if w not in STOP_WORDS and len(w) > 1
                ]
                # Learned words count as shared words, not as phrases of the record.
                shared = wanted_words.intersection(
                    {*content, *learned.get(r["id"], ())}
                )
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
                bonus = int(procedure and r["kind"] == "procedure")
                ranked.append((len(matched_refs), score + bonus, r["id"], dict(r)))
        # Identical evidence can enter the store from independent tasks.
        unique = {}
        for _, _, _, record in sorted(ranked, reverse=True):
            key = (record["kind"], record["scopes"], record["text"], record["example"])
            unique.setdefault(key, record)
        return list(unique.values())

    def _fixed_initial(self, records, query, scopes):
        if (
            len(records) != 2
            or len(scopes) != 1
            or scopes[0] not in self.nodes
            or reference_ids(query)
        ):
            return records
        first, second = records
        scope = scopes[0]
        if (
            first["kind"] != "rule"
            or second["kind"] != "rule"
            or scope not in json.loads(first["scopes"])
        ):
            return records
        others = json.loads(second["scopes"])
        family = self.nodes[scope].get("parent") or scope
        if any(
            s not in self.nodes or (self.nodes[s].get("parent") or s) == family
            for s in others
        ):
            return records
        words = set(terms(scope_text(query))) - STOP_WORDS - INSTRUCTION_WORDS

        def matched(record):
            return words.intersection(
                terms(record["text"] + " " + (record["example"] or ""))
            )

        return [first] if matched(second) < matched(first) else records

    def _credited(self, task_state, available):
        # Attribute one verified outcome per task and action. Ignore searches after that verdict.
        rows = self.db.execute(
            """WITH credited AS (
            SELECT DISTINCT e.task,e.action,o.success,c.uncached FROM events e
            JOIN outcomes o ON o.task=e.task LEFT JOIN costs c ON c.task=e.task
            WHERE e.state=? AND (SELECT count(*) FROM events prev
                WHERE prev.task=e.task AND prev.seq<=e.seq)<=o.steps)
            SELECT action,count(*) AS n,avg(success) AS rate,
                CASE WHEN count(uncached)=count(*) THEN avg(uncached) END AS cost
            FROM credited GROUP BY action""",
            (task_state,),
        )
        return {r["action"]: r for r in rows if r["action"] in available}

    def _adaptive_action(self, task_state, available):
        policy = os.getenv("MEMORY_ADAPTIVE_POLICY", "ucb")
        if policy not in ("greedy", "ucb"):
            raise ValueError("MEMORY_ADAPTIVE_POLICY must be greedy or ucb.")
        return choose_adaptive_action(
            policy, self._credited(task_state, available), available
        )

    def _select(self, ranked, count, cover):
        # UTF-8 bytes conservatively bound byte-tokenized text without a tokenizer download.
        budget = max(0, int(os.getenv("MEMORY_RECALL_TOKEN_BUDGET", "2048"))) - 2

        def size(record):
            # Add the list separator. The first record gets those two bytes back.
            return len(json.dumps(record, ensure_ascii=True).encode()) + 2

        def fit(order, limit):
            kept = []
            remaining = budget + 2
            for record in order:
                if len(kept) >= limit:
                    break
                cost = size(record)
                if cost <= remaining:
                    kept.append(record)
                    remaining -= cost
            return kept

        if not cover:
            return fit(ranked, count)
        candidates = []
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
                candidates.append((record, direct, direct | related, size(record)))

        def select_scopes(options):
            selected = []
            covered = set()
            remaining = budget + 2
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
        if selected and len(covered) < len(cover):
            # A long first rule can crowd out another domain. Try a smaller complete set.
            compact = sorted(candidates, key=lambda item: item[3] / len(item[2]))
            alternative, covered_alternative = select_scopes(compact)
            if len(covered_alternative) > len(covered):
                return alternative
        return selected or fit(ranked, count)

    def _replay(self, result, mode):
        # Preserve the historical event. A retried delivery must use current verified evidence.
        refreshed = []
        for previous in result["records"]:
            record = self.inspect(previous["id"])
            while record["replaced_by"] and record["status"] in (
                "superseded",
                "forgotten",
            ):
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
        if mode in ("laya", "domain") or (
            mode == "rules" and result["action"] == "cover"
        ):
            refreshed = self._select(refreshed, len(refreshed), [])
        result["mode"] = mode
        return {**result, "records": refreshed}

    def _lookup_scopes(self, labels, mode, query, seq):
        """Return the scopes, the cover scopes, and the preferred scopes of one lookup."""
        adaptive = mode in ("laya", "domain")
        scopes = labels["scopes"]
        requested = labels.get("requested_scopes", [])
        tagged = (
            tagged_scopes(query, self.nodes)
            if mode in ("rules", "laya", "domain")
            else None
        )
        if adaptive and seq:
            # Use the new search terms. A follow-up can cross the initial task boundary.
            scopes = tagged or rule_labels(query, self.nodes)[1]
            requested = scopes
        cover = requested if adaptive and len(requested) > 1 else []
        prefer = cover or [s for s in tagged or () if s not in ("unknown", "project")]
        if mode == "rules":
            cover = prefer
        return scopes, cover, prefer

    def _fallback_can_run(self, labels, query):
        """Whether the vector fallback can run on the first lookup of a domain-mode task.

        It runs only when the shipped ranking finds nothing and the guard does not block it.
        This check reads the store outside the write transaction, so the query is embedded
        only when the vector search can deliver a record.
        """
        scopes, _, prefer = self._lookup_scopes(labels, "domain", query, 0)
        if self._rank(query, scopes, True, False, True, prefer):
            return False
        return not (vector_guard_setting() and self._shares_informative_word(query))

    def recall(
        self, task: str, query: str, event: str | None = None, stuck: bool = False
    ) -> RecallResult:
        if not query.strip():
            raise ValueError("Supply a recall query.")
        event = event or uuid.uuid4().hex
        query_vector = None
        if self.retrieval == "hybrid" and not stuck:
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
                and first[0] == "domain"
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
            if prior:
                return self._replay(json.loads(prior[0]), t["mode"])
            labels, mode = json.loads(t["labels"]), t["mode"]
            seq = self.one("SELECT count(*) AS n FROM events WHERE task=?", (task,))[
                "n"
            ]
            size = self.one("SELECT count(*) AS n FROM memories WHERE status='active'")[
                "n"
            ]
            adaptive = mode in ("laya", "domain")
            scopes, cover, prefer = self._lookup_scopes(labels, mode, query, seq)
            parts = [labels["kind"], min(seq, 2), bool(stuck), min(size // 10, 5)]
            state = json.dumps(
                parts + [mode, bool(cover)] if adaptive or cover else parts
            )
            candidates = self._rank(
                query, scopes, mode == "domain", False, mode != "off", prefer
            )
            available = ["recall1", "recall2", "recall3"]
            if any(r["kind"] == "procedure" for r in candidates):
                available.append("procedure")
            if stuck:
                available.append("retry")
            if not cover and (mode == "rules" or (adaptive and (seq or stuck))):
                dup = self.db.execute("""SELECT min(id) AS keep,max(id) AS drop_id FROM memories
                     LEFT JOIN examples ON memory=id WHERE status='active' AND pinned=0
                     GROUP BY text,scopes,kind,verified HAVING count(*)>1 LIMIT 1""").fetchone()
                if dup:
                    available.append("consolidate")
                stale = self.db.execute(
                    "SELECT id FROM memories WHERE status='superseded' AND pinned=0 LIMIT 1"
                ).fetchone()
                if stale:
                    available.append("forget")
            available.append("skip")
            if mode in ("off", "fixed"):
                action = "skip" if mode == "off" else "recall2"
            elif cover:
                action = "cover"
            elif adaptive:
                initial = os.getenv("MEMORY_ADAPTIVE_INITIAL", "learned")
                if initial not in ("fixed", "learned", "three"):
                    raise ValueError(
                        "MEMORY_ADAPTIVE_INITIAL must be fixed, learned, or three."
                    )
                if not seq and not stuck and initial == "learned" and candidates:
                    # The policy learns how many records the first lookup returns.
                    first = ["recall1", "recall2", "recall3"]
                    if initial_skip_setting():
                        first.append("skip")
                    action = self._adaptive_action(state, first)
                elif not seq and not stuck:
                    # "three" tests the depth that the learned lookup settles on, with no policy.
                    depth = "recall3" if initial == "three" else "recall1"
                    action = depth if candidates else "skip"
                else:
                    if stuck:
                        available.remove("retry")
                        available.insert(0, "retry")
                    action = self._adaptive_action(state, available)
            else:
                counts = dict(
                    self.db.execute(
                        """SELECT action,count(*) FROM events JOIN tasks ON tasks.id=events.task
                   WHERE state=? AND mode NOT IN ('fixed','off') GROUP BY action""",
                        (state,),
                    )
                )
                qs = dict(
                    self.db.execute(
                        "SELECT action,q FROM policy WHERE state=?", (state,)
                    )
                )
                total = sum(counts.values())

                def score(a):
                    n = counts.get(a, 0)
                    return (
                        qs.get(a, ACTIONS[a]) + 1.4 * math.sqrt(math.log(total + 1) / n)
                        if n
                        else math.inf
                    )

                action = max(available, key=score)
            if action == "consolidate":
                self.db.execute(
                    "UPDATE memories SET status='superseded',replaced_by=? WHERE id=?",
                    tuple(dup),
                )
                if self.retrieval == "hybrid":
                    self._drop_vector(dup[1])
            if action == "forget":
                self.db.execute(
                    "UPDATE memories SET previous=status,status='forgotten' WHERE id=?",
                    (stale[0],),
                )
                if self.retrieval == "hybrid":
                    self._drop_vector(stale[0])
            ranked = candidates
            if action == "retry" and (not adaptive or not candidates):
                initial = self.db.execute(
                    "SELECT result FROM events WHERE task=? ORDER BY seq LIMIT 1",
                    (task,),
                ).fetchone()
                if initial:
                    retry_query = query + " " + json.loads(initial[0]).get("query", "")
                    ranked = self._rank(
                        retry_query, scopes, mode == "domain", False, adaptive
                    )
            if action in ("procedure", "forget", "consolidate"):
                ranked = self._rank(
                    query,
                    scopes,
                    mode == "domain",
                    action == "procedure",
                    True,
                )
            if adaptive and action == "retry" and seq and ranked:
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
            count = {"recall1": 1, "recall3": 3, "cover": 1, "skip": 0}.get(action, 2)
            records = (
                self._select(ranked, count, prefer)
                if (adaptive or cover) and count
                else ranked[:count]
            )
            if mode == "fixed" and not seq and not stuck:
                records = self._fixed_initial(records, query, scopes)
            vector_scores = {}
            if (
                query_vector is not None
                and mode == "domain"
                and not seq
                and not candidates
                and not (
                    vector_guard_setting() and self._shares_informative_word(query)
                )
            ):
                # The shipped ranking found nothing. Deliver the nearest record above the cutoff.
                records, vector_scores = self._vector_fallback(query_vector)
            result: RecallResult = {
                "task": task,
                "event": event,
                "action": action,
                "query": query[:2000],
                "scopes": scopes,
                "records": records,
                "mode": mode,
            }
            if vector_scores:
                result["vector_scores"] = vector_scores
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
            return result

    def head(self):
        try:
            return git(self.root, "rev-parse", "HEAD")
        except subprocess.CalledProcessError:
            return "unborn"

    def save_check(self, memory, command):
        """Keep the command that verified a record, so a later recheck can detect drift."""
        if not command or not all(isinstance(part, str) for part in command):
            raise ValueError("Supply the verification command as a list of strings.")
        with self.db:
            self.db.execute(
                """INSERT INTO checks(memory,command,revision) VALUES(?,?,?)
                ON CONFLICT(memory) DO UPDATE SET command=excluded.command,revision=excluded.revision""",
                (memory, json.dumps(command), self.head()),
            )

    def stored_checks(self, memories=()):
        rows = self.db.execute(
            """SELECT c.memory,c.command,c.revision FROM checks c
            JOIN memories m ON m.id=c.memory WHERE m.status='active' ORDER BY c.memory"""
        ).fetchall()
        wanted = set(memories)
        if wanted - {r["memory"] for r in rows}:
            raise ValueError(
                "Each selected record must be active and have a stored check."
            )
        return [
            {
                "memory": r["memory"],
                "command": json.loads(r["command"]),
                "revision": r["revision"],
            }
            for r in rows
            if not wanted or r["memory"] in wanted
        ]

    def report(self) -> dict[str, dict[str, object]]:
        """Summarize how the agents used this store, from the first task to now."""
        # One read transaction gives all counts from the same snapshot.
        with self.db:
            self.db.execute("BEGIN")
            return self._report()

    def _report(self) -> dict[str, dict[str, object]]:
        def count(sql: str) -> int:
            return self.db.execute(sql).fetchone()[0]

        labels = [
            json.loads(row[0]) for row in self.db.execute("SELECT labels FROM tasks")
        ]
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
            WHERE h.task=e.task AND h.turn=e.event) AS hook FROM events e"""
        ).fetchall()
        hook = [row for row in events if row["hook"]]
        searches = [row for row in events if not row["hook"]]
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
                "by_domain": dict(
                    sorted(domains.items(), key=lambda item: (-item[1], item[0]))
                ),
            },
            "retrieval": {
                "hook_lookups": len(hook),
                "hook_lookups_with_records": sum(
                    1 for row in hook if json.loads(row["records"])
                ),
                "agent_searches": len(searches),
                "tasks_with_repeat_searches": sum(
                    1 for n in per_task.values() if n > 1
                ),
                "active_records_never_delivered": len(active - delivered),
            },
            "records": {
                "by_status": {
                    status: statuses.get(status, 0)
                    for status in ("candidate", "active", "superseded", "forgotten")
                },
                "accepted": accepted,
                "rejected": rejected,
                "acceptance_rate": round(accepted / (accepted + rejected), 3)
                if accepted + rejected
                else None,
                "active_with_check": count(
                    """SELECT count(*) FROM checks c JOIN memories m ON m.id=c.memory
                    WHERE m.status='active'"""
                ),
            },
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

    def utility(self):
        """Count the judged tasks that received each record before their verdict."""
        verdicts = {
            r["task"]: (bool(r["success"]), r["steps"])
            for r in self.db.execute("SELECT task,success,steps FROM outcomes")
        }
        delivered = {}
        position = {}
        for r in self.db.execute("SELECT task,records FROM events ORDER BY task,seq"):
            position[r["task"]] = position.get(r["task"], 0) + 1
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

    def outcome(self, task, success, evidence, uncached_tokens=None):
        if not evidence.strip() or type(success) is not bool:
            raise ValueError("Supply a verified verdict and evidence.")
        if uncached_tokens is not None and (
            type(uncached_tokens) is not int or uncached_tokens < 0
        ):
            raise ValueError("Uncached input tokens must be a nonnegative integer.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute(
                "SELECT success FROM outcomes WHERE task=?", (task,)
            ).fetchone()
            if uncached_tokens is not None:
                self.db.execute(
                    """INSERT INTO costs(task,uncached) VALUES(?,?)
                    ON CONFLICT(task) DO UPDATE SET uncached=excluded.uncached""",
                    (task, uncached_tokens),
                )
            steps = self.one("SELECT count(*) AS n FROM events WHERE task=?", (task,))[
                "n"
            ]
            self.db.execute(
                """INSERT INTO outcomes(task,success,evidence,steps) VALUES(?,?,?,?)
                ON CONFLICT(task) DO UPDATE SET success=excluded.success,evidence=excluded.evidence""",
                (task, success, evidence, steps),
            )
            mode = self.one("SELECT mode FROM tasks WHERE id=?", (task,))["mode"]
            if mode not in ("off", "fixed") and (
                previous is None or previous["success"] != success
            ):
                self._update_policy(task, rebuild=previous is not None)
        return {"task": task, "success": success}

    def _update_policy(self, task, rebuild):
        # A correction changes the starting value of later updates for the same state.
        if rebuild:
            self.db.execute("DELETE FROM policy")
            outcomes = self.db.execute("""SELECT outcomes.* FROM outcomes JOIN tasks ON tasks.id=task
                WHERE mode NOT IN ('off','fixed') ORDER BY seq""")
        else:
            outcomes = self.db.execute("SELECT * FROM outcomes WHERE task=?", (task,))
        values = {}
        for o in outcomes:
            reward = 1 + 0.3 * max(0, 1 - o["steps"] / 30) if o["success"] else -0.5
            for i, r in enumerate(
                self.db.execute(
                    "SELECT state,action FROM events WHERE task=? ORDER BY seq LIMIT ?",
                    (o["task"], o["steps"]),
                ).fetchall()[::-1]
            ):
                key = tuple(r)
                if key not in values:
                    saved = (
                        None
                        if rebuild
                        else self.db.execute(
                            "SELECT q FROM policy WHERE state=? AND action=?", key
                        ).fetchone()
                    )
                    values[key] = ACTIONS[r["action"]] if saved is None else saved[0]
                old = values[key]
                values[key] = old + 0.15 * (0.9**i * reward - old)
        self.db.executemany(
            """INSERT INTO policy VALUES(?,?,?) ON CONFLICT(state,action) DO UPDATE SET q=excluded.q""",
            [(s, a, q) for (s, a), q in values.items()],
        )
