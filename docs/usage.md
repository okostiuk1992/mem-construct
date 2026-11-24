# Use pebbletrail

This guide tells you how to work with the memory system after you install it. Read the [install guide](install.md) first.
The [README](../README.md) gives all commands and options.

## How the system works

The system keeps verified knowledge about a repository and gives it to the agent at the start of each task. The agent proposes new knowledge as candidates. A candidate becomes active only after a check or you confirm it.

```mermaid
sequenceDiagram
    actor You
    participant Agent as Codex or Claude Code
    participant Hook as Prompt hook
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
    Agent->>MCP: submit (a new claim with evidence)
    MCP->>Store: Save a candidate
    You->>Store: pbt review (accept, check, or reject)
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
3. When the agent learns something that a test can prove, ask it to submit the claim with the test as its check.
4. Review the candidates when the reminder line tells you to.

The reminder line comes after `git pull` or a branch change:

```text
pebbletrail: 3 candidates to review (pebbletrail review); 1 alias proposals (pebbletrail aliases list)
```

## Review candidates

```sh
pbt review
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

## Verify from the command line

Use these commands when you do not use `review`.

```sh
pbt list
pbt inspect 4
pbt check 4 -- python -m unittest tests.test_refunds
pbt verify 4 'Confirmed with the billing team.'
```

- `check` runs the command. When it passes, the record becomes active, and the store keeps the command.
- `verify` records your own verdict. Add `--replaces OLD_ID` to replace an older record.
- For a rule, give the example that you checked: `pbt check --example '18 refund cents settle to 17 cents.' 4 -- python -m unittest tests.test_refund_boundary`.

## Correct the knowledge

| Command | Effect |
|---|---|
| `pbt scope ID DOMAIN_ID` | Changes the domains of a record. |
| `pbt pin ID` / `pbt unpin ID` | Prevents the recall policy from merging or forgetting the record automatically, or removes that protection. |
| `pbt forget ID` | Removes a record from recall. Its history stays. |
| `pbt restore ID` | Puts a forgotten record back to its previous status. |
| `pbt trace` | Shows the event history. |

## Maintain the catalog

```mermaid
flowchart LR
    R["Reminder line"] --> A{"What waits?"}
    A -->|"alias proposals"| B["pbt aliases list, then accept or reject"]
    A -->|"modules without a domain"| C["Edit the catalog"]
    C --> D["pbt catalog-check --prompt '...'"]
    B --> E["Commit the catalog through a pull request"]
    D --> E
```

1. Run `pbt aliases list`. Accept good phrases with `pbt aliases accept 3 5`. Reject others with `pbt aliases reject 4`.
2. After you add, rename, or remove a module, run `pbt catalog-check`.
3. Fix each entry in `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules`.
4. Test the catalog with typical task words: `pbt catalog-check --prompt "..."`. Read `overlaps` and the domains of each prompt.
5. Commit catalog changes through a pull request.

## Keep the knowledge correct

```sh
pbt recheck
```

`recheck` runs the stored check of each active record again. It exits with status 1 when a check fails, and it does not change the record. Run it after a contract change or before a release. Then forget or replace each record that failed.

## Monitor the use

```sh
pbt report
pbt stats
pbt outcome TASK pass 'All settlement checks passed.'
```

- `report` counts tasks, lookups, records, outcomes, and alias proposals. Save each report and compare it with the previous one.
- `stats` shows the pass rate of the judged tasks that received each record. A low rate can show an old or out-of-scope record.
- `outcome` records the verdict of a task. Agents do not record verdicts, so `stats` and the `outcomes` section of `report` need this command.

## Get project notes

```sh
pbt notes --task "Fix the rounding in billing.py"
```

`notes` prints short notes about recent commits. It needs no store. The `project-notes` skill tells the agent to run it at the start of a task.

## Troubleshoot

| Symptom | Action |
|---|---|
| The agent gets no records. | Run `pbt doctor`. Make sure that the worker runs and that the agent trusts the hook. |
| `doctor` shows a worker problem. | Start the worker with `pebbletrail worker`. |
| A task gets the wrong domains. | Run `pbt catalog-check --prompt "<the prompt>"`. Add aliases, or mark background domains. |
| The agent gets an old record. | Run `pbt recheck`. Then forget or replace the record. |
| A new worktree has no memory. | Run the install command again with `--all-worktrees`. |
