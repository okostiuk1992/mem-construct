"""Test task and candidate history without changing a live store."""

import shutil
import unittest

import test_ui_records_history


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class TasksHistoryFrontendTests(unittest.TestCase):
    run_frontend = test_ui_records_history.RecordsHistoryFrontendTests.run_frontend

    def test_palette_keeps_matching_commands_in_view(self) -> None:
        self.run_frontend(r"""
const rows=Array(50).fill(["Memory","Light"]);
const actions=[["Action","Switch to light theme"]];
const shown=context.paletteMatches(rows,actions,"light").slice(0,40);
assert.equal(shown[0],rows[0]);
assert.ok(shown.includes(actions[0]));
assert.equal(context.paletteMatches([],actions,"").length,0);
""")

    def test_dismiss_undo_and_bulk_use_the_original_project(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
const status=h("div");
document.querySelector=()=>status;
globalThis.calls=[];
projectApi=async(path,{body},digest)=>calls.push([body.dismissed,digest]);
globalThis.dismiss=dismissButton({id:"one",dismissed:false},()=>{});
globalThis.undo=()=>status.children[0].attrs.onclick({currentTarget:status.children[0]});
`,context);
await context.dismiss.attrs.onclick({currentTarget:context.dismiss});
await context.undo();
await context.executeTaskSelection("other","dismiss",[{id:"two"}]);
assert.equal(JSON.stringify(context.calls),JSON.stringify([[true,"project"],[false,"project"],[true,"other"]]));
""")

    def test_project_organization(self) -> None:
        self.run_frontend(r"""
const page=vm.runInContext('state.workspace.display={b:{label:"Second",pinned:true,group:"Work"},c:{hidden:true}};state.projects=["a","b","c"].map(digest=>({digest,name:digest,available:true,records:{active:1,candidate:0}}));projectsView()',context);
const links=nodes(page).filter(n=>n.attrs.href?.endsWith("overview"));
assert.deepEqual(links.map(text).map(s=>s.trim()),["Second","a"]);
assert.match(text(page),/Work/);
assert.match(text(page),/Include hidden/);
""")

    def test_inbox_scopes_and_advances_review_links(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.projects=["a","b"].map(digest=>({digest,available:true,name:digest,records:{candidate:1,active:0},pending_aliases:0}));projectApi=async(path,options,digest)=>({reviews:[{status:"candidate",id:4,text:digest}],tasks:[{id:"task / 1",title:"Recent work"}],aliases:[]})',context);
vm.runInContext('const make=h;h=(...args)=>{const n=make(...args);const add=n.append.bind(n);n.append=(...items)=>{if(items.some(Array.isArray))throw Error("DOM append requires individual nodes");add(...items);};return n;}',context);
const page=await context.dashboardView();
assert.match(text(page), /Needs attention/);
assert.match(text(page), /Recent tasks/);
assert.ok(nodes(page).some(n=>n.attrs.href==="#/b/tasks?task=task%20%2F%201"));
const links=nodes(page).filter(n=>n.attrs["data-queue-link"]).map(n=>n.attrs.href);
// A task without a verdict is not an Inbox item.
assert.equal(links.length,2);
assert.ok(links[0].startsWith("#/a/review?record=4"));
context.location.hash=links[0];
assert.equal(context.advanceInbox(links[1]),false);
assert.equal(context.advanceInbox(links[0]),true);
assert.equal(context.location.hash,links[1]);
assert.ok(links[1].startsWith("#/b/review?record=4"));
vm.runInContext('projectApi=async()=>[{id:4}];loadCatalog=async()=>({});candidateCard=(r,skip)=>{globalThis.skip=skip;return h("div");};',context);
await context.reviewView(4);
context.skip();
assert.equal(context.location.hash,"#/overview");
""")

    def test_project_overview_distinguishes_skips_from_missing_decisions(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`projectApi=async path=>path==="overview"
  ? {changes:0,activity:[],capture:{submitted:3,skipped:2,missing:4,extracted:1}} : [];`,context);
const page=await context.projectDetails({digest:"example"});
const rows=nodes(page).filter(n=>n.tag==="tr");
const count=label=>rows.find(row=>text(row.children[0]).trim()===label).children[1].children[0];
assert.equal(count("Agent skipped with a reason"),2);
assert.equal(count("No recorded decision"),4);
assert.equal(count("Tasks with automatic candidates"),1);
""")

    def test_one_overview_respects_project_scope_and_filters(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.projects=["a","b","hidden","offline"].map(digest=>({digest,name:digest,available:digest!=="offline",
  root:"/"+digest,records:{active:1,candidate:1},failed_checks:digest==="b"?1:0,pending_aliases:0}));
state.workspace.display={hidden:{hidden:true}};
globalThis.reads=[];
projectApi=async(path,options,digest)=>{
  reads.push(digest);
  return {reviews:[{id:1,status:"candidate",text:digest+" claim"}],tasks:[],aliases:[]};
};
`,context);
const page=await context.dashboardView();
assert.equal(context.reads.join(","),"a,b");
assert.match(text(page), /a claim/);
nodes(page).find(n=>n.attrs.id==="filter-failed").attrs.onclick();
assert.doesNotMatch(text(page), /a claim/);
vm.runInContext('state.view="overview";state.digest="b";projectDetails=async()=>h("section");reads=[];',context);
const scoped=await context.dashboardView();
assert.equal(context.reads.join(","),"b");
assert.match(text(scoped), /b claim/);
assert.ok(nodes(scoped).some(n=>n.attrs.href==="#/b/records?health=failed"));
const link=nodes(scoped).find(n=>n.attrs["data-queue-link"]);
context.location.hash=link.attrs.href;
assert.equal(context.advanceInbox(link.attrs.href),true);
assert.equal(context.location.hash,"#/b/overview");
""")

    def test_activity_reset_with_no_hash_filters(self) -> None:
        self.run_frontend(r"""
context.location.hash="#/project/activity";
vm.runInContext('projectApi=async()=>[];globalThis.redraws=0;render=()=>redraws++;',context);
const page=await context.activityView();
nodes(page).find(n=>n.tag==="button"&&text(n).includes("Clear filters")).attrs.onclick();
assert.equal(context.redraws,1);
""")

    def test_metric_charts_use_lookups_and_current_rejections(self) -> None:
        self.run_frontend(r"""
const rows=[{id:1,status:"active",scopes:'["r"]',text:"Refund"},{id:2,status:"forgotten",previous:"candidate"}];
const events=context.activityContext([{action:"delivery",delivered:[1],source_task:"a"},{action:"no delivery",source_task:"b"},
  {action:"archived",memory:2},{action:"restored",memory:2},{action:"archived",memory:2}],rows,[{id:"a",agent:"codex"}]);
