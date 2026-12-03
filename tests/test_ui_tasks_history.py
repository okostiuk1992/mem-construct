"""Test task and candidate history without changing a live store."""

import shutil
import unittest

import test_ui_records_history


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class TasksHistoryFrontendTests(unittest.TestCase):
    run_frontend = test_ui_records_history.RecordsHistoryFrontendTests.run_frontend

    def test_task_views_show_pending_current_and_dismissed_tasks(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({});
projectApi=async()=>[
  {id:"pending",dismissed:false},
  {id:"judged",dismissed:false,verdict:{success:true}},
  {id:"history",dismissed:true,verdict:{success:true}},
  {id:"chat",dismissed:true}
];
taskTable=rows=>{globalThis.rows=rows;return h("div");};
`,context);
const view=await vm.runInContext("tasksView()",context);
assert.deepEqual(Array.from(context.rows,r=>r.id),["pending"]);
const current=nodes(view).find(n=>n.tag==="button"&&n.textContent==="Current (2)");
current.attrs.onclick();
assert.deepEqual(Array.from(context.rows,r=>r.id),["pending","judged"]);
const dismissed=nodes(view).find(n=>n.tag==="button"&&n.textContent==="Dismissed (2)");
dismissed.attrs.onclick();
assert.deepEqual(Array.from(context.rows,r=>r.id),["history","chat"]);
assert.equal(current.attrs["aria-pressed"],"false");
assert.equal(dismissed.attrs["aria-pressed"],"true");
assert.equal(context.rows[0].verdict.success,true);
""")

    def test_source_task_links_open_the_task_in_its_view(self) -> None:
        self.run_frontend(r"""
const digest="a".repeat(64);
const id="source / task ? # &";
Object.assign(context,{digest,id});
vm.runInContext(`
state.digest=digest;
loadCatalog=async()=>({});
projectApi=async()=>[
  {id,dismissed:true},
  {id:"completed",dismissed:false,verdict:{success:true}},
];
taskTable=(rows)=>{globalThis.rows=rows;return h("div");};
location.hash=sourceTaskFact({task:id})[1].attrs.href;
`,context);
const route=vm.runInContext("parseHash()",context);
assert.equal(route.view,"tasks");
assert.equal(route.task,id);
const view=await vm.runInContext("tasksView(parseHash().task)",context);
const dismissed=nodes(view).find(n=>n.textContent==="Dismissed (1)");
assert.equal(dismissed.attrs["aria-pressed"],"true");
assert.deepEqual(Array.from(context.rows,r=>r.id),[id]);
assert.equal(vm.runInContext("state.openTask",context),id);

const currentView=await vm.runInContext('tasksView("completed")',context);
const current=nodes(currentView).find(n=>n.textContent==="Current (1)");
assert.equal(current.attrs["aria-pressed"],"true");
assert.equal(vm.runInContext("state.openTask",context),"completed");

const missing=await vm.runInContext('tasksView("missing")',context);
assert.match(text(missing),/This source task is no longer available/);
assert.equal(vm.runInContext("state.openTask",context),null);
assert.equal(vm.runInContext("sourceTaskFact({task:null})",context),null);
""")

    def test_old_linked_task_load_cannot_change_the_current_view(self) -> None:
        self.run_frontend(r"""
let finish;
context.oldTasks=new Promise(resolve=>{finish=resolve;});
vm.runInContext(`
loadCatalog=async()=>({});
projectApi=()=>oldTasks;
`,context);
const oldView=vm.runInContext('tasksView("old")',context);
vm.runInContext(`
++state.renderCount;
state.openTask="current";
state.taskFilter="all";
`,context);
finish([{id:"old",dismissed:true}]);
await oldView;
assert.equal(vm.runInContext("state.openTask",context),"current");
assert.equal(vm.runInContext("state.taskFilter",context),"all");
""")

    def test_task_domains_preserve_inputs_and_render_the_save_response(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.view="tasks";
state.catalog={domains:[{id:"food",name:"Food"},{id:"training",name:"Training"}]};
globalThis.task={id:"example",scopes:[],confirmed_domains:null};
api=async(path,options)=>{
  calls.push({path,body:options.body});
  if(path.endsWith("/suggest"))return {suggestions:[{id:"training",reason:"Workout evidence."}]};
  return {confirmed_domains:["training","food"]};
};
`,context);
const view=vm.runInContext('taskTable([task],async()=>{throw Error("Unexpected refresh");},()=>{})',context);
const edit=nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Edit domains");
edit.attrs.onclick({stopPropagation(){}});
const food=nodes(context.dialog).find(n=>n.tag==="input"&&n.value==="food");
food.checked=true;
const suggest=nodes(context.dialog).find(n=>n.tag==="button"&&text(n).trim()==="Suggest with Codex");
await suggest.onclick();
assert.equal(nodes(context.dialog).find(n=>n.tag==="input"&&n.value==="food"),food);
assert.equal(food.checked,true);
const save=nodes(context.dialog).find(n=>n.tag==="button"&&text(n).trim()==="Save domains");
await save.onclick();
assert.deepEqual(Array.from(calls[1].body.scopes),["food","training"]);
assert.equal(calls.length,2);
assert.match(text(view),/Training\s+Food/);
assert.deepEqual(Array.from(context.task.confirmed_domains),["training","food"]);
assert.equal(context.dialog.closed,true);
""")

    def test_task_domains_select_the_suggestions_of_a_summary_draft(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.view="tasks";
state.catalog={domains:[{id:"food",name:"Food"},{id:"training",name:"Training"}]};
globalThis.task={id:"example",scopes:[],confirmed_domains:null,
  summary_draft:{status:"ready",started:1,error:null,proposal:null,
    domain_suggestions:[{id:"training",reason:"Workout evidence."}]}};
api=async()=>{throw Error("Unexpected request");};
`,context);
vm.runInContext("editTaskDomains(task,()=>{})",context);
const box=(id)=>nodes(context.dialog).find(n=>n.tag==="input"&&n.value===id);
assert.equal(box("training").checked,true);
assert.equal(Boolean(box("food").checked),false);
assert.match(text(context.dialog),/Training\s+Workout evidence\./);
assert.match(text(context.dialog),/suggested these domains with the summary draft/);
""")

    def test_catalog_change_prompt_selects_the_changed_tasks(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({});
projectApi=async()=>[
  {id:"changed",dismissed:false,confirmed_domains:["food"],domains_catalog_changed:true,scopes:[]},
  {id:"kept",dismissed:false,confirmed_domains:null,domains_catalog_changed:false,scopes:[]},
  {id:"failed",dismissed:false,confirmed_domains:["food"],domains_catalog_changed:true,scopes:[]},
];
localStorage.setItem("memc-revalidation-failed-"+state.digest,JSON.stringify({failed:"No transcript."}));
document.getElementById=()=>null;
taskTable=(rows,reload,paint,selection,limit)=>{globalThis.selection=selection;globalThis.limit=limit;return h("div");};
`,context);
const view=await vm.runInContext("tasksView()",context);
nodes(view).find(n=>n.tag==="button"&&n.textContent.startsWith("Current")).attrs.onclick();
assert.match(text(view),/The domain catalog changed after you confirmed the domains of 1 task\./);
assert.equal(context.limit,20);
const select=nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Select them");
select.attrs.onclick();
assert.deepEqual([...context.selection],["changed"]);
const run=nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Revalidate domains (1)");
assert.equal(Boolean(run.attrs.disabled),false);
vm.runInContext(`state.revalidation={digest:state.digest,total:3,done:1,finished:false,reviews:new Map()};
state.repaintTasks();`,context);
assert.match(text(view),/Codex is reading task 2 of 3/);
const busy=nodes(view).find(n=>n.tag==="button"&&text(n).trim().startsWith("Revalidate domains"));
assert.equal(Boolean(busy.attrs.disabled),true);
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Stop").attrs.onclick();
assert.equal(vm.runInContext("state.revalidation.stopped",context),true);
""")

    def test_revalidation_runs_in_the_background_and_marks_each_row(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.digest="d";
state.catalog={domains:[{id:"food",name:"Food"},{id:"training",name:"Training"}]};
globalThis.tasks=[
  {id:"differs",scopes:[],confirmed_domains:["food"],domains_catalog_changed:true,summary:{title:"Differs"}},
  {id:"matches",scopes:[],confirmed_domains:["training"],domains_catalog_changed:true,summary:{title:"Matches"}},
  {id:"broken",scopes:[],confirmed_domains:null,summary:{title:"Broken"}},
  {id:"unlabeled",scopes:["unknown"],confirmed_domains:null,summary:{title:"Unlabeled"}},
];
globalThis.repaints=0;state.repaintTasks=()=>{repaints++;};
globalThis.reloads=0;
api=async(path,options)=>{
  calls.push([path.split("/").slice(2).join("/"),options.body]);
  const task=options.body.task;
  if(path.endsWith("/suggest")){
    if(task==="broken")throw Error("Codex failed.");
    if(task==="unlabeled")return {suggestions:[]};
    return {suggestions:[{id:"training",reason:"Training plan."}]};
  }
  return {confirmed_domains:options.body.scopes};
};
`,context);
await vm.runInContext("startRevalidation(tasks,async()=>{reloads++;})",context);
const reviews=vm.runInContext("state.revalidation.reviews",context);
assert.deepEqual([...reviews].map(([id,r])=>[id,r.status]),
  [["differs","differs"],["matches","agrees"],["broken","failed"],["unlabeled","agrees"]]);
