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
    participant Push as Push hook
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
    Stop->>Store: Record activity and changed domains
    You->>Agent: Next prompt
    Agent->>Hook: Prompt event
    Hook-->>Agent: Include a submission reminder if applicable
    Agent->>MCP: submit (a new claim with evidence and check)
    MCP->>Store: Save a candidate
    Agent->>Push: PostToolUse after git push
    Push->>Store: Start a summary draft if enabled
    You->>Store: memc review (accept, check, or reject)
```

## Record life cycle

```mermaid
stateDiagram-v2
    [*] --> Candidate: The agent submits
    Candidate --> Active: A check passes, or you accept it
    Active --> Contradicted: you approve Contradict
    Contradicted --> Active: a new proof or a passing check
    Candidate --> Forgotten: You reject it
    Active --> Active: recheck passes
    Active --> Superseded: verify --replaces
    Active --> Forgotten: forget
    Forgotten --> Active: restore (when it was active)
    Superseded --> Candidate: restore
```

Only active records go into recall. By default, an allowed test command can [approve a new fact or pitfall automatically](#automatic-approval). A forgotten record keeps its audit history. `restore` gives a record back its previous status.

| Kind | Use it for | Needs before recall |
|---|---|---|
| `fact` | A fact about the code or the project. | A check, your proof, or a judge recommendation that you accept. |
| `procedure` | The steps of a task in the project. | A check, your proof, or a judge recommendation that you accept. |
| `decision` | A decision and its reason. | A check, your proof, or a judge recommendation that you accept. |
| `fix` | The fix of a problem. | A check, your proof, or a judge recommendation that you accept. |
| `rule` | A business rule. | A check, your proof, or a judge recommendation that you accept. A rule also needs an example that you accept. |
| `pitfall` | A verified cause of a failure. | A check, your proof, or a judge recommendation that you accept. |

## Daily work

1. Give the agent a task in the usual way. You do not need to start memory yourself. The prompt hook does it.
2. To set the scope yourself, add a label to the prompt, for example `@domain(refunds)`.
3. With `MEMORY_SUBMIT_REMINDER=on`, the agent submits knowledge that later tasks need. A routine task needs no decision. After a passing milestone, the stop hook can ask once for a submission or a reason to skip.
4. Review the candidates when the reminder line tells you to.

The agent can call `skip_memory` or run `memc skip-memory TASK "The tests cover an existing rule."`
Use a specific reason of up to 500 characters. Exclude sensitive data.
The task summary shows the reason. A later submission takes precedence in the counts.
**Metrics** separates submissions, deliberate skips and missing decisions for tasks with file changes.
The automatic candidate count can overlap any group. A routine task usually has no decision.

The reminder line comes after `git pull` or a branch change, and before `git push`:

```text
mem-construct: 3 candidates to review (mem-construct review); 1 alias proposals (mem-construct aliases list)
```

## Review candidates

```sh
memc review
```

`review` shows each candidate with its claim, evidence, proposed example, and proposed check.
It also shows a later claim that can replace the candidate. Press a key:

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
If an older proposal contains manual instructions, MemConstruct shows them under “Manual verification” and omits the `c` option.
After you verify the claim, press `a` to enter your proof.

## Use the web UI

```sh
memc ui
```

`memc ui` opens a page in your browser. The page shows the stores of all repositories on this machine. Use it in place of `review`, `list`, `aliases`, `report`, and `stats`. The tables update when a store changes. On macOS, `make tray` adds a menu bar icon that shows the work that waits.

The menu bar app opens **Overview** across visible projects by default.
Inside a repository with a store, `memc ui` opens **Overview** for that repository.
**Overview** shows the work that waits for you and the recent tasks. **To review** counts the new memories. **Needs attention** counts contradicted memories, and active memories with a check review, a domain suggestion, a failed domain check, a removed domain or a source review. A memory with two reasons counts once. A project with such work shows **Waiting for you**.
A project with updates to make in the domain catalog shows **Modules to review** when nothing else waits. **Waiting for you** and the **Modules** card link to the [**Modules** tab](#maintain-the-catalog) of **Domains**. The card shows only when such work exists.
Select a count to filter the projects and pending items. Select it again to clear the filter.
Use the project list in the header to open the same overview for one repository.
Within a project, each count opens the corresponding list.
Under **Waiting for you**, use **J** and **K** to move between items. Press **Enter** to open an item.
Press **Alt+N** to advance to the next item.
Open the project list and select **All projects** to return to the workspace.
The project list in the header shows the projects by their last change, each with its folder and its last change. A project that you hid shows only for a search. Beside each other project, it shows how many items wait for you.
Type in **Find a project** to search all projects by name or folder. Press **Enter** to open the first match, or use the arrow keys to move between the rows.
In **Settings**, set **Open at startup** to **Last project** to reopen your previous project.
On **Metrics**, select a count under **Memory health** to see the matching active memories.
A memory can appear in several counts. A failed recheck adds a **Check failed** count and leaves the verification state unchanged.

Select **Navigation** to collapse the sidebar or open the menu on a small screen.
Press `⌘K` or `Ctrl+K` to find pages, projects, memories, tasks, and alias proposals.
The search includes memories, tasks, and proposals only from the current project.
Use **Project settings** to choose the memory sort order and task view for this project.

- On **Recall explorer**, enter a prompt to see which memories the first lookup would deliver. The preview uses a temporary copy of the store.
- Use **To review** to verify or reject a candidate, or to leave it for later. The sidebar and the **Memories** page open the same queue.
- On **Memories**, select a row to show its details below the claim. Select the row again to hide the details.
  **Review** opens the review card of a candidate. **Archive** retires an active memory.
  **Edit** changes its domains, source lines, and note. Select **Verification** to check the proof or request a second opinion.
  **Verify again** appears after a failed check or a contradiction. **Verify against code** appears after a removed source line. Use `memc verify ID` at other times.
  Use `memc pin ID` to pin a memory.
- To return to the chat that submitted a memory, select **Open in Claude** or **Open in Codex** beside its source task.
  On macOS, this opens the chat in its desktop app. If the app cannot show the chat, Terminal resumes it in its original folder.
  If neither opens, MemConstruct copies the command. Run it in a terminal.
- On **Domains**, the **Tidy up** tab holds each decision about the catalog:
  - **Alias proposals** lists the phrases that agents proposed. Select proposals to accept or reject them.
  - **Aliases to promote** lists accepted aliases that are not in the shared catalog. Promote them to the catalog file, then commit the file.
  - **Suggested catalog changes** holds one plan of the changes that the judge suggests. See [Review domains in the UI](#review-domains-in-the-ui).
- The **All domains** tab shows each domain with its terms, its active memories and its recent lookups.
- The **Modules** and **Alias overlaps** tabs are for work by hand. **Modules** lists modules without a domain and catalog entries of removed modules. **Alias overlaps** lists the pairs of domains that share a term.
- **Domains** opens the tab that you last chose on this page. Otherwise, it opens **Tidy up** if a decision waits, and **All domains** if none waits.
- The **Domains** badge in the sidebar and the count of **Tidy up** show the same number: the alias proposals, the aliases to promote, and the changes of the plan. Without changes in a current plan, they count the updates in **Modules** instead. The **Aliases** card on **Overview** counts the alias proposals and the aliases to promote. A link on the page opens the domain decisions in **Needs attention**.
- On **Metrics**, select a count to see the corresponding events in **Activity**.
  Both pages show all time or the last 7, 30, or 90 days. Date filters exclude events without dates.
  On **Activity**, select **More filters** to filter by day, task, memory or domain, or to group the events by session.
  **Memory health** always describes the current store.
- The app shows dates in your time zone. Point at the date of a task, a memory or an event to see the stored UTC time.

The UI calls a record a memory. The CLI and the store use the word record.
The app stores view preferences in each project’s local `ui-preferences.json` file.
On **Memories**, the app remembers the filters and sort order for each project. The first order is **Recently updated**. The bar above the table shows how many memories match the filters.
The app keeps new search text only until you reload or close the page.
Direct links open their targets without replacing your preferences.
Select active memories and choose **Export selected** to review them in **Team sharing**.

The review card shows the claim, its example, and its evidence first. The first sentence of the claim is the title.
Select **Approve** to make the memory active. MemConstruct saves the submitted evidence as the proof.
To save your own proof, or to check the claim, expand **Not sure? Check the claim first**.
The section contains **Check with agent**, **Get a second opinion**, the source lines, and the proof field.
If a commit removed a source line, the card shows [**Review source change**](#detect-changed-sources) beside the Git diff instead of **Get a second opinion**.
For a revision candidate with removed source lines, **Approve** and `Alt+A` open the [combined review](#review-changes-by-commit).
If MemConstruct has a saved recommendation, review it. Otherwise, preview the request before sending it.
Select **Apply selected** to approve your decision.
Other candidates require your own proof in the following cases.

- A commit removed a source line of the claim.
- The claim can conflict with an active memory.
- The latest recommendation for this version of the memory is **Reject** or **Needs verification**. A new commit does not remove this warning.

A new memory can name the memories that it replaces. The card shows each one with the reason of the agent under **Replaces an earlier memory**.
**Approve** then retires each selected memory. An active memory becomes superseded, and a draft that waits for review is rejected.
Clear **Retire #ID when you approve** to keep a memory. You can restore a retired memory later.
If you reject the new memory, the earlier memories stay unchanged.
If an earlier memory changed after the proposal, its box starts empty. Compare it before you select it.
A draft that a newer draft replaces does not wait in **To review**, and no count includes it.
It returns to the queue if you reject the newer draft, or if you approve that draft without retiring it.

**Possibly out of date** means that the same task later submitted a similar claim with the same check. Compare the two claims before you approve the first one.
Recommendations that no longer apply stay closed under **Earlier Codex recommendation** or **Earlier Claude recommendation**.

Press `Alt+A` to approve, `Alt+S` to select **Later**, `Alt+R` to focus **Reject**, or `Alt+V` to open the proof field. `Alt+A` does nothing while you type in a field.
The page keeps draft proof and examples for each project and memory version until you reload or close it.
After a rejection, you have up to 12 seconds to select **Undo rejection**.
You can also restore the candidate from **Archived**.

### Ask Codex or Claude to review a memory

Select **Get a second opinion** on a candidate. For an active memory, select **Verification** to find this button. The judge setting selects Codex or Claude.

One request reviews the claim, compares related memories, suggests verification steps and proposes edits.
Add context if necessary. Select **Include my note** only if you want to send the local note with this request.
Select **Include repository evidence** to search the latest local commit of the open project.
MemConstruct searches for identifiers from the claim and context in source files, tests, configuration and documentation.
It prefers files that define these identifiers or contain rare ones.
It collects excerpts from up to eight files, recent history and relevant changes since the task started, when available.
The search excludes uncommitted changes. It does not fetch remote changes or run tests.
Select **Ask Codex** or **Ask Claude** again to prepare the preview.
Review **Exact request to the model** before you select **Send request**.
The request can contain sensitive information from excerpts, transcripts, similar active claims and saved checks.
The request identifies the task summary and its validation results as agent reports.

- **Accept** means the evidence supports the claim.
- **Needs verification** means the evidence is incomplete or ambiguous.
- **Reject** means the evidence contradicts the claim or the memory has no reusable value.

MemConstruct saves the recommendation for a candidate. It leaves active memories unchanged.
After a new commit, reopen the review to see which recommendations need an update.
A push does not run this repository search. By default, a push by an agent does send task evidence to the judge. See [what leaves this computer](#what-leaves-this-computer).
Select **Verify against repository** to prepare a fresh request with repository evidence.
Select **Ask again** to change the context. The dialog keeps the previous assessment while you wait.

### Give the test to your coding agent

Select **Check with agent** on a candidate, or in a review that says **Needs verification**.
The task contains the claim, the example, the submitted evidence, the suggested check and the latest review. It does not contain your local note.
Paste it into Codex or Claude Code in the project. The agent can read all the code, run the test and correct it.
The task tells the agent not to confirm the memory. The agent returns a `memc check` command with the test.
Review the test. Then run the command in the project. If the test passes, a candidate becomes active and the store keeps the check.

### Review memory changes

Select **Edit** on a candidate to change its claim, evidence, example, and domains. Expand **Advanced** to change its check, source lines, and note.
On an active memory, **Edit** changes only the domains, source lines, and note. The verified content stays unchanged.
Saving sends no request to a provider. The form saves each changed part separately. If one part fails, the form names it and keeps your text.
After you save the changes, the memory remains a candidate. Earlier recommendations become stale. Verify the new claim before you approve it.

Select **Improve memory** to compare and edit proposed changes when available.
Clear **Apply** beside each change you want to omit. Select **Apply selected changes** to update a candidate.
For an active memory, select **Create revision candidate** to save a separate candidate. The source stays active.
Neither action executes a check or activates the candidate.
The revision candidate identifies its source. Acceptance replaces the source only if its captured version remains active.

Recommendations show their assessed version. A stale recommendation does not describe the current candidate.
**Review history** keeps recommendations and acceptance or rejection decisions, including after the record leaves the queue.
Expand **Assessed content** to see the exact saved fields. Older entries explicitly identify unavailable content.
Accept the candidate with **Approve**, with a passing check that you run, or with **Accept recommendation**. [Automatic approval](#automatic-approval) can accept routine candidates.
**Accept recommendation** appears when the judge recommends acceptance of the current version. Read the evidence before you select it.
The saved proof starts with "Accepted the judge recommendation" and contains the evidence of the judge.

On **Memories**, **Active** shows the records that agents can recall. **Archived** shows archived and superseded records. **All** shows every record.
**Active**, **Needs attention**, and **All** also mark rows with two domain issues. The domains of a record decide which lookups recall it.
A record that names a domain that the catalog no longer has is not recalled for the new domains. Its row shows the removed domain.
A record can need other domains after someone adds or removes a domain. A change to a name, parent, description, or background setting has the same effect.
An alias edit does not flag a record, because the judge does not read aliases.
Alias edits from before this version can still flag records when Git does not track the catalog, or after more than 200 later catalog commits.
A store from before this version starts each record at the current catalog.
For memories, the judge suggests background domains only when no specific domain fits.
You can select a background domain in the memory editor.
A catalog change alone does not reach **Needs attention**. By default, the judge checks the affected memories in the background.
After a catalog change, the UI server finds the memories that the change can affect.
It waits until the catalog file has been unchanged for 5 minutes.
A change affects a memory when one of its domains changed or was removed.
It also affects a memory when a new or changed domain is as near to the memory as a recall match.
A domain that only moves to the background affects only the memories that have it, because the judge uses a background domain only when no other domain fits. An edit of aliases affects no memory.
During the 5 minutes, the banner on **Active** does not say how many memories the change affects, because MemConstruct does not know it yet. **Revalidate** then checks each memory with domains from an earlier catalog.
The other memories lose the **Catalog changed** flag, so the check reads only the affected memories.
A memory whose earlier catalog or vector is unknown stays flagged. A memory without a vector also counts as affected, unless the change only removes domains or moves them to the background. In a store without vectors, the judge thus checks each memory after a new or changed domain.
The judge checks these memories automatically. To stop that, open **Project settings** and turn off **Domain check after a catalog change**. The banner on **Active** links there. The setting applies to the project. With the setting off, select **Revalidate** on **Active** to start the check.
The UI server runs the check in the background, once for each catalog version. While the menu bar app runs, it needs no open page. With `memc ui` alone, keep a page open.
The judge reads each affected memory, the nearest first. The Memories page shows how many memories the judge checked. Select **Stop** to end the run after the current memory.
The run also stops after three judge failures in a row. After a stop, it starts again after one hour, or after the next catalog change.
With the setting on, the button is **Check now**. It starts the check of the page without the wait. The button is **Revalidate** again after the background check stops early.
With the setting on, a memory shows **Catalog changed** only after you turn the setting off. A memory whose domains differ shows **Domain suggestions**.
A memory with a suggestion shows **Domain suggestions** in place of **Catalog changed**.
Select **Apply all** to save each suggestion that names a domain. For an active memory, MemConstruct keeps the earlier domains, so the **Active** tab lists the memory with **Undo** and **Keep**.

To save the suggested domains without a decision, also turn on **Save the suggested domains** in **Project settings**.
The memory then marks each domain that the judge added (+) or removed (−). Select **Changed by the judge** to read the reason for each current domain.
Select **Undo** to restore the earlier domains.
Select **Keep** to accept the new domains, which removes these marks.
While such memories exist, the **Active** tab counts them. **Show them** lists only these memories, and **Undo all** or **Keep all** decides them together after you confirm.
**Needs attention** shows a note that links to this list. The note does not change the count of that tab.
The Overview names these memories, and a background domain check or module check that stopped early. They are notes, and they do not count as items that wait for you.
**Undo** is refused after the domains change again. A domain that left the catalog does not come back with **Undo**. A suggestion without a catalog domain still waits for you.

A difference appears as **Domain suggestions**. Without that second setting, only the memory check of **Tidy up** saves suggested domains. The Overview lists each suggestion for the current catalog as a domain suggestion.
Open **Needs attention**. Select **Removed domain** or **Domain suggestions** to filter the list. The reason row appears when at least two reasons have memories.
Select **All reasons** to clear the reason. The other filters stay active. Changing the domains of a record clears its issue.
Select **Revalidate** to check all shown active memories with domain issues.
This action skips memories with pending suggestions or failed domain checks.
To choose memories yourself, select active memories or candidates. Then select **Revalidate selected**.
Candidates appear in **All**.
If a filter hides a memory, the app removes it from the selection.
The judge reads the claim, evidence, and example of one memory at a time.
During the check, the page shows the progress and the results. In **Needs attention**, a memory leaves the list when the judge agrees with its domains and no other reason applies.
A memory with open details can stay until the check ends.
Select **Review suggestions** to review the suggested changes one after another, also while the check runs.
After **Apply changes**, **Make unclassified** or **Keep current**, the dialog opens the next suggestion. Select **Skip** to decide later.
The results stay on the page after the check. Select **Dismiss results** to remove them.
Select **Stop** to finish the current check and skip the remaining memories.
The check stops after three failures in a row. The remaining memories keep their issues.
A retry continues after failures, unless the judge cannot find Node.js.
A check in another project stops the first check after its current memory.
After you fix a judge error, select **Retry failed** to retry all visible failures.
Select **Check again** to retry one row.

In **Needs attention**, select **Domain suggestions** to show only memories with pending domain changes.
Each **Review changes** button shows how many domains the judge proposes to add (+) or remove (−).
Select **Review changes** to see which domains the judge proposes to add, remove, or keep.
The dialog shows the reasons for the suggested domains.
The text of the memory is in a frame below the suggestion. The suggestion changes only the domains of this memory, not its text or the domain catalog.
Select **Apply changes** to use the suggested domains for recall.
If the judge suggests no domains, the dialog shows **Make unclassified** in place of **Apply changes**, and **Keep current** is the main action.
Agents find an active memory without a domain mostly by matching words. To choose another domain, close the dialog and edit the memory.
Select **Keep current** to retain the existing domains for the current catalog.
After you apply many suggestions, run `make live-deliveries` in memory-harness to compare recall.

In the table, the counts of **Active**, **Archived**, and **All** follow the search, kind, and domain filters. **To review** counts the candidates that wait for you, without the drafts that a newer draft replaces.
Select **Archive** to move a record to **Archived** without deleting it. The API operation remains `forget`.
**Restore** returns an archived record to **Active**. **Restore as candidate** returns an archived candidate or a superseded record to **To review**.
Follow **Revision of** or **Replaced by** to open the related record.

Only archived and superseded records have a **Permanent removal** section. Open **History** to find it.
Review the claim and deletion effects. Type the displayed confirmation phrase before selecting **Delete permanently**.
Linked candidates can block deletion. The dialog lists these records and does not offer confirmation.
Permanent deletion cannot be undone. **Reject** on **To review** still archives the candidate and records the rejection.

Each row shows the main claim first. If the claim has a condition, the row shows it below the title.
The **Status** column flags failed checks and changed source lines. It shows only when a row has a status. **Needs attention** names this column **Reason**.
Select the title to open the memory tabs.

- **Summary** shows the full claim, exceptions, evidence, and source task.
- **Verification** shows the proof, source lines, and checks. A previous success does not establish that the check passes now.
- **Related** compares similar claims and lists other active memories that share a domain.
- **History** shows past reviews, domain IDs, the submission revision, and the last recall time.

The UI does not run checks. Your terminal has the tools and the settings that a check needs. Only [automatic approval](#automatic-approval) runs a check without you.
An active record with a suggested check and no saved check shows a `memc check` command. An active record with a successful check shows a `memc recheck` command. A saved check replaces the suggested check.
For a candidate, **Check with agent** copies a task that contains the suggested check.
Read the command before you copy it. Make sure that it tests the claim. Then run it in a terminal in the project. It runs with your permissions.
When `memc check` passes, a candidate becomes active. An active record keeps its proof, and the store saves the command.
`memc recheck` records the result without changing the verification state.
After you copy a task from the review card and run its check, select **Reload memory** to see the result. The page does not update automatically while it holds your text.

A store from an earlier version shows its digest in place of the repository name. The next task in that repository, or `memc install`, records the name and the path. The server listens on `127.0.0.1` only. Its address contains a token for the session, so keep the address private. The [README](../README.md#web-ui) gives the details.

### Automatic approval

Automatic approval is on by default for standard test commands. It saves you the review of routine facts and pitfalls.
The standard commands run `pytest`, `unittest`, `jest` or `vitest`, directly or through `.venv`, Poetry, uv or `pnpm exec`.
**Settings** lists each one under **Which tests can approve a memory**. The list has no `npx` and no `make`, because they can run other programs.

To allow other commands in one project, replace the list:

1. Open **To review** and expand **Automatic approval**.
2. Enter the test commands to allow, one on each line. For example, enter `make test`.
3. Select **Save**. To use the standard commands again, clear the box and select **Save**.

An empty list also uses the standard commands.
To turn automatic approval off, use [Settings](#settings) for all projects, or **Project settings** for one project. You can also set `MEMORY_AUTO_APPROVE=off`.

After an agent stops, MemConstruct runs the checks of the new candidates of that task in the background. It approves a candidate when all these conditions apply.

- The candidate is a fact or a pitfall, and it has a domain when the project has a catalog.
- Its check is an allowed command. After an allowed command that ends with `pytest`, `unittest`, `jest` or `vitest`, more arguments can name test files, test folders or test names in the repository. Git must track the files. Any other argument waits for you.
- The project has no uncommitted code, and the commit stays the same during the check. New data or binary files and changes of the domain catalog do not count.
- No conflict, possible duplicate, newer claim, or judge objection exists. Other drafts count too.
- You did not approve or reject the memory before.
- The candidate replaces no memory, or only fact and pitfall drafts of the same task. The approval retires these drafts.

All other candidates wait for you. MemConstruct runs one check at a time and each check once. It stops a check after 10 minutes. The review card shows why a check did not approve the candidate.
A run approves only when its output shows a test that passed.
For an automatic check, uv and pnpm do not install packages first.
If uncommitted code or another run is in the way, the next stop of the task tries again.
Without the embedding worker, MemConstruct can miss a duplicate that uses other words. If the store has vectors and the worker gives no answer, the candidate waits.

An allowed command runs without a question and with your permissions. An agent can change the tests that it runs.
A passing check proves that the command passed. It does not prove that the claim is true, so allow only test commands.

The list marks these memories as **Auto-approved**. **Metrics** counts them under **Memory health**.
Open a memory and select **Undo approval** to return it to **To review**. MemConstruct never approves it automatically again.
If the team file contains the memory, archive it instead.

## Settings

Select **Settings** in the header to change the theme, the startup page and the defaults for all projects on this computer.
The page shows one section at a time: **Appearance**, **Automation**, **Project values** and **Help**. The address names the section, for example `#/settings/help`.
The **Help** section explains how MemConstruct works. It also lists the keyboard shortcuts and the version.
You can also press `⌘K` or `Ctrl+K` and search for a theme.