assert.equal(context.lookupSummary(events).rate,.5);
assert.equal(context.lookupSummary([]).rate,null);
assert.equal(events.filter(e=>context.activityMatches(e,new URLSearchParams("series=Rejected+candidates"))).length,1);
assert.equal(events.filter(e=>context.activityMatches(e,new URLSearchParams("series=Lookups"))).length,2);
const chart=context.metricCharts(events,rows,"",{domains:[{id:"r"}]});
const meters=nodes(chart).filter(n=>n.tag==="meter");
assert.ok(meters.length>0&&meters.every(n=>n.attrs["aria-hidden"]==="true"));
const links=nodes(chart).filter(n=>n.tag==="a").map(n=>n.attrs.href);
assert.ok(links.some(link=>link.endsWith("/domain-health")));
assert.ok(!text(chart).includes("Analyze with"));
assert.ok(links.some(link=>link.endsWith("health=active&domain=r")));
assert.ok(links.some(link=>link.includes("memory=1&action=delivery")));
assert.ok(links.some(link=>link.includes("agent=Codex&series=Lookups")));
""")

    def test_activity_filters_use_the_same_event(self) -> None:
        self.run_frontend(r"""
const [event]=context.activityContext([{action:"delivery",source_task:"one",delivered:[4],domains:["r"]}],[{id:4,text:"Refund rule"}],[{id:"one",agent:"codex"}]);
assert.ok(context.activityMatches(event,new URLSearchParams("memory=4&task=one&agent=Codex&domain=r")));
assert.ok(!context.activityMatches(event,new URLSearchParams("memory=3&task=one")));
assert.ok(!context.activityMatches(event,new URLSearchParams("q=missing")));
assert.ok(context.activityMatches(event,new URLSearchParams("q=refund")));
""")

    def test_project_badges_open_the_corresponding_queues(self) -> None:
        self.run_frontend(r"""
const digest="a".repeat(64);
context.digest=digest;
const page=vm.runInContext(`
const project={digest,available:true,name:"Repo",records:{candidate:2,active:3},pending_aliases:1,changed:1};
state.projects=[project,{...project,digest:"blocked",available:false}];
projectsView()`,context);
const links=nodes(page).filter(n=>n.tag==="a"&&n.attrs.class?.startsWith("count "));
assert.ok(links.every(n=>n.attrs["aria-label"]));
// A count of tasks without a verdict is not a badge.
assert.deepEqual(links.map(n=>n.attrs.href),["review","aliases"].map(path=>"#/"+digest+"/"+path));
// A link or a preference of an earlier version names the removed view. It opens Current.
context.location.hash="#/"+digest+"/tasks?filter=needs";
vm.runInContext('state.preferences={taskFilter:"needs"}; restoreView(parseHash())',context);
assert.equal(vm.runInContext("state.taskFilter",context),"all");
context.location.hash="#/"+digest+"/tasks";
vm.runInContext('state.preferences={taskFilter:"dismissed"}; restoreView(parseHash())',context);
assert.equal(vm.runInContext("state.taskFilter",context),"dismissed");
""")

    def test_project_dashboard_filters_and_links_only_available_projects(self) -> None:
        self.run_frontend(r"""
