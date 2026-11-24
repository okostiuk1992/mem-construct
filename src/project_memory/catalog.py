"""Classify work against stable IDs in the project's domain catalog."""

import hashlib
import json
import math
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

MODEL = "convaiinnovations/laya-typed-decisions"
REV = "3903ff997712bd73ccb2dc879262dac8f0d443bb"
# Phase 2 selected this embedder. The worker loads this revision from the local cache.
EMBEDDER = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDER_REV = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
EMBEDDER_ID = f"{EMBEDDER}@{EMBEDDER_REV}"
EMBEDDING_DIM = 384
# The worker answers at most this many texts per embedding request.
EMBED_BATCH = 32
# Keywords first, then module names as weak evidence when the keywords find no domain.
MODULE_CLASSIFIER = "rules-modules"
RULE_CLASSIFIERS = ("rules", MODULE_CLASSIFIER)
KINDS = {
    "fix": "fix repair regression bug incorrect",
    "feature": "add implement introduce support create",
    "refactor": "refactor simplify reorganize",
    "test": "test coverage assert verify",
    "documentation": "document guide explain readme",
    "other": "other work",
}


def terms(text):
    return re.findall(r"[^\W_]+", text.casefold())


def catalog(root):
    """Read the catalog that MEMORY_CATALOG names, relative to the root, or the default file."""
    return read_catalog(root / os.environ.get("MEMORY_CATALOG", ".memory/domains.json"))


def valid_domain_node(node: object) -> bool:
    """Check the field types that the classifier reads, before it reads them."""
    if not isinstance(node, dict):
        return False
    aliases = node.get("aliases", [])
    return (
        isinstance(node.get("id"), str)
        and isinstance(node.get("name"), str)
        and isinstance(node.get("parent", ""), str | None)
        and isinstance(node.get("description", ""), str)
        and isinstance(aliases, list)
        and all(isinstance(a, str) for a in aliases)
        and isinstance(node.get("background", False), bool)
    )


def read_catalog(path: Path) -> dict[str, dict[str, Any]]:
    """Read and check a catalog. An error names the file."""
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError(f"The catalog {path} is not a file.")
    try:
        return checked_catalog(json.loads(path.read_text()))
    except ValueError as exc:
        raise ValueError(f"The catalog {path} is not valid: {exc}") from exc


def shared_modules(path: Path) -> list[str]:
    """Return the modules that the catalog marks as shared. read_catalog checks them."""
    data = json.loads(path.read_text()) if path.is_file() else {}
    return list(data.get("shared_modules", []))


def checked_catalog(data: object) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise ValueError("A catalog is a JSON object.")
    version = data.get("version")
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported domain catalog version.")
    shared = data.get("shared_modules", [])
    if not isinstance(shared, list) or not all(isinstance(m, str) for m in shared):
        raise ValueError("shared_modules must be a list of module names.")
    domains = data.get("domains")
    if not isinstance(domains, list) or not all(valid_domain_node(n) for n in domains):
        raise ValueError(
            "Each domain needs a string id and name. A parent, description, or alias "
            "must be a string. background must be true or false."
        )
    nodes = {n["id"]: n for n in domains}
    if len(nodes) != len(domains):
        raise ValueError("Duplicate domain ID.")
    for key, node in nodes.items():
        parent = node.get("parent")
        if not node["name"] or not usable_domain_id(key):
            raise ValueError(f"Invalid domain: {key}")
        if parent and (parent not in nodes or nodes[parent].get("parent")):
            raise ValueError(f"Invalid parent for {key}")
    return nodes


# A draft catalog leaves out files that hold no project domain.
DRAFT_SKIPPED_FOLDERS = {"tests", "test", "docs", "alembic", "migrations", "scripts"}
DRAFT_SKIPPED_FILES = {"__init__", "__main__", "conftest", "setup"}


