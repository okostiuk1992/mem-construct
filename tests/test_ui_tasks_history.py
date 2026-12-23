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
// The project can change after the selection.
const bulk=vm.runInContext(`
taskBulkDialog=(digest,tasks,run)=>run(tasks);
state.digest="other";
const bulk=taskBulkActions([{id:"two"}],new Set(["two"]),()=>{},h("div"));
state.digest="project";
bulk`,context);
await bulk.attrs.onclick({currentTarget:bulk});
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
vm.runInContext('state.projects=["a","b"].map(digest=>({digest,available:true,name:digest,records:{candidate:1,active:0},pending_aliases:0}));projectApi=async(path,options,digest)=>({reviews:[{status:"candidate",review:"candidate",id:4,text:digest}],tasks:[{id:"task / 1",title:"Recent work"}],aliases:[]})',context);
vm.runInContext('const make=h;h=(...args)=>{const n=make(...args);const add=n.append.bind(n);n.append=(...items)=>{if(items.some(Array.isArray))throw Error("DOM append requires individual nodes");add(...items);};return n;}',context);
const page=await context.dashboardView();
assert.match(text(page), /Waiting for you/);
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
vm.runInContext('projectApi=async path=>path==="approvals"?{commands:[],suggestions:[]}:[{id:4}];loadCatalog=async()=>({});candidateCard=(r,skip)=>{globalThis.skip=skip;return h("div");};',context);
await context.reviewView(4);
context.skip();
assert.equal(context.location.hash,"#/overview");
""")

    def test_metrics_distinguish_skips_from_missing_decisions(self) -> None:
        self.run_frontend(r"""
const report={tasks:{by_domain:{},by_scope_source:{},provisional_confirmed:{},provisional_replaced:{}},retrieval:{},
  records:{by_status:{}},reminders:{},aliases:{}};
context.reply={report,stats:[],activity:[],capture:{submitted:3,skipped:2,missing:4,extracted:1}};
vm.runInContext(`projectApi=async path=>path==="metrics" ? reply : path==="catalog" ? {domains:[]} : path.startsWith("records")
  ? [{id:1,status:"active",text:"Refund",deliveries:0}] : [];`,context);
const page=await context.metricsView();
// Memory health lists only the counts with memories.
assert.match(text(page),/Verified \(1\)[^]*No saved check \(1\)[^]*Never recalled \(1\)/);
assert.doesNotMatch(text(page),/Source changed|Check failed/);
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
  root:"/"+digest,records:{active:1,candidate:1},pending_aliases:0}));
