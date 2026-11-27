// The MemConstruct UI. Each change goes to the local server, which calls the Store.
// Agents write the record text, so the page inserts it only as text, never as HTML.
"use strict";

const VIEWS = ["projects", "review", "records", "aliases", "tasks", "metrics"];
const STATUSES = ["candidate", "active", "superseded", "forgotten"];
const HARNESS = "https://github.com/okostiuk1992/memory-harness";
const THEMES = ["auto", "light", "dark"];

const state = {
  projects: [],
  digest: null,
  view: "projects",
  catalog: null,
  skipped: new Set(),
  openRecord: null,
  recordVisibility: "current",
  openTask: null,
  taskFilter: "needs",
  taskVisibility: "current",
  reviewVisibility: "current",
  filters: { status: "", kind: "", domain: "", q: "" },
  renderCount: 0,
};

const $ = (selector, root = document) => root.querySelector(selector);

function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "value") node.value = value;
    else if (key === "checked") node.checked = Boolean(value);
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

// The server and its errors.

async function api(path, options = {}) {
  const init = { method: "GET", headers: {} };
  if (options.body !== undefined) {
    init.method = "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch("api/" + path, init);
  let data;
  try {
    data = await response.json();
  } catch (error) {
    throw new Error(`The server sent status ${response.status} without data.`);
  }
  if (!response.ok) {
    const error = new Error(data && data.error ? data.error : `The server sent status ${response.status}.`);
    error.code = data?.code;
    error.recover = data?.recover;
    throw error;
  }
  return data;
}

function projectApi(path, options) {
  return api(`projects/${state.digest}/${path}`, options);
}

let statusTimer;
function say(message, error = false) {
  const line = $("#status");
  line.textContent = message;
  line.classList.toggle("error", error);
  clearTimeout(statusTimer);
  statusTimer = setTimeout(() => { line.textContent = ""; }, error ? 9000 : 4000);
}

// Disable the button while the request runs. Show a refusal of the server.
async function act(button, work) {
  button.disabled = true;
  try {
    return await work();
  } catch (error) {
    say(error.message, true);
    return undefined;
  } finally {
    button.disabled = false;
  }
}

// Small parts.

function domains(record) {
  try {
    return JSON.parse(record.scopes);
  } catch (error) {
    return [];
  }
}

function tag(text, kind) {
  return h("span", { class: kind ? `tag ${kind}` : "tag" }, text);
}

function domainName(id) {
  const found = state.catalog && state.catalog.domains.find((d) => d.id === id);
  return found?.name || (id === "project" ? "Project" : id === "unknown" ? "Unclassified" : id);
}

function domainTags(record) {
  return h("span", { class: "tags" }, domains(record).map((id) => tag(domainName(id))));
}

function commandList(command) {
  if (!command || !command.length) return h("span", { class: "muted" }, "None");
  return h("ol", { class: "args" }, command.map((part) => h("li", {}, h("code", {}, part))));
}

// Write a command as one shell line. A shell reads it as the same arguments.
function shellLine(command) {
  return command.map((part) => (/^[\w@%+=:,./-]+$/.test(part) ? part : `'${part.replaceAll("'", "'\\''")}'`)).join(" ");
}

function facts(rows) {
  return h(
    "dl",
    { class: "facts" },
    rows.filter(Boolean).map(([label, value]) => [h("dt", {}, label), h("dd", {}, value)]),
  );
}

function optional(text) {
  return text ? text : h("span", { class: "muted" }, "None");
}

function empty(message, ...extra) {
  return h("div", { class: "empty" }, h("p", {}, message), extra);
}

function percent(rate) {
  return rate === null || rate === undefined ? "—" : `${Math.round(rate * 1000) / 10}%`;
}

function ratio(part, whole) {
  return whole ? percent(part / whole) : "—";
}

function textField(label, value, attrs = {}) {
  const input = attrs.multiline
    ? h("textarea", { rows: attrs.rows || 3 })
    : h("input", { type: attrs.type || "text", inputmode: attrs.inputmode });
  input.value = value || "";
  if (attrs.placeholder) input.placeholder = attrs.placeholder;
  return { input, label: h("label", {}, h("span", {}, label), input) };
}

// Domain IDs come from the catalog. "project" and "unknown" stand alone.
function domainPicker(selected) {
  const names = new Map(state.catalog.domains.map((d) => [d.id, d.name]));
  const ids = [...names.keys(), "project", "unknown"];
  const boxes = ids.map((id) => {
    const box = h("input", { type: "checkbox", value: id, checked: selected.includes(id) });
    const name = names.get(id);
    const text = name && name !== id ? h("span", {}, name, " ", h("code", {}, id)) : h("span", {}, id);
    return { id, box, label: h("label", {}, box, text) };
  });
  return {
    node: h("div", { class: "domain-picker", role: "group", "aria-label": "Domains" }, boxes.map((b) => b.label)),
    values: () => boxes.filter((b) => b.box.checked).map((b) => b.id),
  };
}

function checkResult(result) {
  let headline;
  if (result.timed_out) headline = "The check stopped. It ran for too long.";
  else if (result.exit_code === null) headline = "The command did not start.";
  else headline = `Exit code ${result.exit_code}`;
  const passed = result.exit_code === 0;
  const notes = [];
  if (result.purpose === "proposed") {
    notes.push(result.verified
      ? "The check passed. The record is active, and the store keeps the check."
      : "The record did not change.");
  } else if (passed) {
    notes.push("The saved check still passes.");
  } else {
    notes.push("The saved check failed. The record did not change. Forget or replace it if its claim is no longer true.");
  }
  if (result.error) notes.push(result.error);
  return h(
    "div",
    { class: `result ${passed ? "pass" : "fail"}`, role: "status" },
    h("strong", {}, headline),
    notes.map((n) => h("p", {}, n)),
    result.current_revision
      ? h("p", { class: "muted" }, `Saved at ${String(result.verified_revision).slice(0, 12)}. Ran at ${result.current_revision.slice(0, 12)}.`)
      : null,
    h("pre", { class: "output" }, result.output || "(no output)"),
  );
}

// Show the exact argument list, and run the check only when the user confirms it.
function confirmCheck(preview, effect) {
  const dialog = $("#check-dialog");
  $("#check-cwd").textContent = preview.cwd;
  $("#check-args").replaceChildren(...preview.command.map((part) => h("li", {}, h("code", {}, part))));
  $("#check-line").textContent = preview.shell;
  $("#check-effect").textContent = effect || (preview.purpose === "proposed"
    ? "If the command exits with code 0, it verifies the displayed record. A candidate becomes active. An active record keeps its existing proof. The store keeps the successful command for recheck."
    : "The record does not change. A failed check shows that the claim can be out of date.");
  return new Promise((resolve) => {
    let answered = false;
    const answer = (value) => {
      if (answered) return;
      answered = true;
      $("#check-run").onclick = null;
      $("#check-cancel").onclick = null;
      dialog.onclose = null;
      if (dialog.open) dialog.close();
      resolve(value);
    };
    $("#check-run").onclick = () => answer(true);
    $("#check-cancel").onclick = () => answer(false);
    dialog.onclose = () => answer(false);
    dialog.showModal();
    $("#check-cancel").focus();
  });
}

async function runCheck(memory, purpose, example, recordVersion) {
  const version = recordVersion ? `&record_version=${encodeURIComponent(recordVersion)}` : "";
  const preview = await projectApi(`records/${memory}/check?purpose=${purpose}${version}`);
  if (!(await confirmCheck(preview))) {
    say("The command did not run.");
    return null;
  }
  say("The command runs. Wait for its result.");
  const result = await projectApi(`records/${memory}/check`, {
    body: { purpose, command: preview.command, confirmation: preview.confirmation, example: example || null },
  });
  if (result.exit_code === 0) say(result.verified ? `The check passed. Record ${memory} is active.` : "The check passed.");
  else say(result.exit_code === null ? "The command did not complete." : `The check failed with exit code ${result.exit_code}.`, true);
  return result;
}

// Data that several views use.

async function loadProjects() {
  state.projects = await api("projects");
}

async function loadCatalog() {
  if (!state.catalog) state.catalog = await projectApi("catalog");
  return state.catalog;
}

function currentProject() {
  return state.projects.find((p) => p.digest === state.digest) || null;
}

function projectLabel(project) {
  return project.name || `Store ${project.digest.slice(0, 12)}`;
}

// The header, the project switcher, and the tabs.

function updateChrome() {
  const select = $("#project-select");
  const options = state.projects.map((p) =>
    h("option", { value: p.digest, disabled: !p.available }, projectLabel(p) + (p.available ? "" : " (no record)")));
  select.replaceChildren(h("option", { value: "" }, "Select a project"), ...options);
  select.value = state.digest || "";
  const project = currentProject();
  $("#project-title").textContent = project ? projectLabel(project) : "Projects";
  document.title = project ? `${projectLabel(project)} · MemConstruct` : "MemConstruct";
  for (const link of document.querySelectorAll(".tabs a")) {
    const view = link.dataset.view;
    if (view !== "projects") {
      if (project && project.available) {
        link.href = `#/${project.digest}/${view}`;
        link.removeAttribute("aria-disabled");
      } else {
        link.removeAttribute("href");
        link.setAttribute("aria-disabled", "true");
      }
    }
    if (view === state.view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  const counts = {
    review: project ? project.records.candidate : 0,
    aliases: project ? project.pending_aliases : 0,
    tasks: project ? project.pending_verdicts : 0,
  };
  for (const badge of document.querySelectorAll("[data-count]")) {
    const n = counts[badge.dataset.count];
    badge.textContent = n ? String(n) : "";
  }
}

// The page remembers the last project for this browser only. Storage can be unavailable.
function rememberProject(digest) {
  try {
    localStorage.setItem("memc-project", digest);
  } catch (error) {
    // The project list then opens without a selection.
  }
}

function lastProject() {
  try {
    const digest = localStorage.getItem("memc-project");
    return digest && /^[0-9a-f]{64}$/.test(digest) ? digest : null;
  } catch (error) {
    return null;
  }
}

function parseHash() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  if (parts[0] && /^[0-9a-f]{64}$/.test(parts[0])) {
    return { digest: parts[0], view: VIEWS.includes(parts[1]) ? parts[1] : "review" };
  }
  return { digest: null, view: "projects" };
}

async function render() {
  const run = ++state.renderCount;
  const route = parseHash();
  if (route.digest) rememberProject(route.digest);
  else if (!state.digest) state.digest = lastProject();
  if (route.digest && route.digest !== state.digest) {
    state.digest = route.digest;
    state.catalog = null;
    state.skipped = new Set();
    state.openRecord = null;
    state.recordVisibility = "current";
    state.taskVisibility = "current";
    state.reviewVisibility = "current";
  }
  state.view = route.view;
  const view = $("#view");
  view.setAttribute("aria-busy", "true");
  try {
    await loadProjects();
    if (run !== state.renderCount) return;
    updateChrome();
    const project = currentProject();
    if (state.view !== "projects" && (!project || !project.available)) {
      view.replaceChildren(empty(project ? project.problem : "This project does not exist.",
        h("a", { href: "#/projects" }, "Show the projects")));
      return;
    }
    const content = await RENDERERS[state.view]();
    if (run === state.renderCount) view.replaceChildren(content);
  } catch (error) {
    if (run === state.renderCount) {
      view.replaceChildren(h("div", { class: "callout" }, h("strong", {}, "The page could not load."), h("p", {}, error.message)));
    }
  } finally {
    if (run === state.renderCount) view.removeAttribute("aria-busy");
  }
}

// Refresh the counts of the header after a change, without a new page.
async function refreshChrome() {
  try {
    await loadProjects();
    updateChrome();
  } catch (error) {
    say(error.message, true);
  }
}

// Projects.

function projectsView() {
  const section = h(
    "section",
    {},
    h("h1", {}, "Projects"),
    h("p", { class: "muted" }, "Each Git repository has one store. Linked worktrees share it. A store records its repository when a task starts or when memc install runs."),
  );
  if (!state.projects.length) {
    section.append(empty("The state folder has no stores. Install MemConstruct in a repository, and start a task."));
    return section;
  }
  for (const p of state.projects) {
    const r = p.records;
    const open = (view) => () => { location.hash = `#/${p.digest}/${view}`; };
    section.append(h(
      "article",
      { class: ["card", p.digest === state.digest ? "current" : "", p.available ? "" : "unavailable"].join(" ") },
      h("div", { class: "card-head" },
        h("h2", {}, p.name || "Store without a project record"),
        p.digest === state.digest ? tag("Selected", "pinned") : null),
      facts([
        ["Path", p.root ? h("code", {}, p.root) : h("span", { class: "muted" }, "Not recorded")],
        ["Store", h("code", {}, p.digest)],
      ]),
      h("div", { class: "counts" },
        h("span", {}, h("b", {}, r.active), " active"),
        h("span", {}, h("b", {}, r.candidate), " candidates"),
        h("span", {}, h("b", {}, r.superseded), " superseded"),
        h("span", {}, h("b", {}, r.forgotten), " forgotten"),
        h("span", {}, h("b", {}, p.pending_aliases), " alias proposals")),
      p.problem ? h("p", { class: "muted" }, p.problem) : null,
      p.available
        ? h("div", { class: "actions" },
          h("button", { class: "primary", type: "button", onclick: open("review") }, "Review the candidates"),
          h("button", { type: "button", onclick: open("records") }, "Records"),
          h("button", { type: "button", onclick: open("metrics") }, "Metrics"))
        : null,
    ));
  }
  return section;
}

// Review queue.

async function reviewView() {
  const [candidates, history] = await Promise.all([projectApi("candidates"), projectApi("candidates?visibility=history"), loadCatalog()]);
  const section = h("section", {});
  const waiting = candidates.filter((c) => !state.skipped.has(c.id));
  const head = h("div", { class: "card-head" }, h("h1", {}, "Review queue"));
  section.append(head, h("div", { class: "record-views", role: "group", "aria-label": "Review views" },
    [["current", `Current (${candidates.length})`], ["history", `History (${history.length})`]].map(([view, label]) =>
      h("button", { type: "button", "aria-pressed": String(state.reviewVisibility === view), onclick: () => { state.reviewVisibility = view; render(); } }, label))));
  if (state.reviewVisibility === "history") {
    section.append(h("p", { class: "muted" }, "Archived and rejected candidates stay out of retrieval. Restore a candidate to review it again."));
    if (!history.length) { section.append(empty("No archived candidates.")); }
    for (const record of history) {
      section.append(h("article", { class: "card" }, h("h2", {}, `Record #${record.id}`),
        h("p", { class: "claim" }, record.text), facts([["Evidence", record.evidence]]), recordReviewHistory(record),
        h("button", { type: "button", onclick: event => act(event.currentTarget, async () => {
          await projectApi(`records/${record.id}/restore`, { body: { record_version: record.record_version } });
          state.skipped.delete(record.id);
          state.reviewVisibility = "current";
          say(`Record ${record.id} was restored as an unverified candidate.`);
          refreshChrome(); render();
        }) }, "Restore as candidate")));
    }
    return section;
  }
  if (!candidates.length) {
    section.append(empty("No candidates wait for review."));
    return section;
  }
  if (!waiting.length) {
    section.append(empty(
      candidates.length === 1 ? "You skipped the only candidate." : `You skipped all ${candidates.length} candidates.`,
      h("button", { type: "button", onclick: () => { state.skipped.clear(); render(); } }, "Show the skipped candidates again"),
    ));
    return section;
  }
  const record = waiting[0];
  head.append(h("span", { class: "muted" },
    `Candidate ${candidates.indexOf(record) + 1} of ${candidates.length}` + (state.skipped.size ? ` · ${state.skipped.size} skipped` : "")));
  section.append(h("p", { class: "muted" }, "A candidate enters retrieval only when you accept it with a proof, or when its check passes."));
  section.append(candidateCard(record));
  return section;
}

// A recommendation never replaces independent verification.
function proposedReview(proposal) {
  return h("div", { class: "card inset" },
    h("div", { class: "card-head" }, h("h3", {}, proposal.stale ? "Earlier Codex recommendation" : "Codex recommendation"),
      h("span", { class: "tags" }, tag(proposal.accept ? "accept" : "reject", proposal.stale ? "candidate" : proposal.accept ? "active" : "forgotten"),
        proposal.stale ? tag("stale", "candidate") : null)),
    h("p", {}, proposal.evidence),
    h("p", { class: "muted" }, proposal.stale
      ? "The candidate changed after this review. Ask Codex to review the current version, or verify it independently."
      : "Codex reviewed the supplied task evidence. Accepting the candidate still requires your proof or a passing check."),
    h("small", { class: "muted" }, proposal.record_version
      ? `Assessed version ${proposal.record_version.slice(0, 12)}` : "This older recommendation has no recorded version."));
}

function assessedRecordContent(snapshot) {
  return facts([
    ["Status", snapshot.status], ["Kind", snapshot.kind], ["Domains", domains(snapshot).join(", ")],
    ["Claim", snapshot.text], ["Evidence", snapshot.evidence],
    ["Recorded proof", snapshot.proof || "No proof was captured."],
    ["Proposed example", snapshot.proposed_example || "None recorded."],
    ["Verified example", snapshot.example || "None recorded."],
    ["Proposed check", snapshot.proposed_check ? h("code", { class: "command" }, shellLine(snapshot.proposed_check)) : "None recorded."],
  ]);
}

function recordReviewHistory(record) {
  if (!record.review_history?.length) { return null; }
  return h("details", {}, h("summary", {}, `Review history (${record.review_history.length})`),
    h("ol", {}, record.review_history.map((entry) => h("li", {},
      h("strong", {}, entry.event === "recommendation" ? `Codex recommended ${entry.accept ? "accept" : "reject"}`
        : entry.event === "accepted" ? "Record accepted" : "Record rejected"),
      h("p", {}, entry.evidence),
      h("small", { class: "muted" }, entry.record_version ? `Record version ${entry.record_version.slice(0, 12)}` : "Version not recorded."),
      entry.record_snapshot ? h("details", {}, h("summary", {}, "Assessed content"), assessedRecordContent(entry.record_snapshot))
        : h("p", { class: "muted" }, "Assessed content is unavailable for this older entry.")))));
}

function reviewControls(record, slot) {
  return h("div", { class: "card-body" }, record.proposed_review ? proposedReview(record.proposed_review) : null,
    h("div", { class: "actions" }, h("button", { type: "button", onclick: () => recordAssistanceDialog(record, (changed) => refreshReviewedCandidate(record, changed, slot)) }, "Ask Codex"), h("span", { class: "muted" }, "Review again or propose improvements. You decide what to apply.")),
    recordReviewHistory(record));
}

function refreshReviewedCandidate(record, changed, slot) {
  if (record.record_version !== changed.record_version) {
    render();
    say("The candidate changed during review. Its content and verification form were reloaded; enter proof for the new version.");
    return true;
  }
  Object.assign(record, changed);
  slot.replaceChildren(reviewControls(record, slot));
  return false;
}

function proposalFieldValue(key, value) {
  if (value === null || value === undefined || value === "") { return "Not set."; }
  if (key === "check") { return h("code", { class: "command" }, shellLine(value)); }
  if (Array.isArray(value)) { return summaryItems(value); }
  return h("p", { class: "proposal-text" }, value);
}

function proposalComparison(current, proposed, fields) {
  const changed = [];
  const unchanged = [];
  for (const [key, label] of fields) {
    const before = current?.[key] ?? null;
    const after = proposed[key] ?? null;
    if (JSON.stringify(before) === JSON.stringify(after)) {
      unchanged.push([label, proposalFieldValue(key, after)]);
      continue;
    }
    changed.push(h("section", { class: "proposal-field" },
      h("div", { class: "card-head" }, h("h3", {}, label), tag("changed", "candidate")),
      h("div", { class: "proposal-values" },
        h("div", {}, h("strong", {}, "Current"), proposalFieldValue(key, before)),
        h("div", { class: "proposal-new" }, h("strong", {}, "Proposed"), proposalFieldValue(key, after)))));
  }
  return { changed: changed.length, node: h("div", { class: "proposal-diff" },
    changed.length ? changed : h("p", {}, "No changes proposed."),
    unchanged.length ? h("details", {}, h("summary", {}, `Unchanged fields (${unchanged.length})`), facts(unchanged)) : null) };
}

function recordAssistanceDialog(record, reviewed, options = {}) {
  const revision = options.revision === true;
  const context = textField("Additional context (optional)", "", { multiline: true, rows: 4 });
  context.input.maxLength = 8000;
  const mode = h("select", {}, h("option", { value: "review", disabled: revision }, "Review again"), h("option", { value: "improve" }, revision ? "Propose revision" : "Propose improvements"));
  if (revision) { mode.value = "improve"; }
  const status = h("p", { role: "status", "aria-live": "polite" });
  const comparison = h("div", { class: "proposal-comparison" });
  const cancel = h("button", { type: "button", class: "quiet" }, "Cancel");
  const submit = h("button", { type: "button", class: "primary" }, revision ? "Generate revision" : "Ask Codex");
  const dialog = h("dialog", { class: "record-assistance-dialog", "aria-labelledby": "record-assistance-title" },
    h("div", { class: "dialog-body" }, h("h2", { id: "record-assistance-title" }, revision ? `Propose a revision of record #${record.id}` : `Ask Codex about record #${record.id}`),
      h("p", {}, revision
        ? "Apply creates a separate revision candidate. The active record stays unchanged until the revision is independently verified."
        : "Request another recommendation or propose changes to the claim, evidence, example, and check. Codex does not verify or activate the candidate."),
      h("label", {}, h("span", {}, "Request"), mode), context.label, comparison, status,
      h("div", { class: "actions" }, cancel, submit)));
  let busy = false;
  let token = null;
  let generated = false;
  let complete = false;
  let revisionCandidate = null;
  const resetProposal = () => {
    token = null;
    generated = false;
    context.input.disabled = false;
    mode.disabled = false;
    submit.textContent = "Generate again";
  };
  dialog.addEventListener("cancel", (event) => { if (busy) { event.preventDefault(); } });
  dialog.addEventListener("close", () => dialog.remove());
  cancel.onclick = () => dialog.close();
  submit.onclick = async () => {
    if (complete) {
      dialog.close();
      if (revisionCandidate !== null) {
        state.recordVisibility = "current";
        state.filters = { status: "candidate", kind: "", domain: "", q: "" };
        state.openRecord = revisionCandidate;
        location.hash = `#/${state.digest}/records`;
        render();
      }
      return;
    }
    busy = true;
    cancel.disabled = true;
    submit.disabled = true;
    status.textContent = generated ? "Applying the improvements…" : "Preparing the Codex request…";
    try {
      if (!generated) {
        if (!token) {
          const preview = await projectApi(`records/${record.id}/assistance/preview`, { body: { mode: mode.value, additional_context: context.input.value } });
          const effect = `Your Codex provider receives ${preview.prompt_chars} characters of record and task evidence, plus your context. `
            + "This can include sensitive data. Codex runs read-only in an empty temporary folder. "
            + (preview.mode === "improve" ? revision
              ? "Proposed changes wait for comparison and Apply. Apply creates a separate candidate; the active record stays unchanged. No suggested check runs."
              : "Proposed changes wait for comparison and Apply. No suggested check runs, and the record remains a candidate."
              : "Codex saves a recommendation. It does not accept, reject, or verify the candidate.");
          if (!(await confirmCheck({ ...preview, cwd: "A new empty temporary folder" }, effect))) {
            status.textContent = "The Codex request was cancelled.";
            return;
          }
          token = preview.token;
          context.input.disabled = true;
          mode.disabled = true;
        }
        status.textContent = "Codex is reading the supplied evidence. This can take a few minutes.";
        const result = await projectApi(`records/${record.id}/assistance/generate`, { body: { token } });
        if (mode.value === "review") {
          const candidateChanged = reviewed(result.record);
          comparison.replaceChildren(proposedReview(result.review));
          complete = true;
          cancel.hidden = true;
          submit.textContent = "Close";
          status.textContent = result.review.retained_current
            ? "A newer recommendation remains current. This older result was saved in Review history."
              + (candidateChanged ? " The candidate and verification form were reloaded." : "")
            : candidateChanged
              ? "The candidate changed during review. Its content and verification form were reloaded. Close this dialog and verify the new version."
              : "The recommendation is saved. The candidate still needs independent verification.";
        } else {
          const difference = proposalComparison({ text: result.current_record.text, evidence: result.current_record.evidence,
            example: result.current_record.proposed_example, check: result.current_record.proposed_check }, result.proposal,
            [["text", "Claim"], ["evidence", "Evidence"], ["example", "Example"], ["check", "Check"]]);
          comparison.replaceChildren(difference.node);
          if (difference.changed) {
            generated = true;
            submit.textContent = revision ? "Create revision candidate" : "Apply improvements";
            status.textContent = revision
              ? "Review the changed fields. Apply creates a revision candidate and leaves the active record unchanged."
              : "Review the changed fields. Apply keeps the record as a candidate. Cancel leaves its content unchanged.";
          } else {
            resetProposal();
            status.textContent = "No changes proposed. Update the context and generate again, or cancel without changing the candidate.";
          }
        }
      } else {
        const result = await projectApi(`records/${record.id}/assistance/apply`, { body: { token } });
        complete = true;
        cancel.hidden = true;
        revisionCandidate = revision ? result.record.id : null;
        submit.textContent = revision ? "Review revision candidate" : "Close";
        status.textContent = revision
          ? `Revision candidate #${result.record.id} was created for record #${record.id}. The original remains active until the revision is independently verified.`
          : "The improvements were saved. The record remains a candidate; no check ran. Verify the updated claim independently.";
        if (options.reload) { options.reload(); } else { render(); }
        refreshChrome();
      }
    } catch (error) {
      if (error.recover === "regenerate") {
        resetProposal();
        comparison.replaceChildren();
        status.textContent = `${error.message} Select Generate again. Your context and request choice are preserved.`;
      } else {
        status.textContent = error.message;
      }
    } finally {
      busy = false;
      cancel.disabled = false;
      submit.disabled = false;
    }
  };
  document.body.append(dialog);
  dialog.showModal();
  context.input.focus();
}

function candidateCard(record) {
  const card = h("article", { class: "card" });
  const results = h("div", { class: "results" });
  const example = textField("Example", record.proposed_example, {
    multiline: true,
    rows: 2,
    placeholder: record.kind === "rule" ? "A rule needs one concrete input and its expected result." : "Optional",
  });
  const proof = textField("Proof: what you checked", "", { multiline: true, rows: 2 });
  const picker = domainPicker(domains(record));
  const exampleValue = () => example.input.value.trim();
  const needExample = (message) => {
    if (record.kind !== "rule" || exampleValue()) return;
    example.input.focus();
    throw new Error(message);
  };

  const finish = (message) => {
    say(message);
    refreshChrome();
    render();
  };

  const buttons = [];
  const run = record.proposed_check ? h("button", {
    type: "button",
    class: "primary",
    onclick: (event) => act(event.currentTarget, async () => {
      needExample("A rule needs an example before its check can verify it.");
      const result = await runCheck(record.id, "proposed", exampleValue(), record.record_version);
      if (!result) return;
      results.replaceChildren(checkResult(result));
      if (result.verified) {
        refreshChrome();
        results.append(h("div", { class: "actions" },
          h("button", { type: "button", class: "primary", onclick: () => render() }, "Next candidate")));
        for (const b of buttons) b.disabled = true;
      }
    }),
  }, "Run suggested check") : null;
  const accept = h("button", {
    type: "button",
    class: record.proposed_check ? "" : "primary",
    onclick: (event) => act(event.currentTarget, async () => {
      if (!proof.input.value.trim()) {
        proof.input.focus();
        throw new Error("Write your proof first: what you checked.");
      }
      needExample("A rule needs an example.");
      await projectApi(`records/${record.id}/verify`, {
        body: { proof: proof.input.value, example: exampleValue() || null, expect: "candidate", record_version: record.record_version },
      });
      finish(`Record ${record.id} is active.`);
    }),
  }, "Accept with this proof");
  const domainCell = h("span", {}, domainTags(record));
  const saveDomains = h("button", {
    type: "button",
    onclick: (event) => act(event.currentTarget, async () => {
      const changed = await projectApi(`records/${record.id}/scope`, {
        body: { scopes: picker.values(), expect: "candidate", record_version: record.record_version },
      });
      say(`Domains saved: ${domains(changed).join(", ")}. The candidate and verification form were reloaded.`);
      render();
    }),
  }, "Save the domains");
  const domainEditor = h("details", { class: "domain-editor" },
    h("summary", {}, "Change the domains"),
    picker.node,
    h("div", { class: "actions" }, saveDomains));
  const reject = h("button", {
    type: "button",
    class: "danger",
    onclick: (event) => act(event.currentTarget, async () => {
      await projectApi(`records/${record.id}/forget`, { body: { expect: "candidate", record_version: record.record_version } });
      finish(`Record ${record.id} is rejected. Restore it from Review History if you change your mind.`);
    }),
  }, "Reject");
  const skip = h("button", {
    type: "button",
    class: "quiet",
    onclick: () => { state.skipped.add(record.id); render(); },
  }, "Skip");
  const archive = h("button", { type: "button", onclick: event => act(event.currentTarget, async () => {
    await projectApi(`records/${record.id}/forget`, { body: { expect: "candidate", record_version: record.record_version } });
    finish(`Record ${record.id} was archived in Review History. The rejection decision was recorded.`);
  }) }, "Archive");
  buttons.push(accept, saveDomains, reject, archive, skip);
  if (run) buttons.push(run);

  const proposal = h("div", {});
  proposal.append(reviewControls(record, proposal));
  const checkOption = run ? h("div", { class: "card inset option" },
    h("h3", {}, "Run the suggested check"),
    h("p", { class: "muted" }, "If the command exits with code 0, the record becomes active."),
    h("code", { class: "command" }, shellLine(record.proposed_check)),
    h("div", { class: "actions" }, run)) : null;
  const proofOption = h("div", { class: "card inset option" },
    h("h3", {}, run ? "Or accept with your proof" : "Accept with your proof"),
    h("p", { class: "muted" }, "You checked the claim yourself. The record becomes active with your proof."),
    proof.label,
    h("div", { class: "actions" }, accept));
  card.append(
    h("div", { class: "card-head" },
      h("span", { class: "tags" }, tag(`#${record.id}`), tag(record.kind), tag("candidate", "candidate")),
      h("span", { class: "muted", title: record.task ? `Task ${record.task}` : null },
        record.task ? `Task ${record.task.slice(0, 8)} · ` : "",
        `Revision ${String(record.revision).slice(0, 12)}`)),
    record.revision_of ? h("p", { class: "callout" }, "Revision candidate for ", recordReference(record.revision_of), ". The source stays active until this candidate is independently verified.") : null,
    h("p", { class: "claim" }, record.text),
    facts([
      ["Evidence", record.evidence],
      ["Domains", h("div", { class: "domain-cell" }, domainCell, domainEditor)],
    ]),
    proposal,
    h("div", { class: "decision" },
      h("h3", {}, "Your decision"),
      h("div", { class: "card-body" }, example.label,
        h("p", { class: "muted" }, record.proposed_example
          ? "The agent proposed this example. Review uses it when you accept the record or run its check."
          : "Review uses this example when you accept the record or run its check.")),
      h("div", { class: run ? "grid2" : "" }, checkOption, proofOption),
      results,
      h("div", { class: "actions" }, reject, archive, skip),
      actionHelp([
        ...(run ? [["Run the check", "The command runs in the repository. If it exits with code 0, the record becomes active, and the store keeps the check."]] : []),
        ["Accept", "The record becomes active with your proof. No command runs."],
        ["Reject", "Record a rejection and move the candidate to History. It stays out of retrieval."],
        ["Archive", "Move the candidate to History and record a rejection. Restore it later for independent review."],
        ["Skip", "The candidate stays in the queue. It shows again when you reload the page."],
      ])),
  );
  return card;
}

// Record table.

function recordStatusLabel(status) {
  return { active: "Active", candidate: "Candidate", forgotten: "Archived", superseded: "Superseded" }[status] || status;
}

function recordVisibilityMatches(record, visibility) {
  if (visibility === "all") { return true; }
  return visibility === "current" ? ["active", "candidate"].includes(record.status) : ["forgotten", "superseded"].includes(record.status);
}

function recordReference(id) {
  return h("button", { type: "button", class: "quiet record-reference", onclick: () => {
    state.recordVisibility = "all";
    state.filters = { status: "", kind: "", domain: "", q: "" };
    state.openRecord = id;
    location.hash = `#/${state.digest}/records`;
    render();
  } }, `Record #${id}`);
}

async function recordsView() {
  const catalog = await loadCatalog();
  const section = h("section", {}, h("h1", {}, "Records"));
  const table = h("div", {});
  const visibilityButtons = new Map();
  const statusSelect = h("select", {});
  const updateStatusOptions = () => {
    const statuses = STATUSES.filter(status => recordVisibilityMatches({ status }, state.recordVisibility));
    if (!statuses.includes(state.filters.status)) { state.filters.status = ""; }
    statusSelect.replaceChildren(h("option", { value: "" }, "All statuses"), ...statuses.map(status => h("option", { value: status }, recordStatusLabel(status))));
    statusSelect.value = state.filters.status;
  };
  updateStatusOptions();
  statusSelect.addEventListener("change", () => { state.filters.status = statusSelect.value; loadTable(); });
  const views = h("div", { class: "record-views", role: "group", "aria-label": "Record views" });
  for (const [visibility, label] of [["current", "Current"], ["history", "History"], ["all", "All records"]]) {
    const button = h("button", { type: "button", "aria-pressed": state.recordVisibility === visibility ? "true" : "false", onclick: () => {
      state.recordVisibility = visibility;
      state.filters.status = "";
      state.openRecord = null;
      updateStatusOptions();
      loadTable();
    } }, label);
    visibilityButtons.set(visibility, { button, label });
    views.append(button);
  }
  const select = (label, key, options) => {
    const node = h("select", {}, h("option", { value: "" }, "All"), options.map(([value, text]) => h("option", { value }, text)));
    node.value = state.filters[key];
    node.addEventListener("change", () => { state.filters[key] = node.value; loadTable(); });
    return h("label", {}, h("span", {}, label), node);
  };
  const search = h("input", { type: "search", placeholder: "Claim, evidence, proof, or example" });
  search.value = state.filters.q;
  let timer;
  search.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { state.filters.q = search.value.trim(); loadTable(); }, 250);
  });
  const domainOptions = [...catalog.domains.map((d) => d.id), "project", "unknown"].map((id) => [id, domainName(id)]);
  section.append(views, h("p", { class: "muted" }, "Current contains active records and candidates. History contains archived and superseded records."),
    h("div", { class: "filters" }, h("label", {}, h("span", {}, "Status"), statusSelect),
      select("Kind", "kind", catalog.kinds.map((kind) => [kind, kind])), select("Domain", "domain", domainOptions),
      h("label", {}, h("span", {}, "Search"), search)),
    h("p", { class: "muted" }, "View counts follow the search, kind, and domain filters."), table);

  let loadNumber = 0;
  async function loadTable() {
    updateStatusOptions();
    const load = ++loadNumber;
    const params = new URLSearchParams({ visibility: "all" });
    for (const [key, value] of Object.entries(state.filters)) {
      if (key !== "status" && value) { params.set(key, value); }
    }
    let records;
    try {
      records = await projectApi(`records?${params}`);
    } catch (error) {
      if (load === loadNumber) { table.replaceChildren(h("div", { class: "callout" }, h("p", {}, error.message))); }
      return;
    }
    if (load !== loadNumber) { return; }
    for (const [visibility, { button, label }] of visibilityButtons) {
      button.textContent = `${label} (${records.filter(record => recordVisibilityMatches(record, visibility)).length})`;
      button.setAttribute("aria-pressed", state.recordVisibility === visibility ? "true" : "false");
    }
    const shown = records.filter(record => recordVisibilityMatches(record, state.recordVisibility)
      && (!state.filters.status || record.status === state.filters.status));
    table.replaceChildren(recordTable(shown, loadTable));
  }
  await loadTable();
  return section;
}

