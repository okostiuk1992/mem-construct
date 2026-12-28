"""Place the modules of the project in the domain catalog, by the user or by an agent."""

import json
import subprocess
import time
from collections.abc import Collection
from typing import Any

from mem_construct.classification.domain.catalog import (
    checked_catalog,
    label_words,
    overlapping_domain,
    terms,
)
from mem_construct.classification.domain.changes import alias_key
from mem_construct.classification.domain.modules import (
    has_other_changes,
    ConsideredDomain,
    ModuleAnswer,
    ModuleSuggestion,
    NewDomain,
    PlacedModule,
    SavedSuggestion,
)
from mem_construct.classification.infrastructure.catalog_files import (
    catalog_coverage,
    catalog_text,
    is_code_file,
    judged_catalog_version,
    module_coverage,
    module_domains,
    module_name,
    shared_modules,
    tracked_code_files,
    worktree_code_files,
)
from mem_construct.memory.application.store_tasks import TaskStore
from mem_construct.workspace.infrastructure.project import git, git_paths


# With more modules than this, the catalog needs new domains before a user can place each module.
UNPLACED_MODULES_MAX = 50
# A claim this old belongs to a judge call that never ended. A call takes at most 10 minutes.
MODULE_CLAIM_SECONDS = 900
CHANGED_DURING_SAVE = "The catalog changed during the save. Try again."
USER_REMOVED_NAME = "The user removed this module name from the catalog."


def needs_more_domains(gaps: dict[str, list[Any]]) -> bool:
    return len(gaps["uncovered_modules"]) > UNPLACED_MODULES_MAX


def maintenance_count(gaps: dict[str, list[Any]]) -> int:
    """Count the catalog updates that the user makes. A catalog without enough domains is one update."""
    if needs_more_domains(gaps):
        return 1
    return sum(map(len, gaps.values()))


def pending_module(path_of_module: str, reason: str) -> ModuleAnswer:
    return ModuleAnswer(
        module=path_of_module,
        status="pending",
        next=f"{reason} The user decides later. Do not edit the catalog.",
    )