state.workspace.display={hidden:{hidden:true}};
globalThis.reads=[];
projectApi=async(path,options,digest)=>{
  reads.push(digest);
  return {reviews:[{id:1,status:"candidate",review:"candidate",text:digest+" claim"}],tasks:[],aliases:[]};
};
`,context);
const page=await context.dashboardView();
assert.equal(context.reads.join(","),"a,b");
assert.match(text(page), /a claim/);
nodes(page).find(n=>n.attrs.id==="filter-aliases").attrs.onclick();
assert.doesNotMatch(text(page), /a claim/);
vm.runInContext('state.view="overview";state.digest="b";projectDetails=async()=>h("section");reads=[];',context);
const scoped=await context.dashboardView();
assert.equal(context.reads.join(","),"b");
assert.match(text(scoped), /b claim/);
const link=nodes(scoped).find(n=>n.attrs["data-queue-link"]);
context.location.hash=link.attrs.href;
assert.equal(context.advanceInbox(link.attrs.href),true);
assert.equal(context.location.hash,"#/b/overview");
""")

    def test_the_date_range_keeps_the_filters_and_the_focus(self) -> None:
        self.run_frontend(r"""
context.location.hash="#/project/activity?action=verified";
context.history.pushState=(state,title,url)=>{context.location.hash=url;};
vm.runInContext('globalThis.focused=[];render=selector=>focused.push(selector);',context);
const pick=(days,value)=>nodes(context.reportHeader("Activity",days)).find(n=>n.tag==="input"&&n.attrs.value===value);
pick("","7").attrs.onchange({target:{id:"range-7",value:"7"}});
assert.equal(context.location.hash,"#/project/activity?action=verified&days=7");
pick("7","").attrs.onchange({target:{id:"range-",value:""}});
assert.equal(context.location.hash,"#/project/activity?action=verified");
assert.equal(context.focused.join(),"#range-7,#range-");
""")

    def test_activity_reset_with_no_hash_filters(self) -> None:
        self.run_frontend(r"""
context.location.hash="#/project/activity";
vm.runInContext('projectApi=async()=>[];globalThis.redraws=0;render=()=>redraws++;',context);
const page=await context.activityView();
const clear=()=>nodes(page).find(n=>n.tag==="button"&&text(n).includes("Clear filters"));
assert.equal(clear(),undefined);
nodes(page).find(n=>n.attrs.type==="search").attrs.oninput({target:{value:"refund"}});
clear().attrs.onclick();
assert.equal(context.redraws,1);
context.location.hash="#/project/activity?days=7&action=verified";
vm.runInContext('state.digest="project"',context);
const ranged=await context.activityView();
nodes(ranged).find(n=>n.tag==="button"&&text(n).includes("Clear filters")).attrs.onclick();
assert.equal(context.location.hash,"#/project/activity?days=7");
""")

    def test_activity_rows_group_by_local_day_and_fold_the_filters(self) -> None:
        self.run_frontend(r"""
process.env.TZ="Asia/Tokyo";
context.location.hash="#/project/activity?domain=r";
context.events=[
  {action:"delivery",created:"2026-01-01 20:00:00",delivered:[1,2],source_task:"t",domains:["r"]},
  {action:"verified",created:"2026-01-01 10:00:00",memory:1,source_task:"t",domains:["r"]}];
vm.runInContext(`
state.digest="project";
projectApi=async path=>path==="timeline"?events:path==="catalog"?{domains:[{id:"r",name:"Refunds"}]}:path==="tasks"?[{id:"t",agent:"codex",query_title:"Fix refunds"}]
  :[{id:1,text:"First claim",scopes:'["r"]'},{id:2,text:"Second claim",scopes:'["r"]'}];`,context);
const page=await context.activityView();
// 20:00 UTC on 1 January is 2 January in Tokyo, so the two events have different days.
assert.equal(nodes(page).filter(n=>n.tag==="h2").length,2);
assert.equal(context.localDay("2026-01-01 20:00:00"),"2026-01-02");
const times=nodes(page).filter(n=>n.tag==="time");
assert.deepEqual(times.map(n=>n.attrs.title),["2026-01-01 20:00:00 UTC","2026-01-01 10:00:00 UTC"]);
const [many,one]=nodes(page).filter(n=>n.attrs.class==="timeline-list").map(n=>text(n).replace(/\s+/g," "));
assert.match(many,/2 memories .*First claim .*Second claim .*Fix refunds/);
assert.match(one,/First claim .*Fix refunds .*Refunds/);
const [event]=context.activityContext([{action:"verified",memory:1}],[{id:1,text:"Claim",scopes:'["r"]'}],[]);
assert.ok(context.activityMatches(event,new URLSearchParams("q=refunds")));
// A folded filter that is on opens its group and shows a count.
const more=nodes(page).find(n=>n.tag==="details");
assert.equal(more.attrs.open,true);
assert.equal(more.children[0].textContent,"More filters (1)");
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
assert.ok(links.some(link=>link.endsWith("/aliases?tab=health")));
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
// A narrow page hides the table header, so each cell names its column.
assert.deepEqual(nodes(page).filter(n=>n.tag==="td"&&n.attrs["data-label"]).map(n=>n.attrs["data-label"]),
  ["To review","Needs attention","Aliases","Active","Last change"]);
// A link or a preference of an earlier version names the removed view. It opens Current.
context.location.hash="#/"+digest+"/tasks?filter=needs";
vm.runInContext('state.preferences={taskFilter:"needs"}; restoreView(parseHash())',context);
assert.equal(vm.runInContext("state.taskFilter",context),"all");
context.location.hash="#/"+digest+"/tasks";
vm.runInContext('state.preferences={taskFilter:"dismissed"}; restoreView(parseHash())',context);
assert.equal(vm.runInContext("state.taskFilter",context),"dismissed");
""")

    def test_open_reviews_reach_the_project_list(self) -> None:
        self.run_frontend(r"""
const page=vm.runInContext(`
const project={digest:"p",name:"Repo",root:"/p",available:true,records:{candidate:0,active:2},pending_aliases:0,changed:1};
state.projects=[project];
const reviews=[["domains",1],["check",2],["source",3],["candidate",4],["contradicted",5],["removed_domain",6],["domain_check_failed",7]].map(([review,id])=>({id,review,text:"Claim "+id,created:null}));
projectsView(new Map([["p",{aliases:[],tasks:[],reviews}]]))`,context);
const byId=id=>nodes(page).find(n=>n.attrs.id===id);
// Work waits in the project, and its badge opens Needs attention.
assert.match(text(page),/Waiting for you/);
assert.match(text(byId("filter-open")),/6.*1 project/);
assert.ok(nodes(page).some(n=>n.attrs.href==="#/p/records?attention=1"));
// The queue filter keeps every open review in the inbox, and leaves the candidate out.
byId("filter-open").attrs.onclick();
assert.equal(nodes(page).filter(n=>n.attrs["data-queue-link"]).length,6);
// A reason without a verification tab opens the memory.
assert.ok(nodes(page).some(n=>n.attrs.href==="#/p/records?record=5&from=inbox"));
// A feed that did not load makes no claim about the project.
const failed=vm.runInContext('projectList.queue=null;projectsView(new Map([["p",{error:"Store locked."}]]))',context);
assert.match(text(failed),/Reviews unknown/);
assert.doesNotMatch(text(failed),/All clear/);
""")

    def test_project_dashboard_filters_and_links_only_available_projects(self) -> None:
        self.run_frontend(r"""
const page=vm.runInContext(`
const first={name:"Zulu",digest:"one",root:"/Users/sam/work/Zulu",changed:23,available:true,
 records:{candidate:2,active:7},pending_aliases:0};