function automatedCheckLabel(record) {
  if (record.saved_check) { return "Previously passed"; }
  return record.proposed_check ? "Suggested check" : "No check";
}

function recordTable(records, reload) {
  if (!records.length) { return empty("No record matches the filters."); }
  const body = h("tbody", {});
  for (const record of records) {
    const isOpen = state.openRecord === record.id;
    const toggle = () => {
      state.openRecord = isOpen ? null : record.id;
      reload();
    };
    const expand = h("button", {
      type: "button", class: "quiet record-expand", "aria-expanded": isOpen ? "true" : "false",
      "aria-controls": `record-detail-${record.id}`, "aria-label": `${isOpen ? "Hide" : "Show"} details for record ${record.id}`,
      onclick: (event) => { event.stopPropagation(); toggle(); },
    }, isOpen ? "Hide details" : "Show details");
    const row = h("tr", { class: isOpen ? "selectable open" : "selectable" },
      h("td", { class: "n", "data-label": "ID" }, `#${record.id}`),
      h("td", { "data-label": "Status" }, h("span", { class: "tags" }, tag(recordStatusLabel(record.status), record.status), record.pinned ? tag("pinned", "pinned") : null)),
      h("td", { "data-label": "Kind" }, record.kind),
      h("td", { "data-label": "Domains" }, domainTags(record)),
      h("td", { "data-label": "Claim" }, h("p", { class: "record-claim" }, record.text), expand),
      h("td", { "data-label": "Automated check" }, automatedCheckLabel(record)));
    row.addEventListener("click", toggle);
    body.append(row);
    if (isOpen) {
      body.append(h("tr", { class: "detail", id: `record-detail-${record.id}` }, h("td", { colspan: "6" }, recordDetail(record, reload))));
    }
  }
  return h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", {}, `${counted(records.length, "record", "records")}. Show details to read the full claim and its verification evidence.`),
    h("thead", {}, h("tr", {}, ["ID", "Status", "Kind", "Domains", "Claim", "Automated check"].map((t) => h("th", { scope: "col" }, t)))), body));
}