def usable_domain_id(key: str) -> bool:
    return key not in ("project", "unknown") and bool(re.fullmatch(r"[\w.-]+", key))


def domain_name(module: str) -> str:
    return module.replace("_", " ").replace("-", " ").strip().capitalize()


def project_modules(root: Path) -> list[tuple[str, str, tuple[str, ...]]]:
    """Return each tracked Python module that can hold project rules.

    Each item is the file, the module name, and the subpackage folders below the
    package. Tests, migrations, scripts, and private modules are left out.
    """
    files = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.py"], text=True
    ).split("\0")
    modules = []
    for file in sorted(f for f in files if f):
        parts = Path(file).parts
        if parts[0] == "src":
            parts = parts[1:]
        module = Path(parts[-1]).stem
        if (
            len(parts) < 2
            or DRAFT_SKIPPED_FOLDERS.intersection(parts[:-1])
            or module in DRAFT_SKIPPED_FILES
            or module.startswith(("_", "test_"))
        ):
            continue
        modules.append((file, module, tuple(parts[1:-1])))
    return modules


def draft_catalog(root: Path) -> dict[str, Any]:
    """Propose one domain for each Python module that Git tracks, for the user to edit.

    A module in a subpackage gets the subpackage as its parent domain. The catalog allows
    one parent level, so a deeper module uses its first subpackage as the parent. The
    module classifier matches a module name in a prompt to the domain ID. Add a
    description and aliases in the words that tasks use.
    """
    domains: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    for file, module, folders in project_modules(root):
        if not usable_domain_id(module):
            skipped.append(file)
            continue
        parent = folders[0] if folders and usable_domain_id(folders[0]) else None
        if parent == module:
            # The module that has the name of its subpackage describes the subpackage.
            parent = None
        if parent:
            if parent not in domains:
                domains[parent] = {"id": parent, "name": domain_name(parent)}
            elif "parent" in domains[parent]:
                # The ID is a child elsewhere, and a child cannot be a parent.
                skipped.append(file)
                continue
        if module in domains:
            if domains[module].get("parent") != parent:
                skipped.append(file)
            continue
        node: dict[str, Any] = {"id": module, "name": domain_name(module)}
        if parent:
            node["parent"] = parent
        # The classifier reads the name, description, and aliases. "source" is a note.
        node["source"] = file
        domains[module] = node
    draft: dict[str, Any] = {"version": 1, "domains": list(domains.values())}
    if skipped:
        draft["skipped_files"] = skipped
    return draft


def same_family(nodes: dict[str, dict[str, Any]], a: str, b: str) -> bool:
    """A domain, its parent, and its children. The keyword rules expect their
    words to overlap, and keep a parent only when the prompt also names it."""
    return a == b or nodes[a].get("parent") == b or nodes[b].get("parent") == a


def label_words(node: dict[str, Any]) -> list[frozenset[str]]:
    """The word sets that label the domain. The keyword rules read the name and the
    aliases. The module classifier also reads the ID."""
    names = [node["id"], node["name"], *node.get("aliases", [])]
    return [frozenset(terms(name)) for name in names if terms(name)]


def overlapping_domain(
    nodes: dict[str, dict[str, Any]], domain: str, words: frozenset[str]
) -> str | None:
    """Return another domain that a prompt with these words would also label.

    Outside the family, the words must neither contain nor be part of a label of the
    other domain. In the family, only one overlap is safe: a child label that contains
    a parent label. The rules then keep the parent only when the prompt names it with
    other words. A child label inside a parent label would take the prompts that name
    only the parent.
    """
    for key, node in nodes.items():
        if key == domain:
            continue
        parent_of_words = nodes[domain].get("parent") == key
        child_of_words = node.get("parent") == domain
        for other in label_words(node):
            if parent_of_words:
                clash = words <= other
            elif child_of_words:
                clash = other <= words
            else:
                # A background label inside a foreground label is safe: the rules drop
                # the background domain. The reverse hides the background domain.
                inside_words = other <= words and not (
                    is_background(nodes, key) and not is_background(nodes, domain)
                )
                around_words = words <= other and not (
                    is_background(nodes, domain) and not is_background(nodes, key)
                )
                clash = inside_words or around_words
            if clash:
                return key
    return None