const page=vm.runInContext(`
const first={name:"Zulu",digest:"one",root:"/Users/sam/work/Zulu",changed:23,available:true,
 records:{candidate:2,active:7},pending_aliases:0};
state.projects=[first,{...first,name:"Alpha",digest:"two",root:"/srv/alpha",changed:8,
 records:{candidate:0,active:2},pending_aliases:3,failed_checks:1,linked_sessions:true},
 {...first,available:false,digest:"off",name:null,problem:"Missing folder",linked_sessions:true}];
projectsView()`,context);
const byId=id=>nodes(page).find(n=>n.attrs.id===id);
const links=()=>nodes(page).filter(n=>n.tag==="a").map(n=>n.attrs.href);
const order=()=>links().filter(href=>href.endsWith("/overview"));
assert.deepEqual(order(),["#/one/overview","#/two/overview"]);
assert.match(text(page),/9 active memories/);
assert.match(text(page),/Missing folder/);
const find=nodes(page).find(n=>n.tag==="input");
find.value="off";
find.attrs.oninput();
assert.doesNotMatch(text(page),/No projects match/);
byId("clear-projects").attrs.onclick();
assert.ok(links().includes("api/projects/two/sessions/open"));
assert.ok(links().includes("#/two/records?health=failed"));
assert.ok(links().includes("#/one/activity"));
assert.ok(!links().some(href=>href.includes("off/")));
assert.match(text(byId("filter-review")),/2.*1 project/);
assert.match(text(page),/…\/work\/Zulu/);
const sort=nodes(page).find(n=>n.tag==="select");
for(const [key,expected] of [["name","two"],["pending","two"],["active","one"],["recent","one"]]){
  sort.value=key;
  sort.attrs.onchange();
  assert.equal(order()[0],"#/"+expected+"/overview");
}
byId("filter-aliases").attrs.onclick();
assert.deepEqual(order(),["#/two/overview"]);
const input=nodes(page).find(n=>n.tag==="input");
input.value="SAM";
input.attrs.oninput();
assert.match(text(page),/No projects match/);
byId("filter-aliases").attrs.onclick();
assert.deepEqual(order(),["#/one/overview"]);
assert.equal(nodes(context.projectsView()).find(n=>n.tag==="input").value,"SAM");
byId("clear-projects").attrs.onclick();
assert.equal(order().length,2);
const offline=vm.runInContext("state.projects=[state.projects[2]];projectsView()",context);
assert.ok(!nodes(offline).some(n=>n.tag==="table"||n.tag==="a"));
assert.match(text(offline),/Disconnected stores/);
const broken=vm.runInContext(`
state.projects=[{...first,available:false,problem:"Cannot read the store",records:{active:0,candidate:0}}];
projectsView()`,context);
assert.doesNotMatch(text(nodes(broken).find(n=>n.attrs.class==="disconnected")),/0 active/);
""")

    def test_inline_review_opens_the_first_pending_memory_and_advances_on_rejection(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext(`
const field=textField;
textField=(...args)=>{const entry=field(...args);entry.input.setSelectionRange=()=>{};return entry;};
state.catalog={domains:[]};
projectApi=async path=>{
  if(path.startsWith("tasks/produced"))return [1,2,3,4].map(id=>({
    id,status:id%2?"active":"candidate",preview:"Claim "+id
  }));
  if(path==="records/2/review")return {id:2,status:"candidate",kind:"fact",text:"Claim",preview:"Claim 2",scopes:"[]"};
  if(path==="records/4/review")return {id:4,status:"candidate",kind:"fact",text:"Next",preview:"Next",scopes:"[]"};
  if(path==="records/2/forget")return {id:2,status:"forgotten"};
  throw Error(path);
};`,context);
const review=context.producedMemories("task");
await review.start();
const section=review.section;
const reviewed=section.children[0];
assert.match(text(reviewed),/Reviewed memories \(2\)/);
assert.ok(!reviewed.open);
assert.match(text(section),/Memory #2/);
const reject=nodes(section).find(n=>n.tag==="button"&&text(n).trim()==="Reject");
await reject.attrs.onclick({currentTarget:reject});
assert.match(text(review.section),/Proposed\s+memories \(1\)/);
assert.match(text(section),/Memory #4/);
assert.match(text(section),/Memory #2\s+Archived/);
assert.ok(!reviewed.open);
""")

    def test_task_shows_recalled_memories_without_proposals(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
const detail=vm.runInContext(`
projectApi=async path=>{
  calls.push(path);
  if(path==="tasks/produced?task=booking")return [];
  if(path==="tasks/delivered?task=booking")return {1:"Check time",2:"Hold slot",3:"Confirm booking"};
  throw Error(path);
};
taskDetail({id:"booking",delivered:[1,2,3,4]},()=>{})
`,context);
await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(calls,["tasks/produced?task=booking"]);
const select=name=>nodes(detail).find(n=>n.tag==="button"&&text(n).trim()===name).attrs.onclick();
await select("Recalled (4)");
const section=nodes(detail).find(n=>n.attrs["aria-label"]==="Recalled memories");
assert.equal(section.hidden,false);
assert.match(text(section),/Check time/);
assert.match(text(section),/Memory #4 is no longer available/);
assert.doesNotMatch(text(section),/This task has no memories/);
assert.equal(nodes(section).filter(n=>n.tag==="a").length,3);
await select("Created (0)");
assert.equal(section.hidden,true);
assert.match(text(detail),/The agent did not create any memories during this task/);
await select("Recalled (4)");
assert.deepEqual(calls,["tasks/produced?task=booking","tasks/delivered?task=booking"]);
""")

    def test_task_counts_each_group_and_retries_recall_previews(self) -> None:
        self.run_frontend(r"""
const detail=vm.runInContext(`
let failed=false;
projectApi=async path=>{
  if(path.startsWith("tasks/produced"))return [{id:1,status:"active",preview:"Hold slot"}];
  if(!failed){failed=true;throw Error("Unavailable");}
  return {1:"Hold slot",2:"Confirm booking"};
};
taskDetail({id:"booking",delivered:[1,2]},()=>{})
`,context);
await new Promise(resolve=>setImmediate(resolve));
const select=name=>nodes(detail).find(n=>n.tag==="button"&&text(n).trim()===name).attrs.onclick();
await select("Created (1)");
const created=nodes(detail).find(n=>n.attrs.class==="task-review");
const reviewed=created.children[0];
assert.equal(reviewed.open,true);
assert.match(text(reviewed),/Reviewed memories \(1\)/);
assert.equal(nodes(reviewed).find(n=>n.tag==="a").attrs.href,"#/project/records?record=1");
assert.doesNotMatch(text(created),/No memories need review/);
assert.doesNotMatch(text(detail),/Unavailable/);
await select("Recalled (2)");
assert.equal(created.hidden,true);
assert.match(text(detail),/Unavailable/);
await nodes(detail).find(n=>n.tag==="button"&&text(n).includes("Retry")).attrs.onclick();
assert.match(text(detail),/Confirm booking/);
assert.doesNotMatch(text(detail),/Unavailable/);
""")

    def test_task_sections_keep_history_and_review_requests_lazy(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
const detail=vm.runInContext(`
projectApi=async path=>{
  calls.push(path);
  return path.startsWith("tasks/commits")?["abc123 Hold the reservation"]:[];
};
taskDetail({id:"booking",delivered:[],summary:{goal:"Book",current_state:"Ready",
  remaining:["Notify patient"],changes:["New calendar"],decisions:["Clinic time"],
  validation:["Agent-reported tests passed.","Agent-reported checks passed."],covered_turn:"turn-1"}},()=>{})
`,context);
const byClass=name=>nodes(detail).find(n=>n.attrs.class?.split(" ").includes(name));
const select=name=>nodes(detail).find(n=>n.tag==="button"&&text(n).trim()===name).attrs.onclick();
const summary=byClass("task-overview"), history=byClass("task-history");
assert.equal(summary.hidden,false);
assert.equal(history.hidden,true);
assert.match(text(summary),/Notify patient/);
assert.doesNotMatch(text(summary),/turn-1|Agent-reported/);
assert.match(text(history),/turn-1/);
assert.equal(nodes(summary).filter(n=>n.tag==="details"&&!n.attrs.open).length,3);
await select("Recalled (0)");
assert.match(text(detail),/MemConstruct did not recall any memories for this task/);
assert.deepEqual(calls,["tasks/produced?task=booking"]);
await select("History");
assert.equal(summary.hidden,true);
assert.equal(history.hidden,false);
assert.match(text(history),/Hold the reservation/);
select("Summary");await select("History");
assert.deepEqual(calls,["tasks/produced?task=booking","tasks/commits?task=booking"]);
""")

    def test_duplicate_comparison_preserves_text_and_marks_the_changed_words(
        self,
    ) -> None:
        self.run_frontend(r"""
const duplicate=context.similarMemory({text:"Search from today through Sunday.",
  possible_duplicate:{id:5,text:"Search from tomorrow through Sunday.",similarity:0.91}});
const marks=nodes(duplicate).filter(node=>node.tag==="mark").map(text);
assert.deepEqual(marks.map(word=>word.trim()),["today","tomorrow"]);
assert.equal(context.comparedClaim("Same rule", "Same rule"),"Same rule");
const added=context.comparedClaim("Same rule plus this.", "Same rule");
assert.equal(added.map(part=>typeof part==="string"?part:part.children.join("")).join(""),"Same rule plus this.");
assert.equal(added[1].children[0],"plus this.");
""")

    def test_task_review_ignores_late_reads_and_restores_skipped_candidates(
        self,
    ) -> None:
        self.run_frontend(r"""
let finish;
context.slow=new Promise(resolve=>{finish=resolve;});
const review=vm.runInContext(`
const field=textField;
textField=(...args)=>{const entry=field(...args);entry.input.setSelectionRange=()=>{};return entry;};
state.catalog={domains:[]};
const items=[1,2].map(id=>({id,status:"candidate",kind:"fact",preview:"Pick "+id,text:"Full "+id,scopes:"[]",
  possible_duplicate:{id:5,text:"Earlier rule",similarity:0.77}}));
let first=true;
projectApi=async path=>{
  if(path.startsWith("tasks/produced"))return items.map(item=>({...item}));
  if(path==="records/1/review"&&first){first=false;await slow;}
  return items[path==="records/1/review"?0:1];
};
producedMemories("booking")
`,context);
const click=label=>nodes(review.section).find(n=>n.tag==="button"&&(label==="Later"?text(n).trim()===label:text(n).includes(label))).attrs.onclick();
const started=review.start();
await new Promise(resolve=>setImmediate(resolve));
await click("Pick 2");
finish();await started;
assert.match(text(review.section),/Full 2/);
assert.doesNotMatch(text(review.section),/Full 1/);
const duplicate=nodes(review.section).find(n=>n.attrs.class==="similar-memory");
assert.ok(!duplicate.attrs.open);
assert.match(text(duplicate),/Earlier rule/);
await click("Later");await click("Later");
assert.match(text(review.section),/You left the remaining candidates for later/);
await click("Show them now");
assert.match(text(review.section),/Full 1/);
assert.match(text(review.section),/Proposed\s+memories \(2\)/);
""")

    def test_task_views_show_current_and_dismissed_tasks(self) -> None:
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
// The page opens in Current. It has no view of the tasks without a verdict.
assert.ok(!nodes(view).some(n=>n.tag==="button"&&/verdict/i.test(n.textContent)));
const current=nodes(view).find(n=>n.tag==="button"&&n.textContent==="Current (2)");
assert.equal(current.attrs["aria-pressed"],"true");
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
const source=sourceTaskFact({task:id})[1];
location.hash=source.children.find(node=>node.tag==="a").attrs.href;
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

    def test_task_row_actions_follow_the_review_state(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
document.getElementById=()=>null;
projectApi=async(path,options)=>{calls.push([path,options?.body]);return {prompt_chars:10};};
`,context);
let paints=0;
const table=fields=>context.taskTable([{id:"task",scopes:[],...fields}],()=>{},()=>{paints++;});
const click=async(view,label)=>{
  const button=nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
  assert.ok(button,label);
  await button.attrs.onclick({currentTarget:button,stopPropagation(){}});
};
assert.doesNotMatch(text(table({})),/Assessment|Assess with|Reassess/);
assert.match(text(table({})),/Show details/);
assert.doesNotMatch(text(table({dismissed:true})),/Assess with|Dismiss task/);
const missing=table({});
await click(missing,"Dismiss task");
assert.deepEqual(calls.pop(),["tasks/dismiss",{task:"task",dismissed:true}]);
assert.equal(paints,0);
const draft=table({summary_draft:{status:"ready"}});
const status=nodes(draft).find(n=>n.attrs["data-label"]==="Status");
assert.match(text(status),/Draft ready\s*Review draft/);
const titled=table({first_query:"Attachment details",query_title:"Show A & B"});
assert.match(text(titled),/Show A & B/);
assert.doesNotMatch(text(titled),/Attachment details/);
assert.match(text(table({summary:{title:"Saved title"},query_title:"Prompt"})),/Saved title/);
await click(draft,"Review draft");
assert.equal(paints,1);
assert.equal(vm.runInContext("state.openTask",context),"task");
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

    def test_catalog_change_prompt_revalidates_the_changed_tasks(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({});
projectApi=async()=>[
  {id:"changed",dismissed:false,confirmed_domains:["food"],domains_catalog_changed:true,scopes:[]},
  {id:"kept",dismissed:false,confirmed_domains:null,domains_catalog_changed:false,scopes:[]},
  {id:"failed",dismissed:false,confirmed_domains:["food"],domains_catalog_changed:true,scopes:[],
   domain_review:{status:"failed",suggestions:[],error:"No transcript."}},
];
document.getElementById=()=>null;
taskTable=(rows,reload,paint,selection,limit)=>{globalThis.selection=selection;globalThis.limit=limit;return h("div");};
`,context);
const view=await vm.runInContext("tasksView()",context);
nodes(view).find(n=>n.tag==="button"&&n.textContent.startsWith("Current")).attrs.onclick();
assert.match(text(view),/The domain catalog changed after you confirmed the domains of 1 task\./);
assert.equal(context.limit,20);
const now=nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Revalidate 1 task");
assert.equal(Boolean(now.attrs.disabled),false);
vm.runInContext(`state.revalidations.task={digest:state.digest,total:3,done:1,finished:false,steps:new Map(),agrees:new Set()};
state.repaintDomains.task();`,context);
assert.match(text(view),/Codex is reading task 2 of 3/);
const busy=nodes(view).find(n=>n.tag==="button"&&text(n).trim().startsWith("Revalidate domains"));
assert.equal(Boolean(busy.attrs.disabled),true);
assert.equal(Boolean(nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Revalidate 1 task").attrs.disabled),true);
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Stop").attrs.onclick();
assert.equal(vm.runInContext("state.revalidations.task.stopped",context),true);
""")

    def test_revalidation_runs_in_the_background_and_marks_each_row(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.digest="d";
state.catalog={domains:[{id:"food",name:"Food"},{id:"training",name:"Training"}]};
globalThis.tasks=[
  {id:"differs",scopes:[],confirmed_domains:["food"],summary:{title:"Differs"}},
  {id:"matches",scopes:[],confirmed_domains:["training"]},
  {id:"broken",scopes:[],confirmed_domains:null},
  {id:"refused",scopes:[],confirmed_domains:null},
  {id:"skipped",scopes:[],confirmed_domains:null,domain_review:{status:"failed",suggestions:[],error:"Old."}},
];
globalThis.repaints=0;state.repaintDomains.task=()=>{repaints++;};
globalThis.reloads=0;
api=async(path,options)=>{
  calls.push([path.split("/").slice(2).join("/"),options.body]);
  const task=options.body.task;
  if(path.endsWith("/revalidate")){
    if(task==="refused")throw Error("Task refused does not exist.");
    if(task==="broken")return {review:{status:"failed",suggestions:[],error:"Codex failed."}};
    if(task==="matches")return {review:{status:"agrees",suggestions:[{id:"training",reason:"Workouts."}]}};
    return {review:{status:"differs",suggestions:[{id:"training",reason:"Training plan."}]}};
  }
  return {};
};
`,context);
await vm.runInContext("startRevalidation(TASK_DOMAINS,tasks,async()=>{reloads++;})",context);
assert.deepEqual(calls.map(([p,b])=>b.task),["differs","matches","broken","refused"]);
assert.equal(vm.runInContext("state.revalidations.task.skipped",context),1);
assert.equal(vm.runInContext("state.revalidations.task.finished",context),true);
assert.ok(context.repaints>=9);
assert.equal(context.reloads,1);

const row=(id)=>vm.runInContext(`revalidationResult(TASK_DOMAINS,tasks.find(t=>t.id==="${id}"),async()=>{reloads++;})`,context);
assert.match(text(row("matches")),/Codex agrees/);
assert.match(text(row("broken")),/Codex failed\s+Codex failed\.\s*Check again/);
assert.match(text(row("refused")),/Codex failed\s+Task refused does not exist\./);
const differs=row("differs");
assert.match(text(differs),/Codex suggests other domains/);
nodes(differs).find(n=>n.tag==="button"&&text(n).trim()==="Review").attrs.onclick({stopPropagation(){},currentTarget:null});
const dialog=context.dialog;
assert.match(text(dialog),/Differs[\s\S]*Current:\s+Food\s+Suggested:\s+Training[\s\S]*Training plan\./);
await nodes(dialog).find(n=>n.tag==="button"&&text(n).trim()==="Apply suggested domains").onclick();
assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-1))),["tasks/domains",{task:"differs",scopes:["training"]}]);
assert.equal(dialog.closed,true);
assert.equal(context.reloads,2);
assert.match(text(differs),/Suggested:\s+Training/);
const apply=nodes(differs).find(n=>n.tag==="button"&&text(n).trim()==="Apply suggested");
let stopped=false;
await apply.attrs.onclick({currentTarget:apply,stopPropagation(){stopped=true;}});
assert.equal(stopped,true);
assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-1))),["tasks/domains",{task:"differs",scopes:["training"]}]);
assert.equal(context.reloads,3);

calls.length=0;
await nodes(row("broken")).find(n=>n.tag==="button"&&text(n).trim()==="Check again").attrs.onclick({stopPropagation(){}});
await vm.runInContext("new Promise(r=>setTimeout(r,0))",context);
assert.deepEqual(calls.map(([p,b])=>[p,b.task]),[["tasks/domains/revalidate","broken"]]);
""")

    def test_keep_confirms_domains_or_dismisses_the_review(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.digest="d";
state.catalog={domains:[{id:"food",name:"Food"}]};
globalThis.review={status:"differs",suggestions:[]};
globalThis.lookup={id:"lookup",scopes:["food"],confirmed_domains:null,domain_review:review};
globalThis.confirmed={id:"confirmed",scopes:[],confirmed_domains:["food"],domain_review:review};
api=async(path,options)=>{calls.push([path.split("/").slice(2).join("/"),options.body]);return {};};
`,context);
for(const id of ["lookup","confirmed"]){
  const result=vm.runInContext(`revalidationResult(TASK_DOMAINS,${id},async()=>{})`,context);
  nodes(result).find(n=>n.tag==="button"&&text(n).trim()==="Review").attrs.onclick({stopPropagation(){},currentTarget:null});
  assert.match(text(context.dialog),/Codex found no catalog domain for this task\./);
  await nodes(context.dialog).find(n=>n.tag==="button"&&text(n).trim()==="Keep current domains").onclick();
}
assert.deepEqual(JSON.parse(JSON.stringify(calls)),[
  ["tasks/domains/review/dismiss",{task:"lookup"}],
  ["tasks/domains",{task:"confirmed",scopes:["food"]}],
]);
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
assert.match(text(records),/Memories to keep/);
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

    def test_restore_returns_a_rejected_memory_to_the_review_tab(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
act=async(button,work)=>work();
loadCatalog=async()=>state.catalog;
state.catalog={domains:[]};
projectApi=async(path,options)=>{
  calls.push({path,body:options?.body});
  return {id:9,status:path.startsWith("records/9")?"candidate":"active"};
};
state.recordTab="archived";
state.skipped.add(9);
`,context);
const restore=async(record)=>{
  context.record=record;
  const detail=vm.runInContext("recordDetail(record,()=>{},()=>{})",context);
  const button=nodes(detail).find(n=>n.tag==="button"&&text(n).trim().startsWith("Restore"));
  await button.attrs.onclick({currentTarget:button});
  return [text(button).trim(),text(detail)];
};
const [label,detail]=await restore({id:9,status:"forgotten",previous:"candidate",text:"Rejected claim",scopes:"[]",
  record_version:"v9",review_history:[{event:"rejected",evidence:"Rejection proof"}]});
assert.equal(label,"Restore as candidate");
assert.match(detail,/Memory rejected\s+Rejection proof/);
assert.equal(calls[0].path,"records/9/restore");
assert.equal(calls[0].body.record_version,"v9");
assert.equal(context.location.hash,"#/project/review?record=9");
assert.equal(vm.runInContext("state.skipped.has(9)",context),false);
assert.equal(vm.runInContext("state.recordTab",context),"archived");
const [activeLabel]=await restore({id:11,status:"forgotten",previous:"active",text:"Archived claim",scopes:"[]"});
assert.equal(activeLabel,"Restore");
assert.equal(vm.runInContext("state.recordTab",context),"active");
""")

    def test_review_tabs_count_a_decision_without_advancing(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({});
state.projects=[{digest:"project",records:{active:2,candidate:1,forgotten:1,superseded:0}}];
projectApi=async()=>[{id:9,status:"candidate",text:"A claim"}];
candidateCard=(record,skip,resolve)=>{
  globalThis.resolveCandidate=resolve;
  return h("article",{},record.text);
};
`,context);
const view=await vm.runInContext("reviewView()",context);
const tabs=nodes(view).find(n=>n.attrs?.["aria-label"]==="Memory views").children;
assert.deepEqual(tabs.map(n=>n.textContent),["Active (2)","To review (1)","Archived (1)","All (4)"]);
assert.equal(tabs[1].attrs["aria-pressed"],"true");
context.resolveCandidate();
assert.equal(tabs[1].textContent,"To review (0)");
assert.match(text(view),/A claim/);
tabs[2].attrs.onclick();
assert.equal(context.location.hash,"#/project/records");
assert.equal(vm.runInContext("state.recordTab",context),"archived");
""")

    def test_memories_page_opens_the_queue_only_when_candidates_wait(self) -> None:
        self.run_frontend(r"""
const digest="a".repeat(64);
const page=vm.runInContext("h('div')",context);
context.page=page;
context.window={history:{replaceState(_state,_title,hash){context.location.hash=hash;}}};
vm.runInContext(`
document.querySelector=(selector)=>selector==="#view"?page:null;
page.removeAttribute=()=>{};
updateChrome=()=>{};
projectApi=async()=>({agent:"Codex"});
RENDERERS.review=RENDERERS.records=async()=>h("section");
`,context);
for (const [candidate,view] of [[2,"review"],[0,"records"]]) {
  context.projects=[{digest,available:true,records:{candidate}}];
  vm.runInContext('loadProjects=async()=>{state.projects=projects;};state.recordTab="archived"',context);
  context.location.hash=`#/${digest}/memories`;
  await vm.runInContext("renderView()",context);
  assert.equal(context.location.hash,`#/${digest}/${view}`);
  assert.equal(vm.runInContext("currentPage()",context),"memories");
  assert.equal(vm.runInContext("state.recordTab",context),"active");
}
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
assert.deepEqual(Array.from(context.requests),["candidates"]);
""")

    def test_pending_memory_link_opens_the_requested_candidate(self) -> None:
        self.run_frontend(r"""
const digest="a".repeat(64);
context.digest=digest;
context.location.hash=`#/${digest}/review?record=2`;
context.window={history:{replaceState(_state,_title,hash){context.location.hash=hash;}}};
vm.runInContext(`
state.digest=digest;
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
assert.doesNotMatch(text(detail),/python smoke\.py|Recorded verdict|Assessment history|assess/i);
const links=nodes(detail).filter(n=>n.tag==="a"&&n.attrs.href.includes("?record="));
assert.deepEqual(links.map(n=>n.attrs.href),["#/project/records?record=8"]);
assert.match(text(detail),/Proposed\s+memories \(1\)/);
assert.equal(nodes(detail).find(n=>n.attrs.class==="task-review").hidden,true);
assert.match(text(detail),/Memory #8\s+Verified\s+Verified claim/);
""")

    def test_inline_review_accepts_a_memory_in_a_task_without_verdict_controls(
        self,
    ) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
const makeField=textField;
textField=(...args)=>{const field=makeField(...args);field.input.setSelectionRange=()=>{};return field;};
state.catalog={domains:[]};
loadCatalog=async()=>state.catalog;
let improved=false;
recordAssistanceDialog=(_record,_reviewed,options)=>{improved=true;return options.reload();};
projectApi=async(path,options)=>{
  calls.push([path,options?.body]);
  if(path==="tasks?visibility=all")return [{id:"task",delivered:[],scopes:[]}];
  if(path.startsWith("tasks/produced"))return [
    {id:7,status:"candidate",preview:"Verify this claim."},
    {id:8,status:"candidate",preview:"Leave this claim pending."},
    {id:9,status:"active",preview:"Prior claim."}
  ];
  if(path==="records/7/review")return {id:7,status:"candidate",kind:"fact",text:improved?"Improved claim. Full text.":"Verify this claim.",preview:improved?"Improved claim.":"Verify this claim.",scopes:"[]",record_version:improved?"v2":"v1"};
  if(path==="records/8/review")return {id:8,status:"candidate",kind:"fact",text:"Leave this claim pending.",preview:"Leave this claim pending.",scopes:"[]"};
  if(path==="records/7/verify")return {id:7,status:"active",text:"Improved claim.",revision_of:9};
};
`,context);
const task=await vm.runInContext('tasksView("task")',context);
await new Promise(resolve=>setImmediate(resolve));
const findButton=label=>nodes(task).find(n=>n.tag==="button"&&text(n).trim().replace(/\s+/g," ")===label);
findButton("Created (3)").attrs.onclick();
await new Promise(resolve=>setImmediate(resolve));
await findButton("Get a second opinion from Codex").attrs.onclick();
assert.match(text(task),/Improved claim\.\s+Full text/);
const proof=nodes(task).find(n=>n.tag==="label"&&text(n).includes("What did you verify?"));
const proofInput=nodes(proof).find(n=>n.tag==="input");
proofInput.value="Checked against the source.";
await findButton("Recalled (0)").attrs.onclick();
await findButton("Created (3)").attrs.onclick();
assert.equal(nodes(task).includes(proofInput),true);
// The task has no verdict control. The memory review is the only decision.
assert.ok(!findButton("Pass")&&!findButton("Fail"));
assert.ok(!nodes(task).some(n=>n.id==="verdict-evidence-task"));
const accept=findButton("Approve");
await accept.attrs.onclick({currentTarget:accept});
assert.deepEqual(calls.map(([path])=>path),[
  "tasks?visibility=all","tasks/produced?task=task","records/7/review","records/7/review",
  "records/7/verify","records/8/review"
]);
assert.equal(calls[4][1].record_version,"v2");
assert.equal(calls[4][1].proof,"Checked against the source.");
assert.match(text(task),/Proposed\s+memories \(1\)/);
assert.match(text(task),/Memory #7\s+Verified\s+Improved claim/);
assert.match(text(task),/Memory #9\s+Superseded/);
assert.match(text(task),/Memory #8/);
assert.match(text(task),/Leave this claim pending/);
assert.equal(nodes(task).filter(n=>n.tag==="article").length,1);
assert.doesNotMatch(text(task),/Task verdict/);
""")

    def test_reopening_a_task_reads_newly_submitted_memories(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.catalog={domains:[]};
loadCatalog=async()=>state.catalog;
let reads=0;
projectApi=async path=>path==="tasks?visibility=all"
  ? [{id:"task",delivered:[],scopes:[]}]
  : ++reads===1 ? [] : [{id:7,status:"candidate",preview:"Submitted after opening."}];
`,context);
const task=await vm.runInContext('tasksView("task")',context);
await new Promise(resolve=>setImmediate(resolve));
assert.doesNotMatch(text(task),/Submitted after opening/);
const clickRow=()=>nodes(task).find(n=>n.tag==="tr"&&n.listeners.click).listeners.click();
clickRow();
clickRow();
await new Promise(resolve=>setImmediate(resolve));
assert.match(text(task),/Proposed\s+memories \(1\)/);
""")

    def test_reloading_a_reviewed_candidate_preserves_focus_outside_the_queue(
        self,
    ) -> None:
        self.run_frontend(r"""