function verificationEvidence(record) {
  return h("section", { class: "card-body" }, h("h3", {}, "Verification evidence"), facts([
    ["Recorded proof", record.proof || "No verification proof is recorded."],
    ["Verified example", record.example || "No verified example is recorded."],
    ["Automated check", automatedCheckLabel(record)],
    record.saved_check ? ["Successful check", h("div", {}, commandList(record.saved_check),
      h("p", { class: "muted" }, record.saved_check_revision
        ? `The successful check was recorded at revision ${record.saved_check_revision}.` : "The successful check has no recorded revision."),
      h("p", { class: "muted" }, "This records an earlier success. Run Recheck for a current result."))] : null,
  ]));
}

async function deleteRecordDialog(record, reload) {
  const digest = state.digest;
  const endpoint = `projects/${digest}/records/${record.id}`;
  const preview = await api(`${endpoint}/delete-preview`, { body: { record_version: record.record_version } });
  const dialog = h("dialog", { class: "delete-record-dialog", "aria-labelledby": "delete-record-title" });
  const phrase = textField(`Type ${preview.confirmation_text} to confirm`, "");
  phrase.input.autocomplete = "off";
  const error = h("p", { role: "alert" });
  let busy = false;
  let failed = false;
  const close = () => { if (!busy) { dialog.close(); dialog.remove(); } };
  const cancel = h("button", { type: "button", onclick: close }, "Cancel");
  const remove = h("button", { type: "button", class: "danger", disabled: true, onclick: async () => {
    if (busy || failed || !preview.allowed || phrase.input.value !== preview.confirmation_text) { return; }
    busy = true;
    remove.disabled = true;
    cancel.disabled = true;
    phrase.input.disabled = true;
    try {
      await api(`${endpoint}/delete`, { body: {
        record_version: preview.record_version,
        confirmation: preview.confirmation,
        confirmation_text: phrase.input.value,
      } });
      busy = false;
      close();
      if (state.digest === digest) {
        state.openRecord = null;
        say(`Record ${preview.memory} was permanently deleted.`);
        refreshChrome();
        await reload();
      }
    } catch (failure) {
      failed = true;
      error.textContent = `${failure.message} Close this dialog and refresh the records before trying again.`;
    } finally {
      busy = false;
      cancel.disabled = false;
    }
  } }, "Delete permanently");
  phrase.input.addEventListener("input", () => {
    remove.disabled = busy || failed || !preview.allowed || phrase.input.value !== preview.confirmation_text;
  });
  dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
  dialog.append(h("div", { class: "dialog-body" },
    h("h2", { id: "delete-record-title" }, `Permanently delete record #${preview.memory}?`),
    h("blockquote", { class: "delete-record-claim" }, preview.text),
    h("p", {}, "This action cannot be undone. It deletes this record and the associated data listed below."),
    h("ul", { class: "delete-record-effects" }, preview.effects.map(effect => h("li", {}, effect))),
    !preview.allowed ? h("p", { class: "callout" }, `Deletion is blocked by records: ${preview.blockers.map(id => `#${id}`).join(", ")}.`) : phrase.label,
    error, h("div", { class: "actions" }, cancel, preview.allowed ? remove : null)));
  document.body.append(dialog);
  dialog.showModal();
  cancel.focus();
}

async function deleteTaskDialog(task, reload, trigger) {
  const digest = state.digest;
  const endpoint = `projects/${digest}/tasks`;
  const preview = await api(`${endpoint}/delete-preview`, { body: { task: task.id } });
  const dialog = h("dialog", {
    class: "delete-task-dialog", "aria-labelledby": "delete-task-title", "aria-describedby": "delete-task-message",
  });
  const body = h("div", { class: "dialog-body" },
    h("h2", { id: "delete-task-title" }, preview.allowed ? "Delete task permanently?" : "Task deletion blocked"),
    h("p", { class: "muted" }, preview.title || task.summary?.title || task.first_query || "Untitled task"));
  const close = () => dialog.close();
  dialog.addEventListener("close", () => {
    dialog.remove();
    trigger?.focus();
  });
  if (!preview.allowed) {
    body.append(h("p", { id: "delete-task-message" }, "This task is no longer dismissed. Dismiss it before permanent deletion."));
    dialog.append(body, h("div", { class: "task-delete-footer" },
      h("div", { class: "actions" }, h("button", { type: "button", autofocus: true, onclick: close }, "Close"))));
    document.body.append(dialog);
    dialog.showModal();
    return;
  }
  const phrase = textField(`Type ${preview.confirmation_text} to confirm`, "");
  phrase.input.autocomplete = "off";
  phrase.input.spellcheck = false;
  const error = h("p", { role: "alert" });
  let busy = false;
  let failed = false;
  const cancel = h("button", { type: "button", autofocus: true, onclick: close }, "Cancel");
  const remove = h("button", { type: "button", class: "danger", disabled: true, onclick: async () => {
    if (busy || failed || phrase.input.value !== preview.confirmation_text) { return; }
    busy = true;
    remove.disabled = true;
    cancel.disabled = true;
    phrase.input.disabled = true;
    try {
      await api(`${endpoint}/delete`, { body: {
        task: task.id,
        effects_version: preview.effects_version,
        confirmation: preview.confirmation,
        confirmation_text: phrase.input.value,
      } });
      busy = false;
      close();
      if (state.digest === digest) {
        state.openTask = null;
        say(`Task ${preview.task} was permanently deleted.`);
        refreshChrome();
        await reload();
      }
    } catch (failure) {
      failed = true;
      error.textContent = `${failure.message} Close this dialog and refresh the tasks before trying again.`;
    } finally {
      busy = false;
      cancel.disabled = false;
    }
  } }, "Delete permanently");
  phrase.input.addEventListener("input", () => {
    remove.disabled = busy || failed || phrase.input.value !== preview.confirmation_text;
  });
  dialog.addEventListener("cancel", event => { if (busy) { event.preventDefault(); } });
  const counts = Object.entries(preview.owned_counts).filter(([, count]) => count > 0);
  body.append(h("p", { id: "delete-task-message" }, "This deletes the task and its stored history. You cannot undo this action."),
    preview.preserved_records.length ? h("div", { class: "task-delete-records" },
      h("h3", {}, "Memory records to keep"),
      h("p", {}, "Each record loses its task link."),
      h("div", { class: "tags" }, preview.preserved_records.map(id => tag(`#${id}`)))) : null,
    h("details", { class: "task-delete-effects" }, h("summary", {}, "Deletion details"),
      h("ul", {}, preview.effects.map(effect => h("li", {}, effect))),
      counts.length ? facts(counts.map(([name, count]) => [name.replaceAll("_", " "), String(count)])) : null),
    phrase.label);
  dialog.append(body, h("div", { class: "task-delete-footer" }, error,
    h("div", { class: "actions" }, cancel, remove)));
  document.body.append(dialog);
  dialog.showModal();
}

function recordDetail(record, reload) {
  const box = h("div", { class: "card" });
  const results = h("div", {});
  const changed = (message) => { say(message); refreshChrome(); reload(); };
  const post = (operation, body = {}) => projectApi(`records/${record.id}/${operation}`, { body: { record_version: record.record_version, ...body } });
  const actions = h("div", { class: "actions" });
  const forms = h("div", { class: "grid2" });
  const example = textField("Verified example", record.example || record.proposed_example, { multiline: true, rows: 2 });

  if (record.status === "candidate" || record.status === "active") {
    const proof = textField("Proof: what you checked", "", { multiline: true, rows: 2 });
    const replaces = textField(record.revision_of ? "Source record replaced after verification" : "Replaces active record ID (optional)", record.revision_of || "", { type: "text", inputmode: "numeric" });
    replaces.input.readOnly = Boolean(record.revision_of);
    forms.append(h("div", { class: "card" },
      h("h3", {}, record.status === "active" ? "Verify again" : "Verify"),
      proof.label, example.label, replaces.label,
      h("div", { class: "actions" }, h("button", {
        type: "button",
        class: "primary",
        onclick: (event) => act(event.currentTarget, async () => {
          const old = replaces.input.value.trim();
          if (old && !/^[1-9][0-9]*$/.test(old)) throw new Error("Give the ID of the record to replace as a number.");
          await post("verify", {
            proof: proof.input.value,
            example: example.input.value.trim() || null,
            replaces: old ? Number(old) : null,
            expect: record.status,
          });
          changed(`Record ${record.id} is verified.`);
        }),
      }, "Verify"))));
  }
  const picker = domainPicker(domains(record));
  forms.append(h("div", { class: "card" }, h("h3", {}, "Domains"), picker.node,
    h("div", { class: "actions" }, h("button", {
      type: "button",
      onclick: (event) => act(event.currentTarget, async () => {
        await post("scope", { scopes: picker.values() });
        changed(`The domains of record ${record.id} changed.`);
      }),
    }, "Save the domains"))));

  const button = (label, cls, work) => h("button", {
    type: "button", class: cls, onclick: (event) => act(event.currentTarget, work),
  }, label);
  actions.append(record.pinned
    ? button("Unpin", "", async () => { await post("unpin"); changed(`Record ${record.id} is not pinned.`); })
    : button("Pin", "", async () => { await post("pin"); changed(`Record ${record.id} is pinned.`); }));
  if (record.status === "active" || record.status === "candidate") {
    actions.append(button("Archive", "", async () => {
      await post("forget", { expect: record.status });
      changed(`Record ${record.id} was archived. Find it in History to restore it.`);
    }));
  }
  if (["forgotten", "superseded"].includes(record.status)) {
    actions.append(button(record.status === "superseded" ? "Restore as candidate" : "Restore", "", async () => {
      const restored = await post("restore");
      state.recordVisibility = "current";
      state.filters.status = "";
      state.openRecord = restored.id;
      changed(`Record ${record.id} was restored as ${recordStatusLabel(restored.status).toLowerCase()}.`);
    }));
  }
  if (record.status === "active" && record.saved_check) {
    actions.append(button("Recheck", "warn", async () => {
      const result = await runCheck(record.id, "saved", null, record.record_version);
      if (result) results.replaceChildren(checkResult(result));
    }));
  }
  if (["candidate", "active"].includes(record.status) && record.proposed_check) {
    actions.append(button("Run suggested check", "primary", async () => {
      const suppliedExample = example.input.value.trim();
      if (record.kind === "rule" && !suppliedExample) {
        example.input.focus();
        throw new Error("A rule needs an example before its suggested check can verify it.");
      }
      const result = await runCheck(record.id, "proposed", suppliedExample, record.record_version);
      if (result) {
        results.replaceChildren(checkResult(result));
        if (result.verified) {
          refreshChrome();
          results.append(h("button", { type: "button", onclick: reload }, "Reload verification evidence"));
        }
      }
    }));
  }
  if (record.status === "active") {
    actions.append(button("Propose revision", "", () => recordAssistanceDialog(record, () => false, { revision: true, reload })));
  }

  box.append(
    h("div", { class: "card-head" }, h("h3", {}, `Record #${record.id}`),
      h("span", { class: "tags" }, tag(recordStatusLabel(record.status), record.status), tag(record.kind), record.pinned ? tag("pinned", "pinned") : null)),
    facts([
      ["Claim", record.text],
      ["Evidence", record.evidence],
      ["Proposed example", optional(record.proposed_example)],
      ["Domains", domainTags(record)],
      ["Domain IDs", h("code", {}, domains(record).join(", "))],
      ["Task", record.task || "No linked task"],
      ["Submission revision", h("code", {}, record.revision)],
      ["Deliveries", `${counted(record.deliveries, "lookup", "lookups")} delivered this record`],
      record.revision_of ? ["Revision of", h("span", {}, recordReference(record.revision_of), ". Verification replaces that source only if its captured version is still active.")] : null,
      record.previous ? ["Status before archive", recordStatusLabel(record.previous)] : null,
      record.replaced_by ? ["Replaced by", recordReference(record.replaced_by)] : null,
      ["Suggested check", commandList(record.proposed_check)],
    ]),
    verificationEvidence(record),
    recordReviewHistory(record),
    actions,
    actionHelp([
      ...(record.proposed_check && ["candidate", "active"].includes(record.status)
        ? [["Run suggested check", "A passing check activates a candidate. An active record keeps its proof and saves the successful command."]] : []),
      ...(record.saved_check && record.status === "active"
        ? [["Recheck", "Run the saved command and report its result without changing verification."]] : []),
    ]),
    results,
    forms,
    ["forgotten", "superseded"].includes(record.status) ? h("details", { class: "permanent-removal" },
      h("summary", {}, "Permanent removal"),
      h("p", {}, "Permanent deletion cannot be undone. Review the record and its deletion effects before confirming."),
      button("Delete permanently…", "danger", () => deleteRecordDialog(record, reload))) : null,
  );
  return box;
}

// Alias proposals.

async function aliasesView() {
  const [proposals, catalog] = await Promise.all([projectApi("aliases"), loadCatalog()]);
  const section = h("section", {}, h("h1", {}, "Alias proposals"),
    h("p", { class: "muted" }, `An accepted alias goes into the catalog ${catalog.catalog}. Commit the catalog to share it with the other worktrees. A proposal changes no retrieval until you accept it.`));
  const outcome = h("div", {});
  section.append(outcome);
  if (!proposals.length) {
    section.append(empty("No alias proposals wait."));
    return section;
  }
  const boxes = proposals.map((p) => h("input", { type: "checkbox", value: String(p.id), "aria-label": `Select proposal ${p.id}` }));
  const all = h("input", { type: "checkbox", "aria-label": "Select all proposals" });
  all.addEventListener("change", () => { for (const b of boxes) b.checked = all.checked; });
  const decide = (accept) => (event) => act(event.currentTarget, async () => {
    const ids = boxes.filter((b) => b.checked).map((b) => Number(b.value));
    if (!ids.length) throw new Error("Select one or more proposals.");
    const results = await projectApi("aliases/decide", { body: { ids, accept } });
    const failed = results.filter((r) => r.error);
    say(`${results.length - failed.length} ${accept ? "accepted" : "rejected"}, ${failed.length} refused.`, failed.length > 0);
    state.catalog = null;
    await refreshChrome();
    const fresh = await aliasesView();
    fresh.querySelector("div").replaceChildren(h("ul", { class: "result plain-list" },
      results.map((r) => h("li", {}, r.error ? `Proposal ${r.id}: ${r.error}` : `Proposal ${r.id}, "${r.alias}" for ${r.domain}: ${r.status}`))));
    $("#view").replaceChildren(fresh);
  });
  section.append(
    h("div", { class: "actions" },
      h("button", { type: "button", class: "primary", onclick: decide(true) }, "Accept the selected"),
      h("button", { type: "button", class: "danger", onclick: decide(false) }, "Reject the selected")),
    h("div", { class: "table-wrap" }, h("table", { class: "stack" },
      h("thead", {}, h("tr", {}, h("th", { scope: "col" }, all), ["ID", "Domain", "Phrase", "Task"].map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, proposals.map((p, i) => h("tr", {},
        h("td", { "data-label": "Select" }, boxes[i]),
        h("td", { class: "n", "data-label": "ID" }, p.id),
        h("td", { "data-label": "Domain" }, domainName(p.domain)),
        h("td", { "data-label": "Phrase" }, h("code", {}, p.alias)),
        h("td", { "data-label": "Task" }, p.task)))))));
  return section;
}

// Tasks and their verdicts.

function verdictTag(verdict) {
  if (!verdict) return tag("no verdict");
  return verdict.success ? tag("pass", "active") : tag("fail", "forgotten");
}

async function tasksView() {
  const section = h("section", {}, h("h1", {}, "Tasks"),
    h("p", { class: "muted" }, "Current contains tasks that are not dismissed. History contains dismissed tasks and preserves their verdicts."));
  const list = h("div", {});
  const views = h("div", { class: "record-views", role: "group", "aria-label": "Task views" });
  const show = h("select", {}, h("option", { value: "needs" }, "Needs a verdict"), h("option", { value: "all" }, "All tasks in this view"));
  show.value = state.taskFilter;
  show.addEventListener("change", () => { state.taskFilter = show.value; load(); });
  section.append(views, h("div", { class: "filters" }, h("label", {}, h("span", {}, "Show"), show)), list);
  let loadNumber = 0;
  async function load() {
    const request = ++loadNumber;
    const tasks = await projectApi("tasks?visibility=all");
    if (request !== loadNumber) { return; }
    views.replaceChildren(...[["current", false], ["history", true]].map(([view, dismissed]) =>
      h("button", { type: "button", "aria-pressed": String(state.taskVisibility === view), onclick: () => {
        state.taskVisibility = view;
        state.openTask = null;
        load();
      } }, `${dismissed ? "History" : "Current"} (${tasks.filter(task => Boolean(task.dismissed) === dismissed).length})`)));
    const selected = tasks.filter(task => Boolean(task.dismissed) === (state.taskVisibility === "history"));
    const shown = state.taskFilter === "all" ? selected : selected.filter(task => !task.verdict || Boolean(pendingProposal(task)));
    list.replaceChildren(shown.length ? taskTable(shown, load) : empty("No tasks match this view and verdict filter. Select All tasks in this view to see the others."));
  }
  await load();
  return section;
}

// A proposal of an agent that waits for your decision, or null.
function pendingProposal(task) {
  const proposal = task.proposed_verdict;
  return proposal && proposal.status === "pending" ? proposal : null;
}

function verdictName(verdict) {
  return verdict.success ? "pass" : "fail";
}

// A dismissed task needs no verdict. A pending proposal waits for your decision.
function needsVerdict(task) {
  return !task.dismissed && (!task.verdict || Boolean(pendingProposal(task)));
}

function taskTable(tasks, reload) {
  if (!tasks.length) {
    return empty(state.taskFilter === "all"
      ? "No task yet. The prompt hook starts a task for each agent session."
      : "No task needs a verdict. Select All tasks to see the others.");
  }
  const body = h("tbody", {});
  for (const task of tasks) {
    const isOpen = state.openTask === task.id;
    const row = h("tr", {
      class: isOpen ? "selectable open" : "selectable",
      tabindex: "0",
      "aria-expanded": isOpen ? "true" : "false",
    },
    h("td", { "data-label": "Task" }, h("code", { title: task.id }, task.id.slice(0, 8))),
    h("td", { "data-label": "Domains" }, h("span", { class: "tags" }, task.scopes.map((id) => tag(domainName(id))))),
    h("td", { "data-label": "Summary" }, task.summary
      ? h("div", {}, h("strong", {}, task.summary.title), h("p", { class: "muted" }, task.summary.current_state))
      : task.first_query || "No summary yet."),
    h("td", { class: "n", "data-label": "Lookups" }, task.lookups),
    h("td", { class: "n", "data-label": "Delivered" }, task.delivered.length),
    h("td", { "data-label": "Verdict" }, h("span", { class: "tags" },
      task.verdict || !pendingProposal(task) ? verdictTag(task.verdict) : null,
      pendingProposal(task) ? tag(`${verdictName(task.proposed_verdict)} proposed`, "candidate") : null,
      pendingProposal(task)?.stale ? tag("stale", "candidate") : null,
      task.chat_only ? tag("chat only") : null,
      task.dismissed ? tag("dismissed") : null)));
    const toggle = () => {
      state.openTask = isOpen ? null : task.id;
      reload();
    };
    row.addEventListener("click", toggle);
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); toggle(); }
    });
    body.append(row);
    if (isOpen) body.append(h("tr", { class: "detail" }, h("td", { colspan: "6" }, taskDetail(task, reload))));
  }
  return h("div", { class: "table-wrap" }, h("table", { class: "stack" },
    h("caption", {}, `${counted(tasks.length, "task", "tasks")}. The latest lookup comes first. Select a row to record its verdict.`),
    h("thead", {}, h("tr", {}, ["Task", "Domains", "Summary", "Lookups", "Delivered", "Verdict"].map((t) => h("th", { scope: "col" }, t)))),
    body));
}