def catalog_overlaps(nodes: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Return each name or alias that makes the rules label two unrelated domains."""
    rows = []
    for key, node in nodes.items():
        for alias in [node["name"], *node.get("aliases", [])]:
            words = frozenset(terms(alias))
            other = overlapping_domain(nodes, key, words) if words else None
            if other:
                rows.append({"domain": key, "alias": alias, "also_labels": other})
    return rows


def description(node):
    return " ".join(
        [node["name"], node.get("description", ""), *node.get("aliases", [])]
    )


def scope_ids(nodes, values):
    ids = sorted(set(values or ["unknown"]))
    if set(ids) - nodes.keys() - {"project", "unknown"}:
        raise ValueError("Unknown domain ID.")
    if len(ids) > 1 and {"project", "unknown"}.intersection(ids):
        raise ValueError("Use project or unknown as a single scope.")
    return ids


def scope_text(prompt):
    prose = re.sub(r"(?<!\w)(?:[\w./-]+/)?[\w.-]+\.[a-zA-Z]{1,8}\b", " ", prompt)
    # The verb in "return the result" does not name the Returns domain.
    return re.sub(r"\breturn(?=\s+(?:the|a|an|its|both)\b)", " ", prose, flags=re.I)


def tagged_scopes(prompt, nodes):
    tags = re.findall(r"@domain\(([\w.-]+)\)", prompt)
    return scope_ids(nodes, tags) if tags else None


def is_background(nodes: dict[str, dict[str, Any]], key: str) -> bool:
    return bool(nodes.get(key, {}).get("background"))


def foreground(nodes, labels):
    """Drop background domains when the task also names another domain.

    A background domain is a data-model noun or a technical layer, such as users or api.
    Most prompts name one, so it labels a task only when no other domain matches.
    """
    kept = [k for k in labels if not is_background(nodes, k)]
    return kept if kept else labels


def rule_labels(prompt, nodes):
    words = set(terms(prompt))
    scores = {k: len(words.intersection(terms(v))) for k, v in KINDS.items()}
    kind = max(scores, key=scores.get) if any(scores.values()) else "other"
    # A filename alone does not establish the business scope of a task.
    scope_words = set(terms(scope_text(prompt)))
    matched: dict[str, set[str]] = {}
    for key, node in nodes.items():
        for alias in [node["name"], *node.get("aliases", [])]:
            words = set(terms(alias))
            if words and words <= scope_words:
                matched.setdefault(key, set()).update(words)
    # Drop background matches first, so a background child cannot hide its parent.
    if any(not is_background(nodes, k) for k in matched):
        matched = {k: v for k, v in matched.items() if not is_background(nodes, k)}
    labels = []
    for key in matched:
        children = [k for k in matched if nodes[k].get("parent") == key]
        # A child name can contain its parent name. Keep the parent only when the task
        # also names it with other words: then the task concerns both domains.
        rest = scope_words - set().union(*(matched[k] for k in children))
        if not children or any(
            words and words <= rest
            for words in (
                set(terms(alias))
                for alias in [nodes[key]["name"], *nodes[key].get("aliases", [])]
            )
        ):
            labels.append(key)
    return kind, labels or ["unknown"]


def module_names(nodes: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Map each ID, name, and alias to its domain, as the module classifier reads them."""
    names = {}
    for key, node in nodes.items():
        for alias in [key, node["name"], *node.get("aliases", [])]:
            names[alias.casefold()] = key
    return names


def tracked_python_names(root: Path) -> set[str]:
    """Return the casefolded names of all tracked Python modules and their folders."""
    files = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.py"], text=True
    ).split("\0")
    names: set[str] = set()
    for file in filter(None, files):
        path = Path(file)
        names.update(part.casefold() for part in path.parent.parts)
        names.add(path.stem.casefold())
    return names