assert.equal(vm.runInContext("state.revalidation.finished",context),true);
assert.ok(context.repaints>=8);
// Only the task where Codex agrees with confirmed domains of an older catalog is confirmed again.
assert.deepEqual(JSON.parse(JSON.stringify(calls.filter(([p])=>p==="tasks/domains"))),
  [["tasks/domains",{task:"matches",scopes:["training"]}]]);
assert.equal(context.reloads,1);

const row=(id)=>vm.runInContext(`revalidationResult(tasks.find(t=>t.id==="${id}"),async()=>{reloads++;})`,context);
assert.match(text(row("matches")),/Codex agrees/);
assert.match(text(row("broken")),/Codex failed\s+Codex failed\./);
const differs=row("differs");
assert.match(text(differs),/Codex suggests other domains/);
nodes(differs).find(n=>n.tag==="button"&&text(n).trim()==="Review").attrs.onclick({stopPropagation(){},currentTarget:null});
const dialog=context.dialog;
assert.match(text(dialog),/Differs[\s\S]*Current:\s+Food\s+Suggested:\s+Training[\s\S]*Training plan\./);
const apply=nodes(dialog).find(n=>n.tag==="button"&&text(n).trim()==="Apply suggested domains");
await apply.onclick();
assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-1))),["tasks/domains",{task:"differs",scopes:["training"]}]);
assert.equal(reviews.has("differs"),false);
assert.equal(dialog.closed,true);
assert.equal(context.reloads,2);
""")

    def test_a_later_run_skips_tasks_where_codex_failed(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.digest="d";
state.catalog={domains:[{id:"food",name:"Food"}]};
globalThis.tasks=[
  {id:"broken",scopes:[],confirmed_domains:null},
  {id:"fine",scopes:["food"],confirmed_domains:null},
];
globalThis.fail=true;
api=async(path,options)=>{
  calls.push(options.body.task);
  if(options.body.task==="broken"&&fail)throw Error("No transcript.");
  return {suggestions:[{id:"food",reason:"Food."}]};
};
`,context);
await vm.runInContext("startRevalidation(tasks,async()=>{})",context);
assert.deepEqual(calls,["broken","fine"]);
assert.deepEqual(JSON.parse(context.localStorage.items["memc-revalidation-failed-d"]),{broken:"No transcript."});

calls.length=0;
await vm.runInContext("startRevalidation(tasks,async()=>{})",context);
assert.deepEqual(calls,["fine"]);
assert.equal(vm.runInContext("state.revalidation.skipped",context),1);

// The new run has no result for the skipped task, so its row shows the earlier failure.
const row=vm.runInContext('revalidationResult(tasks[0],async()=>{})',context);
assert.match(text(row),/Codex failed before\s+No transcript\./);
vm.runInContext("fail=false",context);
calls.length=0;
await nodes(row).find(n=>n.tag==="button"&&text(n).trim()==="Check again").attrs.onclick({stopPropagation(){}});
await vm.runInContext("new Promise(r=>setTimeout(r,0))",context);
assert.deepEqual(calls,["broken"]);
assert.deepEqual(JSON.parse(context.localStorage.items["memc-revalidation-failed-d"]),{});
""")

    def test_keeping_lookup_labels_only_drops_the_suggestion(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.digest="d";
state.catalog={domains:[{id:"food",name:"Food"}]};
globalThis.task={id:"lookup",scopes:["food"],confirmed_domains:null};
state.revalidation={digest:"d",total:1,done:1,finished:true,
  reviews:new Map([["lookup",{status:"differs",current:["food"],suggestions:[]}]])};
api=async(path,options)=>{calls.push(path);return {};};
`,context);
const result=vm.runInContext("revalidationResult(task,async()=>{})",context);
nodes(result).find(n=>n.tag==="button"&&text(n).trim()==="Review").attrs.onclick({stopPropagation(){},currentTarget:null});
assert.match(text(context.dialog),/Codex found no catalog domain for this task\./);
await nodes(context.dialog).find(n=>n.tag==="button"&&text(n).trim()==="Keep current domains").onclick();
assert.equal(calls.length,0);
assert.equal(vm.runInContext("state.revalidation.reviews.size",context),0);
""")

    def test_catalog_creation_and_domain_assignment_exclude_each_other(self) -> None:
        self.run_frontend(r"""
let releaseCreate;
const pendingCreate=new Promise(resolve=>{releaseCreate=resolve;});
let creates=0;
context.request=async()=>{creates++;return pendingCreate;};
const editor=vm.runInContext(`
state.catalog={domains:[]};
globalThis.save=h("button");
globalThis.cancel=h("button");
api=(...args)=>request(...args);
newDomainEditor({task:"example"},domainPicker([]),[save,cancel])
`,context);
const create=nodes(editor.node).find(n=>n.tag==="button"&&text(n).trim()==="Create domain");
const propose=nodes(editor.node).find(n=>n.tag==="button"&&text(n).trim()==="Propose new domain");
const creating=create.onclick();
assert.equal(context.save.disabled,true);
assert.equal(context.cancel.disabled,true);
await editor.lock(()=>{throw Error("Assignment ran while creation was pending");});
releaseCreate({id:"audit",name:"Audit"});
await creating;
assert.equal(context.save.disabled,false);
assert.equal(context.cancel.disabled,false);

let releaseSave;
const saving=editor.lock(()=>new Promise(resolve=>{releaseSave=resolve;}));
assert.equal(create.disabled,true);
assert.equal(propose.disabled,true);
await create.onclick();
assert.equal(creates,1);
releaseSave();
await saving;
assert.equal(create.disabled,false);
assert.equal(propose.disabled,false);
""")

    def test_task_delete_binds_full_id_and_preview_effects(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`api=async(path,options)=>{calls.push({path,body:options.body});return {task:"chat/task",title:"Captured task title",effects_version:"effects",preserved_records:[7,9],owned_counts:{milestones:2,verdicts:0},effects:["Delete two milestones."],allowed:true,confirmation:"task-token",confirmation_text:"DELETE chat/task"};};`,context);
await vm.runInContext('deleteTaskDialog({id:"chat/task"},async()=>{})',context);
assert.match(text(context.dialog),/Captured task title/);
assert.match(text(context.dialog),/chat\/task/);
assert.match(text(context.dialog),/Delete two milestones/);
const details=nodes(context.dialog).find(n=>n.tag==="details");
const records=nodes(context.dialog).find(n=>n.attrs.class==="task-delete-records");
assert.match(text(records),/Memory records to keep/);
assert.match(text(records),/#7\s+#9/);
assert.equal(details.attrs.open,undefined);
assert.match(text(details),/milestones  2/);
assert.doesNotMatch(text(details),/verdicts/);
const input=nodes(context.dialog).find(n=>n.tag==="input");
const remove=nodes(context.dialog).find(n=>n.tag==="button"&&text(n).includes("Delete permanently"));
assert.equal(remove.disabled,true);
input.value="DELETE chat/task";input.listeners.input();await remove.attrs.onclick();
assert.equal(calls[0].path,"projects/project/tasks/delete-preview");
assert.equal(calls[1].path,"projects/project/tasks/delete");
assert.equal(calls[1].body.task,"chat/task");
assert.equal(calls[1].body.effects_version,"effects");
assert.equal(calls[1].body.confirmation,"task-token");
""")

    def test_bulk_task_delete_sends_the_previewed_tasks(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`api=async(path,options)=>{calls.push({path,body:options.body});return {tasks:["a","b"],blocked:[],allowed:true,preserved_records:[3],effects_version:"effects",confirmation:"token",confirmation_text:"DELETE 2 TASKS"};};`,context);
await vm.runInContext('deleteTasksDialog(["b","a"],async()=>{})',context);
assert.match(text(context.dialog),/Delete 2 tasks permanently/);
assert.match(text(context.dialog),/#3/);
const input=nodes(context.dialog).find(n=>n.tag==="input");
const remove=nodes(context.dialog).find(n=>n.tag==="button"&&text(n).includes("Delete permanently"));
assert.equal(remove.disabled,true);
input.value="DELETE 2 TASKS";input.listeners.input();await remove.attrs.onclick();
assert.equal(calls[0].path,"projects/project/tasks/delete-many-preview");
assert.deepEqual([...calls[0].body.tasks],["b","a"]);
assert.equal(calls[1].path,"projects/project/tasks/delete-many");
assert.deepEqual([...calls[1].body.tasks],["a","b"]);
assert.equal(calls[1].body.confirmation,"token");
""")

    def test_review_history_restore_returns_to_current(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
loadCatalog=async()=>({});
act=async(button,work)=>work();
const records=[
  {id:9,status:"forgotten",previous:"candidate",text:"Rejected claim",record_version:"v9",
    review_history:[{event:"rejected",evidence:"Rejection proof"}]},
  {id:10,status:"active",text:"Accepted claim",proof:"Later proof",
    review_history:[{event:"accepted",evidence:"Acceptance proof"}]},
  {id:11,status:"forgotten",previous:"active",text:"Archived after acceptance",
    review_history:[{event:"accepted",evidence:"Earlier proof"}]},
  {id:12,status:"candidate",text:"Pending claim",
    review_history:[{event:"recommendation",accept:true,evidence:"Unconfirmed recommendation"}]},
];
projectApi=async(path,options)=>{
  calls.push({path,body:options?.body});
  return path.endsWith("restore")?{}:records;
};
state.digest="project";
state.reviewVisibility="history";
state.skipped.add(9);
`,context);
const view=await vm.runInContext("reviewView()",context);
assert.match(text(view),/History \(3\)/);
assert.match(text(view),/Record rejected\s+Rejection proof/);
assert.match(text(view),/Record accepted\s+Acceptance proof/);
assert.match(text(view),/Record accepted\s+Earlier proof/);
assert.doesNotMatch(text(view),/Later proof|Unconfirmed recommendation|Pending claim/);
const link=nodes(view).find(n=>n.tag==="a"&&text(n).trim()==="Record #10");
assert.equal(link.attrs.href,"#/project/records?record=10");
const restores=nodes(view).filter(n=>n.tag==="button"&&text(n).includes("Restore as candidate"));
assert.equal(restores.length,1);
const [restore]=restores;
await restore.attrs.onclick({currentTarget:restore});
assert.equal(calls[1].path,"records/9/restore");
assert.equal(calls[1].body.record_version,"v9");
assert.equal(vm.runInContext("state.reviewVisibility",context),"current");
assert.equal(vm.runInContext("state.skipped.has(9)",context),false);
""")

    def test_review_history_updates_without_advancing_to_the_next_candidate(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({});
projectApi=async()=>[{id:9,status:"candidate",text:"A claim"}];
candidateCard=(record,skip,resolve)=>{
  globalThis.resolveCandidate=resolve;
  return h("article",{},record.text);
};
`,context);
const view=await vm.runInContext("reviewView()",context);
const history=nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="History (0)");
history.attrs.onclick();
context.resolveCandidate({id:9,status:"active",text:"A claim",
  review_history:[{event:"accepted",evidence:"The suggested check passed."}]});
assert.equal(history.textContent,"History (1)");
assert.match(text(view),/Record accepted\s+The suggested check passed/);
""")

    def test_skip_uses_loaded_candidates(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({});
projectApi=async(path)=>{(globalThis.requests??=[]).push(path);return [
  {id:1,status:"candidate",text:"First candidate"},
  {id:2,status:"candidate",text:"Second candidate"}
];};
candidateCard=(record,skip)=>h("article",{},record.text,h("button",{onclick:skip},"Skip"));
`,context);
const view=await vm.runInContext("reviewView()",context);
assert.match(text(view),/First candidate/);
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Skip").attrs.onclick();
assert.match(text(view),/Second candidate/);
assert.deepEqual(Array.from(context.requests),["candidates?visibility=all"]);
""")

    def test_pending_memory_link_opens_the_requested_candidate(self) -> None:
        self.run_frontend(r"""
const digest="a".repeat(64);
context.digest=digest;
context.location.hash=`#/${digest}/review?record=2`;
context.window={history:{replaceState(_state,_title,hash){context.location.hash=hash;}}};
vm.runInContext(`
state.digest=digest;
state.reviewVisibility="history";
state.skipped.add(2);
loadCatalog=async()=>({});
projectApi=async()=>[
  {id:1,status:"candidate",text:"First candidate"},
  {id:2,status:"candidate",text:"Linked candidate"}
];
candidateCard=(record,skip)=>h("article",{},record.text,h("button",{onclick:skip},"Skip"));
`,context);
assert.equal(vm.runInContext("parseHash().record",context),2);
const view=await vm.runInContext("reviewView(parseHash().record)",context);
assert.match(text(view),/Linked candidate/);
assert.doesNotMatch(text(view),/First candidate/);
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Skip").attrs.onclick();
assert.match(text(view),/First candidate/);
assert.equal(context.location.hash,`#/${digest}/review`);

const stale=await vm.runInContext("reviewView(9)",context);
assert.match(text(stale),/This memory is no longer pending/);
assert.equal(nodes(stale).find(n=>n.tag==="a").attrs.href,`#/${digest}/records?record=9`);
""")

    def test_task_details_show_unsummarized_query_and_historical_check(self) -> None:
        self.run_frontend(r"""
const requests=[];context.requests=requests;
vm.runInContext(`projectApi=async path=>{requests.push(path);return [
    {id:7,status:"candidate",preview:"Pending claim."},
    {id:8,status:"active",preview:"Verified claim."}
  ];};`,context);
const detail=vm.runInContext(`taskDetail({
  id:"task", first_query:"Check the original query.", delivered:[],
  verdict:{success:true,evidence:"Verified."},
  proposed_verdict:{status:"confirmed",success:true},
  verdict_history:[{status:"confirmed",success:true,check:["python","smoke.py"]}]
},()=>{})`,context);
await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(requests,["tasks/produced?task=task"]);
assert.match(text(detail),/Check the original query/);
assert.match(text(detail),/python smoke\.py/);
const links=nodes(detail).filter(n=>n.tag==="a"&&n.attrs.href.includes("?record="));
assert.deepEqual(links.map(n=>n.attrs.href),["#/project/review?record=7","#/project/records?record=8"]);
assert.match(text(detail),/Record #7\s+Pending\s+Pending claim/);
assert.match(text(detail),/Record #8\s+Verified\s+Verified claim/);
""")

    def test_restored_task_preview_explains_dismissal_requirement(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`api=async()=>({task:"restored",title:"Restored task",dismissed:false,allowed:false,preserved_records:[7],effects:[],owned_counts:{},confirmation_text:"DELETE restored"});`,context);
await vm.runInContext('deleteTaskDialog({id:"restored"},async()=>{})',context);
assert.match(text(context.dialog),/This task is no longer dismissed/);
assert.doesNotMatch(text(context.dialog),/Delete permanently/);
assert.equal(nodes(context.dialog).some(n=>n.tag==="input"),false);
""")

    def test_summary_draft_shows_changes_and_sends_apply(self) -> None:
        self.run_frontend(r"""
const requests=[];context.requests=requests;
vm.runInContext(`projectApi=async(path,options)=>{requests.push([path,options?.body]);return [];};
refreshChrome=()=>{};`,context);
const summary={title:"Fix",goal:"Export once.",current_state:"Uncommitted.",
  decisions:[],changes:[],validation:[],remaining:[]};
context.task={id:"task",summary,
  summary_draft:{status:"ready",started:1,error:null,proposal:{...summary,current_state:"Pushed."}}};
let reloaded=false;context.reload=()=>{reloaded=true;};
const draft=vm.runInContext("summaryDraft(task,reload)",context);
assert.match(text(draft),/Summary draft from a push/);
assert.match(text(draft),/Current state\s+changed\s+Current\s+Uncommitted\.\s+Proposed\s+Pushed\./);
const apply=nodes(draft).find(n=>n.tag==="button"&&text(n).trim()==="Apply draft");
await apply.attrs.onclick({currentTarget:apply});
assert.deepEqual(requests,[["tasks/summary/draft",{task:"task",action:"apply",started:1}]]);
assert.equal(reloaded,true);

assert.doesNotMatch(text(draft),/Suggested domains/);
context.task.summary_draft.domain_suggestions=[{id:"refunds",reason:"The task fixes refunds."}];
const suggested=vm.runInContext("summaryDraft(task,reload)",context);
assert.match(text(suggested),/Suggested domains[\s\S]*Apply does not save them[\s\S]*The task fixes refunds\./);

context.task.summary_draft={status:"failed",started:1,error:"Codex failed.",proposal:null};
const failed=vm.runInContext("summaryDraft(task,reload)",context);
assert.match(text(failed),/The summary draft failed\s+failed\s+Codex failed\./);
assert.equal(nodes(failed).some(n=>text(n).trim()==="Apply draft"),false);
context.task.summary_draft=null;
assert.equal(vm.runInContext("summaryDraft(task,reload)",context),null);
""")