function taskDetail(task, reload) {
  const stale = pendingProposal(task)?.stale;
  const verdict = verdictForm(task, reload);
  return h("div", { class: "card" },
    h("div", { class: "card-head" }, h("h3", {}, task.summary?.title || "Task"),
      h("div", { class: "actions" }, verdictTag(task.verdict),
        h("button", { type: "button", onclick: () => updateSummaryDialog(task, reload) }, "Update summary"))),
    taskSummary(task),
    taskMilestones(task),
    facts([
      ["ID", h("code", {}, task.id)],
      ["Kind", task.kind],
      ["Domains", h("span", { class: "tags" }, task.scopes.map((id) => tag(domainName(id))))],
      task.scope_source === "recall" ? ["Domain source", "An agent recall named the domains."] : null,
      ["First query", optional(task.first_query)],
      ["Delivered records", task.delivered.length ? task.delivered.map((id) => `#${id}`).join(", ") : "None"],
      task.verdict ? ["Verdict evidence", h("p", {}, task.verdict.evidence)] : null,
      task.chat_only ? ["Chat only", "This session changed and committed no files, so it is dismissed by default. Restore it if it needs a verdict."] : null,
    ]),
    stale ? verdict : null,
    proposedVerdict(task),
    verdictHistory(task),
    stale ? null : judgeAction(task, reload),
    stale ? null : verdict,
    task.dismissed ? h("details", { class: "permanent-removal" }, h("summary", {}, "Permanent removal"),
      h("p", {}, "Check whether you can permanently delete this task and its stored history."),
      h("button", { type: "button", onclick: event => {
        const trigger = event.currentTarget;
        return act(trigger, () => deleteTaskDialog(task, reload, trigger));
      } }, "Review deletion…")) : null);
}