def catalog_coverage(
    root: Path, nodes: dict[str, dict[str, Any]], shared: list[str]
) -> dict[str, list[Any]]:
    """Find modules that no domain names, and module names that no module has.

    A module is covered when a domain ID, name, or alias, or a shared module entry,
    names the module or one of its package folders. A shared module or package holds
    the rules of many domains. An alias in snake_case counts as a module name, so it
    is stale when no tracked module or folder has that name.
    """
    names = set(module_names(nodes))
    shared_names = {m.casefold() for m in shared}
    known = names | shared_names
    present = tracked_python_names(root)
    return {
        "uncovered_modules": [
            file
            for file, module, folders in project_modules(root)
            if not known.intersection(n.casefold() for n in (module, *folders))
        ],
        "stale_module_aliases": [
            {"domain": key, "alias": alias}
            for key, node in nodes.items()
            for alias in node.get("aliases", [])
            if re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)+", alias, re.I)
            and alias.casefold() not in present
        ],
        "stale_shared_modules": [m for m in shared if m.casefold() not in present],
    }


def module_scopes(prompt, nodes):
    """Return the domains whose ID, name, or alias names a Python module in the prompt."""
    names = module_names(nodes)
    modules = re.findall(r"([\w-]+)\.py\b", prompt)
    return sorted({names[m.casefold()] for m in modules if m.casefold() in names})


def model_labels(agent, prompt, nodes):
    def choice(options, instruction):
        return {"type": "choice", "criteria": options, "instructions": instruction}

    questions = {"kind": choice(KINDS, "Which kind of engineering work is requested?")}
    for key, node in nodes.items():
        if not node.get("parent"):
            questions["domain." + key] = {
                "type": "noul",
                "instructions": "Does the requested work concern this business domain? "
                + description(node),
            }
    answers = agent.predict(prompt, questions)["answers"]
    kind = answers["kind"]
    labels = []
    for key in nodes:
        answer = answers.get("domain." + key, {})
        if answer.get("noul", 0) >= 0.5 and not answer.get("abstain"):
            children = {
                k: description(n) for k, n in nodes.items() if n.get("parent") == key
            }
            if children:
                options = {**children, "unknown": "No specific subdomain is clear."}
                sub = agent.predict(
                    prompt, {"sub": choice(options, "Which subdomain best applies?")}
                )["answers"]["sub"]
                if not sub.get("abstain") and sub["choice"] in children:
                    labels.append(sub["choice"])
                    continue
            labels.append(key)
    return {
        "kind": "other" if kind.get("abstain") else kind["choice"],
        "scopes": labels or ["unknown"],
        "confidence": kind.get("confidence"),
        "classifier": "laya",
        "revision": REV,
    }


def kind_threshold():
    """Return the opt-in Laya confidence below which a keyword kind is preferred."""
    value = os.environ.get("MEMORY_LAYA_MIN_KIND_CONFIDENCE", "")
    if not value:
        return None
    threshold = float(value)
    if not 0 <= threshold <= 1:
        raise ValueError("MEMORY_LAYA_MIN_KIND_CONFIDENCE must be between 0 and 1.")
    return threshold


class ClassifierReply(TypedDict):
    classifier: str
    kind: str
    scopes: list[str]
    confidence: NotRequired[float | None]


def parse_classifier_reply(value: object) -> ClassifierReply:
    if not isinstance(value, dict):
        raise ValueError("The classifier returned an invalid reply.")
    confidence = value.get("confidence")
    if (
        value.get("classifier") != "laya"
        or not isinstance(value.get("kind"), str)
        or value["kind"] not in KINDS
        or not isinstance(value.get("scopes"), list)
        or not all(isinstance(scope, str) for scope in value["scopes"])
        or (
            confidence is not None
            and (type(confidence) not in (int, float) or not 0 <= confidence <= 1)
        )
    ):
        raise ValueError("The classifier returned invalid labels.")
    return cast(ClassifierReply, value)


