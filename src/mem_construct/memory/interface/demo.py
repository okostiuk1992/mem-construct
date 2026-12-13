"""Show the verification boundary in a disposable Git repository."""

import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from mem_construct.memory.application.checks import run_check
from mem_construct.memory.application.store import Store


@contextmanager
def demo_project() -> Iterator[Path]:
    """Keep Git, the catalog, and the worker separate from the caller's project."""
    with tempfile.TemporaryDirectory(prefix="memc-demo-") as directory:
        root = Path(directory).resolve()
        inherited = {
            k: v for k, v in os.environ.items() if k.startswith(("GIT_", "MEMORY_"))
        }
        try:
            for name in inherited:
                del os.environ[name]
            os.environ.update(
                GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL=os.devnull,
                MEMORY_STATE=str(root / "state"),
                MEMORY_SOCKET=str(root / "offline.sock"),
            )
            project = root / "shop"
            subprocess.run(
                ["git", "init", "-q", "--template=", str(project)], check=True
            )
            yield project
        finally:
            for name in list(os.environ):
                if name.startswith(("GIT_", "MEMORY_")):
                    del os.environ[name]
            os.environ.update(inherited)


def demonstrate(store: Store) -> None:
    claim = "The shop offers free shipping on orders of $50 or more."
    query = "What is the free shipping threshold?"
    (store.root / "shipping.py").write_text(
        "def free_shipping(dollars: int) -> bool:\n    return dollars >= 50\n"
    )
    print("1. Save a candidate in a temporary shop project.")
    store.start("shipping", "Check the free shipping threshold.")
    memory = store.submit("shipping", claim, "See free_shipping in shipping.py.")["id"]
    print(f"   {claim}")
    if store.recall("shipping", query)["records"]:
        raise RuntimeError("The lookup returned an unverified memory.")
    print("   Recall found no verified memories.")

    print("\n2. Check the shipping threshold in shipping.py.")
    command = [
        sys.executable,
        "-I",
        "-S",
        "-c",
        "import runpy, sys; free = runpy.run_path('shipping.py')['free_shipping']; "
        "sys.exit(0 if not free(49) and free(50) else 1)",
    ]
    code, _ = run_check(store, memory, command, None, expect="candidate")
    if code:
        raise RuntimeError("The shipping check failed.")
    print("   The check passed. A $49 order pays for shipping. A $50 order ships free.")

    print(f"\n3. Ask in a new task. {query}")
    store.start("checkout", "Write the shipping message for checkout.")
    records = store.recall("checkout", query)["records"]
    if not records or records[0]["id"] != memory:
        raise RuntimeError("The new task could not recall the verified memory.")
    print(f"   Verified memory  {records[0]['text']}")


def demo() -> None:
    with demo_project() as project, closing(Store(project)) as store:
        demonstrate(store)
    print("\nMemConstruct removed the temporary project and its store.")
    print("Run memc init in your Git repository to save your own first memory.")