| Setting | Variable | Default |
|---|---|---|
| Automatic approval | `MEMORY_AUTO_APPROVE` | `on` |
| Reminder to submit a memory | `MEMORY_SUBMIT_REMINDER` | `on` |
| Domain suggestions from agents | `MEMORY_DOMAIN_PROPOSALS` | `on` |
| Add new modules to the catalog | `MEMORY_PLACE_MODULES` | `on` |
| Review agent | `MEMORY_JUDGE_PROVIDER` | `codex` |
| Codex model | `MEMORY_JUDGE_CODEX_MODEL` | `default` |
| Claude model | `MEMORY_JUDGE_CLAUDE_MODEL` | `default` |
| Reasoning | `MEMORY_JUDGE_EFFORT` | `default` |
| Task summary after a push | `MEMORY_SUMMARY_ON_PUSH` | `on` |

The page groups these settings under **Memories**, **Domains**, and **Reviews and summaries**.
Select a button to change a setting. For a model, enter a name and select **Save**. An empty field uses the default. In a project, **Default** follows the value for all projects, and the button shows that value.
The model and reasoning settings apply to each run of the review agent: summaries, second opinions, domain suggestions and tidy-up plans.
When you save a model name, MemConstruct sends one short test request to that agent with the model. The request holds no project data, and it counts toward your usage. If the agent does not answer within 60 seconds or reports an error, the page shows the reason and keeps the earlier value. This check needs the command-line tool of the agent and a network connection.
`default` and an empty field need no check. MemConstruct does not check a name in an environment variable or a settings file. A run with an unknown model then fails, and the page shows the error of the agent.
`MEMORY_JUDGE_EFFORT` accepts `default`, `low`, `medium` and `high`. With `default`, the command-line tool of the agent selects the model or the level. The review agent does not read the model in your own Codex or Claude configuration.
MemConstruct versions without these settings refuse a settings file that holds them. Remove them before you go back to such a version.
Select **More** next to a description to see the details of a setting, such as the data that it sends.
In Codex, turn off **Add new modules to the catalog** on this page. Codex does not pass `MEMORY_PLACE_MODULES` to the MCP server.
Thus `MEMORY_PLACE_MODULES=off` in the shell does not stop the additions in Codex.
An environment variable wins over a project setting. A project setting wins over the default for all projects.
When a variable of the server sets a value, the page shows **In use on this server** with that value and the name of the variable. An agent without this variable uses your choice.
To change one project, open the project and select **Project settings**. The page shows one section at a time: **Automation**, **View** and **Status**. The address names the section, for example `#/<project>/settings/view`.
The page marks a value that differs from the default with **Changed**.
Its **Status** section shows the agent setup, the catalog file and the recall limits. Select **Run diagnostics** there to check the store.
An agent with a missing or outdated setup shows its `memc install` command. **Status** is the first section, and the one that opens, when no agent has a current setup, or when the check of an agent failed.
The **Project values** section lists each project setting. The page shows this section only when a project has one. Select **Use default** to remove one.
The installation profiles save some of these settings in each project. Select **Use the default everywhere** to remove a setting from all projects.
A later `memc install --profile` turns on the submission reminder and the task summaries of the project again. The `guarded` profile also turns on the domain suggestions. The `default` profile keeps their value.
The defaults are in `settings.json` in the state folder. Hooks read them at each run. An MCP server reads them when its session starts. It reads **Add new modules to the catalog** at each call.