def classify(
    prompt: str,
    nodes: dict[str, dict[str, Any]],
    mode: str,
    explicit: list[str] | None = None,
) -> dict[str, object]:
    start = time.monotonic()
    kind, scopes = rule_labels(prompt, nodes)
    if explicit is None:
        explicit = tagged_scopes(prompt, nodes)
    classifier = os.environ.get("MEMORY_CLASSIFIER", "rules")
    # Module names count when the rules found no domain, or only background domains.
    weak_rules = scopes == ["unknown"] or all(is_background(nodes, k) for k in scopes)
    from_modules = False
    if (
        classifier == MODULE_CLASSIFIER
        and mode in ("laya", "domain")
        and explicit is None
        and weak_rules
    ):
        named = [k for k in module_scopes(prompt, nodes) if k not in scopes]
        if named:
            ruled = [k for k in scopes if k != "unknown"]
            combined = foreground(nodes, [*named, *ruled])
            from_modules = combined != ruled
            scopes = combined
    requested = scope_ids(nodes, explicit if explicit is not None else scopes)
    model_nodes = nodes if mode == "domain" and explicit is None else {}
    # Each label records its source, so an evaluation can attribute it to Laya or to keywords.
    result: dict[str, object] = {
        "kind": kind,
        "scopes": scopes,
        "classifier": "rules",
        "confidence": None,
        "kind_source": "rules",
        "scope_source": "module_name" if from_modules else "rules",
    }
    use_model = classifier not in RULE_CLASSIFIERS
    threshold = kind_threshold()
    if mode in ("laya", "domain") and use_model:
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(float(os.environ.get("MEMORY_CLASSIFY_TIMEOUT", "8")))
                client.connect(str(worker_socket()))
                client.sendall(
                    json.dumps([scope_text(prompt[:8000]), model_nodes]).encode()
                    + b"\n"
                )
                with client.makefile("rb") as stream:
                    reply = parse_classifier_reply(
                        json.loads(stream.readline(1_000_000))
                    )
            reply["scopes"] = scope_ids(nodes, foreground(nodes, reply["scopes"]))
            result = dict(reply)
            result["kind_source"] = "model"
            result["scope_source"] = "model" if model_nodes else "rules"
            if result["scopes"] == ["unknown"] and scopes != ["unknown"]:
                result["scopes"] = scopes
                result["scope_source"] = "catalog_alias"
            elif result["scopes"] == ["unknown"]:
                result["scope_source"] = "rules"
            confidence = reply.get("confidence")
            if (
                threshold is not None
                and kind != "other"
                and result["kind"] != kind
                and (confidence is None or confidence < threshold)
            ):
                result["model_kind"] = result["kind"]
                result["kind"] = kind
                result["kind_source"] = "rules_low_confidence"
        except (OSError, ValueError) as exc:
            result["fallback"] = type(exc).__name__
    elif mode in ("laya", "domain"):
        result["classifier_override"] = classifier
    if explicit is not None:
        result["scopes"] = requested
        result["scope_source"] = "explicit_tag"
    result["requested_scopes"] = requested
    result["latency_ms"] = round((time.monotonic() - start) * 1000, 2)
    return result


def worker_socket():
    return Path(
        os.environ.get(
            "MEMORY_SOCKET", str(Path.home() / ".local/state/project-memory/laya.sock")
        )
    )


def parse_embedding_reply(value: object, count: int) -> list[list[float]]:
    if not isinstance(value, dict) or value.get("model") != EMBEDDER_ID:
        raise ValueError("The worker returned vectors from another embedder.")
    vectors = value.get("vectors")
    if not isinstance(vectors, list) or len(vectors) != count:
        raise ValueError("The worker returned the wrong number of vectors.")
    for vector in vectors:
        if (
            not isinstance(vector, list)
            or len(vector) != EMBEDDING_DIM
            or not all(type(x) in (int, float) and math.isfinite(x) for x in vector)
        ):
            raise ValueError("The worker returned an invalid vector.")
    return cast(list[list[float]], vectors)