let finish;
context.response=new Promise(resolve=>{finish=resolve;});
const review=vm.runInContext(`
const makeNode=h;
h=(...args)=>{const node=makeNode(...args);node.focus=()=>{document.activeElement=node;};return node;};
const candidate={id:7,status:"candidate",preview:"Claim."};
let first=true;
projectApi=async path=>{
  if(path.startsWith("tasks/produced"))return [candidate];
  if(first){first=false;return candidate;}
  return response;
};
candidateCard=(_record,skip)=>h("button",{onclick:skip},"Later");
producedMemories("task")
`,context);
await review.start();
const click=label=>nodes(review.section).find(n=>n.tag==="button"&&text(n).trim()===label).attrs.onclick();
await click("Later");
const request=click("Show them now");
const outside={};context.document.activeElement=outside;
finish({id:7,status:"active",preview:"Claim."});
await request;
assert.match(text(review.section),/Memory #7\s+Verified/);
assert.equal(context.document.activeElement,outside);
""")

    def test_completed_task_reviews_preserve_focus_outside_the_queue(self) -> None:
        self.run_frontend(r"""
let complete;
context.completion=new Promise(resolve=>{complete=resolve;});
const row=vm.runInContext(`
(() => {
const makeNode=h;
h=(...args)=>{const node=makeNode(...args);node.focus=()=>{document.activeElement=node;};return node;};
const makeField=textField;
textField=(...args)=>{const field=makeField(...args);field.input.setSelectionRange=()=>{};return field;};
state.catalog={domains:[]};
const candidate={id:7,status:"candidate",kind:"fact",text:"Claim.",preview:"Claim.",scopes:"[]",record_version:"v1"};
projectApi=async path=>path.startsWith("tasks/produced")?[candidate]:path.endsWith("/review")?candidate:completion;
return producedMemories("task");
})()
`,context);
await row.start();
const proof=nodes(row.section).find(n=>n.tag==="label"&&text(n).includes("What did you verify?"));
nodes(proof).find(n=>n.tag==="input").value="Proof.";
const button=nodes(row.section).find(n=>n.tag==="button"&&text(n).trim()==="Approve");
const request=button.attrs.onclick({currentTarget:button});
const verdict={};context.document.activeElement=verdict;
const verified={id:7,status:"active"};
complete(verified);
await request;
assert.equal(context.document.activeElement,verdict);
assert.equal(row.section.children[0].open,true);
assert.doesNotMatch(text(row.section),/No memories need review/);
assert.match(text(row.section),/Memory #7\s+Verified/);
""")

    def test_request_confirmation_cannot_replace_an_unfinished_confirmation(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext(`
const dialog=h("dialog");
dialog.showModal=()=>{dialog.open=true;};
dialog.close=(value)=>{dialog.returnValue=value;dialog.open=false;};
const parts=new Map([["#request-dialog",dialog],["pre",h("pre")]]);
for (const part of ["title","prompt","cwd","args","copy","effect","send","cancel"])parts.set("#request-"+part,h("div"));
parts.get("#request-prompt").querySelector=()=>parts.get("pre");
document.querySelector=selector=>parts.get(selector);
globalThis.beginRequest=command=>confirmRequest({cwd:"/tmp",command:[command]});
globalThis.finishRequest=()=>dialog.onclose();
globalThis.clickSend=()=>parts.get("#request-send").onclick();
`,context);
const first=vm.runInContext('beginRequest("first")',context);
assert.throws(()=>vm.runInContext('beginRequest("second")',context),/Finish the open confirmation/);
vm.runInContext('clickSend()',context);
assert.throws(()=>vm.runInContext('beginRequest("second")',context),/Finish the open confirmation/);
vm.runInContext('finishRequest()',context);
assert.equal(await first,true);
const second=vm.runInContext('beginRequest("second")',context);
vm.runInContext('finishRequest()',context);
assert.equal(await second,false);
""")

    def test_outgoing_controls_are_inert_during_a_project_switch(self) -> None:
        self.run_frontend(r"""
let sendProjects;
context.projectList=new Promise(resolve=>{sendProjects=resolve;});
vm.runInContext(`
globalThis.page=h("main");
page.removeAttribute=()=>{};
document.querySelector=selector=>selector==="#view"?page:null;
parseHash=()=>({digest:"other",view:"tasks"});
loadProjects=()=>projectList;
updateChrome=()=>{};
currentProject=()=>null;
`,context);
const rendering=vm.runInContext('renderView()',context);
assert.equal(context.page.inert,true);
assert.equal(vm.runInContext('state.digest',context),"other");
sendProjects();
await rendering;
assert.equal(context.page.inert,false);
""")

    def test_assistance_does_not_cross_projects_during_preview_or_confirmation(
        self,
    ) -> None:
        self.run_frontend(r"""
for (const switchBeforeConfirmation of [true,false]) {
  const calls=[];context.calls=calls;
  let sendPreview, confirm;
  context.preview=new Promise(resolve=>{sendPreview=resolve;});
  context.confirmation=new Promise(resolve=>{confirm=resolve;});
  vm.runInContext(`
state.digest="original";state.judge="Codex";
projectApi=(path,options,digest)=>{calls.push([path,digest]);return preview;};
globalThis.effect=undefined;
confirmRequest=(_preview,text)=>{globalThis.effect=text;return confirmation;};
recordAssistanceDialog({id:7},()=>{});
`,context);
  const dialog=context.dialog;
  const ask=nodes(dialog).find(n=>n.tag==="button"&&text(n).trim()==="Ask Codex");
  const request=ask.onclick();
  if (switchBeforeConfirmation)vm.runInContext('state.digest="other";state.judge="Codex"',context);
  sendPreview({agent:"Claude",prompt_chars:10,mode:"review",token:"token"});
  await new Promise(resolve=>setImmediate(resolve));
  if (switchBeforeConfirmation) {
    assert.equal(context.effect,undefined);
  } else {
    assert.match(context.effect,/Your Claude provider receives/);
    vm.runInContext('state.digest="other";state.judge="Codex"',context);
  }
  confirm(true);
  await request;
  assert.deepEqual(calls,[["records/7/assistance/preview","original"]]);
  assert.equal(dialog.closed,true);
}
""")

    def test_restored_task_preview_explains_dismissal_requirement(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`api=async()=>({task:"restored",title:"Restored task",dismissed:false,allowed:false,preserved_records:[7],effects:[],owned_counts:{},confirmation_text:"DELETE restored"});`,context);
await vm.runInContext('deleteTaskDialog({id:"restored"},async()=>{})',context);
assert.match(text(context.dialog),/This task is no longer dismissed/);
assert.doesNotMatch(text(context.dialog),/Delete permanently/);
assert.equal(nodes(context.dialog).some(n=>n.tag==="input"),false);
""")

    def test_bulk_task_review_and_partial_failure(self) -> None:
        self.run_frontend(r"""
const requests=[];context.requests=requests;
vm.runInContext(`
document.getElementById=()=>null;
loadCatalog=async()=>({domains:[]});
const rows=["first","second","third"].map((id,index)=>({
  id, delivered:[], scopes:[], summary:{title:"Before "+id},
  summary_draft:{status:"ready",started:index+1,stale:index===2,proposal:{title:"After "+id}},
  domain_review:{status:"differs",checked:index+1,
    suggestions:[["a","b"],["b","a"],["c"]][index].map(id=>({id,reason:"Reason "+id}))}
}));
projectApi=async(path,options)=>{
  if(path==="tasks?visibility=all"){return rows;}
  requests.push([path,options.body]);
  if(path==="tasks/dismiss"&&options.body.task==="second"){throw new Error("Cannot dismiss.");}
  return {};
};
`,context);
const view=await vm.runInContext("tasksView()",context);
const select=id=>nodes(view).find(n=>n.attrs.id==="task-select-"+id).attrs.onchange({currentTarget:{checked:true}});
const open=async label=>{
  const button=nodes(view).find(n=>n.tag==="button"&&text(n).trim().startsWith(label));
  assert.ok(button&&!button.disabled,label);
  await button.attrs.onclick({currentTarget:button});
  return nodes(context.dialog).find(n=>n.attrs.class==="primary");
};
for(const id of ["first","second","third"]){select(id);}
let confirm=await open("Apply drafts");
assert.match(text(context.dialog),/Before first/);
assert.match(text(context.dialog),/After second/);
assert.doesNotMatch(text(context.dialog),/After third/);
nodes(context.dialog).find(n=>text(n).trim()==="Cancel"&&n.tag==="button").onclick();
assert.equal(requests.length,0);
assert.doesNotMatch(text(view),/Request assessments/);
confirm=await open("Accept domains");
assert.match(text(context.dialog),/Reason a/);
assert.doesNotMatch(text(context.dialog),/Reason c/);
await confirm.onclick();
assert.deepEqual(requests.splice(0),[["tasks/domains",{task:"first",checked:1,current:[],scopes:["a","b"]}],
  ["tasks/domains",{task:"second",checked:2,current:[],scopes:["b","a"]}]]);
select("first");select("second");
confirm=await open("Apply drafts");
const box=nodes(context.dialog).find(n=>n.attrs.type==="checkbox");
box.checked=false;box.attrs.onchange();
await confirm.onclick();
assert.deepEqual(requests.splice(0),[["tasks/summary/draft",{task:"second",action:"apply",started:2}]]);
select("second");
confirm=await open("Dismiss selected");
await confirm.onclick();
assert.deepEqual(requests.map(r=>r[1].task),["first","second","third"]);
assert.match(text(view),/Cannot dismiss/);
assert.deepEqual(nodes(view).filter(n=>n.attrs.id?.startsWith("task-select-")&&n.checked).map(n=>n.attrs.id),["task-select-second"]);
""")

    def test_apply_draft_saves_the_domains_and_records_no_verdict(self) -> None:
        self.run_frontend(r"""
const requests=[];context.requests=requests;
vm.runInContext(`
state.openTask="first";
document.getElementById=()=>null;
loadCatalog=async()=>({domains:[]});
const first={id:"first",delivered:[],scopes:[],summary_draft:{status:"ready",started:42,
  proposal:{title:"Fix",goal:"Test",current_state:"Done",decisions:[],changes:[],remaining:[],validation:[]},
  domain_suggestions:[{id:"r",reason:"Refunds."},{id:"s",reason:"Shipping."}]}};
const second={id:"second",delivered:[],scopes:[],proposed_verdict:{status:"pending",success:true,evidence:"Tests passed."}};
projectApi=async(path,options)=>{
  if(path==="tasks?visibility=all"){return [first,{id:"hidden",dismissed:true},{id:"done",delivered:[],scopes:[],verdict:{success:true}},second];}
  if(path.startsWith("tasks/produced")){return [];}
  requests.push(options.body);
  if(requests.length===1){throw new Error("Save failed.");}
};
`,context);
const view=await vm.runInContext("tasksView()",context);
const click=async label=>{
  const button=nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
  await button.attrs.onclick({currentTarget:button});
};
// The only checkboxes are the domain choices. No control records a verdict.
const boxes=nodes(view).filter(n=>n.attrs.type==="checkbox"&&!n.attrs.id?.startsWith("task-select-"));
assert.equal(boxes.length,3);
boxes[0].checked=true;boxes[0].attrs.onchange();
await click("Apply draft");
assert.equal(vm.runInContext("state.openTask",context),"first");
await click("Apply draft");
assert.deepEqual(requests[1],{task:"first",action:"apply",started:42,scopes:["r","s"]});
assert.equal(vm.runInContext("state.openTask",context),"first");
assert.doesNotMatch(text(view),/Apply draft &|UI checked/);
assert.ok(!nodes(view).some(n=>n.tag==="button"&&/^(Pass|Fail|Confirm|Change to)/.test(text(n).trim())));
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
context.task.summary_draft.domain_suggestions=[
  {id:"refunds",reason:"The task fixes refunds."},{id:"shipping",reason:"Shipping changed."}];
const suggested=vm.runInContext("summaryDraft(task,reload)",context);
assert.match(text(suggested),/Suggested domains[\s\S]*The task fixes refunds\./);
const [all,...boxes]=nodes(suggested).filter(n=>n.attrs.type==="checkbox");
assert.equal(boxes.length,2);
assert.ok(boxes.every(box=>!box.checked&&!box.attrs.checked));
all.checked=true;all.attrs.onchange();
assert.ok(boxes.every(box=>box.checked));
boxes[0].checked=false;boxes[0].listeners.change();
assert.ok(all.indeterminate&&!all.checked);
const save=nodes(suggested).find(n=>n.tag==="button"&&text(n).trim()==="Apply draft");
await save.attrs.onclick({currentTarget:save});
assert.deepEqual(requests.at(-1),["tasks/summary/draft",{task:"task",action:"apply",started:1,scopes:["shipping"]}]);
context.task.summary_draft.stale=true;
const stale=vm.runInContext("summaryDraft(task,reload)",context);
assert.match(text(stale),/The task fixes refunds/);
assert.ok(!nodes(stale).some(n=>n.attrs.type==="checkbox"));

context.task.summary_draft={status:"failed",started:1,error:"Codex failed.",proposal:null};
const failed=vm.runInContext("summaryDraft(task,reload)",context);
assert.match(text(failed),/The summary draft failed\s+failed\s+Codex failed\./);
assert.equal(nodes(failed).some(n=>text(n).trim()==="Apply draft"),false);
context.task.summary_draft=null;
assert.equal(vm.runInContext("summaryDraft(task,reload)",context),null);
""")