These five choices are only in the **Automation** section of **Project settings**. They apply to one project, and they have no `MEMORY_*` variable.
The UI server does this work, so it needs `memc ui` or the menu bar app. The file `ui-preferences.json` of the project holds the choices.

| Choice | Default | Effect |
|---|---|---|
| **Domain check after a catalog change** | On | The judge checks the domains of each memory that a catalog change affects. |
| **Save the suggested domains** | Off | A suggestion of the domain check replaces the domains of the memory. You can undo each change. This choice needs the domain check. |
| **Tidy-up plan in the background** | Off | The judge prepares the plan of **Tidy up** when the project has no plan, after a catalog change, and after 20 new tasks. |
| **Apply the safe tidy-up changes** | Off | MemConstruct saves the safe changes of a background plan. It adds new terms to the catalog file, and it keeps overlaps without an effect in the local store. This choice needs the plan in the background. |
| **Domain check of new modules** | Off until you answer | The judge suggests a domain for each committed module without one. **Domains** > **Modules** asks one time whether to turn it on. In 0.7.0, it was on by default. |

[What leaves this computer](#what-leaves-this-computer) lists the data that each choice sends.

### Other settings

Set these variables in the `settings.json` of a project or in the environment of the agent. The settings pages do not show them.

| Variable | Default | Effect |
|---|---|---|
| `MEMORY_TASK_SUMMARIES` | `on` | Track committed changes and task summaries. |
| `MEMORY_JUDGE_CODEX`, `MEMORY_JUDGE_CLAUDE` | `codex`, `claude` | The command of the judge. |
| `MEMORY_RECALL_TOKEN_BUDGET` | `2048` | The size limit of a lookup in bytes. |
| `MEMORY_VECTOR_MIN_SIMILARITY` | `0.35` | The lowest similarity of the vector fallback. |

Set `MEMORY_STATE` only in the environment. It selects the state folder.

### What leaves this computer

The store stays on this computer. The judge is your own Codex or Claude command, and its provider receives each request.
MemConstruct sends these requests to the judge:

| Action | Data | Before it sends |
|---|---|---|
| An agent runs `git push` | The first prompt, summary, milestones, commit subjects, changed file names, worktree paths and transcript excerpts. Transcript excerpts can contain code and tool output. A second request can send the draft summary, change counts, Python declaration names and related claims. | Nothing asks you. Turn off **Task summary after a push** to stop it. |
| **Get a second opinion**, **Verify against code**, **Update summary** | The request that the dialog shows. In a source review, the judge can also read committed files. | You see the exact request. |
| **Ask … why it failed** | The claim, evidence, example, proof, command and output. The judge can read committed files. | The button sends it at once. |
| **Revalidate** | The claim, evidence and example of each memory, and the catalog. | The button sends it at once. |
| **Domain check after a catalog change** | The same data for each affected memory after a catalog change. | Nothing asks you. On by default. Turn it off in **Project settings** to stop it. |
| **Suggest domains** | The path and the first 200 lines of each file without a domain, and the catalog. | The button sends it at once. |
| **Domain check of new modules** | The same data for each committed file without a domain. | **Domains** > **Modules** asks one time. After **Turn on**, nothing asks you again. Turn it off in **Project settings** to stop it. In 0.7.0, it was on by default. |
| **Prepare a plan** in **Tidy up** | The catalog and counts, the data of **Suggest a fix** for each pair of domains that waits and up to 5 pairs in all with the kept ones, and the data of **Suggest domains** for each module without a domain and each module that a suggested change would leave without one. | The button sends it at once. |
| **Apply** with the memory check, or **Check the memories** in **Tidy up** | The data of **Revalidate** for each memory that a catalog change affects or whose last domain check failed. | The button sends it at once. Clear the box beside **Apply** to leave it out. With **Domain check after a catalog change** on, the judge then reads the affected memories 5 minutes after the last change. |
| **Tidy-up plan in the background** | The catalog and counts, and the data of **Suggest a fix** for up to 5 pairs of domains. It never includes the data of **Suggest domains**. | Off by default. After you turn it on, nothing asks you. |
| **Suggest a fix** in **Alias overlaps** | The catalog fields and the aliases of the two domains, their shared terms, and the number of recent tasks. | The button sends it at once. |
| **Propose new domain** | The saved evidence of the memory, and the catalog. | The button sends it at once. |

Your coding agent also receives the recalled memories, and its provider processes them with your prompt.
A team export goes to the Git remote only after you confirm it.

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
- `check` and `verify` do not retire the memories that a submission proposes to replace. They print the IDs that stay. `memc review` asks about each one.
- For a rule, give the example that you checked: `memc check --example '18 refund cents settle to 17 cents.' 4 -- python -m unittest tests.test_refund_boundary`.

## Share selected memories with a teammate

Run these commands in the source repository. Replace the sample IDs with active record IDs.
Use a new file each time. The shell can truncate an existing file before the export starts.

```sh
memc list
memc inspect 4
memc inspect 9
(set -C; memc export-jsonl 4 9 > memories.jsonl)
```

Check the claims, evidence, domains, and verified examples for private information before you share the file.
The export excludes task history, verification proofs, commands, and local record IDs.
Use UTF-8 without a byte order mark. Omit blank lines.
Keep the exported claims and examples free of leading and trailing whitespace.
Each JSON line contains the format version, a content ID, the claim, evidence, kind, domains, and an example or `null`.
The ID detects changes to the content. It does not authenticate the sender.

Give the file to your teammate for the same project.
Use the same domain IDs in both repositories.
In the receiving repository, run these commands.

```sh
memc import-jsonl memories.jsonl
memc review
```

The import reports new local IDs in `imported` and the number of duplicates in `skipped`.
An invalid line or an unknown domain stops the entire import.
New records remain candidates until local verification. Review each example as a proposal.
An exact match with a local record counts as a duplicate, including a revision or a rejected candidate.
A repeat import preserves local edits and rejections. Permanent deletion also removes the import history for that record.
Changed content has a new ID and can create a separate candidate.
Removing a line from the file leaves the local record unchanged.

### Review team revisions in the UI

Run `memc ui`. Open **Team sharing** for the project.
Choose **Preview from Git** to read `.memory/team.jsonl` from `origin`'s default branch (`main` or `master`).
Alternatively, select **Choose file** to preview a local file.
The preview does not change your index, working files, or memories.
The UI accepts files up to 4 MB.
If a domain ID is missing, update the local domain catalog first.

If the preview shows conflicts, compare the claims, evidence, and examples.
Choose **Keep local** to decline the incoming revision.
Choose **Accept as candidate** or **Merge** to prepare a revision for verification.
Similar claims in the same domain can overlap without sharing a revision history.
Choose **Keep both** when both claims apply.
Undo any decision before you apply the preview.

Choose **Apply import** after you resolve all conflicts.
An exact match can link an active memory to the team revision without creating another candidate.
A verified revision replaces its linked original only if the original still matches the reviewed version.
An explicit retraction requires a separate decision and confirmation before the UI removes a memory from recall.
A missing line never retracts a memory.

### Export selected changes

Open **Choose memories** under **Export memories**.
The list shows changes since your last export. Use **Change** to include previously shared memories.
Expand a memory to check its evidence, example, and revision history.
**Select all safe memories** selects only visible memories with no privacy warnings.
Filters preserve your selection. Choose **Show selected** to check hidden selections.

The privacy check detects common local paths and credential patterns. It can miss sensitive data.
Expand each warning to compare the original with the redaction preview.
Choose **Redact and select** to change only the exported copy.
Exclude any memory that still contains sensitive information.

Select the destination. Choose **Review export** to compare the selected revisions before you send them.
Expand **Raw JSONL** to check the exact revisions.
After a successful export, MemConstruct keeps the latest exported copy of each memory locally for comparison.
A successful retraction removes that copy. Older exports can lack the previous content.

The default destination creates a branch under `memc/sync-` and opens a draft pull request against `origin`'s default branch.
Use a GitHub origin and sign in to the GitHub CLI (`gh`) first.
Git builds the commit from the remote snapshot and preserves unrelated team memories.
Your working branch and index stay unchanged.
If Git pushes the branch but GitHub cannot open the pull request, check the reported branch before retrying.
The export remains pending after this failure.

Choose **Download JSONL** for a file transfer.
Choose **Stage team file** to update and stage only `.memory/team.jsonl` in your checkout.
Commit any existing changes to that file first.
**Push directly to the default branch** bypasses pull request review and requires confirmation.

### Use the CLI for team revisions

The original ID-based export produces version 1. The following commands use version 2.

```sh
memc export-jsonl --v2 4 9
memc export-jsonl --since-last --out team-delta.jsonl
memc import-jsonl --dry-run team-delta.jsonl
memc import-jsonl team-delta.jsonl
memc sync pull --dry-run
memc sync pull
memc review
memc sync push --branch memc/sync-refunds 4 9
```

Each version 2 line has a stable lineage, a parent revision, a revision hash, and a record.
A null record retracts a previous revision. Hashes identify revisions but cannot authenticate their authors.
The local store tracks each exported memory separately across all destinations.
Successful output marks only the selected revisions as exported, even for a download or draft pull request.
Use explicit IDs to send them again. Use a new filename with `--out`.
Add `--redact` to remove detected private values from the exported copy.
Without IDs, `memc sync push` sends all pending changes, including retractions.
Use `--direct` only if you intend to push to `origin`'s default branch without review.
Resolve conflicts and confirm retractions in the UI before you retry a blocked import.

## Correct the knowledge

| Command | Effect |
|---|---|
| `memc scope ID DOMAIN_ID` | Changes the domains of a record. |
| `memc pin ID` / `memc unpin ID` | Puts a record first among the related memories that the Agent Sessions view suggests for a domain, or removes that priority. No lookup merges or forgets a record automatically. |
| `memc forget ID` | Removes a record from recall. Its history stays. |
| `memc restore ID` | Puts a forgotten record back to its previous status. A superseded record returns as a candidate. |
| `memc trace` | Shows the event history. |

## Maintain the catalog

Ask [MemConstruct Maintain](../skills/mem-construct-maintain/SKILL.md) to “review project memory health” for a prioritized report.
The skill requires explicit approval for each catalog, alias, or memory change. Separately, agents add the names of their new modules by default. See [Settings](#settings).
The skill also requests permission before it sends catalog details and counts to the configured judge.

### Review domains in the CLI

Run `memc domain-health` in a repository with an existing store. The default report stays local.
Use `--recent 10`, `--recent 50` (default), or `--recent 200` to select the task window.
The JSON report lists the judge, current priorities, and usage statistics for every catalog domain.

For recommendations, run `memc domain-health --analyze codex` or `memc domain-health --analyze claude`.
Use the configured judge. This option sends catalog details and aggregate counts to that judge.

Preview one or more changes locally. Replace these example IDs with IDs from `domains`.

```sh
memc domain-health --background extension --foreground scheduling
```

Compare `impact.current` with `impact.background`. The latter contains the proposed result for the entire selection, including foreground changes.
Check `impact.examples` for the affected task IDs, domain changes, and original deliveries.
To save the reviewed changes, repeat the preview command with `--apply` and the returned `preview_token`.
If the token no longer matches, preview the changes again.
Saving also removes background domains from memories that keep a foreground domain. The result lists them in `narrowed_records`.

### Review domains in the UI

Open **Domains** in the project sidebar, or select **Review domain health** on **Metrics**.
**Suggested catalog changes** in **Tidy up** gathers the changes in one plan. Select **Prepare a plan with Codex** or **Prepare a plan with Claude** to ask the judge about the domains and the pairs of overlapping domains that changed a recent task. The button names your judge. When the tab has a plan, the button is **Prepare a new plan**. The judge also suggests a place for each committed module that has no domain and no suggestion. It receives the first 200 lines of each file. The page shows the progress. Select **Stop** to skip the other modules: the plan then goes on with the modules that have an answer. The plan also takes the suggestions that the modules already have. It says how many modules have no suggestion. The plan names each module that the judge could not place. **Suggest domains** in **Modules** reads such a module again. A new domain can also place other files that have its ID or a term as their name. The change then names them. As in **Modules**, the judge reads no module while more than 50 modules have no domain. **Tidy up** and **Alias overlaps** always read the last 200 tasks, so a domain that you use seldom does not look unused.
The plan lists **Safe changes** (new terms that place no module, and kept overlaps that changed no recent task), the changes under **Needs a look** (a removed term, a new term that places a file or folder in the domain, also a shared one or one with another domain, an overlap that the judge keeps, the place of a module, a new domain with its modules, a shared module, the name of a module that the project no longer has, a merge, a removal, or the priority of a domain) and **Advice** that it cannot apply. When a removed term or domain would leave a module without a domain, the judge selects another place for that module, and the same change moves it. If the module has no other place, the plan keeps the term, or leaves the merge or the removal out. The judge stops after 3 failures in a row, and the plan names what it did not read. The judge reads each pair of overlapping domains that waits, and then pairs that you kept, up to 5 pairs in all. A plan in the background reads at most 5 pairs, and it says how many other pairs it did not read. When another change of the plan ends an overlap, the plan does not also suggest to keep it. If you do not apply that change, the pair waits in **Alias overlaps**. A kept pair is in the plan only when it changed a recent task and the judge suggests other terms. That change is under **Needs a look** and says that you kept a term earlier. The rows start with the changes of a whole domain. The changes of terms and then of modules follow. Each change is one row with the terms that it adds (**+**), removes (**−**), moves or keeps, with what else moves, and with the start of its reason. Select **Details** to read its **Effect** after you apply it and **Why** it is in the plan, or to select **Review change**. The details of an advice row show **What to do** in place of an effect. One row holds the safe changes, and they are selected. Select its **Details** to read them or to leave one out. The bar at the bottom of the window shows how many changes are selected. **Select all** beside **Needs a look** selects each change of that group. Select **Apply** to save the selected changes one after another. The button shows their number, and says when it also checks the memories. The selection stays when you decide on an alias. A change that the catalog refuses stays in the plan. After the saved changes, the plan drops each other change that the new catalog cannot take. When the catalog refuses a new term, the plan leaves out only that term and keeps the rest of the change. **Left out of the plan** lists each refused term or change with its reason. You do not need to act on it.
With **Then check the memories and save their domains** selected, the judge then checks each memory that the new catalog affects, without the wait of 5 minutes. It also checks again each memory whose last check failed. MemConstruct saves the domains that it suggests, and the suggestions that already wait. **Memories** lists each change with **Undo** and **Keep**. The box is selected at the start when **Domain check after a catalog change** is on in **Project settings**. **Stop** ends the check after the current memory.
**All settled** says that the plan, the overlaps, the modules and the memories need no change. Until then, the tab names what is left, such as a memory for which the judge found no domain of the catalog. **Check the memories and save their domains** starts the check again. Alias proposals and aliases to promote are separate decisions above the plan. New tasks, files and memories can bring new suggestions later.
The store keeps the latest plan. When the catalog changes after the plan, such as after a pull or an edit in **All domains**, the plan keeps the suggestions that still fit. The page says so, and you can apply them. **Left out of the plan** lists the others. The judge did not read the changed catalog, so prepare a new plan to get suggestions for it. A promotion of an alias keeps the plan, because this computer already used the alias.
To let MemConstruct prepare the plan automatically, open **Project settings** and turn on **Tidy-up plan in the background**. The UI server then prepares a new plan when the project has no plan, after a change of the catalog, and after 20 new tasks. It waits until the catalog file has been unchanged for 5 minutes. It only prepares the plan: you still select and apply the changes. This plan sends no source code. So it keeps each term that is the only name of a module, and it leaves out each merge or removal that needs another place for a module. When **Domain check of new modules** is on, the plan starts after that check has read each new module, and takes its suggestions. If you stop that check, or if it fails, the plan waits until the check ends. The Overview and the menu of the menu bar app say when a plan has changes that wait. The icon shows no count for them. If the judge does not answer a part of the plan, MemConstruct tries again after 1 hour or after a change of the catalog, and **Tidy up** shows the reason. One plan runs at a time. While MemConstruct prepares a plan, the button that prepares a plan is off. While the menu bar app runs, it needs no open page.
To let it also save the safe changes of such a plan, turn on **Apply the safe tidy-up changes**. MemConstruct then saves the changes that take nothing away: it adds terms that place no module, and keeps overlaps without an effect on the recent tasks. A kept overlap leaves the list of **Alias overlaps**, also when it changes a later task. A later plan can then suggest other terms for it, but MemConstruct does not save that change by itself. This includes an overlap of a term that you added recently. To get it back, select **List again** in the **Kept** list of **Alias overlaps**. It never removes a term, places a module, merges or removes a domain, or changes a priority. **Tidy up** lists what it saved under **Applied by itself**. These are the changes that the plan lists as **Safe changes**, which the page also selects at the start.
New terms are edits of the catalog file in the worktree. Commit the file to share them. A kept overlap stays in the store of this computer until you select **Share in the catalog file** in **Alias overlaps**. While the file has uncommitted changes, an agent does not add the name of its new module to the catalog.
The **All domains** and **Alias overlaps** tabs show the domain health.
**All domains** shows the description and the first 3 terms of each domain. Select the link beside them to see the others.
Search for a domain by its name, description or term. **Sort by** changes the order, for example to **Fewest lookups**. The tag **No active memories** marks a domain that has no memory to recall. Select the name of a domain to see its active memories.
**Lookups** shows how many recent tasks had this domain in their first lookup. If some of these lookups returned no memory, a second number counts the lookups **with memories**.
Select 10, 50, or 200 recent tasks for the lookup counts. The task window is independent of the Metrics date filter.
**Hidden matches** shows how many more tasks would match a background domain if only that domain had foreground priority.
Check **All domains** and **Alias overlaps** locally. These views do not call the judge automatically.
**Alias overlaps** lists each pair of domains that share a term, with the terms of each domain. A prompt with such a term can get both domains.
The pairs under **Had an effect** changed the domains of a recent task. The pairs under **No effect** did not, and **Keep all** keeps them in one step.
Select **Edit** beside a domain to change its terms. Select **Keep** when a prompt with the term needs both domains. The pair then moves to **Kept**. **List again** returns a kept pair.
Each pair names its recent tasks. These are the tasks whose prompt has such a term and that got both domains. A prompt with a domain tag does not count. The pair with the most tasks is first. A pair without a task had no effect in these tasks.
Select **Suggest a fix** to ask the judge about one pair. It suggests to keep the overlap, or to remove a shared alias from one domain and add a more specific one. The suggestion shows the terms that it removes (**−**) and adds (**+**), the reason, and the effect on the recent tasks and on the files. Select **Remove term** or **Replace terms** to save that change in the catalog file, or **Adjust** to change it first in the dialog of the domain. The buttons come after the page shows the effect. It has no highlight when a task would lose all matches or a file would have no domain. The page cannot add back a removed term while another domain has it. Restore the catalog file in Git to undo the change. A term that is only on this computer is not in that file, so Git cannot restore it.
A kept pair stays in the store of this computer until you select **Share in the catalog file** in **Kept**. The catalog file then holds it in `kept_overlaps`, and your team gets it with the catalog. Commit the file to share it. **List again** on a shared pair removes it from the file.
A kept term that is only on this computer, such as an alias that you did not promote, stays in the store until the catalog file has the term.
A domain merge moves the kept pairs of the domain, and a removal drops them. `memc catalog-check` still reports each overlap.

To add a domain, select **+ New domain** under **All domains**.
Enter the domain ID, name, and optional description.
Select **Create domain** to add the domain to the project catalog immediately.

To change a domain, select **Edit** beside its name. Then select **Preview** to see the effect before you save.

- **Edit** changes the name, the description and the aliases. The domain ID stays the same, because memories use it.
  An added alias must not match other domains. A dropped alias also leaves the local aliases, and agents cannot propose it again.
- **Merge** moves the memories, the tasks and the open alias proposals to another domain.
  That domain takes the name and the aliases of the merged domain as its aliases. Drafts that replace or revise these memories stay valid.
- **Remove** deletes a domain that no active or waiting memory uses. It also leaves the labels of the tasks.

The preview shows the moved memories, the affected tasks, and the source files that lose their domain.
All worktrees share the memories, but each branch has its own catalog file. Commit the catalog soon after a merge.
A merge changes only the memories on this machine. A teammate who gets the new catalog must change the domains of their own memories.
If the team file holds moved memories, export them again.

In **Edit memory**, select **+ New domain** beside **Domains** to open the same dialog.
Here, **Propose new domain** asks the judge to draft an entry from the saved evidence for this memory.
You can edit the draft before you create the domain.
The memory editor selects the new domain. Select **Save changes** to assign it to the memory.
If you cancel the memory edit, the domain stays in the catalog.

For a plan, the judge receives the catalog with all its terms and overlaps, and aggregate counts for all foreground and background domains. It gets one more request for each pair of overlapping domains that it reads.
The button also sends the path and the first 200 lines of each module without a domain, and of each module that a suggested change would leave without one. The plan in the background sends no source code.
Prompts and memory claims stay local while the judge prepares a plan. The memory check after **Apply** sends the claim, the evidence and the example of each memory that it reads.

The heat map counts saved assignments. The plan counts the first hook lookup for each sampled task.
Each domain in a lookup gets credit for a delivery if the lookup returned any memory.
These counts cannot show which domain caused the delivery or whether the memory helped.

The counts include automatic matches on first prompts and on active and candidate memory claims. The judge gets the counts, not the texts.
They count the matches of a background domain as if it had foreground priority, alone and together with the other background domains. A domain that a plan moves to the background thus keeps the reason for that change.
A background recommendation requires at least five texts with a domain and two matches alongside other domains. At least half of the matches of the domain must be alongside other domains.
The judge can recommend foreground priority only for a background domain that does not meet these conditions. A plan thus does not reverse a priority change while the counts stay the same.
The judge can also recommend refining aliases or splitting a domain.
It can also recommend that you merge a domain into another domain, or remove a domain.
MemConstruct shows a removal only with at least 50 recent tasks, and only when no memory, lookup, match or source file uses the domain.
A domain split stays advice. Create each new domain, then change the domains of the memories.

On a change of terms, a merge or a removal, select **Review change** to open it in the dialog of the domain. The dialog shows the effect, and you can adjust the change before you save it. The saved change leaves the plan, and the other changes stay.

On a change of the priority, expand **Effect on recent tasks**. It compares current and proposed matches for recent task prompts. The average includes tasks with no matching domain.
For a change to background priority, a line there shows the confidence that the replay supports fewer overlapping matches. It does not measure recall quality.
Moderate confidence needs at least 5 matching tasks, fewer matches for the domain, and fewer domains per task on average.
High confidence also needs at least 10 matching tasks and a reduction of at least half of the matches for that domain.
If a task loses all domain matches, the confidence is low. Without a matching task, the line shows **Insufficient replay evidence**.
Expand **Affected tasks** to compare the replay with the domains and memories from the original lookup.
The replay honors explicit domain tags and excludes memory claims.
It skips prompts with invalid tags or saved text that reaches the 2,000-character limit.
The table reports the number of skipped prompts.

A background domain matches automatically only when no foreground domain matches.
Saving a change of the priority also removes background domains from memories that keep a foreground domain.

```mermaid
flowchart LR
    R["Reminder line"] --> A{"What waits?"}
    A -->|"alias proposals"| B["memc aliases list, then accept or reject"]
    A -->|"modules without a domain"| C["Edit the catalog"]
    C --> D["memc catalog-check --prompt '...'"]
    B --> E["Commit the catalog through a pull request"]
    D --> E
```

1. Run `memc aliases list`. Accept good phrases with `memc aliases accept 3 5`. Accepted aliases stay local in the store until you promote them. Reject others with `memc aliases reject 4`. Take back a local accepted alias with `memc aliases withdraw 3`.
   Run `memc aliases local` to list local accepted aliases that are not yet in `.memory/domains.json`. Run `memc aliases promote --all` (or pass IDs) to write them to the catalog, or add `--pr` to open a draft pull request without changing your working tree.
2. After you add, rename, or remove a module, run `memc catalog-check`.
3. Check `uncovered_modules`, `stale_module_aliases`, and `stale_shared_modules` against the tracked files.
   Propose corrections to aliases or `shared_modules` for review.
   In the UI, open **Domains** > **Modules**. Select **Suggest domains** to ask the judge about each module without a domain.
   The button is off when each module has a chosen domain or a draft of a new domain. **Review new domain** then opens the first draft.
   The judge receives the first 200 lines of each committed file. Select **Save**, or **Save all** for each chosen domain, to add the module names to the catalog file.
   MemConstruct keeps each suggestion until you save a domain, so the rows stay filled in after a reload.
   The page also asks one time whether the judge can start automatically. Select **Turn on** or **Keep off**. To change the answer, open **Project settings** and use **Domain check of new modules**. The setting applies to the project.
   When the setting is on, the UI server asks the judge about each committed file without a suggestion. While the menu bar app runs, it needs no open page. With `memc ui` alone, keep a page open.
   The check starts after the catalog file has been unchanged for 5 minutes. If the file is already unchanged for 5 minutes, the check starts when the UI server first reads the project.
   It never changes the catalog, so you still select **Save** or **Save all**.
   **Modules** shows how many files the judge checked. Select **Stop** to end the run after the current file.
   The run also stops after three judge failures in a row. After a stop, it starts again after one hour, or after the next catalog change, and reads the failed files last.
   If you turn the setting off, the run ends after the current file.
   If the judge gives no suggestion for one file, the row shows the reason. The background check asks again after a change that the judge reads, such as a new domain. Select **Suggest domains** to ask at once.
   Under the reason, **Also considered** names the closest other domain and why it fits less well. A suggestion from an earlier version, or a file without a close domain, does not have this line.
   If a new domain fits a file better, the judge drafts it. Select **Review new domain** in the row.
   Edit the draft and select **Create domain**. The row then selects the new domain, and **Save** places the file.
   A domain with the same ID or name as the file places it at once.
   A generic file name, such as `service.py`, cannot name a new domain. Mark that file as shared.
   A file name can hold a shorter alias of another domain. For example, `sync_nextiva.py` can join a domain when another domain has the alias `nextiva`.
   A prompt with all words of the name, such as “the sync nextiva job”, can then get both domains. **Alias overlaps** lists both aliases as one pair. Select **Keep** to accept it.
   The name needs a distinctive word of its own, so `nextiva_service.py` is refused. A name inside a longer alias of another domain is also refused.
   If the shorter alias is only local, promote it first.
   The stop hook asks an agent once about each module without a domain that its task added. To stop these requests, set `MEMORY_PLACE_MODULES` and `MEMORY_DOMAIN_PROPOSALS` to `off`.
   Files from other people, such as those of a `git pull`, and new files from before the task do not count.
   One request names at most 10 modules. The agent calls the MCP tool `suggest_module_domain`.
   MemConstruct uses the worktree of the latest prompt of the task. When a new prompt comes from another worktree, the task starts again there. The commits and files that this worktree already has do not count for the task, and its summary no longer reads the commits of the previous worktree.
   If another task has a request that no agent answered, the task that added the file can still answer.
   The status `covered` means that the file needs no domain. The catalog already covers it, or its name or folder shows this, such as a test, a script, or a migration.
   The tab shows its suggestion and reason in the row when Git tracks the file in the worktree of the project page. With `MEMORY_PLACE_MODULES=off`, the catalog changes only when you save.
   With `MEMORY_PLACE_MODULES=on`, the default, the agent gives the domain before it commits a new module.
   MemConstruct then adds the module name to that domain in the catalog of the worktree. It makes no commit. The agent includes the change in the commit of the module.
   The suggestion waits for you in these cases:
   - The module needs a new domain, or many domains share it.
   - The catalog is not in a commit, is outside the worktree, or has other changes that are not in a commit.
   - You selected **Undo** for the same module name before, or removed the name in **All domains**.

   The agent gets an error when the name overlaps another domain. In **Modules**, **Added by agents** lists the added modules under their domains. Select **Undo** to remove a name from the catalog.
   The list shows the catalog of the worktree of the project page. A module from another worktree appears after its merge.
   If two worktrees add a file with the same path, the list keeps only the latest one.
   If you remove the name by hand in the catalog file, an agent can add it again. Use **Undo** instead.
   If you delete the task that added a module, the name stays in the catalog and leaves this list. Remove it in **All domains**.
   If that name is not in a commit, agents add no other module until you commit the catalog.
   With more than 50 modules without a domain, MemConstruct adds no module, the stop hook and the background check ask nothing, and the tab asks you to extend the catalog with an agent first. This counts as one update.
   **Removed modules in the catalog** lists names in the catalog that no tracked module or folder has.
   For a term of a domain, select **Review removal**. The dialog of the domain opens without the term. Select **Preview** to see the effect on recent tasks, then save.
   A term also matches prompts. Keep it if prompts still use the name. It then stays in the list.
   For a shared module, select **Remove**. MemConstruct refuses the change if a module or folder has the name again.
   Commit the catalog file to share the change. Agents cannot propose a removed term again.
   Investigate `broad_domains` with representative tasks. A frequent domain can still be useful.
   Review each claim in `background_scoped_records`. Run `memc catalog-check --fix-scopes` to strip background scopes from records that also have a foreground domain, or adjust individual records with `memc scope MEMORY DOMAIN...`.
4. Test the catalog with typical task words: `memc catalog-check --prompt "..."`. Read `overlaps` and the domains of each prompt.
5. Commit catalog changes through a pull request.

## Keep the knowledge correct

### Detect changed sources

A memory can name up to five source lines that its claim depends on, such as `"run_at": "document_idle",` in `extension/manifest.json`.
Agents supply them with the `source_lines` argument of `submit`. The CLI accepts `memc submit --line PATH TEXT`.
To add lines to an existing memory, select **Edit** in the UI, or run `memc source-lines ID --line PATH TEXT`.
The new lines replace the stored lines. The claim and its verification stay unchanged.
Copy the whole line. Indentation is not significant.
The `submit` tool records the commit of the worktree of the task, and takes the domains from the files that changed there. If that worktree is removed, the tool saves the memory from the project folder and reads no changed files.
MemConstruct refuses a line that no worktree of the repository contains, and a file that Git ignores.

MemConstruct compares the lines with the current commit when you open a page or run a command. It needs no manual check.
If a commit removed a line, the memory shows **Source changed** and the commit. Other changes in the file cause no flag.
The memory stays active, and agents receive a warning to check the current code before they use it.
A changed source alone does not add the memory to **Needs attention**. The **Health center** lists the changed sources that need no decision.
The memory appears under **Needs attention** when an agent suggests a fix, or when you save an investigation. The Git reminder counts these decisions.
`review_stale()` reports removed lines, failed checks, claims that name a missing file, and catalog changes to agents.
Its `missing_paths` field holds the paths that a claim names and that the worktree lacks. Only a path with a folder and a file extension counts. A shortened path is present when the path of a file ends with it.
A line that exists only in another branch or in uncommitted work causes no flag.
A moved file or a reworded line causes a flag, even if the claim is still correct.

**Verification** shows the validity of the claim separately from its source lines and last check.
A removed line or a failed check leaves the memory active. Agents receive a warning with the memory ID in `evidence_warnings`.
They must verify the claim against current evidence before using it. A retry evaluates the warnings again.
A restored line clears its source warning. A successful check clears the check warning.
A failed check alone does not reach **Needs attention**, the Overview, or the project badges. The Health center lists the failed checks that need no decision.
On **Verification**, select **Ask JUDGE why it failed** to sort a failed check that kept its exit code.
The judge receives the claim, evidence, example, proof, command and output. It can search and read the committed files of the repository.
It answers **Check broken**, **Unrelated failure**, **Environment problem**, or **Claim disproved**, with one reason.
An unrelated failure is a failed test that does not cover the claim.
For a broken check or an unrelated failure, it can propose a corrected or narrower command as a `memc check` command. A later run of the check needs a new verdict.
A verdict of **Claim disproved**, or a verdict with a proposed command, reaches **Needs attention** and the Overview as a check review.
**Contradict** suspends recall of a disproved memory. A new proof or a passing check ends the review.
When the judge cannot read the repository, it answers **Environment problem**. When it gives no valid answer, the UI shows **No verdict** and **Ask JUDGE again**.
Open **Verification** on an active memory or open the review card of a candidate.
The Git diff shows the change that removed the line.
MemConstruct searches the current commit for the same line in other files or similar lines from that change.
It excludes private paths from this search. A suggested replacement can change the meaning of the claim.

The **Memories** badge counts each active memory with a source decision or a domain issue once.
A failed domain check also counts.
It also counts contradicted memories. Open **Needs attention** to filter by reason. The view lists the reasons with memories and the selected reason.
A memory can have several reasons. **To review** lists candidates separately.

When an agent needs a memory with changed sources, the recall instructions ask it to check the current implementation and tests.
The agent can use `inspect` and `propose_sources` to save a recommendation for your approval.
A pending recommendation does not change recall, proof, or source lines.
The saved proposal stays available for the same commit, memory, checks, and linked drafts.
A successful fresh review replaces the saved proposal and any saved clarification.
If the fresh review is unclear, the earlier findings and clarification stay with the new result.
The preview lists the affected memories. You still approve memory changes separately.
Select **Review recommendation** to compare the changes. Select **Request a fresh review** to get another assessment.
For a group, the judge receives only the cases without saved recommendations unless you request a fresh review.

For an active memory, select **Verify against code** to preview a request to the configured judge, Codex or Claude.
Review the diff, suggestions, and repository evidence before you select **Send request**.
The judge compares the claim, example, and proof with the code. It can search and read files of the latest commit.
It cannot read uncommitted files, private paths such as dotfiles, or files outside the repository.
It cannot change files or run tests. You approve its recommendation in the dialog.
A revision also replaces the claim and the example.
To save your own proof instead, expand **I checked this myself** and select **Save my proof**. The claim and example stay unchanged, and agents still receive a warning. Use **Verify against code** if the claim is wrong.
A new proof also closes a saved recommendation or investigation. After **Verify again**, the Health center no longer lists a failed check.
For a candidate, select **Review source change**. The assessment stays in the dialog.

If the result is **Investigate further**, MemConstruct saves the findings locally. The source warning stays open.
Agents that inspect this memory receive the saved findings and clarification while the investigation stays open.

- Select **Investigate in Codex** to continue with the findings and committed code. The button names your configured judge.
- Select **Clarify requirement** to describe the intended behavior. Select **Preview updated request** to review the clarification before sending it.
- Select **Keep for later** to leave the investigation open. Select **Resume investigation** under **Needs attention** to reopen it without another judge request.

A successful follow-up updates the saved result. Only **Apply selected** changes the memory or closes linked drafts.
A different commit, memory version, check, or linked draft requires another review.
The memory then shows **Investigation outdated** with the earlier findings. It stays under **Needs attention** until you finish the review.
An outdated recommendation leaves the list, because an agent can suggest a new one.

For a linked revision with removed source lines, select **Approve** or **Review with** beside the original memory ID.
MemConstruct includes pending revisions that share the original version and its saved source lines.
The review shows one recommendation for the original and its listed drafts.
For a separate opinion on the draft, select **Inspect evidence only**.
Approval closes the listed drafts and applies the recommendation together. You can inspect the closed drafts in History.
Select **Use in editor** to replace a line manually.
Team exports do not include source lines. A memory without source lines gets no flag.

### Review changes by commit

The **Health center** lists **Changed sources**. An agent that recalls such a memory compares it with the code and proposes a fix.
A memory with a recommendation or an open investigation moves to **Needs attention**.
Open **Needs attention** and expand **Review source changes by commit**. Each group lists active memories that cite lines removed by the same commit.
A memory can appear under several commits. Review unrelated candidates separately.

1. Select up to six memories in one group.
2. Select **Review recommendations**. When every selected memory has a saved recommendation, the assessment opens directly. Go to step 5.
3. Otherwise, inspect the exact request for sensitive information. The request includes claims, proof, checks, Git changes and selected repository excerpts.
   The judge can also read other committed files, except private paths.
4. Select **Send request** to ask the configured judge for one assessment of the group.
5. Compare each recommendation with the current requirement, implementation and tests. The judge cannot run tests.
6. Select the decisions you approve. Select **Apply selected**.

| Recommendation | Effect of approval |
|---|---|
| Keep | MemConstruct replaces the source lines. The claim and proof stay unchanged. |
| Revise | You confirm the evidence and example. MemConstruct activates the revised memory and supersedes the original immediately. |
| Archive | MemConstruct removes the obsolete memory from recall. |
| Contradict | MemConstruct suspends recall and keeps the previous proof. Review **History** before you supply new proof with **Verify again**. |
| Investigate | The warning stays open. Check for missing evidence or a regression before changing the memory. |

A change in wording alone does not require a revision. Keep and Revise require current replacement lines.
Possible regressions, conflicting claims, missing evidence and unresolved questions need investigation. The original stays active and the drafts stay pending.
An open objection to any pending draft of the original blocks revision approval in this dialog, even when the wording changes.
Review notes stay separate from the claim.
A recommendation alone changes nothing. MemConstruct applies the selected decisions together.
MemConstruct keeps current lines from excluded paths in the proposed replacements. The judge does not receive those lines.
If the combined list exceeds five lines, MemConstruct marks only that memory for investigation.
**History** shows the approved decision, the verification procedure and the previous and replacement source lines.
If the commit or a selected memory changes, prepare another review.
**Needs attention** lists suspended memories with the reason **Contradicted**. Editing their sources does not resume recall.

### Run saved checks

`memc recheck ID` runs the stored check for one active record. The UI shows this command on an active memory with a saved check.
`memc recheck --stale --dry-run` lists stale records and deduplicated commands without running them. `memc recheck --stale` runs only stale checks, executing each unique command once and updating `saved_check_revision` on pass.
Review the stored command and the working directory before you run it. Maintain requires separate approval for each check.
Without IDs or `--stale`, `memc recheck` runs all stored checks for active records.

The UI does not run checks. When an agent recalls a memory with a stale check, the lookup lists its ID in `stale_checks`.
A stale check last ran 20 or more commits ago, and the code that it covers changed since then.
The memory stays valid. If the task relies on it, the agent runs `memc recheck ID`, at most once for each task.
The agent runs the command with its own permissions. A pass updates the check without a message to you.
After a failure, agents receive the memory with a warning, and `stale_checks` does not list it.

`memc recheck ID` also updates the other active memories that share the command.
`memc recheck` saves a result only when tracked files match the commit before and after the run.
With uncommitted changes, it still runs the check and prints `"saved": false`.

A failed check records the result and leaves verification unchanged. The command exits with status 1 if any check fails.
The store keeps the exit code and the last 20 output lines, at most 2,000 characters, of each failed check.
The UI shows both. The agent warning shows the exit code, and `review_stale` also returns the output.
The store replaces secrets such as tokens and passwords with `[redacted]`. It keeps only the output of the latest failure.
When pytest exits with status 4, it reported a usage error, for example a test ID that it did not find. The result shows `"outdated": true`, and the UI shows **Check out of date**.
Agents still receive the memory with a warning. Replace the check with `memc check ID -- COMMAND` and the current test ID.
Investigate the cause before deciding whether to forget or replace a record.

## Maintain context for a long task

Keep one current summary for the task. You can request a manual update between pushes.
The summary records the title, goal, current state, decisions, changes, validation, and remaining work.
Include the last covered chat turn when the host supplies its identifier.
Each changed summary receives a revision number.

Agents can use `update_task_summary` and `get_task_summary` through MCP.
After an upgrade, reconnect the MCP server to load the new tools. Restart a running `memc ui` process to load updated handlers.
Use `record_milestone` for an intermediate assessment with the status `passed`, `partial`, or `blocked`.
A milestone records its evidence and the assessed summary revision and repository snapshot.
Milestones describe intermediate progress.

The CLI provides the same operations:

```sh
memc task-summary TASK
memc task-summary TASK --title 'Compact patient history' --goal 'Improve caller navigation.' --current-state 'The controls are implemented.' --decision 'Keep history private to the operator.' --change 'Combine history navigation and search.' --validation 'The extension tests passed.' --remaining 'Check the layout in Chrome.' --covered-turn TURN
memc milestone TASK 'Caller navigation' partial 'The tests passed. The browser check remains.'
```

A summary update replaces its structured content. Include the decisions and remaining work that still apply.
The stop hook records task activity.
The hook can request a missing decision once per task.
The latest milestone must have passed for the current turn and code snapshot.
Otherwise, the next prompt can include the reminder. With `MEMORY_TASK_SUMMARIES=on`, it also tracks committed changes for review.
A commit alone starts no draft. The Tasks page shows the latest summary and the milestone assessments.

Task history shows read-only domain labels. You can filter tasks by domain.

Select **Update summary** to ask the judge agent for a proposed replacement.
Enter corrections or additional evidence in the dialog.
Review the current and proposed summaries before you apply the replacement. Cancel leaves the saved summary unchanged.
Applying a summary leaves task domains unchanged.
The proposal distinguishes user-reported validation from tool results.
If another update changes the saved revision or the proposal expires, select **Generate again**.
The dialog preserves your context. Comparisons highlight changed fields and collapse unchanged fields.
An identical summary has no Apply action.
The judge receives this context with the task evidence.
The complete summary must fit within 24,000 serialized characters. The covered turn identifier can contain at most 200 characters.

When Codex, Claude Code, or Antigravity runs `git push`, the push hook starts a background draft immediately for the latest review.
The hook skips dry runs and failures that the agent reports. It ignores repeated notifications with the same tool use ID.
The judge agent receives the same task evidence and transcripts as **Update summary**, without a confirmation prompt.
A session without a task starts no draft.
The judge can propose one memory when a simple current-branch push matches the remote tracking reference and the draft includes validation results.
It receives the draft summary, change counts, changed Python declaration names and recent claims from the task or matching domains.
An unknown domain does not match claims from other tasks.
MemConstruct checks for duplicate claims before saving a candidate. Only verified memories enter recall.
A matching submission counts as an agent decision. The candidate still needs verification.
If the kind, evidence, example or explicit domains differ, MemConstruct rejects the conflicting submission.
The candidate stays in **To review** even if you undo the summary.
An extraction failure shows a warning on the task. The summary is still saved.
`MEMORY_SUMMARY_ON_PUSH` is `on` by default. Set it to `off` in [Settings](#settings) to send nothing to the judge agent after a push.
The draft runs in the background for some minutes. It then becomes the task summary. The task domains stay the same.
A new push replaces an earlier run for the same review. The store ignores late results from older runs.
If the summary or the covered turn changes during generation, the judge retries once with the latest evidence.
If the task changes again, MemConstruct drops the draft and keeps the saved summary. Push again or use **Update summary**.
An open task shows the new summary automatically. The page waits while you edit fields.
Open **What changed** on the task to compare the summary with the previous one.
Select **Undo** to restore the previous summary. Undo removes a first summary.
You can undo only the latest automatic summary, until the summary changes again.
A failed draft shows its error. Select **Discard draft** to remove the message.
The Tasks page saves the drafts that an earlier version left for you. It applies the same checks.
A push that you run yourself, outside the agent, starts no draft.
Run `memc summary-draft TASK` to start a draft yourself.
The judge prompt contains at most 120,000 characters.
It includes up to 20 recent milestones within a 12,000-character budget and reports the number of omitted entries.
It marks omitted text in long queries, commit evidence, and transcripts. It never truncates structured JSON.
If an older summary exceeds the limit, replace it with a shorter summary.

Task summaries and milestones are agent reports. They do not become verified memory records automatically.
Submit reusable knowledge separately, with evidence that supports its claim.

## Monitor the use

```sh
memc report
memc stats
```

- `report` counts tasks, lookups, records, reminders, and alias proposals.
- `stats` counts the distinct tasks that received each memory.

## Troubleshoot

| Symptom | Action |
|---|---|
| The agent gets no records. | Run `memc doctor`. Make sure that the worker runs and that the agent trusts the hook. |
| `doctor` shows a worker problem. | Start the worker with `mem-construct worker`. |
| A task gets the wrong domains. | Run `memc catalog-check --prompt "<the prompt>"`. Review the matches before changing the catalog. |
| The agent gets an old record. | Compare `memc inspect ID` with current evidence. Review any stored check before running it. |
| A new worktree has no memory. | Run the install command again with `--all-worktrees`. |
| Codex gets no memory in a linked worktree. | Run `memc init --agent codex` in the worktree, and follow the warning if it shows one. Codex runs the hooks of the main checkout there, and only when the worktree has a `.codex/` folder. |

## Task and review history

By default, Tasks opens in **Current**, which shows all tasks except dismissed tasks.
Filter tasks by search text, domain, agent, or start date. Older tasks can lack the agent name or start date.

Select up to 20 tasks in either view. The action shows how many tasks you selected.
You can clear individual checkboxes in the review dialog before you confirm.

- **Dismiss selected** moves the tasks to **Dismissed**. You can restore them later.

The app reports failures by task. It keeps failed tasks selected for another attempt.

Select the title to open a task. Point at a row to show **Dismiss task**. A touch screen always shows it.
**Summary** shows the goal, current state, and remaining work. Expand decisions, changes, or validation for details.
**History** shows validation, milestones, task metadata, and up to 50 recent commits between the task start and the last recorded review.
This range can include changes from other work in the same branch.

Select **Proposed memories** to open the first pending memory. Select another memory in the list to review it.
The page shows similar active memories. Similar wording does not prove a duplicate.
Use **Compare memories** to inspect the conditions and exceptions. Read **Evidence** on the card.
For a revision with removed source lines, **Approve** opens the [combined review](#review-changes-by-commit).
For other candidates, select **Approve** to save the submitted evidence or enter your own proof first.
Select **Later** to keep the candidate in the queue and show the next one.
You can also [give the test to your coding agent](#give-the-test-to-your-coding-agent).
The task and **To review** support the same [shortcuts](#use-the-web-ui).
After you accept or reject a memory, the next pending memory opens. Each memory requires a separate decision.
Pending memories also appear on **Memories**, under **To review**.
**Dismiss task** is with **Update summary** at the top of the task, because it acts on the whole task.
**Dismissed** preserves the summaries and milestones of dismissed tasks.
**Restore** returns a dismissed task to **Current**.

For a dismissed task, open **Permanent removal** and select **Review deletion…**.
Review the task and the records that the store will keep.
Type the displayed confirmation phrase before selecting **Delete permanently**.
Deletion removes the task, its stored history, and the links from its memory records.
The records keep their IDs, content, and verification status. Permanent deletion cannot be undone.

Open a memory on **Memories**. Select **History** to see its **Review history**. It shows recorded acceptances and rejections, and their proof when available.
**Later** hides a candidate until you reload the page or select **Show them now**. **Archive** moves it to **Archived** and records a rejection, like **Reject**.

## Review a chat with Agent Sessions

Run `memc ui` and Agent Sessions under the same local account.
Open **Overview** to see chats from the last 24 hours.
Select **Connect Agent Sessions** or open a linked chat to authorize the new browser tab.
The link carries a single-use ticket that expires after 60 seconds. Agent Sessions checks it through the private socket.
Reconnect after you restart Agent Sessions or close the tab.
MemConstruct matches the Git common directory, agent and recorded session ID. Linked worktrees share the same repository.
A task without a matching host turn has no conversation link.

Open a linked task to check the conversation and review pending memories.
Use **Team sharing** to select verified memories for export.
Return to Agent Sessions to mark the chat reviewed.

In Agent Sessions, **Usage** shows today's reported tokens for linked chats, including sub-agents.
The memory counts cover the linked tasks, which can span several days.

The apps exchange metadata through a private socket in `~/.memconstruct-links`.
Agent Sessions sends repository hashes, session identifiers, statuses, token totals and relative paths for up to 30 overlapping files per chat.
MemConstruct returns counts, task identifiers, navigation keys and short verified claims for matching file domains.
The connection excludes prompts, transcripts, proofs and the UI token.
Set `MEMC_SESSION_LINK=0` before you start either app to disable the connection.