function summaryItems(items) {
  return items.length ? h("ul", { class: "summary-list" }, items.map((item) => h("li", {}, item))) : "None recorded.";
}

function taskSummary(task) {
  const summary = task.summary;
  if (!summary) {
    return h("p", { class: "muted" }, "No summary yet. An agent can save the goal, current state, decisions, changes, validation, and remaining work.");
  }
  return h("section", { class: "task-summary" },
    h("div", { class: "card-head" }, h("h4", {}, "Current summary"),
      summary.revision === undefined ? null : tag(`revision ${summary.revision}`)),
    facts([
      ["Goal", summary.goal],
      ["Current state", summary.current_state],
      ["Decisions", summaryItems(summary.decisions)],
      ["Changes", summaryItems(summary.changes)],
      ["Validation", summaryItems(summary.validation)],
      ["Remaining work", summaryItems(summary.remaining)],
      ["Covered turn", summary.covered_turn ? h("code", {}, summary.covered_turn) : "Not recorded."],
    ]),
    h("p", { class: "muted" }, "This summary supports the next iteration. It does not verify a memory or train the recall policy."));
}

function updateSummaryDialog(task, reload) {
  const context = textField("Additional context (optional)", "", { multiline: true, rows: 4 });
  context.input.maxLength = 8000;
  const reassess = h("select", {},
    h("option", { value: "summary" }, "Update summary only"),
    h("option", { value: "reassess", disabled: Boolean(task.verdict || task.proposed_verdict?.snapshot_unavailable) }, "Update summary and reassess"));
  const status = h("p", { role: "status", "aria-live": "polite" });
  const comparison = h("div", { class: "proposal-comparison" });
  const cancel = h("button", { type: "button", class: "quiet" }, "Cancel");
  const submit = h("button", { type: "button", class: "primary" }, "Generate proposal");
  const dialog = h("dialog", { class: "summary-dialog", "aria-labelledby": "summary-dialog-title" },
    h("div", { class: "dialog-body" }, h("h2", { id: "summary-dialog-title" }, "Update task summary"),
      h("p", {}, "Codex proposes a summary from the available task evidence and your context. Nothing is saved until you apply the proposal."),
      context.label, h("label", {}, h("span", {}, "After applying the summary"), reassess),
      task.verdict ? h("p", { class: "muted" }, "This task already has a final verdict. You can update its summary only.") : null,
      task.proposed_verdict?.snapshot_unavailable ? h("p", { class: "muted" }, "Restore the assessment worktree before requesting reassessment.") : null,
      comparison, status, h("div", { class: "actions" }, cancel, submit)));
  let busy = false;
  let token = null;
  let generated = false;
  let applied = false;
  const resetProposal = () => {
    token = null;
    generated = false;
    context.input.disabled = false;
    reassess.disabled = false;
    submit.textContent = "Generate again";
  };
  dialog.addEventListener("cancel", (event) => { if (busy) { event.preventDefault(); } });
  dialog.addEventListener("close", () => dialog.remove());
  cancel.onclick = () => dialog.close();
  submit.onclick = async () => {
    if (applied) { dialog.close(); return; }
    busy = true;
    cancel.disabled = true;
    submit.disabled = true;
    status.textContent = generated ? "Applying the summary…" : "Preparing the summary proposal…";
    try {
      if (!generated) {
        if (!token) {
          const preview = await projectApi("tasks/summary/preview", { body: {
            task: task.id, additional_context: context.input.value, reassess: reassess.value === "reassess",
          } });
          const effect = `Your Codex provider receives ${preview.prompt_chars} characters of task evidence and context. `
            + "This can include sensitive data. Codex runs read-only in an empty temporary folder. "
            + (preview.reassess ? "After you apply the summary, a second Codex run proposes a verdict. You must decide that verdict separately." : "The generated summary waits for your review and Apply.");
          if (!(await confirmCheck({ ...preview, cwd: "A new empty temporary folder" }, effect))) {
            status.textContent = "Generation was cancelled. Nothing was saved.";
            return;
          }
          token = preview.token;
          context.input.disabled = true;
          reassess.disabled = true;
        }
        status.textContent = "Codex is generating a proposal. This can take a few minutes.";
        const result = await projectApi("tasks/summary/generate", { body: { task: task.id, token } });
        const difference = proposalComparison(result.current_summary, { ...result.proposal, covered_turn: result.covered_turn },
          [["title", "Title"], ["goal", "Goal"], ["current_state", "Current state"], ["decisions", "Decisions"],
            ["changes", "Changes"], ["validation", "Validation"], ["remaining", "Remaining work"], ["covered_turn", "Covered turn"]]);
        comparison.replaceChildren(difference.node);
        if (difference.changed) {
          generated = true;
          submit.textContent = result.reassess ? "Apply and reassess" : "Apply summary";
          status.textContent = "Review the changed fields. Apply saves the proposal; Cancel leaves the summary unchanged.";
        } else {
          resetProposal();
          status.textContent = result.reassess
            ? pendingProposal(task) && !task.proposed_verdict.stale
              ? "No changes proposed. The existing pending verdict is unchanged. Cancel to review it in the task."
              : "No changes proposed. Cancel and use the task assessment action to request a verdict."
            : "No changes proposed. Update the context and generate again, or cancel without changing the summary.";
        }
      } else {
        const result = await projectApi("tasks/summary/apply", { body: { task: task.id, token } });
        applied = true;
        cancel.hidden = true;
        submit.textContent = "Close";
        status.textContent = result.reassessment_error
          ? `The summary was saved, but reassessment failed: ${result.reassessment_error}. Close this dialog to retry assessment from the task.`
          : reassess.value === "reassess" ? "The summary was saved. Review the pending verdict proposal in the task." : "The summary was saved.";
        reload();
        refreshChrome();
      }
    } catch (error) {
      if (error.recover === "regenerate") {
        resetProposal();
        comparison.replaceChildren();
        status.textContent = `${error.message} Select Generate again. Your context and request choice are preserved.`;
      } else {
        status.textContent = error.message;
      }
    } finally {
      busy = false;
      cancel.disabled = false;
      submit.disabled = false;
    }
  };
  document.body.append(dialog);
  dialog.showModal();
  context.input.focus();
}