def embed(
    texts: list[str], socket_path: Path | None = None
) -> list[list[float]] | None:
    """Ask the worker for one vector per text. Return None when the worker cannot answer.

    socket_path replaces MEMORY_SOCKET, for a check of settings that are not in effect yet.
    """
    if not texts or len(texts) > EMBED_BATCH:
        raise ValueError(f"Embed between 1 and {EMBED_BATCH} texts per request.")
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(float(os.environ.get("MEMORY_CLASSIFY_TIMEOUT", "8")))
            client.connect(str(socket_path or worker_socket()))
            request = {"embed": [t[:8000] for t in texts]}
            client.sendall(json.dumps(request).encode() + b"\n")
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(16_000_000))
        return parse_embedding_reply(reply, len(texts))
    except (OSError, ValueError):
        return None


def worker(model_dir):
    import fcntl
    import socketserver

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import laya
    import torch

    torch.set_num_threads(min(4, torch.get_num_threads()))

    path = worker_socket()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checkpoint = Path(model_dir).resolve(strict=True) / "model.safetensors"
        with checkpoint.open("rb") as weights:
            if (
                hashlib.file_digest(weights, "sha256").hexdigest()
                != "4fa56de72383a9d3efa9cfa78955733c81b9fc8067a587ca4beb82c78107a24e"
            ):
                raise ValueError(
                    "The local weights do not match the pinned Laya checkpoint."
                )
        # Laya also accepts "mps" on Apple silicon. The default keeps recorded results comparable.
        agent = laya.load(
            str(Path(model_dir).resolve(strict=True)),
            device=os.environ.get("MEMORY_LAYA_DEVICE", "cpu"),
            vegaml=False,
        )

        encoder: dict[str, Any] = {}

        def vectors(texts):
            if (
                not isinstance(texts, list)
                or not 1 <= len(texts) <= EMBED_BATCH
                or not all(isinstance(t, str) for t in texts)
            ):
                raise ValueError("Send 1 to 32 texts to embed.")
            if not encoder:
                # Load the embedder on first use. A worker for Laya alone never loads it.
                from transformers import AutoModel, AutoTokenizer

                encoder["tokenizer"] = AutoTokenizer.from_pretrained(
                    EMBEDDER, revision=EMBEDDER_REV
                )
                encoder["model"] = AutoModel.from_pretrained(
                    EMBEDDER, revision=EMBEDDER_REV
                ).eval()
            batch = encoder["tokenizer"](
                [t[:8000] for t in texts],
                padding=True,
                truncation=True,
                max_length=256,
                return_tensors="pt",
            )
            with torch.inference_mode():
                hidden = encoder["model"](**batch).last_hidden_state
                # Mean pooling over real tokens, as the sentence-transformers model defines.
                mask = batch["attention_mask"].unsqueeze(-1).to(hidden.dtype)
                pooled = (hidden * mask).sum(1) / mask.sum(1).clamp(min=1e-9)
                unit = torch.nn.functional.normalize(pooled, dim=1)
            return {"model": EMBEDDER_ID, "vectors": unit.tolist()}

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    request = json.loads(self.rfile.readline(1_000_000))
                    if isinstance(request, dict) and "embed" in request:
                        reply = vectors(request["embed"])
                    else:
                        prompt, nodes = request
                        reply = model_labels(agent, prompt, nodes)
                except Exception as exc:
                    reply = {"error": type(exc).__name__}
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        path.unlink(missing_ok=True)
        with socketserver.UnixStreamServer(str(path), Handler) as server:
            path.chmod(0o600)
            server.serve_forever()
