"""Ask the embedding worker for vectors of records and queries."""

import json
import math
import os
import socket
from pathlib import Path
from typing import cast

from mem_construct.workspace.infrastructure.project import default_state_root

# Phase 2 selected this embedder. The worker loads this revision from the local cache.
EMBEDDER = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDER_REV = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
EMBEDDER_ID = f"{EMBEDDER}@{EMBEDDER_REV}"
EMBEDDING_DIM = 384
# The worker answers at most this many texts per embedding request.
EMBED_BATCH = 32


def worker_socket() -> Path:
    # The name comes from the earlier Laya worker. Settings and running workers use it.
    if socket_path := os.environ.get("MEMORY_SOCKET"):
        return Path(socket_path)
    return default_state_root() / "laya.sock"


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