function taskMilestones(task) {
  if (!task.milestones?.length) {
    return null;
  }
  return h("section", { class: "task-milestones" },
    h("h4", {}, "Milestone assessments"),
    h("p", { class: "muted" }, "These assessments record progress. They do not train the recall policy."),
    h("ol", {}, task.milestones.map((milestone) => h("li", {},
      h("div", { class: "card-head" }, h("strong", {}, milestone.title), tag(milestone.status, milestone.status === "passed" ? "active" : "candidate")),
      h("p", {}, milestone.evidence),
      h("small", { class: "muted" }, `Summary revision ${milestone.summary_revision} · Snapshot `,
        h("code", { title: milestone.code_snapshot }, milestone.code_snapshot.slice(0, 12)))))));
}

function verdictHistory(task) {
  if (!task.verdict_history?.length) {
    return null;
  }
  return h("details", {},
    h("summary", {}, `Decision history (${task.verdict_history.length})`),
    h("ol", {}, task.verdict_history.map((assessment) => h("li", {},
      h("p", {}, tag(assessment.status), ` Proposed ${verdictName(assessment)}`),
      facts([
        ["Assessment evidence", assessment.evidence],
        assessment.decision_evidence ? ["Decision evidence", assessment.decision_evidence] : null,
        ["Scope", assessment.code_snapshot
          ? h("span", {}, `Summary revision ${assessment.summary_revision} · Turn revision ${assessment.turn_revision} · Snapshot `,
            h("code", { title: assessment.code_snapshot }, assessment.code_snapshot.slice(0, 12)))
          : "This older assessment has no recorded snapshot."],
      ])))));
}

