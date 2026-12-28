"""Exercise the live updates and the project switcher of app.js without a browser."""

import shutil
import subprocess
import unittest
from pathlib import Path

DIGEST = "a" * 64

HARNESS = r"""
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const timers = [];
const doc = {addEventListener(){}, activeElement: null, visibilityState: "visible", title: "",
  selection: {isCollapsed: true}, getSelection(){ return this.selection; }, dialog: null,
  querySelector(selector){ return selector === "dialog[open]" ? this.dialog : found[selector] ?? null; }};
// $ answers from this table. A selector that is not in it finds nothing.
const found = {};
const context = vm.createContext({document: doc, URLSearchParams, location: {hash: "#/DIGEST/records"},
  setTimeout: (fn, ms) => timers.push(ms), clearTimeout(){}, window: {history: {replaceState(){}}}});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);

// A small node: tag, attributes, children, and the methods that the live code calls.
function node(tag, props = {}, ...children) {
  const n = {tagName: tag.toUpperCase(), attrs: props.attrs || {}, children, classes: new Set(props.classes || []),
    isConnected: true, open: false, inert: false, focused: false, ...props};
  n.getAttribute = (key) => n.attrs[key] ?? null;
  n.matches = (selector) => (n.matchSelectors || []).includes(selector);
  n.closest = (selector) => (n.ancestors || {})[selector] ?? null;
  n.contains = (other) => n === other || n.children.some((child) => child.contains?.(other));
  n.querySelectorAll = (t) => n.children.flatMap((child) => [child, ...child.querySelectorAll(t)])
    .filter((child) => child.tagName === t.toUpperCase());
  n.querySelector = (selector) => /^[a-z0-9]+$/.test(selector) ? n.querySelectorAll(selector)[0] ?? null : null;
  n.replaceChildren = (...nodes) => { n.children = nodes; n.replaced = (n.replaced || 0) + 1; };
  n.setAttribute = (key, value) => { n.attrs[key] = value; };
  n.removeAttribute = (key) => { delete n.attrs[key]; };
  n.focus = () => { n.focused = true; doc.activeElement = n; };
  n.classList = {toggle(name, on){ if (on) n.classes.add(name); else n.classes.delete(name); }};
  return n;
}
context.node = node;

const view = node("main");
const live = node("span");
found["#view"] = view;
found[".live"] = live;
context.found = found;
vm.runInContext(`h = (tag, attrs = {}, ...children) => ({tag, attrs, value: attrs.value, children: children.flat()});`, context);
function project(digest, changed, extra = {}) {
  return {digest, name: digest.slice(0, 4), root: "/r/" + digest, problem: null, available: true, changed,
    records: {candidate: 0, active: 1}, pending_aliases: 0, pending_verdicts: 0, ...extra};
}
const run = (code) => vm.runInContext(code, context);
// Node exits with status 0 when its event loop empties, also while a promise still waits.
// The test passes only after every assertion ran.
process.exitCode = 1;
(async () => { ASSERTIONS })().then(() => { process.exitCode = 0; },
  (error) => { console.error(error); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class LiveUpdateFrontendTests(unittest.TestCase):
    def run_frontend(self, assertions: str) -> None:
        source = (
            Path(__file__).parents[1] / "src/mem_construct/ui/interface/static/app.js"
        )
        script = HARNESS.replace("DIGEST", DIGEST).replace("ASSERTIONS", assertions)
        result = subprocess.run(
            ["node", "-e", script, str(source)],
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_project_page_follows_only_its_own_project(self) -> None:
        self.run_frontend(
            r"""
context.shown = project("DIGEST", 10);
context.other = project("b".repeat(64), 10);
run(`state.digest = "DIGEST"; state.view = "records";`);
const before = run("liveSignature([shown, other])");
context.other.changed = 99;
assert.equal(run("liveSignature([shown, other])"), before);
context.shown.records = {candidate: 1, active: 1};
assert.notEqual(run("liveSignature([shown, other])"), before);
run(`state.view = "projects";`);
const all = run("liveSignature([shown, other])");
context.other.name = "renamed";
assert.notEqual(run("liveSignature([shown, other])"), all);
""".replace("DIGEST", DIGEST)
        )

    def test_session_help_does_not_block_the_live_connection(self) -> None:
        self.run_frontend(
            r"""
const help = node("details", {open:true, matchSelectors:[".sessions-help"]});
context.summary = node("summary", {parentElement:help});
context.summary.ancestors = {summary:context.summary};
context.item = project("DIGEST",10);
run('state.view="projects";markTouched({type:"click", target:summary})');
const before=run("liveSignature([item])");
assert.equal(run("projectSessions([item]).tag"),"details");
context.item.linked_sessions=true;
assert.notEqual(run("liveSignature([item])"),before);
assert.equal(run("canRepaint()"),true);
assert.equal(run("projectSessions([item]).tag"),"a");
"""
        )

    def test_touched_controls_and_opened_sections_hold_the_page(self) -> None:
        self.run_frontend(
            r"""
