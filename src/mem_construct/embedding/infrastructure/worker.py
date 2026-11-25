"""Serve embeddings of the pinned embedder through a private Unix socket.

Only the worker function imports torch and transformers. The embeddings extra
provides them, and the hooks start without them.
"""

import json
import os

from mem_construct.embedding.infrastructure.embedder import (
    EMBED_BATCH,
    EMBEDDER,
    EMBEDDER_ID,
    EMBEDDER_REV,
    worker_socket,
)


def worker() -> None:
    """Serve embeddings of the pinned embedder through a private Unix socket."""
    import fcntl
    import socketserver

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import torch
    from transformers import AutoModel, AutoTokenizer

    torch.set_num_threads(min(4, torch.get_num_threads()))

    path = worker_socket()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        tokenizer = AutoTokenizer.from_pretrained(EMBEDDER, revision=EMBEDDER_REV)
        model = AutoModel.from_pretrained(EMBEDDER, revision=EMBEDDER_REV).eval()

        def vectors(texts: object) -> dict[str, object]:
            if (
                not isinstance(texts, list)
                or not 1 <= len(texts) <= EMBED_BATCH
                or not all(isinstance(t, str) for t in texts)
            ):
                raise ValueError("Send 1 to 32 texts to embed.")

            batch = tokenizer(
                [t[:8000] for t in texts],
                padding=True,
                truncation=True,
                max_length=256,
                return_tensors="pt",
            )
            with torch.inference_mode():
                hidden = model(**batch).last_hidden_state
                # Mean pooling over real tokens, as the sentence-transformers model defines.
                mask = batch["attention_mask"].unsqueeze(-1).to(hidden.dtype)
                pooled = (hidden * mask).sum(1) / mask.sum(1).clamp(min=1e-9)
                unit = torch.nn.functional.normalize(pooled, dim=1)

            return {"model": EMBEDDER_ID, "vectors": unit.tolist()}

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                try:
                    request = json.loads(self.rfile.readline(1_000_000))
                    if not isinstance(request, dict) or "embed" not in request:
                        raise ValueError("Send an embed request.")
                    reply = vectors(request["embed"])
                except Exception as exc:
                    reply = {"error": type(exc).__name__}
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        path.unlink(missing_ok=True)
        with socketserver.UnixStreamServer(str(path), Handler) as server:
            path.chmod(0o600)
            server.serve_forever()