// One set of verdict buttons. A pending proposal gets a decision. Without it, you
// record the verdict yourself.
function verdictForm(task, reload) {
  const proposal = pendingProposal(task);
  const short = task.id.slice(0, 8);
  const evidence = textField(
    proposal ? "Your evidence: what you checked. Confirm uses the evidence of the agent if you write none." : "Evidence: what you checked",
    !proposal && task.verdict ? task.verdict.evidence : "", { multiline: true, rows: 2 });
  evidence.input.id = `verdict-evidence-${task.id}`;
  const needEvidence = () => {
    if (evidence.input.value.trim()) return;
    evidence.input.focus();
    throw new Error("Write your evidence first: what you checked.");
  };
  const record = (verdict) => (event) => act(event.currentTarget, async () => {
    needEvidence();
    await projectApi("tasks/outcome", { body: { task: task.id, verdict, evidence: evidence.input.value } });
    say(`Task ${short} has the verdict ${verdict}.`);
    reload();
  });
  const decide = (decision) => (event) => act(event.currentTarget, async () => {
    if (decision === "change") needEvidence();
    await projectApi("tasks/verdict-decision", { body: { task: task.id, decision, evidence: evidence.input.value } });
    if (proposal?.stale && decision === "reject") {
      say("Proposal rejected. Use the verdict form to record your decision.");
      refreshChrome();
      await reload();
      document.getElementById(evidence.input.id)?.focus();
      return;
    }
    say(`You chose ${decision} for the proposed verdict of task ${short}.`);
    refreshChrome();
    reload();
  });
  const dismiss = h("button", {
    type: "button",
    class: "quiet",
    onclick: (event) => act(event.currentTarget, async () => {
      await projectApi("tasks/dismiss", { body: { task: task.id, dismissed: !task.dismissed } });
      if (task.dismissed) { state.taskVisibility = "current"; state.taskFilter = "all"; }
      say(task.dismissed ? `Task ${short} shows again.` : `Task ${short} needs no verdict. Its data stays.`);
      reload();
    }),
  }, task.dismissed ? "Restore" : "Dismiss: no verdict needed");
  const dismissHelp = [task.dismissed ? "Restore" : "Dismiss", task.dismissed
    ? "Return the task to Current without changing its verdict."
    : "No verdict is needed, for example for a chat or a session with many topics. Memory learns nothing from it, and its data stays."];

  if (proposal?.stale) {
    const unavailable = proposal.snapshot_unavailable;
    const reassess = unavailable ? null : judgeAction(task, reload);
    return h("div", { class: "verdict-recovery" },
      h("h3", {}, unavailable ? "Assessment worktree unavailable" : "The proposed verdict is out of date"),
      h("p", {}, unavailable
        ? "MemConstruct cannot open the worktree used for the assessment."
        : "The task changed after the assessment."),
      unavailable && !task.verdict ? h("p", {}, "Restore the worktree and refresh this page to reassess the task.") : null,
      h("p", {}, "To use your own evidence, reject the proposal and enter your verdict."),
      h("div", { class: "actions" },
        reassess,
        h("button", { type: "button", class: reassess ? null : "primary", onclick: decide("reject") }, "Reject and enter verdict"),
        h("span", { class: "spacer" }), dismiss));
  }

  let buttons;
  let help;
  if (proposal) {
    const proposed = verdictName(proposal);
    const opposite = proposal.success ? "fail" : "pass";
    buttons = [
      h("button", { type: "button", class: "primary", onclick: decide("confirm") }, `Confirm ${proposed}`),
      h("button", { type: "button", onclick: decide("change") }, `Change to ${opposite}`),
      h("button", { type: "button", onclick: decide("reject") }, "Reject the proposal"),
    ];
    help = [
      ["Confirm", `Record ${proposed}, the verdict of the agent.`],
      ["Change", `Record ${opposite}. This needs your evidence.`],
      ["Reject", "Record no verdict. Memory learns nothing from this proposal. You can then record your own verdict."],
    ];
  } else {
    buttons = [
      h("button", { type: "button", class: "primary", onclick: record("pass") }, task.verdict ? "Change to pass" : "Pass"),
      h("button", { type: "button", onclick: record("fail") }, task.verdict ? "Change to fail" : "Fail"),
    ];
    help = [
      ["Pass", "The task reached its goal. Memory keeps the choices that it made in this task."],
      ["Fail", "The task did not reach its goal. Memory tries other choices in similar tasks."],
    ];
  }
  return h("div", { class: "verdict-form" },
    h("div", {},
      h("h3", {}, proposal ? "Your decision" : "Your verdict"),
      h("p", { class: "muted" }, "A verdict trains the recall policy. It credits the lookups of the task before the verdict. Record it when the task is complete.")),
    evidence.label,
    h("div", { class: "actions" }, buttons, h("span", { class: "spacer" }), dismiss),
    actionHelp([...help, dismissHelp]));
}

// A short, plain description of each action, next to its buttons.
function actionHelp(rows) {
  return h("dl", { class: "facts action-help" }, rows.map(([name, text]) => [h("dt", {}, name), h("dd", {}, text)]));
}

// Codex judges a task on request. Its verdict waits as a proposal for your decision.
function judgeAction(task, reload) {
  const proposal = pendingProposal(task);
  if (task.verdict || (proposal && !proposal.stale)) {
    return null;
  }
  const snapshotUnavailable = Boolean(task.proposed_verdict?.snapshot_unavailable);
  const request = (event) => act(event.currentTarget, async () => {
    const preview = await projectApi(`tasks/judge?task=${encodeURIComponent(task.id)}`);
    const effect = `Codex reads ${preview.prompt_chars} characters of this task: its summary, first query, commits, and transcript. `
      + "Your Codex provider receives that text, and the transcript can hold sensitive data. "
      + "Codex runs read-only in an empty temporary folder. Its verdict becomes a pending proposal and trains nothing until you decide.";
    if (!(await confirmCheck({ ...preview, cwd: "A new empty temporary folder" }, effect))) {
      say("Codex did not run.");
      return;
    }
    say("Codex judges the task. This can take a few minutes.");
    await projectApi("tasks/judge", { body: { task: task.id, confirmation: preview.confirmation } });
    say(`Codex proposed a verdict for task ${task.id.slice(0, 8)}. Review it below.`);
    refreshChrome();
    reload();
  });
  if (proposal?.stale) {
    return h("button", { type: "button", class: "primary", onclick: request }, "Reassess with Codex");
  }
  return h("div", { class: "actions" },
    h("button", { type: "button", disabled: snapshotUnavailable, onclick: request }, "Request a proposed verdict from Codex"),
    h("p", { class: "muted" }, snapshotUnavailable
      ? "Restore the assessment worktree and refresh this page to request a new assessment."
      : "Codex reads this task and proposes pass or fail. You decide."));
}