const field = node("textarea");
const search = node("input", {ancestors: {".filters": node("search")}});
const row = node("input", {matchSelectors: [run("SELECTION_BOX")]});
const section = node("details");
const summary = node("summary", {parentElement: section});
summary.ancestors = {"summary": summary};
context.events = {field, search, row, summary};
run(`markTouched({type: "input", target: events.search});
markTouched({type: "change", target: events.row});`);
assert.equal(run("holdsInput()"), false, "filters and row selections are not touched input");
run(`markTouched({type: "input", target: events.field});`);
assert.equal(run("holdsInput()"), true);
field.isConnected = false;
assert.equal(run("holdsInput()"), false, "a control that a repaint removed holds nothing");
run(`markTouched({type: "click", target: events.summary});`);
assert.equal(run("holdsInput()"), false, "a closed section holds nothing");
section.open = true;
assert.equal(run("holdsInput()"), true, "an opened section holds the page");
"""
        )

    def test_each_guard_blocks_a_repaint(self) -> None:
        self.run_frontend(
            r"""
const SELECTED = `#view :is(.spinner, ${run("SELECTED_ROWS")})`;
assert.equal(run("canRepaint()"), true);
// A radio button holds no text, so the focus on a date range does not stop the updates.
const EDITED = "input:not([type=radio]), textarea, select, [contenteditable]";
const field = node("input", {matchSelectors: [EDITED],
  ancestors: {"#view": view}});
doc.activeElement = field;
assert.equal(run("canRepaint()"), false, "focus in a field");
doc.activeElement = null;
run("state.actions = 1");
assert.equal(run("canRepaint()"), false, "an action runs");
run("state.actions = 0");
found["#view tr.detail:not([hidden])"] = node("tr");
assert.equal(run("canRepaint()"), false, "a detail row is open");
run('state.view = "tasks"');
assert.equal(run("canRepaint()"), true, "an untouched task can receive a new draft");
run("state.touched.add({isConnected:true})");
assert.equal(run("canRepaint()"), false, "an edited task keeps its inputs");
run('state.touched.clear(); state.view = "records"');
delete found["#view tr.detail:not([hidden])"];
found[SELECTED] = node("input");
assert.equal(run("canRepaint()"), false, "rows are selected, or a spinner shows");
delete found[SELECTED];
run('state.view = "aliases"');
found["#view .domain-bar:not([hidden])"] = node("div");
assert.equal(run("canRepaint()"), false, "an open priority preview keeps its selection");
delete found["#view .domain-bar:not([hidden])"];
run('state.view = "records"');
doc.selection = {isCollapsed: false};
assert.equal(run("canRepaint()"), false, "the user selected text");
doc.selection = {isCollapsed: true};
doc.dialog = node("dialog");
assert.equal(run("canRepaint()"), false, "a dialog is open");
doc.dialog = null;
view.inert = true;
assert.equal(run("canRepaint()"), false, "a navigation renders");
view.inert = false;
assert.equal(run("canRepaint()"), true);
"""
        )

    def test_a_task_link_shows_the_open_task_at_the_top(self) -> None:
        self.run_frontend(
            r"""
context.projects = [project("DIGEST", 5)];
let scrolled = null;
const row = node("tr", {scrollIntoView: (options) => { scrolled = options.block; }});
const details = node("button", {ancestors: {tr: row}});
// The browser ignores a focus call in an inert page.
details.focus = () => { details.focused = !view.inert; };
const content = node("section", {}, node("h1"));
const find = content.querySelector;
content.querySelector = (selector) => selector.startsWith("button[aria-controls") ? details : find(selector);
context.content = content;
context.location.hash = "#/DIGEST/tasks?task=t1";
run(`state.digest = "DIGEST"; state.judge = "Codex"; state.preferences = {};
loadProjects = async () => { state.projects = projects; };
updateChrome = () => {};
saveWorkspace = () => {};
RENDERERS.tasks = async () => content;`);
await run('render("h1")');
assert.equal(details.focused, true);
assert.equal(scrolled, "start");
""".replace("DIGEST", DIGEST)
        )

    def test_a_live_render_paints_only_when_the_page_allows_it(self) -> None:
        self.run_frontend(
            r"""
context.projects = [project("DIGEST", 5)];
const shownHooks = () => "shown page";
run(`state.digest = "DIGEST"; state.view = "records"; state.judge = "Codex";
loadProjects = async () => { state.projects = projects; };
updateChrome = () => {};
state.repaintMemoryTabs = shownHooks;`.replace("shownHooks", "(" + shownHooks + ")"));
const keep = run("state.repaintMemoryTabs");
const count = run("state.renderCount");