class ModuleStore(TaskStore):
    def module_gaps(self, files: list[str] | None = None) -> dict[str, list[Any]]:
        """Compare the module names of the catalog with the tracked files.

        files are the tracked code files, for a caller that has them already.
        """
        if not self.nodes:
            # Without a catalog, each module has no domain. The reminder skips this case too.
            return {
                "uncovered_modules": [],
                "stale_module_aliases": [],
                "stale_shared_modules": [],
            }
        shared = shared_modules(self.catalog_path())
        return catalog_coverage(self.root, self.nodes, shared, files)

    def assign_module(self, path_of_module: str, domain: str | None) -> list[str]:
        """Name a module in the aliases of a domain, or in the shared modules without a domain.

        Return the modules that still have no domain. One name can place many files.
        """
        path = self.catalog_path()
        previous = catalog_text(path)
        if previous is None:
            raise ValueError(f"The catalog {path} does not exist.")
        files = tracked_code_files(self.root)
        data = self._catalog_with_module(previous, path_of_module, domain, files)
        if not self._save_catalog(path, previous, data):
            raise ValueError(CHANGED_DURING_SAVE)
        # The save also read the new catalog into the store.
        return self._forget_settled_reviews(files, data)

    def new_domain_placements(
        self, new: NewDomain, modules: list[str], files: list[str]
    ) -> list[str]:
        """Return the other files that the ID, the name or a term of a new domain names.

        files are the tracked code files. A caller with many domains reads them once.
        """
        node = {**new, "aliases": [module_name(module) for module in modules]}
        domains = module_domains(files, {new["id"]: node})
        return [path for path in files if domains[path] and path not in modules]

    def create_module_domain(
        self, new: NewDomain, modules: list[str], *, may_place: Collection[str] = ()
    ) -> None:
        """Add a domain and name its modules in the same save of the catalog.

        may_place has the other files that the user saw as an effect of the new domain.
        """
        path = self.catalog_path()
        previous = catalog_text(path)
        if previous is None:
            raise ValueError(f"The catalog {path} does not exist.")
        data = json.loads(previous)
        if new["id"] in checked_catalog(data):
            raise ValueError(f"The domain ID {new['id']} already exists.")
        files = tracked_code_files(self.root)
        # The ID or the name of the new domain can name a module, so look before it is there.
        waiting = self.module_gaps(files)["uncovered_modules"]
        if not set(modules) & set(waiting):
            raise ValueError("No module waits for this domain now.")
        for other in self.new_domain_placements(new, modules, files):
            if other not in may_place:
                raise ValueError(
                    f"The new domain also places {other}. Reload the page."
                )
        data["domains"].append(dict(new))
        for module in modules:
            nodes = self._merge_local_aliases(checked_catalog(data))
            shared = data.get("shared_modules", [])
            if module in module_coverage(files, nodes, shared)["uncovered_modules"]:
                data = self._catalog_with_module(
                    json.dumps(data), module, new["id"], files
                )
        if not self._save_catalog(path, previous, data):
            raise ValueError(CHANGED_DURING_SAVE)
        self._forget_settled_reviews(files, data)

    def _forget_settled_reviews(
        self, files: list[str], data: dict[str, Any]
    ) -> list[str]:
        """Drop the answers of the judge for the modules that the saved catalog covers.

        Return the modules that still have no domain.
        """
        coverage = module_coverage(files, self.nodes, data.get("shared_modules", []))
        left = coverage["uncovered_modules"]
        with self.db:
            # The user decided, so a later removal of the name starts without old answers.
            self.db.executemany(
                "DELETE FROM module_reviews WHERE path=?",
                [(file,) for file in set(files).difference(left)],
            )
        return left

    def _catalog_with_module(
        self, text: str, path_of_module: str, domain: str | None, files: list[str]
    ) -> dict[str, Any]:
        """Return the catalog of the text with the name of a module added."""
        module = module_name(path_of_module)
        data = json.loads(text)
        nodes = checked_catalog(data)
        effective = self._merge_local_aliases(nodes)
        # Another process can place the module first. The save compares the same catalog text.
        coverage = module_coverage(files, effective, data.get("shared_modules", []))
        if path_of_module not in coverage["uncovered_modules"]:
            raise ValueError("Select a module without a domain. Reload the page.")
        if domain is None:
            data.setdefault("shared_modules", []).append(module)
        else:
            if problem := self._module_alias_problem(effective, domain, module):
                raise ValueError(problem)
            nodes[domain].setdefault("aliases", []).append(module)
        return data

    def _module_alias_problem(
        self, nodes: dict[str, dict[str, Any]], domain: str, module: str
    ) -> str | None:
        if domain not in nodes:
            return "Select an existing catalog domain."
        words = frozenset(terms(module))
        # The coverage compares the exact module name. An alias with the same words is not enough.
        if words in label_words(nodes[domain]):
            return None
        reason = self.alias_conflict(nodes, domain, words, module=True)
        if reason:
            return f"{module} cannot name {domain}: {reason}."
        for local in self.local_aliases():
            other, alias = local["domain"], frozenset(local["alias"].split())
            if other not in nodes:
                # The change that nodes shows takes this domain out of the catalog.
                continue
            # A promotion uses the strict rule. This name must not make it refuse the alias.
            pair = {domain: nodes[domain], other: nodes[other]}
            if overlapping_domain(pair, {domain: [words]}, other, alias):
                return (
                    f"{module} holds the local alias {local['alias']} of domain "
                    f"{local['domain']}. Promote that alias first."
                )
        return None

    def module_move_problem(
        self,
        nodes: dict[str, dict[str, Any]],
        path_of_module: str,
        domain: str | None,
        files: list[str],
    ) -> str | None:
        """Return why a module cannot move to a domain of a changed catalog, or None.

        nodes is the catalog after the change that leaves the module without a domain.
        Without a domain, the module becomes a shared one. A module name places each file
        that has it, so it cannot be the name of a file of another domain. files are the
        tracked code files. A caller with many modules reads them once.
        """
        if domain is None:
            return None
        name = module_name(path_of_module)
        if problem := self._module_alias_problem(nodes, domain, name):
            return problem
        named = {**nodes[domain], "aliases": [*nodes[domain].get("aliases", []), name]}
        before = module_domains(files, nodes)
        after = module_domains(files, {**nodes, domain: named})
        for path, domains in after.items():
            if before[path] and domains != before[path]:
                return f"{name} also places {path} in {domain}."
        return None

    def new_domain_problem(self, path_of_module: str) -> str | None:
        """Return why the name of a module cannot be an alias of a new domain, or None."""
        module = module_name(path_of_module)
        # An empty domain stands for the new one, so only the other domains can conflict.
        new = {"id": "", "name": ""}
        reason = self.alias_conflict(
            {**self.nodes, "": new}, "", frozenset(terms(module)), module=True
        )
        if reason is None:
            return None
        return (
            f"{module} cannot name a new domain: {reason}. "
            "Mark the module as shared, or select the domain that it overlaps."
        )

    def module_suggestion_problem(
        self, path_of_module: str, suggestion: ModuleSuggestion
    ) -> str | None:
        """Return why the catalog cannot take a suggestion, or None."""
        domain, new = suggestion["domain"], suggestion["new_domain"]
        if domain is not None:
            return self._module_alias_problem(
                self.nodes, domain, module_name(path_of_module)
            )
        if new is None:
            return None
        if new["id"] in self.nodes:
            return f"The domain {new['id']} exists. Suggest it as the existing domain."
        return self.new_domain_problem(path_of_module)

    def _new_suggestion_problem(
        self, path_of_module: str, suggestion: ModuleSuggestion
    ) -> str | None:
        """Return why the store cannot save a suggestion, or None."""
        considered = suggestion.get("also_considered")
        if considered and considered["domain"] not in self.nodes:
            return (
                f"The domain {considered['domain']} in also_considered does not exist."
            )
        return self.module_suggestion_problem(path_of_module, suggestion)

    def _known_considered(self, saved: ModuleSuggestion) -> ConsideredDomain | None:
        """Return the other domain of a saved suggestion while the catalog has it."""
        considered = saved.get("also_considered")
        return considered if considered and considered["domain"] in self.nodes else None

    def new_modules(self, task: str) -> list[str]:
        """Return the modules without a domain that the task added and no hook asked about.

        A catalog that names almost no module needs new domains first, so it gives none.
        """
        # The scan of the repository is slow, so do it only for a file that can be a module.
        added = self._unasked_files(task)
        if not added or not self.nodes:
            return []
        gaps = self._gaps_in(worktree_code_files(self.root))
        if needs_more_domains(gaps):
            return []
        return [path for path in gaps["uncovered_modules"] if path in added]

    def _gaps_in(self, files: list[str]) -> dict[str, list[Any]]:
        return module_coverage(files, self.nodes, shared_modules(self.catalog_path()))

    def _unasked_files(self, task: str) -> set[str]:
        """Return the code files that the task added and no hook asked about."""
        # A discarded branch can remove a name that an agent added. Then ask again.
        named = {item["path"] for item in self.placed_modules()}
        lost = {
            path
            for path, saved in self._saved_suggestions().items()
            if saved["state"] == "placed" and path not in named
        }
        rows = self.db.execute("SELECT path FROM module_suggestions")
        asked = {row[0] for row in rows} - lost
        return {
            path
            for path in self._files_added_by_task(task) - asked
            if is_code_file(path, "")
        }

    def claim_module_request(self, task: str, modules: list[str]) -> list[str]:
        """Mark modules as asked. Return those that no other hook claimed first."""
        with self.db:
            return [path for path in modules if self._claim_request(task, path)]

    def _claim_request(
        self, task: str, path_of_module: str, *, take_unanswered: bool = False
    ) -> bool:
        """Give the request for a module to the task. The caller owns the transaction.

        The caller names a placed module only when this catalog does not have its name.
        With take_unanswered, the task also takes a request that no agent answered.
        """
        claimed = self.db.execute(
            """INSERT INTO module_suggestions(path,task) VALUES(?,?)
            ON CONFLICT(path) DO UPDATE SET task=excluded.task,suggestion=NULL
            WHERE json_extract(suggestion,'$.state')='placed'
            OR (? AND suggestion IS NULL)""",
            (path_of_module, task, take_unanswered),
        )
        return claimed.rowcount == 1

    def suggest_module(
        self,
        task: str,
        path_of_module: str,
        suggestion: ModuleSuggestion,
        *,
        place: bool,
    ) -> ModuleAnswer:
        """Save the domain that an agent gives a module, also before the stop hook asks.

        With place, write the name to the catalog, so one commit can hold both.
        """
        files = worktree_code_files(self.root)
        if path_of_module not in files:
            raise ValueError(
                f"{self.root} has no code file {path_of_module}. Use its path from the "
                "repository root."
            )
        for item in self.placed_modules():
            if item["path"] == path_of_module:
                # The agent can call again when it lost the first answer.
                return self._placed_answer(path_of_module, item["domain"])
        gaps = self._gaps_in(files)
        if path_of_module not in gaps["uncovered_modules"]:
            return ModuleAnswer(
                module=path_of_module,
                status="covered",
                next="The catalog already covers this file, or its name or folder shows "
                "that it needs no domain, such as a test, a script, or a migration. "
                "Do not call again for it.",
            )
        if problem := self._new_suggestion_problem(path_of_module, suggestion):
            raise ValueError(problem)
        if needs_more_domains(gaps):
            return pending_module(
                path_of_module,
                "Too many modules have no domain, so domains come first.",
            )

        added = path_of_module in self._files_added_by_task(task)
        saved = self._save_suggestion(task, path_of_module, suggestion, added=added)
        if place:
            return self._place_module(path_of_module, saved, files)
        return pending_module(path_of_module, "The suggestion is saved.")

    def _save_suggestion(
        self,
        task: str,
        path_of_module: str,
        suggestion: ModuleSuggestion,
        *,
        added: bool,
    ) -> SavedSuggestion:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if added:
                # Another task can hold the request for a file that it did not add.
                self._claim_request(task, path_of_module, take_unanswered=True)
            row = self.db.execute(
                "SELECT task FROM module_suggestions WHERE path=?", (path_of_module,)
            ).fetchone()
            earlier = self._saved_suggestions().get(path_of_module)
            if row is None or row["task"] != task:
                raise ValueError(self._request_problem(task, path_of_module, earlier))
            # A later suggestion does not cancel an Undo of the user.
            undone = earlier is not None and earlier["state"] == "undone"
            saved: SavedSuggestion = {
                **suggestion,
                "state": "undone" if undone else "suggested",
            }
            self._write_suggestion(path_of_module, saved)
        return saved

    def _request_problem(
        self, task: str, path_of_module: str, earlier: SavedSuggestion | None
    ) -> str:
        """Return why a task cannot suggest the domain of a module."""
        if earlier is not None and earlier["state"] == "undone":
            return USER_REMOVED_NAME
        if earlier is not None:
            return (
                "Another task already suggested a domain for this module. The user "
                "decides later."
            )
        if self.db.execute(
            "SELECT 1 FROM task_earlier_files WHERE task=?", (task,)
        ).fetchone():
            return (
                f"Name a module that this task added. The task did not add "
                f"{path_of_module}, or the file is older than its work in this worktree."
            )
        return (
            "MemConstruct does not know which files this task added. The task is "
            "unknown, or it started without a catalog."
        )

    def _write_suggestion(self, path_of_module: str, saved: SavedSuggestion) -> None:
        self.db.execute(
            "UPDATE module_suggestions SET suggestion=? WHERE path=?",
            (json.dumps(saved, ensure_ascii=False), path_of_module),
        )

    def _saved_suggestions(self) -> dict[str, SavedSuggestion]:
        rows = self.db.execute(
            """SELECT path,suggestion FROM module_suggestions
            WHERE suggestion IS NOT NULL ORDER BY rowid DESC"""
        )
        suggestions = {}
        for path, text in rows:
            saved: SavedSuggestion = json.loads(text)
            # An older version saved no state.
            saved.setdefault("state", "suggested")
            suggestions[path] = saved
        return suggestions

    def _place_module(
        self, path_of_module: str, saved: SavedSuggestion, files: list[str]
    ) -> ModuleAnswer:
        """Write the name of a module to its suggested domain, for the commit of the module.

        The suggestion waits for the user when the catalog cannot take the name now.
        """
        path = self.catalog_path()
        previous = catalog_text(path)
        if previous is None:
            return pending_module(path_of_module, "The catalog does not exist.")
        domain = saved["domain"]
        if domain is None:
            return pending_module(
                path_of_module, "Only an existing domain takes a module."
            )
        if refusal := self._placement_refusal(path_of_module, previous):
            return pending_module(path_of_module, refusal)

        placed: SavedSuggestion = {**saved, "state": "placed"}
        try:
            data = self._catalog_with_module(previous, path_of_module, domain, files)
            # The save refuses a catalog that changed after the checks above.
            written = self._save_catalog(
                path,
                previous,
                data,
                move_data=lambda: self._write_suggestion(path_of_module, placed),
            )
        except ValueError as exc:
            return pending_module(path_of_module, str(exc))
        if not written:
            return pending_module(path_of_module, "The catalog changed in the save.")
        return self._placed_answer(path_of_module, domain)

    def _placed_answer(self, path_of_module: str, domain: str) -> ModuleAnswer:
        return ModuleAnswer(
            module=path_of_module,
            status="placed",
            next=f"{self.catalog_path()} names the module in domain {domain}. "
            "Include this change when you commit the module. Do not commit only for "
            "this change. Only the user can select another domain.",
        )

    def _placement_refusal(self, path_of_module: str, text: str) -> str | None:
        """Return why an agent cannot add this module to the catalog text, or None."""
        name = module_name(path_of_module).casefold()
        saved = self._saved_suggestions()
        # The catalog holds module names, so an Undo covers each file with the same name.
        if any(
            item["state"] == "undone" and module_name(path).casefold() == name
            for path, item in saved.items()
        ):
            return USER_REMOVED_NAME
        catalog, root = self.catalog_path().resolve(), self.root.resolve()
        if not catalog.is_relative_to(root):
            return "The catalog is not in this worktree."
        file = catalog.relative_to(root).as_posix()
        try:
            committed = json.loads(git(root, "show", f"HEAD:{file}"))
        except subprocess.CalledProcessError:
            return "The catalog is not in the last commit."
        placed = {
            (item["domain"], module_name(path))
            for path, item in saved.items()
            if item["state"] == "placed" and item["domain"] is not None
        }
        if has_other_changes(json.loads(text), committed, placed):
            # The agent would commit these changes with its own.
            return "The catalog has other changes that are not in a commit."
        return None

    def placed_modules(self) -> list[PlacedModule]:
        """Return the modules that agents added to the catalog of this worktree, newest first."""
        placed = []
        for path, saved in self._saved_suggestions().items():
            domain, name = saved["domain"], module_name(path)
            if saved["state"] != "placed" or domain not in self.nodes:
                continue
            if name not in self.nodes[domain].get("aliases", []):
                continue
            item = PlacedModule(
                path=path, name=name, domain=domain, reason=saved["reason"]
            )
            if considered := self._known_considered(saved):
                item["also_considered"] = considered
            placed.append(item)
        return placed

    def undo_placed_module(self, path_of_module: str) -> None:
        """Remove a module name that an agent added. The suggestion then waits for the user."""
        placed = {item["path"]: item for item in self.placed_modules()}
        if path_of_module not in placed:
            raise ValueError("The catalog does not have this module. Reload the page.")
        item = placed[path_of_module]
        path = self.catalog_path()
        previous = catalog_text(path)
        data = json.loads(previous or "{}")
        node = checked_catalog(data).get(item["domain"], {})
        if item["name"] not in node.get("aliases", []):
            raise ValueError("The catalog does not have this module. Reload the page.")
        node["aliases"].remove(item["name"])
        saved = self._saved_suggestions()[path_of_module]
        undone: SavedSuggestion = {**saved, "state": "undone"}
        if not self._save_catalog(
            path,
            previous,
            data,
            move_data=lambda: self._write_suggestion(path_of_module, undone),
        ):
            raise ValueError(CHANGED_DURING_SAVE)

    def remove_shared_module(self, module: str) -> None:
        """Remove a name from the shared modules when no module of the project has it."""
        path = self.catalog_path()
        previous = catalog_text(path)
        # The page can be old. A module with this name can exist again.
        if module not in self.module_gaps()["stale_shared_modules"]:
            raise ValueError(
                "Select a shared module that no longer exists. Reload the page."
            )
        data = json.loads(previous or "{}")
        shared = data.get("shared_modules", [])
        data["shared_modules"] = [name for name in shared if name != module]
        if not self._save_catalog(path, previous, data):
            raise ValueError(CHANGED_DURING_SAVE)

    def keep_modules_out(self, domain: str, dropped: set[str]) -> None:
        """Treat an alias that the user removed from a domain as an Undo of its modules."""
        for path, saved in self._saved_suggestions().items():
            if (
                saved["state"] == "placed"
                and saved["domain"] == domain
                and alias_key(module_name(path)) in dropped
            ):
                self._write_suggestion(path, {**saved, "state": "undone"})

    def modules_to_judge(self) -> list[str]:
        """Return the committed modules that wait for a suggestion of the judge.

        An error waits for a change of the catalog that the judge reads. A module with an
        earlier error comes last, the oldest error first. A catalog that names almost no
        module needs new domains first, so it gives none.
        """
        gaps = self.module_gaps()
        modules = gaps["uncovered_modules"]
        if not modules or needs_more_domains(gaps):
            return []
        version = judged_catalog_version(self.nodes)
        errors = self.db.execute(
            "SELECT path,judged_version FROM module_reviews WHERE error IS NOT NULL ORDER BY rowid"
        ).fetchall()
        settled = {path for path, judged in errors if judged == version}
        settled |= self.module_suggestions(modules).keys()
        failed = [path for path, _ in errors]
        waiting = [path for path in modules if path not in settled]
        waiting.sort(key=lambda path: failed.index(path) if path in failed else -1)
        head = self.head()
        if not waiting or head == "unborn":
            return []
        # The judge reads the commit, so a file that is only staged waits for its commit.
        listing = ("ls-tree", "-r", "--full-tree", "--name-only", head)
        committed = set(git_paths(self.root, *listing, errors="replace"))
        return [path for path in waiting if path in committed]

    def module_check_wait(self) -> float | None:
        """Return the seconds until the judge can read modules, or None when no module waits."""
        return self.catalog_quiet_wait() if self.modules_to_judge() else None

    def claim_module(self, path_of_module: str) -> bool:
        """Whether this caller can send the module to the judge. Then release the claim."""
        now = time.time()
        with self.db:
            claimed = self.db.execute(
                """INSERT INTO module_claims VALUES(?,?) ON CONFLICT(path)
                DO UPDATE SET claimed=excluded.claimed WHERE claimed<?""",
                (path_of_module, now, now - MODULE_CLAIM_SECONDS),
            )
        return claimed.rowcount == 1

    def release_module(self, path_of_module: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM module_claims WHERE path=?", (path_of_module,))

    def keep_module_suggestion(
        self, path_of_module: str, suggestion: ModuleSuggestion
    ) -> None:
        """Keep a suggestion of the judge until the user saves a domain for the module."""
        if problem := self._new_suggestion_problem(path_of_module, suggestion):
            raise ValueError(problem)
        content = json.dumps(suggestion, ensure_ascii=False)
        version = judged_catalog_version(self.nodes)
        self._keep_module_review(path_of_module, content, None, version)

    def keep_module_error(self, path_of_module: str, error: str, version: str) -> None:
        """Keep why the judge gave no suggestion. version is the judged catalog that it read."""
        self._keep_module_review(path_of_module, None, error, version)

    def _keep_module_review(
        self, path: str, suggestion: str | None, error: str | None, version: str
    ) -> None:
        if path not in self.module_gaps()["uncovered_modules"]:
            # The user placed the module while the judge read it.
            return
        with self.db:
            self.db.execute(
                """INSERT OR REPLACE INTO module_reviews(path,suggestion,error,judged_version)
                VALUES(?,?,?,?)""",
                (path, suggestion, error, version),
            )

    def retry_modules(self, modules: list[str]) -> None:
        """Let the judge read these modules again, because the judge failed and not the modules."""
        with self.db:
            self.db.executemany(
                "UPDATE module_reviews SET judged_version='' WHERE path=? AND error IS NOT NULL",
                [(path,) for path in modules],
            )

    def module_errors(self, modules: list[str]) -> dict[str, str]:
        """Return why the judge gave no suggestion for these modules."""
        rows = self.db.execute(
            "SELECT path,error FROM module_reviews WHERE error IS NOT NULL"
        )
        return {path: error for path, error in rows if path in modules}

    def module_suggestions(self, modules: list[str]) -> dict[str, ModuleSuggestion]:
        """Return the suggestions of agents and the judge that the current catalog can take."""
        judged = self.db.execute(
            "SELECT path,suggestion FROM module_reviews WHERE suggestion IS NOT NULL"
        )
        suggestions = {}
        # The agent that added a module knows it best, so its suggestion replaces the judge's.
        for path, saved in (
            *((path, json.loads(text)) for path, text in judged),
            *self._saved_suggestions().items(),
        ):
            suggestion = ModuleSuggestion(
                domain=saved["domain"],
                new_domain=saved["new_domain"],
                reason=saved["reason"],
            )
            if considered := self._known_considered(saved):
                suggestion["also_considered"] = considered
            new = suggestion["new_domain"]
            if new is not None and new["id"] in self.nodes:
                # The user created the domain for another module.
                suggestion = {**suggestion, "domain": new["id"], "new_domain": None}
            if path in modules and not self.module_suggestion_problem(path, suggestion):
                suggestions[path] = suggestion
        return suggestions