// A verdict that an agent proposed counts only after the user confirms or changes it.
function proposedVerdict(task) {
  const proposal = task.proposed_verdict;
  if (!proposal) return null;
  const pending = proposal.status === "pending";
  return h("div", { class: pending && !proposal.stale ? "card inset current" : "card inset" },
    h("div", { class: "card-head" }, h("h3", {}, "Proposed by an agent"),
      h("span", { class: "tags" }, verdictTag(proposal), tag(proposal.status, pending ? "candidate" : ""),
        pending && proposal.stale ? tag("stale", "candidate") : null)),
    facts([
      ["Assessment scope", proposal.code_snapshot
        ? h("span", {}, `Summary revision ${proposal.summary_revision} · Turn revision ${proposal.turn_revision} · Snapshot `,
          h("code", { title: proposal.code_snapshot }, proposal.code_snapshot.slice(0, 12)))
        : "This older proposal has no recorded revision or code snapshot."],
      !pending ? ["Historical snapshot", "This recorded decision applies to the saved assessment. MemConstruct does not check its current freshness."] : null,
      ["Evidence", h("p", {}, proposal.evidence)],
      ["Check", proposal.check
        ? h("div", { class: "check" }, h("code", { class: "command" }, shellLine(proposal.check)),
          pending && !proposal.stale ? h("p", { class: "muted" }, "Run this command yourself before you confirm.") : null)
        : optional(null)],
    ]));
}

// Metrics.

// Add the counts of an object, such as the counts for each source.
function sum(counts) {
  return Object.values(counts).reduce((total, n) => total + n, 0);
}

// Write a count with the singular or plural form of its noun.
function counted(n, one, many) {
  return `${n} ${n === 1 ? one : many}`;
}

function stat(label, big, note) {
  return h("div", { class: "stat", role: "listitem" },
    h("span", { class: "label" }, label), h("span", { class: "big" }, big), note ? h("span", { class: "note" }, note) : null);
}

function smallTable(title, rows) {
  return h("div", {}, h("h3", {}, title), h("div", { class: "table-wrap" }, h("table", {},
    h("tbody", {}, rows.length
      ? rows.map(([key, value]) => h("tr", {}, h("td", {}, key), h("td", { class: "n" }, value)))
      : h("tr", {}, h("td", { class: "muted" }, "None"))))));
}

async function metricsView() {
  const data = await projectApi("metrics");
  const r = data.report;
  const tasks = r.tasks, retrieval = r.retrieval, records = r.records, outcomes = r.outcomes, reminders = r.reminders;
  // A lookup of an earlier store has no in-scope count. Show the note only then.
  const uncounted = retrieval.hook_lookups_counted < retrieval.hook_lookups
    ? ` ${retrieval.hook_lookups_counted} of ${retrieval.hook_lookups} lookups have an in-scope count.` : "";
  const section = h("section", {}, h("h1", {}, "Metrics"),
    h("p", { class: "muted" }, "These numbers come from this store only: the same data as memc report and memc stats."));
  section.append(h("div", { class: "stats", role: "list" },
    stat("Tasks", tasks.total, `${tasks.from_hook} from the prompt hook, ${tasks.prompts} prompts`),
    stat("Tasks with a verdict", `${outcomes.judged} of ${tasks.total}`, `${ratio(outcomes.judged, tasks.total)} of the tasks`),
    stat("Lookups that delivered a record", `${retrieval.hook_lookups_with_records} of ${retrieval.hook_lookups}`, `${ratio(retrieval.hook_lookups_with_records, retrieval.hook_lookups)} of the hook lookups`),
    stat("Missed lookups", `${retrieval.hook_misses} of ${retrieval.hook_lookups_with_in_scope_records}`, `Hook lookups that had a record in scope and delivered none. A lookup without a domain has each active record in scope.${uncounted}`),
    stat("Agent searches", retrieval.agent_searches, `${counted(retrieval.tasks_with_repeat_searches, "task", "tasks")} searched more than once`),
    stat("Tasks without a domain", tasks.no_domain, `${counted(tasks.no_domain_with_issue_key, "names", "name")} an issue key. ${counted(tasks.domains_from_recall, "other task", "other tasks")} took domains from an agent recall.`),
    stat("Issue requests followed", `${tasks.issue_requests_followed} of ${tasks.issue_requests_sent}`, "Tasks that started from an issue key without a domain, and then made an agent search"),
    stat("Worked tasks with an issue key", tasks.worked_with_issue_key, `${tasks.worked_with_issue_key_no_domain} of them have no domain. Dismissed tasks do not count.`),
    stat("Provisional labels confirmed", sum(tasks.provisional_confirmed), `${sum(tasks.provisional_replaced)} replaced. The changed files of the task confirm an agent recall label when they share a domain family.`),
    stat("Prompt labels that disagreed", tasks.prompt_label_disagreed, "Tasks whose changed files name no domain family of the first prompt"),
    stat("Records without a domain", records.without_domain, "Candidate and active records with the scope unknown"),
    stat("Submit reminders", `${reminders.with_submission} of ${reminders.sent}`, "Reminded tasks that then submitted a record"),
    stat("Review acceptance rate", percent(records.acceptance_rate), `${records.accepted} accepted, ${records.rejected} rejected`),
    stat("Saved checks", records.active_with_check, "Active records with a check for recheck"),
    stat("Outcomes", `${outcomes.passed} pass · ${outcomes.failed} fail`, "Verdicts from the Tasks page or memc outcome"),
    stat("Agent verdicts you agreed with", percent(r.verdict_proposals.agreement_rate),
      `${r.verdict_proposals.confirmed} confirmed, ${r.verdict_proposals.changed} changed, ${r.verdict_proposals.rejected} rejected, ${r.verdict_proposals.pending} pending`),
    stat("Records that no lookup delivered", retrieval.active_records_never_delivered, "Active records")));
  if (!outcomes.judged) {
    section.append(h("div", { class: "callout calm" },
      h("p", {}, "No task has a verdict yet. Pass rates need verdicts. Record one on the ", h("a", { href: `#/${state.digest}/tasks` }, "Tasks"), " page, or with this command:"),
      h("code", {}, "memc outcome TASK pass 'What you checked.'")));
  }
  section.append(h("div", { class: "grid2" },
    smallTable("Records by status", Object.entries(records.by_status)),
    smallTable("Tasks by domain", Object.entries(tasks.by_domain).map(([id, n]) => [id === "unknown" ? "unknown (no domain matched)" : domainName(id), n])),
    smallTable("Tasks by domain source", Object.entries(tasks.by_scope_source)),
    smallTable("Provisional labels by source", Object.keys(tasks.provisional_confirmed).map((source) =>
      [source, `${tasks.provisional_confirmed[source]} confirmed, ${tasks.provisional_replaced[source]} replaced`])),
    smallTable("Alias proposals", Object.entries(r.aliases))));

  const used = data.stats.filter((s) => s.tasks > 0).sort((a, b) => b.tasks - a.tasks || a.id - b.id);
  section.append(h("h2", {}, "Pass rate of the tasks that received each record"));
  section.append(h("div", { class: "callout" },
    h("strong", {}, "These pass rates are associations, not causes."),
    h("p", {}, "A record goes to the tasks of its domains, and those tasks differ in difficulty. A high or low rate does not show that the record caused the verdict. A low rate can point to an old or out-of-scope record. Inspect it before you act.")));
  section.append(used.length
    ? h("div", { class: "table-wrap" }, h("table", { class: "stack" },
      h("caption", {}, "Only judged tasks count for the pass rate. A search after the verdict does not count."),
      h("thead", {}, h("tr", {}, ["ID", "Status", "Kind", "Claim", "Tasks", "Passed", "Failed", "No verdict", "Pass rate"].map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, used.map((s) => h("tr", {},
        h("td", { class: "n", "data-label": "ID" }, `#${s.id}`),
        h("td", { "data-label": "Status" }, tag(s.status, s.status)),
        h("td", { "data-label": "Kind" }, s.kind),
        h("td", { "data-label": "Claim" }, s.text),
        h("td", { class: "n", "data-label": "Tasks" }, s.tasks),
        h("td", { class: "n", "data-label": "Passed" }, s.passed),
        h("td", { class: "n", "data-label": "Failed" }, s.failed),
        h("td", { class: "n", "data-label": "No verdict" }, s.unjudged),
        h("td", { class: "n", "data-label": "Pass rate" }, percent(s.pass_rate)))))))
    : empty("No lookup delivered a record yet."));

  section.append(h("h2", {}, "Benchmark results"));
  section.append(h("div", { class: "card" },
    h("p", {}, "The benchmarks and the evaluations are in memory-harness. This page does not copy their data."),
    data.benchmark_report
      ? h("p", {}, h("a", { href: "benchmark-report", target: "_blank", rel: "noopener noreferrer" }, "Open the benchmark report"))
      : h("p", { class: "muted" }, "To link the report here, run ", h("code", {}, "make final-report"),
        " in memory-harness. Then start the UI again with ", h("code", {}, "memc ui --benchmark-report PATH"),
        ", where PATH is the file runs/report/index.html."),
    h("p", {}, h("a", { href: HARNESS, target: "_blank", rel: "noopener noreferrer" }, "memory-harness on GitHub"))));
  return section;
}

const RENDERERS = {
  projects: async () => projectsView(),
  review: reviewView,
  records: recordsView,
  aliases: aliasesView,
  tasks: tasksView,
  metrics: metricsView,
};

// The theme follows the system setting until the user selects one.

function currentTheme() {
  try {
    return localStorage.getItem("memc-theme") || "auto";
  } catch (error) {
    return document.documentElement.dataset.theme || "auto";
  }
}

function applyTheme(theme) {
  if (theme === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem("memc-theme", theme);
  } catch (error) {
    // The theme then lasts until the page closes.
  }
  $("#theme-button").textContent = `Theme: ${theme}`;
}

document.addEventListener("DOMContentLoaded", () => {
  applyTheme(currentTheme());
  $("#theme-button").addEventListener("click", () => {
    const next = THEMES[(THEMES.indexOf(currentTheme()) + 1) % THEMES.length];
    applyTheme(next);
  });
  $("#project-select").addEventListener("change", (event) => {
    const digest = event.target.value;
    if (!digest) {
      location.hash = "#/projects";
      return;
    }
    const view = state.view === "projects" ? "review" : state.view;
    state.filters = { status: "", kind: "", domain: "", q: "" };
    state.recordVisibility = "current";
    state.taskVisibility = "current";
    state.reviewVisibility = "current";
    location.hash = `#/${digest}/${view}`;
  });
  window.addEventListener("hashchange", render);
  render();
});