// The user starts to type while the renderer loads: the page and its hooks stay.
context.content = node("section", {}, node("h1"));
run(`RENDERERS.records = async () => {
  state.repaintMemoryTabs = () => "new page";
  state.touched.add(node("input"));
  return content;
};`);
await run("render(undefined, true)");
assert.equal(view.replaced, undefined, "no paint");
assert.equal(run("state.repaintMemoryTabs"), keep, "the shown page keeps its hooks");
assert.equal(run("state.renderCount"), count, "a live render takes no render number");

// A records table that could not load keeps the shown table and marks the Live label.
run(`state.touched.clear();
RENDERERS.records = async () => { const c = node("section");
  c.querySelector = (s) => s === ".load-error" ? {textContent: "The store is busy."} : null; return c; };`);
await run("render(undefined, true)");
assert.equal(view.replaced, undefined);
assert.equal(run("state.liveError"), "The store is busy.");

// The filters change while the renderer loads: no paint.
run(`RENDERERS.records = async () => { state.filters.q = "typed"; const c = node("section");
  c.querySelector = () => null; return c; };`);
await run("render(undefined, true)");
assert.equal(view.replaced, undefined);

// The user closes the reasons of a domain change while the renderer loads: no paint.
run(`state.filters.q = ""; openReasons.add("DIGEST/1");
RENDERERS.records = async () => { openReasons.delete("DIGEST/1"); const c = node("section");
  c.querySelector = () => null; return c; };`);
await run("render(undefined, true)");
assert.equal(view.replaced, undefined);

// A clean page paints, clears the touched set, and records the signature.
run(`RENDERERS.records = async () => { const c = node("section", {}, node("h1"));
  c.querySelector = () => null; return c; };`);
await run("render(undefined, true)");
assert.equal(view.replaced, 1);
assert.equal(run("state.painted"), run("liveSignature(state.projects)"));
assert.equal(run("state.liveError"), null);
assert.equal(run("state.renderCount"), count);

// A navigation takes a new render number.
await run("render()");
assert.equal(run("state.renderCount"), count + 1);
""".replace("DIGEST", DIGEST)
        )

    def test_overlapping_refreshes_keep_the_hooks_of_the_shown_page(self) -> None:
        self.run_frontend(
            r"""
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve)); };
context.served = [project("DIGEST", 5)];
context.replies = [];
run(`state.digest = "DIGEST"; state.view = "records"; state.judge = "Codex";
loadProjects = async () => { state.projects = served; };
api = async () => served.map((p) => ({...p}));
projectApi = async () => ({agent: "Claude"});
updateChrome = () => {};
let pages = 0;
RENDERERS.records = async () => {
  const page = node("section", {}, node("h1"));
  page.number = ++pages;
  state.repaintMemoryTabs = () => page.number;
  await new Promise((resolve) => replies.push(resolve));
  return page;
};`);
const shownHook = () => assert.equal(run("state.repaintMemoryTabs()"), view.children[0].number);

// The agent changes, and a store changes while that refresh loads. The newest reply arrives first.
const judge = run("refreshJudge()");
await settle();
const poll = run("pollProjects()");
await settle();
while (context.replies.length) { context.replies.pop()(); await settle(); }
await Promise.all([judge, poll]);
shownHook();
assert.equal(view.replaced, 1, "the first refresh already shows the change");

// A failed refresh does not stop the next one.
run(`const working = render; render = async () => { render = working; throw new Error("Broken."); };`);
await assert.rejects(run("renderLive(() => true)"));
const next = run("renderLive(() => true)");
await settle();
context.replies.pop()();
await next;
assert.equal(view.replaced, 2);
shownHook();

// A refresh that waited does not start while a navigation loads its page.
view.inert = true;
await run("renderLive()");
assert.equal(context.replies.length, 0);
""".replace("DIGEST", DIGEST)
        )

    def test_a_poll_repaints_only_after_a_change(self) -> None:
        self.run_frontend(
            r"""
const renders = [];
context.served = [project("DIGEST", 5)];
context.fail = false;
context.renders = renders;
run(`state.digest = "DIGEST"; state.view = "records";
api = async () => { if (fail) throw new Error("offline"); return served.map((p) => ({...p})); };
updateChrome = () => {};
render = async (focus, live) => { renders.push(live); state.painted = liveSignature(state.projects); };
state.painted = liveSignature(served);`);
await run("pollProjects()");
assert.deepEqual(renders, [], "an unchanged project does not repaint");
assert.equal(timers.at(-1), 3000, "the next poll waits 3 s after this one");
context.served[0].changed = 6;
await run("pollProjects()");
assert.deepEqual(renders, [true], "a change repaints quietly");
context.fail = true;
await run("pollProjects()");
assert.ok(live.classes.has("off"));
assert.match(live.title, /offline/);
assert.equal(timers.length, 3, "a failed poll still schedules the next one");
context.fail = false;
await run("pollProjects()");
assert.ok(!live.classes.has("off"));
""".replace("DIGEST", DIGEST)
        )

    def test_the_switcher_lists_the_projects_and_searches_them(self) -> None:
        self.run_frontend(
            r"""
