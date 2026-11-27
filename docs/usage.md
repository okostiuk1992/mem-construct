# Use MemConstruct

This guide tells you how to work with the memory system after you install it. Read the [install guide](install.md) first.
The [README](../README.md) gives all commands and options.

## How the system works

The system keeps verified knowledge about a repository and gives it to the agent at the start of each task. The agent proposes new knowledge as candidates. A candidate becomes active only after a check or you confirm it.

```mermaid
sequenceDiagram
    actor You
    participant Agent as Codex or Claude Code
    participant Hook as Prompt hook
    participant Stop as Stop hook
    participant Store
    participant MCP as MCP server

    You->>Agent: Prompt "Fix the refund rounding."
    Agent->>Hook: Prompt event
    Hook->>Store: Label the task (kind, domains)
    Store-->>Hook: Verified records for the domains
    Hook-->>Agent: Task ID and records as context
    Agent->>MCP: recall (when it needs more)
    MCP->>Store: Search
    Store-->>MCP: Records
    Agent->>Stop: End of the turn
    Stop->>Store: Task changed files and submitted nothing?
    Stop-->>Agent: Once per task: submit what a test proved
    Agent->>MCP: submit (a new claim with evidence and check)
    MCP->>Store: Save a candidate
    You->>Store: memc review (accept, check, or reject)
```

## Record life cycle

```mermaid
stateDiagram-v2
    [*] --> Candidate: The agent submits
    Candidate --> Active: A check passes, or you accept it
    Candidate --> Forgotten: You reject it
    Active --> Active: recheck passes
    Active --> Superseded: verify --replaces
    Active --> Forgotten: forget
    Forgotten --> Active: restore (when it was active)
```

Only active records go into recall. A forgotten record keeps its audit history. `restore` gives a record back its previous status.

| Kind | Use it for | Needs before recall |
|---|---|---|
| `fact` | A fact about the code or the project. | A check or your proof. |
| `rule` | A business rule. | A check or your proof, and an example that you accept. |
| `pitfall` | A verified cause of a failure. | A check or your proof. |

## Daily work

1. Give the agent a task in the usual way. You do not need to start memory yourself. The prompt hook does it.
2. To set the scope yourself, add a label to the prompt, for example `@domain(refunds)`.
3. With the `guarded` profile, the stop hook asks the agent once per task to submit what a test proved. Without it, ask the agent yourself.
4. Review the candidates when the reminder line tells you to.

The reminder line comes after `git pull` or a branch change, and before `git push`:

```text
mem-construct: 3 candidates to review (mem-construct review); 1 alias proposals (mem-construct aliases list)
```

## Review candidates

```sh
memc review
```

`review` shows each candidate with its claim, evidence, proposed example, and proposed check. Press a key:

| Key | Action |
|---|---|
| `c` | Run the proposed check. If it passes, the record becomes active, and the store keeps the check. |
| `a` | Accept the record with your own proof. |
| `e` | Change the example. |
| `d` | Change the domains. |
| `r` | Reject the record. |
| `s` | Skip the record. |
| `q` | Stop. |

Read each proposed check before you press `c`. It runs with your permissions.

## Use the web UI

```sh
memc ui
```

`memc ui` opens a page in your browser. The page shows the stores of all repositories on this machine. Use it in place of `review`, `list`, `aliases`, `report`, and `stats`.

1. Select a project on the **Projects** page or in the header.
2. On **Review**, decide on each candidate. Accept it with a proof, run its proposed check, reject it, or skip it.
3. On **Records**, filter the records. Select a row to verify, pin, change the domains, forget, restore, or recheck the record.
4. On **Aliases**, select one or more proposals. Then accept or reject them.
5. On **Metrics**, read the counts of the store and the pass rate of each record.

Before a check runs, the page shows the folder and each argument of the command. Read them before you select **Run the command**. The command runs with your permissions.

A store from an earlier version shows its digest in place of the repository name. The next task in that repository, or `memc install`, records the name and the path. The server listens on `127.0.0.1` only. Its address contains a token for the session, so keep the address private. The [README](../README.md#web-ui) gives the details.

## Verify from the command line

Use these commands when you do not use `review`.

```sh
memc list
memc inspect 4
memc check 4 -- python -m unittest tests.test_refunds
memc verify 4 'Confirmed with the billing team.'
```

- `check` runs the command. When it passes, the record becomes active, and the store keeps the command.
- `verify` records your own verdict. Add `--replaces OLD_ID` to replace an older record.
- For a rule, give the example that you checked: `memc check --example '18 refund cents settle to 17 cents.' 4 -- python -m unittest tests.test_refund_boundary`.

## Correct the knowledge

| Command | Effect |
|---|---|
| `memc scope ID DOMAIN_ID` | Changes the domains of a record. |
| `memc pin ID` / `memc unpin ID` | Prevents the recall policy from merging or forgetting the record automatically, or removes that protection. |
| `memc forget ID` | Removes a record from recall. Its history stays. |
| `memc restore ID` | Puts a forgotten record back to its previous status. |
| `memc trace` | Shows the event history. |

## Maintain the catalog

```mermaid
flowchart LR
    R["Reminder line"] --> A{"What waits?"}
    A -->|"alias proposals"| B["memc aliases list, then accept or reject"]
    A -->|"modules without a domain"| C["Edit the catalog"]
    C --> D["memc catalog-check --prompt '...'"]
    B --> E["Commit the catalog through a pull request"]
    D --> E
```

1. Run `memc aliases list`. Accept good phrases with `memc aliases accept 3 5`. Reject others with `memc aliases reject 4`.
2. After you add, rename, or remove a module, run `memc catalog-check`.
3. Fix each entry in `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules`.
4. Test the catalog with typical task words: `memc catalog-check --prompt "..."`. Read `overlaps` and the domains of each prompt.
5. Commit catalog changes through a pull request.

## Keep the knowledge correct

```sh
memc recheck
```

`recheck` runs the stored check of each active record again. It exits with status 1 when a check fails, and it does not change the record. Run it after a contract change or before a release. Then forget or replace each record that failed.

## Monitor the use

```sh
memc report
memc stats
memc outcome TASK pass 'All settlement checks passed.'
```

- `report` counts tasks, lookups, records, outcomes, and alias proposals. Save each report and compare it with the previous one.
- `stats` shows the pass rate of the judged tasks that received each record. A low rate can show an old or out-of-scope record.
- `outcome` records the verdict of a task. Agents do not record verdicts, so `stats` and the `outcomes` section of `report` need this command.

## Troubleshoot

| Symptom | Action |
|---|---|
| The agent gets no records. | Run `memc doctor`. Make sure that the worker runs and that the agent trusts the hook. |
| `doctor` shows a worker problem. | Start the worker with `mem-construct worker`. |
| A task gets the wrong domains. | Run `memc catalog-check --prompt "<the prompt>"`. Add aliases, or mark background domains. |
| The agent gets an old record. | Run `memc recheck`. Then forget or replace the record. |
| A new worktree has no memory. | Run the install command again with `--all-worktrees`. |