state.projects=[first,{...first,name:"Alpha",digest:"two",root:"/srv/alpha",changed:8,
 records:{candidate:0,active:2},pending_aliases:3,linked_sessions:true},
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
// Draft 2 replaces draft 5, so draft 5 waits until the rejection of draft 2.
let rejected=false;
projectApi=async path=>{
  if(path.startsWith("tasks/produced"))return [1,2,3,4,5].map(id=>({
    id,status:id===2&&rejected?"forgotten":id%2&&id<5?"active":"candidate",preview:"Claim "+id,
    held_by:id===5&&!rejected?2:null
  }));
  if(path==="records/2/review")return {id:2,status:"candidate",kind:"fact",text:"Claim",preview:"Claim 2",scopes:"[]"};
  if(path==="records/4/review")return {id:4,status:"candidate",kind:"fact",text:"Next",preview:"Next",scopes:"[]"};
  if(path==="records/2/forget"){rejected=true;return {id:2,status:"forgotten"};}
  throw Error(path);
};`,context);
const review=context.producedMemories("task");
await review.start();
assert.match(text(review.section),/Proposed\s+memories \(2\)/);
const section=review.section;
const reviewed=section.children[0];
assert.match(text(reviewed),/Reviewed memories \(2\)/);
assert.ok(!reviewed.open);
assert.match(text(section),/Memory #2/);
const reject=nodes(section).find(n=>n.tag==="button"&&text(n).trim()==="Reject");
await reject.attrs.onclick({currentTarget:reject});
assert.match(text(review.section),/Proposed\s+memories \(2\)/);
assert.match(text(section),/Memory #4/);
assert.match(text(section),/#5\s+Claim 5/);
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
const current=nodes(view).find(n=>n.tag==="button"&&text(n).replace(/\s+/g," ").trim()==="Current 2");
assert.equal(current.attrs["aria-pressed"],"true");
assert.deepEqual(Array.from(context.rows,r=>r.id),["pending","judged"]);
const dismissed=nodes(view).find(n=>n.tag==="button"&&text(n).replace(/\s+/g," ").trim()==="Dismissed 2");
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
const dismissed=nodes(view).find(n=>text(n).replace(/\s+/g," ").trim()==="Dismissed 1");
assert.equal(dismissed.attrs["aria-pressed"],"true");
assert.deepEqual(Array.from(context.rows,r=>r.id),[id]);
assert.equal(vm.runInContext("state.openTask",context),id);

const currentView=await vm.runInContext('tasksView("completed")',context);
const current=nodes(currentView).find(n=>text(n).replace(/\s+/g," ").trim()==="Current 1");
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
assert.match(text(table({delivered:[1],created_count:2})),/1 memory recalled\s+·\s+2 created/);
assert.match(text(table({delivered:[],created_count:1})),/1 created/);
assert.equal(calls.length,0);
assert.doesNotMatch(text(table({dismissed:true})),/Assess with|Dismiss task/);
const missing=table({});
await click(missing,"Dismiss task");
assert.deepEqual(calls.pop(),["tasks/dismiss",{task:"task",dismissed:true}]);
assert.equal(paints,0);
const titled=table({first_query:"Attachment details",query_title:"Show A & B"});
assert.match(text(titled),/Show A & B/);
assert.doesNotMatch(text(titled),/Attachment details/);
assert.match(text(table({summary:{title:"Saved title"},query_title:"Prompt"})),/Saved title/);
await click(table({}),"Untitled task");
assert.equal(paints,1);
assert.equal(vm.runInContext("state.openTask",context),"task");
""")

    def test_task_history_omits_old_domain_reviews_and_catalog_prompts(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({domains:[]});
projectApi=async()=>[
  {id:"changed",confirmed_domains:["food"],domains_catalog_changed:true,scopes:[],
   domain_review:{status:"differs",suggestions:[{id:"training",reason:"Workout."}]}},
  {id:"failed",scopes:[],domain_review:{status:"failed",suggestions:[],error:"No transcript."}},
];
document.getElementById=()=>null;
`,context);
const view=await vm.runInContext("tasksView()",context);
const check=()=>{
  assert.match(text(view),/food/);
  assert.doesNotMatch(text(view),/Edit domains/);
  assert.doesNotMatch(text(view),/Revalidate|catalog changed|training|No transcript|Check again|Accept domains|Retry failed/);
};
check();
nodes(view).find(n=>n.attrs.id==="select-all").attrs.onclick();
check();
assert.match(text(view),/Dismiss selected \(2\)/);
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
  const detail=vm.runInContext("recordDetail(record,()=>{})",context);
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
projectApi=async path=>path==="approvals"?{commands:[],suggestions:[]}:[{id:9,status:"candidate",text:"A claim"}];
candidateCard=(record,skip,resolve)=>{
  globalThis.resolveCandidate=resolve;
  return h("article",{},record.text);
};
`,context);
const view=await vm.runInContext("reviewView()",context);
const tabs=nodes(view).find(n=>n.attrs?.["aria-label"]==="Memory views").children;
assert.deepEqual(tabs.map(n=>text(n).replace(/\s+/g," ").trim()),["Active 2","Needs attention 0","To review 1","Archived 1","All 4"]);
assert.equal(tabs[2].attrs["aria-pressed"],"true");
context.resolveCandidate();
assert.match(text(tabs[2]),/To review\s+0/);
assert.match(text(view),/A claim/);
tabs[3].attrs.onclick();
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
projectApi=async(path)=>{(globalThis.requests??=[]).push(path);if(path==="approvals")return {commands:[],suggestions:[]};return [
  {id:1,status:"candidate",text:"First candidate"},
  {id:2,status:"candidate",text:"Second candidate"}
];};
candidateCard=(record,skip)=>h("article",{},record.text,h("button",{onclick:skip},"Skip"));
`,context);
const view=await vm.runInContext("reviewView()",context);
assert.match(text(view),/First candidate/);
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Skip").attrs.onclick();
assert.match(text(view),/Second candidate/);
assert.deepEqual(Array.from(context.requests),["candidates","approvals"]);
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
projectApi=async path=>path==="approvals"?{commands:[],suggestions:[]}:[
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
let improved=false,approved=false;
recordAssistanceDialog=(_record,_reviewed,options)=>{improved=true;return options.reload();};
projectApi=async(path,options)=>{
  calls.push([path,options?.body]);
  if(path==="tasks?visibility=all")return [{id:"task",delivered:[],scopes:[]}];
  if(path.startsWith("tasks/produced"))return [
    {id:7,status:approved?"active":"candidate",preview:improved?"Improved claim.":"Verify this claim."},
    {id:8,status:"candidate",preview:"Leave this claim pending."},
    {id:9,status:approved?"superseded":"active",preview:"Prior claim."}
  ];
  if(path==="records/7/review")return {id:7,status:"candidate",kind:"fact",text:improved?"Improved claim. Full text.":"Verify this claim.",preview:improved?"Improved claim.":"Verify this claim.",scopes:"[]",record_version:improved?"v2":"v1"};
  if(path==="records/8/review")return {id:8,status:"candidate",kind:"fact",text:"Leave this claim pending.",preview:"Leave this claim pending.",scopes:"[]"};
  if(path==="records/7/verify"){approved=true;return {id:7,status:"active",text:"Improved claim.",revision_of:9};}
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
  "records/7/verify","tasks/produced?task=task","records/8/review"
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
  id, delivered:[], scopes:[], summary:{title:"Title "+id},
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
let confirm=await open("Dismiss selected");
assert.match(text(context.dialog),/Title first[\s\S]*Title third/);
nodes(context.dialog).find(n=>text(n).trim()==="Cancel"&&n.tag==="button").onclick();
assert.equal(requests.length,0);
assert.doesNotMatch(text(view),/Request assessments/);
assert.doesNotMatch(text(view),/Accept domains|Apply drafts/);
confirm=await open("Dismiss selected");
const box=nodes(context.dialog).find(n=>n.attrs.type==="checkbox");
box.checked=false;box.attrs.onchange();
await confirm.onclick();
assert.deepEqual(requests,[["tasks/dismiss",{task:"second",dismissed:true}],["tasks/dismiss",{task:"third",dismissed:true}]]);
assert.match(text(view),/Cannot dismiss/);
assert.deepEqual(nodes(view).filter(n=>n.attrs.id?.startsWith("task-select-")&&n.checked).map(n=>n.attrs.id),["task-select-first","task-select-second"]);
""")

    def test_an_automatic_summary_shows_changes_and_undo(self) -> None:
        self.run_frontend(r"""
const requests=[];context.requests=requests;
vm.runInContext(`let refuse=false;
projectApi=async(path,options)=>{requests.push([path,options?.body]);
  if(refuse){throw Object.assign(new Error("The task summary changed."),{recover:"regenerate"});}};
refreshChrome=()=>{};`,context);
const summary={title:"Fix",goal:"Export once.",current_state:"Pushed.",
  decisions:[],changes:[],validation:[],remaining:[]};
context.task={id:"task",summary,automatic_summary:{run:1,warning:"Extraction failed.",
  previous:{...summary,current_state:"Uncommitted."}}};
let reloads=0;context.reload=()=>{reloads++;};
const show=name=>vm.runInContext(name+"(task,reload)",context);
const click=(view,label)=>{
  const button=nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
  return button.attrs.onclick({currentTarget:button});
};
const saved=show("automaticSummary");
assert.match(text(saved),/updated this summary[\s\S]*Extraction failed\./);
assert.match(text(saved),/Current state\s+changed\s+Previous\s+Uncommitted\.\s+Current\s+Pushed\./);
await click(saved,"Undo");
assert.deepEqual(requests.pop(),["tasks/summary/draft",{task:"task",action:"undo",started:1}]);
assert.equal(reloads,1);
vm.runInContext("refuse=true",context);
await click(saved,"Undo");
assert.equal(reloads,2);
vm.runInContext("refuse=false",context);
context.task.automatic_summary={run:1,warning:null,previous:null};
assert.doesNotMatch(text(show("automaticSummary")),/What changed/);
context.task.automatic_summary=null;
assert.equal(show("automaticSummary"),null);

context.task.summary_draft={status:"running",started:1,error:null};
assert.match(text(show("summaryDraft")),/is drafting a summary/);
context.task.summary_draft={status:"failed",started:1,error:"Codex failed."};
const failed=show("summaryDraft");
assert.match(text(failed),/The summary draft failed\s+failed\s+Codex failed\./);
await click(failed,"Discard draft");
assert.deepEqual(requests.pop(),["tasks/summary/draft",{task:"task",action:"discard",started:1}]);
context.task.summary_draft=null;
assert.equal(show("summaryDraft"),null);
""")