const list = node("div"), name = node("span"), search = node("input", {value: ""}), links = node("nav");
Object.assign(found, {"#project-list": list, "#project-name": name, "#project-search": search, "#project-links": links});
context.list = Array.from({length: 7}, (_, i) => project(String(i).repeat(64), 100 - i));
run(`state.projects = list; state.view = "records";`);
const rows = () => links.children.filter((row) => row.tag === "a");
const hrefs = () => rows().map((row) => row.attrs.href.split("/")[1]);
const text = (row) => JSON.stringify(row.children);
run("paintProjectSwitcher(state.projects[6]); paintProjectRows(state.projects[6])");
assert.deepEqual(hrefs(), ["overview", ...context.list.map((p) => p.digest)],
  "All projects, then each project by its last change");
assert.equal(links.children.length, 8, "the list scrolls, so it has no button for more projects");
assert.equal(name.textContent, context.list[6].name, "the button names the shown project");
assert.equal(rows()[7].attrs["aria-current"], "page");
assert.equal(rows()[1].attrs.href, "#/" + context.list[0].digest + "/memories", "a row keeps the page");
// A row shows the folder and the last change of its project.
assert.match(text(rows()[1]), /\/r\/0000/);
// A page update names the project on the button and builds no row.
links.children = [];
run("paintProjectSwitcher(state.projects[0])");
assert.equal(name.textContent, context.list[0].name);
assert.deepEqual(links.children, [], "no repaint while the user picks a project");
// A project with work names how much waits. The shown project has its counts on the page.
context.list[1].records = {candidate: 2, active: 1}; context.list[1].open_reviews = 1;
run("paintProjectRows(state.projects[0])");
assert.match(text(rows()[2]), /3 waiting/);
assert.doesNotMatch(text(rows()[1]), /waiting/);
run("paintProjectRows(state.projects[1])");
assert.doesNotMatch(text(rows()[2]), /waiting/);
// A search reads all projects, by name or by folder, and offers no other row.
search.value = " /R/66 ";
run("paintProjectRows(state.projects[0])");
assert.deepEqual(hrefs(), [context.list[6].digest]);
search.value = "nothing";
run("paintProjectRows(state.projects[0])");
assert.match(text(links.children[0]), /No project matches/);
search.value = "";
// A hidden project shows only for a search, or while its pages show.
run("state.projects=list.slice(0,2); state.workspace.display={[list[1].digest]:{hidden:true}}; paintProjectRows(list[0])");
assert.deepEqual(hrefs(),["overview",context.list[0].digest]);
search.value = "1111";
run("paintProjectRows(list[0])");
assert.deepEqual(hrefs(),[context.list[1].digest]);
search.value = "";
run("paintProjectRows(list[1])");
assert.deepEqual(hrefs(),["overview",context.list[0].digest,context.list[1].digest]);
// On the page of all projects, that row is the current one.
run(`state.view = "projects"; paintProjectSwitcher(null); paintProjectRows(null)`);
assert.equal(name.textContent, "All projects");
assert.equal(rows()[0].attrs["aria-current"], "page");
"""
        )

    def test_a_live_paint_keeps_the_focus_only_on_a_stable_control(self) -> None:
        self.run_frontend(
            r"""
const old = [node("button", {attrs: {"aria-controls": "record-detail-4"}}),
  node("button", {attrs: {"aria-controls": "record-detail-4"}}), node("button")];
view.children = old;
old[1].focus();
const place = run("focusedPlace($('#view'))");
assert.deepEqual({...place}, {tag: "BUTTON", key: "record-detail-4", index: 1});
const fresh = [node("button", {attrs: {"aria-controls": "record-detail-4"}}),
  node("button", {attrs: {"aria-controls": "record-detail-4"}})];
context.content = node("section", {}, node("h1"), ...fresh);
context.place = place;
run("refocus(content, place)");
assert.ok(fresh[1].focused && !fresh[0].focused, "the same control of the same row");

// A control without a stable key, such as Reject, does not move the focus to another record.
old[2].focus();
const unkeyed = run("focusedPlace($('#view'))");
const heading = node("h1");
context.content = node("section", {}, heading, node("button"));
context.place = unkeyed;
run("refocus(content, place)");
assert.ok(heading.focused);
assert.equal(heading.tabIndex, -1);
"""
        )


if __name__ == "__main__":
    unittest.main()
