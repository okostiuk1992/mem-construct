"""Exercise Records navigation and destructive confirmation without a live store."""

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class RecordsHistoryFrontendTests(unittest.TestCase):
    def test_agent_note_editor_uses_the_captured_project_and_previous_note(
        self,
    ) -> None:
        self.run_frontend(r"""
const record = {id: 6, status: "active", record_version: "v1", user_note: "First"};
vm.runInContext('state.digest="original";projectApi=async(path,{body},digest)=>{globalThis.sent={path,body,digest};return {user_note:body.note}};',context);
const line = context.recallNote(record);
line.children[0].attrs.onclick();
vm.runInContext('state.digest="different"',context);
const field = nodes(context.dialog).find(n=>n.tag==="input");
assert.equal(field.maxLength,240);
field.value = "Updated";
await nodes(context.dialog).find(n=>text(n).trim()==="Save note").onclick();
assert.equal(context.sent.path,"records/6/note");
assert.equal(context.sent.digest,"original");
assert.equal(context.sent.body.previous,"First");
assert.equal(context.sent.body.record_version,"v1");
assert.equal(record.user_note,"Updated");
assert.match(text(line),/Updated/);
const matches = context.comparisons({text:"Refund after 7 days.",possible_duplicate:{id:5,similarity:0.87},
  related:[{id:5,relation:"conflict",text:"Refund after 9 days."}]}).filter(Boolean);
assert.equal(matches.length,1);
assert.match(text(matches[0]),/Possible conflict with #5/);
""")

    def test_domain_health_distinguishes_older_reports_from_insufficient_evidence(
        self,
    ) -> None:
        self.run_frontend(r"""
const item = {id: "app", name: "App", action: "background", impact: {tasks: 0}};
const card = () => context.domainRecommendation(item, {labeled: 5}, new Map(), "project", null, null);
assert.doesNotMatch(text(card()), /Insufficient replay evidence/);
item.overlap_confidence = {level: null, reason: "No task in the replay matched this domain."};
assert.match(text(card()), /Insufficient replay evidence/);
item.overlap_confidence = {level: "High", reason: "The replay removed this domain from 10 of 10 matching tasks."};
assert.match(text(card()), /High confidence in fewer overlapping matches/);
assert.match(text(card()), /10 of 10/);
""")

    def test_domain_health_reuses_reports_and_requires_a_preview(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.view = "domain-health";
globalThis.calls = [];
globalThis.window = {confirm: () => true};
const impact = {tasks: 0, current: {matching_tasks: 0}, background: {matching_tasks: 0}};
const local = {agent: "Claude", version: "v1", sample: "s1", tasks: 0, usage: {app: {active: 1, overlaps: []}}};
projectApi = async (path, options) => {
  calls.push(path);
  if (path === "catalog") { return {version: "v1", domains: [{id: "app", name: "App"}]}; }
  if (path === "tasks") { return []; }
  if (path.endsWith("/health")) { return local; }
  if (path.endsWith("/priorities")) {
    if (options.body.operation === "preview") { return {impact}; }
    return new Promise((resolve, reject) => { globalThis.fail = reject; });
  }
  globalThis.expectedAgent = options.body.agent;
  return {...local, labeled: 5, suggestions: [{action: "background", id: "app", name: "App", matched: 4, shared: 3, impact}]};
};
`, context);
let page = await context.domainHealthView();
const button = label => nodes(page).find(n => n.tag === "button" && text(n).trim().startsWith(label));
const check = () => nodes(page).find(n => n.attrs["aria-label"] === "Select App");
assert.ok(!context.calls.some(path=>path.endsWith("/analyze")));
button("Alias overlaps").attrs.onclick();
page = await context.domainHealthView();
assert.equal(button("Alias overlaps").attrs["aria-pressed"], "true");
await button("Analyze with Claude").onclick();
assert.equal(context.expectedAgent, "Claude");
page = await context.domainHealthView();
assert.equal(context.calls.filter(path=>path.endsWith("/analyze")).length, 1);
check().checked = true;
check().attrs.onchange();
await button("Preview changes").onclick();
assert.equal(context.calls.filter(path=>path.endsWith("/priorities")).length, 1);
const apply = button("Apply selected changes");
const back = button("← Back");
const saving = apply.onclick();
assert.ok(apply.disabled && back.disabled);
context.fail(new Error("The catalog changed."));
await saving;
assert.ok(!apply.disabled && !back.disabled);
back.attrs.onclick();
assert.ok(check().checked);
vm.runInContext('local.sample = "s2"', context);
page = await context.domainHealthView();
assert.match(text(page), /out of date/);
assert.ok(!check());
vm.runInContext('state.digest = "other"', context);
page = await context.domainHealthView();
assert.doesNotMatch(text(page), /Last review by/);
""")

    def test_inspector_keeps_the_list_and_links_related_memories(self) -> None:
        self.run_frontend(r"""
const page=vm.runInContext(`
state.openRecord=2;state.catalog={domains:[]};
globalThis.calls=0;projectApi=async()=>{calls++;return {};};
resizeHandle=()=>h("span");recordDetail=()=>h("div",{},"Evidence");
const sample={status:"active",scopes:'["r"]',text:"Refund"};
const rows=[{...sample,id:2},{...sample,id:3,text:"Related"},{...sample,id:4,scopes:'["s"]',text:"Unrelated"}];
const draw=()=>recordTable(rows,()=>{});
draw();draw()`,context);
await new Promise(resolve=>setImmediate(resolve));
// The inspector reads no task outcome.
assert.equal(context.calls,0);
const panel=nodes(page).find(n=>n.tag==="aside");
assert.equal(panel.attrs.id,"record-detail-2");
const toggle=nodes(page).find(n=>n.attrs.id==="record-toggle-2");
assert.equal(toggle.attrs["aria-expanded"],"true");
assert.equal(toggle.attrs["aria-controls"],panel.attrs.id);
assert.match(text(panel),/Related/);
assert.doesNotMatch(text(panel),/passed|verdict/);
assert.doesNotMatch(text(panel),/Unrelated/);
assert.equal(nodes(page).filter(n=>n.tag==="tr").length,4);
""")

    def run_frontend(self, assertions: str) -> None:
        source = (
            Path(__file__).parents[1] / "src/mem_construct/ui/interface/static/app.js"
        )
        harness = r"""
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const context = vm.createContext({document:{addEventListener(){},body:{append(node){context.dialog=node;}}}, URLSearchParams, setTimeout, clearTimeout, location:{hash:""}});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
vm.runInContext(`
h = (tag, attrs={}, ...children) => ({tag,attrs,children:children.flat(Infinity).filter(x=>x!=null&&x!==false),value:attrs.value||"",disabled:!!attrs.disabled,checked:!!attrs.checked,listeners:{},classList:{toggle(){}},querySelector(){return null;},
 contains(node){return this===node||this.children.some(child=>child?.contains?.(node));},
 closest(){return null;},append(...nodes){this.children.push(...nodes.flat(Infinity));},replaceChildren(...nodes){this.children=nodes.flat(Infinity);},
 setAttribute(key,value){this.attrs[key]=value;},addEventListener(key,fn){const old=this.listeners[key];this.listeners[key]=(...args)=>{old?.(...args);return fn(...args);};},focus(){},scrollIntoView(){},showModal(){},close(){this.closed=true;},remove(){}});
textField=(label,value)=>{const input=h("input");return {input,label:h("label",{},label,input)};};
const renderView=render;
refreshChrome=()=>{};say=()=>{};render=()=>{};
state.digest="project";state.judge="Codex";
`, context);
function nodes(node){return node && typeof node==="object" ? [node,...(node.children||[]).flatMap(nodes)] : [];}
function text(node){return typeof node==="string" ? node : [node.textContent||"",...(node.children||[]).map(text)].join(" ");}
(async()=>{ ASSERTIONS })().catch(error=>{console.error(error);process.exit(1);});
"""
        result = subprocess.run(
            ["node", "-e", harness.replace("ASSERTIONS", assertions), str(source)],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unchanged_record_domains_show_the_uncreated_draft(self) -> None:
        self.run_frontend(r"""
const notices=[];const saved=[];const writes=[];
context.notice=(message)=>notices.push(message);
context.saved=(record)=>saved.push(record);
context.write=(path,options)=>{writes.push(options.body);return {id:7,scopes:'["food"]'};};
const editor=vm.runInContext(`
state.catalog={domains:[{id:"food",name:"Food"}]};
say=(message)=>notice(message);
projectApi=(...args)=>write(...args);
recordDomainsEditor({id:7,scopes:'["unknown"]',record_version:"v1"},saved).node
`,context);
const all=nodes(editor);
all.find(n=>n.tag==="input"&&n.value==="unknown").checked=true;
const save=all.find(n=>n.tag==="button"&&text(n).trim()==="Save domains");
const draft=all.find(n=>n.tag==="details"&&n!==editor);
assert.ok(all.indexOf(save)<all.indexOf(draft));
await save.onclick();
assert.deepEqual(notices,["No domain changes to save."]);
nodes(draft).find(n=>n.tag==="input").value="new-domain";
await save.onclick();
assert.equal(draft.open,true);
assert.match(text(draft),/Select Create domain first/);
all.find(n=>n.tag==="input"&&n.value==="unknown").checked=false;
all.find(n=>n.tag==="input"&&n.value==="food").checked=true;
await save.onclick();
assert.equal(writes.length,0);
nodes(draft).find(n=>n.tag==="button"&&text(n).trim()==="Clear draft").onclick();
await save.onclick();
assert.deepEqual(Array.from(writes[0].scopes),["food"]);
assert.equal(saved[0].scopes,'["food"]');
""")

    def test_record_picker_preserves_assigned_ids_missing_from_cached_catalog(
        self,
    ) -> None:
        self.run_frontend(r"""
const picker=vm.runInContext(`
state.catalog={domains:[]};
domainPicker(["other-tab"])
`,context);
const missing=nodes(picker.node).find(n=>n.tag==="input"&&n.value==="other-tab");
assert.equal(missing.attrs.checked,true);
missing.checked=true;
picker.includeDomain({id:"other-tab",name:"Other tab"});
picker.includeDomain({id:"new-option",name:"New option"});
assert.equal(nodes(picker.node).find(n=>n.tag==="input"&&n.value==="other-tab"),missing);
assert.match(text(picker.node),/Other tab/);
assert.match(text(picker.node),/New option/);
assert.deepEqual(Array.from(picker.values()),["other-tab"]);
""")

    def test_record_domain_save_updates_filtered_list_and_counts_without_reload(
        self,
    ) -> None:
        self.run_frontend(r"""
let reads=0;
context.fetchRecords=async()=>{reads++;return [
  {id:7,status:"active",scopes:'["food"]'},
  {id:8,status:"active",scopes:'["food"]'}
];};
vm.runInContext(`
state.filters.domain="food";
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=fetchRecords;
recordTable=(rows,reload,paint,onSaved)=>{
  globalThis.rows=rows;
  globalThis.onSaved=onSaved;
  return h("div");
};
`,context);
const view=await vm.runInContext("recordsView()",context);
view.isConnected=true;
assert.match(text(view),/food \(removed\)/);
context.onSaved({id:7,status:"active",scopes:'["food","training"]'},context.rows[0]);
assert.equal(context.rows[0].scopes,'["food","training"]');
context.onSaved({id:7,status:"active",scopes:'["training"]'},context.rows[0]);
assert.deepEqual(Array.from(context.rows,r=>r.id),[8]);
assert.ok(nodes(view).some(n=>n.tag==="button"&&n.textContent==="Active (1)"));
assert.equal(reads,1);
""")

    def test_records_page_shows_domain_issues_and_filters_them(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async()=>[
  {id:1,status:"active",scopes:'["gone"]',missing_domains:["gone"],scopes_catalog_changed:true},
  {id:2,status:"active",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:true},
  {id:3,status:"active",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:false},
  {id:4,status:"forgotten",scopes:'["gone"]',missing_domains:["gone"],scopes_catalog_changed:true},
];
recordTable=(rows)=>{globalThis.rows=rows;return h("div");};
`,context);
const view=await vm.runInContext("recordsView()",context);
assert.match(text(view),/Lookups for new domains cannot recall/);
assert.ok(nodes(view).some(n=>n.tag==="button"&&text(n).trim()==="Catalog changed (1)"));
assert.deepEqual(Array.from(context.rows,r=>r.id),[1,2,3]);
const filter=nodes(view).find(n=>n.tag==="label"&&text(n).includes("Domain status"));
const issue=filter.children[1];
assert.equal(Boolean(filter.hidden),false);
assert.deepEqual(issue.children.map(o=>text(o).trim()),["All","Removed domain (1)","Catalog changed (1)"]);
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Removed domain (1)").attrs.onclick();
assert.deepEqual(Array.from(context.rows,r=>r.id),[1]);
assert.equal(issue.value,"missing");
assert.match(text(view),/1 memory\s+Removed domain/);
issue.value="changed";issue.listeners.change();
assert.deepEqual(Array.from(context.rows,r=>r.id),[2]);
assert.match(text(view),/1 memory\s+Older catalog/);
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Clear filter").attrs.onclick();
assert.deepEqual(Array.from(context.rows,r=>r.id),[1,2,3]);
assert.equal(issue.value,"");
""")

    def test_memory_toolbar_revalidates_only_visible_selected_rows(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
document.getElementById=()=>null;
state.filters.issue="changed";
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async()=>Array.from({length:24},(_,id)=>({
  id,text:"Sample",kind:"rule",status:"active",scopes:'["a"]',scopes_catalog_changed:id!==23,
  domain_review:id===22?{status:"failed",error:"Timeout"}:null
}));
startRevalidation=(subject,chosen)=>{globalThis.ids=chosen.map(row=>row.id);};
`,context);
const view=await vm.runInContext("recordsView()",context);
const button=label=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
const box=id=>nodes(view).find(n=>n.attrs.id==="record-select-"+id);
const select=id=>box(id).attrs.onchange({currentTarget:{checked:true}});
assert.ok(button("Revalidate first 20 memories"));
assert.ok(box(22).disabled);
button("Select first 20").attrs.onclick();
assert.ok(box(20).disabled);
assert.ok(button("Revalidate selected (20)"));
assert.ok(!button("Revalidate first 20 memories"));
button("Clear selection").attrs.onclick();
button("Clear filter").attrs.onclick();
select(23);select(1);
button("Catalog changed (22)").attrs.onclick();
assert.ok(!box(23));
button("Revalidate selected (1)").attrs.onclick();
assert.deepEqual(Array.from(context.ids),[1]);
""")

    def test_retry_visible_failures_stops_when_node_is_missing(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.filters.issue="changed";
loadCatalog=async()=>({domains:[],kinds:[]});
const failure={status:"failed",error:"Codex exited with status 127: env: node: No such file or directory"};
const rows=Array.from({length:24},(_,id)=>({
  id,text:"Sample",kind:"rule",status:"active",scopes:'["a"]',scopes_catalog_changed:id!==0,
  domain_review:id===1?null:failure
}));
projectApi=async()=>rows;
globalThis.missing=true;
RECORD_DOMAINS.revalidate=async(digest,item)=>{
  calls.push(item.id);
  return {review:missing?failure:{status:"agrees"}};
};
`,context);
const view=await vm.runInContext("recordsView()",context);
const retry=()=>nodes(view).find(n=>n.tag==="button"&&text(n).trim().startsWith("Retry"));
assert.match(text(view),/could not find Node.js/);
assert.match(text(retry()),/Retry first 20 failed/);
await retry().attrs.onclick();
assert.deepEqual(calls,[2]);
assert.match(text(view),/skipped 19 memories/);
context.missing=false;
calls.length=0;
await retry().attrs.onclick();
assert.deepEqual(calls,Array.from({length:20},(_,i)=>i+2));
assert.match(text(retry()),/Retry failed \(2\)/);
await retry().attrs.onclick();
assert.deepEqual(calls.slice(-2),[22,23]);
assert.ok(!retry());
""")

    def test_records_page_revalidates_records_with_domain_issues(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
document.getElementById=()=>null;
state.digest="d";
loadCatalog=async()=>({domains:[{id:"food",name:"Food"},{id:"training",name:"Training"}],kinds:[]});
state.catalog={domains:[{id:"food",name:"Food"},{id:"training",name:"Training"}]};
globalThis.served=[
  {id:1,text:"Gone",status:"active",record_version:"v1",scopes:'["gone"]',missing_domains:["gone"],scopes_catalog_changed:true},
  {id:2,text:"Older",status:"candidate",record_version:"v2",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:true},
  {id:3,text:"Fine",status:"active",record_version:"v3",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:false},
  {id:4,text:"Failed",status:"active",record_version:"v4",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:true,
   domain_review:{status:"failed",suggestions:[],error:"Codex timed out."}},
  {id:5,text:"Archived",status:"forgotten",record_version:"v5",scopes:'["gone"]',missing_domains:["gone"],scopes_catalog_changed:true},
];
api=async(path,options)=>{
  calls.push([path.split("/").slice(2).join("/"),options?.body]);
  if(path.includes("/domains/revalidate"))return {review:{status:"differs",suggestions:[{id:"training",reason:"Workouts."}]}};
  if(path.startsWith("projects/d/records?"))return served;
  return {};
};
projectApi=(path,options)=>api("projects/d/"+path,options);
recordTable=(rows,reload,paint,onSaved,selection)=>{globalThis.selection=selection;globalThis.rows=rows;return h("div");};
`,context);
const view=await vm.runInContext('state.recordTab="all";recordsView()',context);
assert.doesNotMatch(text(view),/Revalidate domains \(0\)/);
assert.match(text(view),/Codex failed for 1 memory\. A revalidation skips them\./);
calls.length=0;
nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Revalidate 2 memories").attrs.onclick();
await new Promise(resolve=>setTimeout(resolve,0));
assert.deepEqual(calls.map(([p])=>p).filter(p=>p.includes("revalidate")),["records/1/domains/revalidate","records/2/domains/revalidate"]);

calls.length=0;
const record=vm.runInContext("served[1]",context);
const result=vm.runInContext("revalidationResult(RECORD_DOMAINS,served[1],async()=>{})",context);
nodes(result).find(n=>n.tag==="button"&&text(n).trim()==="Review").attrs.onclick({stopPropagation(){},currentTarget:null});
assert.match(text(context.dialog),/Older\s+#2[\s\S]*Current:\s+Food\s+Suggested:\s+Training/);
await nodes(context.dialog).find(n=>n.tag==="button"&&text(n).trim()==="Apply suggested domains").onclick();
assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),
  ["records/2/scope",{scopes:["training"],expect:"candidate",record_version:"v2"}]);

calls.length=0;
const failed=vm.runInContext("revalidationResult(RECORD_DOMAINS,served[3],async()=>{})",context);
assert.match(text(failed),/Codex failed\s+Codex timed out\./);
record.domain_review={status:"differs",suggestions:[]};
const keepRow=vm.runInContext("revalidationResult(RECORD_DOMAINS,served[1],async()=>{})",context);
nodes(keepRow).find(n=>n.tag==="button"&&text(n).trim()==="Review").attrs.onclick({stopPropagation(){},currentTarget:null});
assert.match(text(context.dialog),/Codex found no catalog domain for this memory\./);
await nodes(context.dialog).find(n=>n.tag==="button"&&text(n).trim()==="Keep current domains").onclick();
assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),["records/2/domains/keep",{}]);
const keep=nodes(keepRow).find(n=>n.tag==="button"&&text(n).trim()==="Keep current");
await keep.attrs.onclick({currentTarget:keep,stopPropagation(){}});
assert.deepEqual(JSON.parse(JSON.stringify(calls[1])),["records/2/domains/keep",{}]);
""")

    def test_verification_drafts_belong_to_one_project_and_version(self) -> None:
        self.run_frontend(r"""
const show=vm.runInContext(`
state.catalog={domains:[]};
const field=textField;
textField=(...args)=>{
  const result=field(...args);
  result.input.setSelectionRange=()=>{};
  return result;
};
(digest,version,id=7)=>{
  state.digest=digest;
  return candidateCard({id,record_version:version,kind:"fact",status:"candidate",scopes:"[]"},()=>{},()=>{});
}
`,context);
const proof=card=>nodes(card).find(n=>n.attrs["data-proof"]==="");
const input=proof(show("first","v1"));
input.value="Checked the source";
input.listeners.input();
assert.equal(proof(show("second","v1")).value,"");
assert.equal(proof(show("first","v2")).value,"");
assert.equal(proof(show("first","v1",8)).value,"");
assert.equal(proof(show("first","v1")).value,input.value);
""")

    def test_review_candidate_renders_the_shared_domain_editor(self) -> None:
        self.run_frontend(r"""
const card=vm.runInContext(`
state.catalog={domains:[]};
const field=textField;
textField=(...args)=>{
  const result=field(...args);
  result.input.setSelectionRange=()=>{};
  return result;
};
candidateCard({id:7,kind:"fact",status:"candidate",scopes:'["unknown"]'},()=>{},()=>{})
`,context);
const editor=nodes(card).find(n=>n.tag==="details"&&n.attrs.class==="domain-editor");
const controls=nodes(editor);
const picker=controls.find(n=>n.attrs.class==="domain-picker");
const save=controls.find(n=>n.tag==="button"&&text(n).trim()==="Save domains");
const catalog=controls.find(n=>n.tag==="summary"&&text(n).trim()==="Add to the project catalog");
assert.ok(controls.indexOf(picker)<controls.indexOf(save));
assert.ok(controls.indexOf(save)<controls.indexOf(catalog));
""")

    def test_a_candidate_is_edited_without_a_judge_request(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.catalog={domains:[]};
const field=textField;
textField=(...args)=>{const f=field(...args);f.input.setSelectionRange=()=>{};f.input.value=args[1]||"";f.label.attrs.title=args[0];return f;};
globalThis.calls=[];globalThis.reloads=0;globalThis.failure=null;
projectApi=async(path,{body},digest)=>{calls.push({path,body,digest});if(failure){throw new Error(failure);}return {};};
`,context);
const record={id:7,record_version:"v1",kind:"fact",status:"candidate",scopes:"[]",text:"Old claim.",evidence:"Seen.",
  proposed_example:"Proposed before.",example:"Verified before.",proposed_check:["make","old"],saved_check:["make","test"]};
const reload=()=>{context.reloads++;};
const edit=view=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Edit");
const views=[context.candidateCard(record,()=>{},()=>{},reload)];
assert.equal(edit(context.recordDetail({...record,status:"active"},reload,()=>{})),undefined);
for(const view of views){
  context.calls.length=0;context.reloads=0;
  vm.runInContext('state.digest="project"',context);
  edit(view).attrs.onclick();
  const dialog=context.dialog;
  const input=title=>nodes(nodes(dialog).find(n=>n.attrs?.title===title)).find(n=>n.tag==="input");
  const save=nodes(dialog).find(n=>n.tag==="button"&&text(n).trim()==="Save changes");
  assert.equal(input("Example (optional)").value,"Verified before.");
  assert.equal(input("Check (optional)").value,'["make","test"]');
  await save.onclick();
  assert.match(text(dialog),/Change at least one field/);
  input("Claim").value=" New claim. ";
  input("Check (optional)").value="make test";
  await save.onclick();
  assert.match(text(dialog),/JSON array/);
  assert.equal(context.calls.length,0);
  input("Check (optional)").value="";
  context.failure="The record changed.";
  await save.onclick();
  assert.match(text(dialog),/The record changed/);
  assert.equal(input("Claim").value," New claim. ");
  assert.equal(save.disabled,false);
  assert.ok(!dialog.closed);
  context.failure=null;
  await save.onclick();
  const {path,body,digest}=context.calls.at(-1);
  assert.equal(path,"records/7/edit");
  assert.equal(digest,"project");
  assert.equal(JSON.stringify(body),JSON.stringify({text:"New claim.",evidence:"Seen.",example:"Verified before.",check:null,record_version:"v1"}));
  assert.ok(dialog.closed);
  dialog.attrs.onclose();
  assert.equal(context.reloads,1);

  // After a refusal of an old version, closing the dialog loads the current memory.
  edit(view).attrs.onclick();
  const refused=context.dialog;
  refused.attrs.onclose();
  assert.equal(context.reloads,1);
  nodes(nodes(refused).find(n=>n.attrs?.title==="Claim")).find(n=>n.tag==="input").value="Other.";
  context.projectApi=async()=>{throw Object.assign(new Error("The record changed."),{code:"record_changed"});};
  await nodes(refused).find(n=>n.tag==="button"&&text(n).trim()==="Save changes").onclick();
  refused.attrs.onclose();
  assert.equal(context.reloads,2);
  vm.runInContext('projectApi=async(path,{body},digest)=>{calls.push({path,body,digest});if(failure){throw new Error(failure);}return {};}',context);
}
""")

    def test_a_failed_check_keeps_its_place_beside_a_changed_source(self) -> None:
        self.run_frontend(r"""
const project={digest:"p",name:"P",root:"/p",records:{active:1}};
const review={id:1,status:"active",text:"Claim.",created:null};
const feeds=new Map([["p",{aliases:[],tasks:[],reviews:[
  {...review,check_failed:true,source_removed:true},{...review,id:2,check_failed:false,source_removed:true}]}]]);
const all=text(context.overviewPanels([project],feeds,true,null));
assert.match(all,/Failed check/);
assert.match(all,/Source changed/);
const failed=nodes(context.overviewPanels([project],feeds,true,{id:"failed"})).filter(n=>n.attrs?.class==="inbox-row");
assert.equal(failed.length,1);
assert.match(failed[0].attrs.href,/record=1&/);
""")

    def test_a_removed_source_line_is_flagged_and_can_be_replaced(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.catalog={domains:[]};
const field=textField;
textField=(...args)=>{const f=field(...args);f.input.setSelectionRange=()=>{};f.input.value=args[1]||"";f.label.attrs.title=args[0];return f;};
globalThis.calls=[];globalThis.reloads=0;
projectApi=async(path,{body},digest)=>{calls.push({path,body,digest});return {};};
`,context);
const current={path:"app/manifest.json",line:'"run_at": "document_idle"',state:"current",commit:null};
const removed={...current,state:"removed",commit:"abcdef0123456789"};
const record={id:7,record_version:"v1",kind:"fact",status:"candidate",scopes:"[]",text:"Claim.",evidence:"Seen.",
  source_lines:[removed],source_removed:true};
const reload=()=>{context.reloads++;};
const button=(view,label)=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
for(const view of [context.candidateCard(record,()=>{},()=>{},reload),context.recordDetail({...record,status:"active"},reload,()=>{})]){
  assert.match(text(view),/Source changed/);
  assert.match(text(view),/Removed in abcdef0123/);
  context.calls.length=0;context.reloads=0;
  button(view,"Edit source lines").attrs.onclick();
  const input=nodes(nodes(context.dialog).find(n=>n.attrs?.title==="Source lines")).find(n=>n.tag==="input");
  assert.equal(input.value,'app/manifest.json: "run_at": "document_idle"');
  const save=button(context.dialog,"Save source lines");
  input.value="no separator";
  await save.onclick();
  assert.match(text(context.dialog),/PATH: TEXT/);
  assert.equal(context.calls.length,0);
  input.value='app/manifest.json: "run_at": "document_end"\n\n';
  await save.onclick();
  context.dialog.attrs.onclose();
  assert.equal(JSON.stringify(context.calls),JSON.stringify([{path:"records/7/source-lines",body:{
    lines:[{path:"app/manifest.json",line:'"run_at": "document_end"'}],
    previous:[{path:"app/manifest.json",line:'"run_at": "document_idle"'}]},digest:"project"}]));
  assert.equal(context.reloads,1);
}
const fine=context.candidateCard({...record,source_lines:[current],source_removed:false},()=>{},()=>{},reload);
assert.doesNotMatch(text(fine),/Source changed|Removed in/);
assert.ok(button(context.candidateCard({...record,source_lines:[],source_removed:false},()=>{},()=>{},reload),"Add source lines"));
assert.equal(context.reviewSuggested(record),true);
""")

    def test_manual_steps_replace_the_suggested_command_in_both_views(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.catalog={domains:[]};const field=textField;textField=(...args)=>{const f=field(...args);f.input.setSelectionRange=()=>{};f.input.value=args[1];return f;};',context);
const manual="Run the resolver test with `mode=mixed`.";
const record={id:7,kind:"fact",status:"candidate",scopes:"[]",proposed_check:[manual],
  manual_check:manual,proposed_example:"Use `test@example.com`."};
assert.equal(context.automatedCheckLabel(record),"Manual verification");
for(const view of [context.candidateCard(record,()=>{},()=>{}),context.recordDetail(record,()=>{},()=>{})]){
  assert.match(text(view),/Manual verification/);
  assert.doesNotMatch(text(view),/memc check|Copy command/);
  const code=nodes(view).filter(n=>n.tag==="code").map(n=>text(n).trim());
  assert.ok(code.includes("mode=mixed"));
  const example=nodes(view).some(n=>n.tag==="input"&&n.value==="Use `test@example.com`.");
  assert.ok(example||code.includes("test@example.com"));
}
""")

    def test_candidate_shows_the_claim_example_and_check_before_the_details(
        self,
    ) -> None:
        self.run_frontend(r"""
const card=(record)=>{context.record=record;return vm.runInContext(`
state.catalog={domains:[]};
textField=(label,value)=>{const input=h("input",{value});input.setSelectionRange=()=>{};return {input,label:h("label",{},label,input)};};
candidateCard({id:7,record_version:"v1",kind:"rule",status:"candidate",scopes:"[]",text:"The claim.",evidence:"The evidence.",
  proposed_example:"1 gives 2.",proposed_check:["make","test -k x"],task:"long-task-id",...record},()=>{},()=>{})
`,context);};
const match={id:5,text:"Another claim.",similarity:0.75};
const view=card({task_title:"Fix refunds",possible_duplicate:match});
const shown=text(view);
const order=["Fix refunds","The claim.","Similar to #5","1 gives 2.","The evidence.","memc check '--example=1 gives 2.' 7 -- make 'test -k x'","Add note for agents"].map(part=>shown.indexOf(part));
assert.ok(order.every((at,i)=>at>(i?order[i-1]:-1)),String(order));
assert.equal(shown.split("The claim.").length,2);
assert.doesNotMatch(shown,/0\.75|uplicate|long-task-id/);
assert.match(text(card({})),/Open task\s+long-task-id/);
assert.match(text(card({related:[{...match,relation:"duplicate"}]})),/Same claim as #5/);
assert.match(text(card({related:[{...match,relation:"conflict"}]})),/Possible conflict with #5/);
// Without the claim on the page, the comparison shows both texts.
assert.match(text(vm.runInContext("comparisons",context)({text:"The claim.",possible_duplicate:match})[0]),/This memory\s+The\s+claim/);
""")

    def test_agent_task_leaves_the_confirmation_to_the_user(self) -> None:
        self.run_frontend(r"""
const result={review:{reason:"No assertion.",missing_evidence:"A boundary test."},verification:"Check day 42."};
const record={id:7,kind:"rule",status:"candidate",text:"The claim.",evidence:"The evidence.",
  proposed_example:"Day 42 isn't late.",user_note:"Private note."};
const task=context.agentTask(record,result);
for(const part of ["## Claim\nThe claim.","## Submitted evidence\nThe evidence.","## Review\nNo assertion.",
  "## Missing evidence\nA boundary test.","Do not run `memc check`","The user can paste them as proof"]){assert.ok(task.includes(part),part);}
assert.doesNotMatch(task,/Private note|Open questions|undefined|null/);
assert.ok(task.endsWith(`memc check '--example=Day 42 isn'\\''t late.' 7 -- TEST_COMMAND`),task.slice(-120));
const active=context.agentTask({...record,status:"active",proposed_example:null,example:"Verified."},result);
assert.match(active,/## Example\nVerified\./);
assert.ok(active.endsWith("memc check 7 -- TEST_COMMAND"));
const stale=context.agentTask({...record,proposed_review:{reason:"Old reason.",stale:true}});
assert.match(stale,/## Earlier review .*\nOld reason\./);
// A control character must not reach the terminal. A leading dash must not look like an option.
const command=example=>context.checkCommand(record,["make"],example);
assert.equal(command("a\u001b[201~\u0003\u202eb\nc"),"memc check '--example=a [201~  b\nc' 7 -- make");
assert.equal(command("--verbose"),"memc check --example=--verbose 7 -- make");
""")

    def test_the_claim_shows_the_rule_before_its_condition_and_exceptions(self) -> None:
        self.run_frontend(r"""
const parts=value=>{const {lead,details}=context.claimParts(value);return [lead,...details.map(n=>text(n).trim().replace(/\s+/g," "))];};
assert.deepEqual([...parts("Applies when tax applies. Refunds round down. See app.js 4.4.2 for `round`.\nExceptions: Gift cards.")],
  ["Refunds round down.","Applies when tax applies.","See app.js 4.4.2 for round .","Exceptions: Gift cards."]);
assert.deepEqual([...parts("A.\nExceptions: B.\nExceptions: C.")],["A.","Exceptions: B. Exceptions: C."]);
assert.deepEqual([...parts("One claim")],["One claim"]);
assert.deepEqual([...parts("Applies when tax applies.")],["Applies when tax applies."]);
assert.deepEqual([...parts(undefined)],[""]);
""")

    def test_approve_needs_typed_proof_only_for_a_memory_with_a_warning(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.catalog={domains:[]};
const field=textField;
textField=(...args)=>{
  const result=field(...args);
  result.input.setSelectionRange=()=>{};
  result.input.value=args[1];
  result.input.focus=()=>{globalThis.focused=args[0];};
  return result;
};
act=(_,work)=>work();
globalThis.calls=[];
projectApi=async(path,options)=>{calls.push([path,options.body]);return {id:7,status:"active"};};
`,context);
const record={id:7,kind:"rule",status:"candidate",scopes:"[]",record_version:"v1",text:"The claim.",
  evidence:"12 tests passed.",proposed_example:"1 gives 2."};
const card=change=>context.candidateCard({...record,...change},()=>{},()=>{});
const approve=view=>nodes(view).find(n=>n.attrs?.["data-approve"]==="").attrs.onclick({});
const section=view=>nodes(view).find(n=>n.tag==="details"&&text(n).includes("Check the claim first"));
const review={accept:true,evidence:"Seen.",stale:false,record_version:"v1"};
const match={id:5,text:"Another claim."};

for(const change of [{},{proposed_review:review},{newer_claim:match}]){
  const view=card(change);
  assert.equal(section(view).attrs.open,false);
  await approve(view);
  const [path,body]=context.calls.pop();
  assert.equal(path,"records/7/verify");
  assert.deepEqual({...body},{submitted_evidence:true,
    example:"1 gives 2.",expect:"candidate",record_version:"v1"});
}
for(const change of [{source_removed:true},{proposed_review:{...review,accept:false,stale:true}}]){
  const view=card({...change,approval_needs_proof:true});
  assert.equal(section(view).attrs.open,true);
  context.focused=null;
  await assert.rejects(approve(view),/Enter what you checked/);
  assert.equal(context.focused,"What did you verify?");
  assert.equal(context.calls.length,0);
  nodes(view).find(n=>n.attrs?.["data-proof"]==="").value="Read the source.";
  await approve(view);
  assert.equal(context.calls.pop()[1].proof,"Read the source.");
}
assert.match(text(card({newer_claim:match})),/Possibly out of date\. The same task later submitted #5/);
// One later claim appears once, although the wording also matches.
assert.equal(nodes(card({newer_claim:match,possible_duplicate:match,related:[{...match,relation:"complement"}]}))
  .filter(n=>/^similar-memory/.test(n.attrs?.class)).length,1);
const domains=change=>nodes(card(change)).find(n=>n.tag==="details"&&text(n).includes("Domains, source lines and note")&&!text(n).includes("Check the claim first"));
assert.ok(!domains({}).attrs.open);
assert.ok(domains({suggested_domains:["refunds"]}).attrs.open);
const stale=nodes(card({proposed_review:{...review,stale:true}})).find(n=>n.tag==="details"&&text(n).includes("Earlier Codex recommendation"));
assert.ok(!stale.attrs.open);
""")

    def test_the_inspector_shows_only_the_actions_of_the_status(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.catalog={domains:[]};act=(_,work)=>work();',context);
const copied=[];
context.navigator={clipboard:{writeText:async value=>copied.push(value)}};
const base={id:7,kind:"fact",scopes:"[]",text:"The claim.",evidence:"Seen.",task:"t",source_lines:[]};
const detail=change=>context.recordDetail({...base,...change},()=>{},()=>{});
const bar=view=>nodes(nodes(view).find(n=>n.attrs?.class==="actions inspector-actions"))
  .filter(n=>n.tag==="button"&&!n.attrs.hidden).map(n=>text(n).trim());
const more=view=>nodes(view).find(n=>n.tag==="details"&&text(n.children[0]).trim()==="More");
const verify=view=>nodes(view).find(n=>n.tag==="summary"&&text(n).trim()==="Verify again with proof");
assert.deepEqual(bar(detail({status:"active"})),["Ask Codex","Archive"]);
assert.deepEqual(bar(detail({status:"candidate"})),["Review"]);
assert.deepEqual(bar(detail({status:"forgotten",previous:"active"})),["Restore"]);
assert.equal(verify(detail({status:"candidate"})),undefined);
const healthy=detail({status:"active"}),flagged=detail({status:"active",source_removed:true});
assert.ok(more(healthy).contains(verify(healthy)));
assert.ok(!more(flagged).contains(verify(flagged)));
const domains=view=>nodes(view).find(n=>n.tag==="summary"&&/^Edit domains/.test(text(n).trim()));
const moved=detail({status:"active",missing_domains:["old"]});
assert.ok(more(healthy).contains(domains(healthy)));
assert.ok(!more(moved).contains(domains(moved)));

const chat=view=>nodes(view).find(n=>n.tag==="button"&&/^Resume/.test(text(n).trim()));
for(const [agent,session,command] of [["claude","2f39-a","claude --resume 2f39-a"],["codex","01a2","codex resume 01a2"]]){
  for(const view of [detail({status:"active",chat:{agent,session}}),detail({status:"candidate",chat:{agent,session}})]){
    await chat(view).attrs.onclick({});
    assert.equal(copied.pop(),command);
  }
}
for(const value of [null,{agent:"agy",session:"1"},{agent:"claude",session:"--help"},{agent:"claude",session:"a; b"}]){
  assert.equal(chat(detail({status:"active",chat:value})),undefined);
}
""")

    def test_candidate_shows_proof_and_decisions_without_a_toggle(self) -> None:
        self.run_frontend(r"""
const copied=[];
context.navigator={clipboard:{writeText:async value=>copied.push(value)}};
const said=[];context.said=said;
const [card,detail,active]=vm.runInContext(`
state.catalog={domains:[]};
say=message=>said.push(message);
act=(_,work)=>work();
const field=textField;
textField=(...args)=>{
  const result=field(...args);
  result.input.setSelectionRange=()=>{};
  result.input.focus=()=>{globalThis.focused=args[0];};
  result.input.value=args[1];
  return result;
};
const record={id:7,kind:"rule",status:"candidate",scopes:'["unknown"]',text:"The claim.",evidence:"The evidence.",
  proposed_check:["make","test"],proposed_example:""};
globalThis.record=record;globalThis.reloads=0;const reload=()=>{reloads++;};
[candidateCard(record,()=>{},()=>{},reload),recordDetail({...record,status:"active",saved_check:["make","old"]},reload,()=>{}),
  recordDetail({...record,status:"active",saved_check:["make","old"]},()=>{},()=>{})]
`,context);
const buttons=view=>nodes(view).filter(n=>n.tag==="button").map(n=>text(n).trim());
const button=(view,label)=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
const input=(view,label)=>nodes(nodes(view).find(n=>n.tag==="label"&&text(n).includes(label))).find(n=>n.tag==="input");
const closedAround=(view,node)=>nodes(view).filter(n=>n.tag==="details"&&!n.attrs.open&&n.contains(node)).length;
const checks=nodes(card).find(n=>n.tag==="details"&&text(n).includes("Check the claim first"));
const bar=nodes(card).find(n=>n.attrs.class==="actions review-actions");
assert.deepEqual(buttons(bar),["Edit","Reload memory","Skip","Reject","Approve"]);
assert.equal(button(card,"Approve").attrs.class,"primary");
// The rule has no example, so the section with the required field is open.
assert.equal(closedAround(card,input(card,"Example (required)")),0);
for(const label of ["Ask Codex","Copy task for agent","Copy command"]){assert.ok(checks.contains(button(card,label)),label);}
for(const view of [card,detail,active]){assert.doesNotMatch(buttons(view).join(),/Run|Recheck|Verify…|Hide fields/);}

// A rule needs an example before the user copies its command.
for(const [view,label] of [[card,"Example (required)"]]){
  context.focused=null;
  const section={open:false};
  input(view,label).closest=()=>section;
  await assert.rejects(button(view,"Copy command").attrs.onclick({}),/Enter an example/);
  assert.equal(context.focused,label);
  assert.equal(section.open,true);
  assert.deepEqual(copied,[]);
  assert.equal(button(view,"Reload memory").attrs.hidden,true);
  const example=input(view,label);
  example.value="1 isn't 2.";
  example.listeners.input();
  const command=`memc check '--example=1 isn'\\''t 2.' 7 -- make test`;
  assert.ok(nodes(view).some(n=>n.tag==="code"&&n.textContent===command));
  await button(view,"Copy command").attrs.onclick({});
  assert.equal(copied.pop(),command);
  const before=context.reloads;
  assert.equal(button(view,"Reload memory").hidden,false);
  await button(view,"Reload memory").attrs.onclick({});
  assert.equal(context.reloads,before+1);
}
await button(detail,"Copy command").attrs.onclick({});
assert.equal(copied.pop(),"memc check 7 -- make test");
assert.equal(button(detail,"Reload memory").hidden,false);
button(card,"Reload memory").hidden=true;
await button(card,"Copy task for agent").attrs.onclick({});
assert.equal(button(card,"Reload memory").hidden,false);
const task=copied.pop();
// A reload keeps the text that the user typed in the inspector.
input(detail,"Proof: what you checked").value="Read the test.";
input(detail,"Proof: what you checked").listeners.input();
input(detail,"Verified example").value="1 isn't 2.";
input(detail,"Replaces active memory ID").value="3";
input(detail,"Replaces active memory ID").listeners.input();
const reopened=context.recordDetail({...context.record,status:"active"},()=>{},()=>{});
assert.equal(input(reopened,"Proof: what you checked").value,"Read the test.");
assert.equal(input(reopened,"Verified example").value,"1 isn't 2.");
assert.equal(input(reopened,"Replaces active memory ID").value,"3");
// A task that the user copies in the assessment dialog also shows the button.
context.recordAssistanceDialog=(_record,_reviewed,options)=>options.copied();
const plain={...context.record,id:8,proposed_check:null};
for(const view of [context.candidateCard(plain,()=>{},()=>{}),context.recordDetail({...plain,status:"active"},()=>{},()=>{})]){
  assert.equal(button(view,"Reload memory").attrs.hidden,true);
  await button(view,"Ask Codex").attrs.onclick({});
  assert.equal(button(view,"Reload memory").hidden,false);
}
for(const part of ["## Claim\nThe claim.","## Example\n1 isn't 2.","## Suggested check\nmake test"]){assert.ok(task.includes(part),part);}

assert.ok(nodes(active).some(n=>n.tag==="code"&&n.textContent==="memc check 7 -- make test"));
assert.match(text(active),/memc recheck 7/);
""")

    def test_accept_recommendation_saves_the_evidence_of_the_judge_as_proof(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.catalog={domains:[]};
const field=textField;
textField=(...args)=>{
  const result=field(...args);
  result.input.setSelectionRange=()=>{};
  result.input.value=args[1];
  return result;
};
act=(_,work)=>work();
globalThis.calls=[];
projectApi=async(path,options)=>{calls.push([path,options.body]);return {id:7,status:"active"};};
`,context);
const review={accept:true,reason:"Tests pass.",evidence:"12 tests passed.",stale:false,record_version:"v1"};
const record={id:7,kind:"rule",status:"candidate",scopes:'["unknown"]',record_version:"v1",
  proposed_example:"1 gives 2.",proposed_review:review,review_history:[]};
const button=view=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Accept recommendation");
const views=item=>[context.candidateCard(item,()=>{},()=>{})];
const [card]=views(record);
await button(card).attrs.onclick({});
const [path,body]=context.calls.pop();
assert.equal(path,"records/7/verify");
assert.deepEqual({...body},{proof:"Accepted the judge recommendation: 12 tests passed.",
  example:"1 gives 2.",expect:"candidate",record_version:"v1"});
// The inspector sends a candidate to the review card.
assert.equal(button(context.recordDetail(record,()=>{},()=>{})),undefined);
for(const change of [{accept:false},{stale:true},{record_version:null}]){
  for(const view of views({...record,proposed_review:{...review,...change}})){assert.equal(button(view),undefined);}
}
for(const view of views({...record,proposed_review:null})){assert.equal(button(view),undefined);}

assert.match(text(card),/saves this evidence as its proof/);
assert.match(text(views({...record,proposed_review:{...review,stale:true}})[0]),/Ask Codex for a new review on To review/);
assert.match(text(context.proposedReview(review)),/Close this dialog to accept the recommendation/);

context.recordAssistanceDialog=(_,reviewed)=>reviewed({...record});
const asked=context.candidateCard({...record,proposed_review:null},()=>{},()=>{});
nodes(asked).find(n=>n.tag==="button"&&text(n).trim()==="Ask Codex").attrs.onclick();
assert.ok(button(asked));
""")

    def test_record_domain_save_reconciles_an_overlapping_filter_request(self) -> None:
        self.run_frontend(r"""
const pending=[];
const old={id:7,status:"active",scopes:'["food"]'};
const saved={id:7,status:"active",scopes:'["training"]'};
context.fetchRecords=()=>pending.length===0 ? (pending.push(null),[old]) :
  new Promise(resolve=>pending.push(resolve));
vm.runInContext(`
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=fetchRecords;
recordTable=(rows,reload,paint,onSaved)=>{
  globalThis.rows=rows;
  globalThis.onSaved=onSaved;
  globalThis.reloadRecords=reload;
  return h("div");
};
`,context);
const view=await vm.runInContext("recordsView()",context);
view.isConnected=true;
const flush=()=>new Promise(resolve=>setImmediate(resolve));
vm.runInContext('state.filters.domain="training"',context);
let filter=context.reloadRecords();
let save=context.onSaved(saved,old);
assert.equal(pending.length,3);
pending[2]([saved]); await save;
pending[1]([]); await filter;
assert.equal(context.rows[0].scopes,saved.scopes);

filter=context.reloadRecords();
pending[3]([]); await filter;
save=context.onSaved(saved,old);
assert.equal(pending.length,5);
pending[4]([saved]); await save; await flush();
assert.equal(context.rows[0].scopes,saved.scopes);
""")

    def test_memory_view_remembers_explicit_choices_without_saving_search_text(
        self,
    ) -> None:
        self.run_frontend(r"""
const writes=[];context.writes=writes;
vm.runInContext(`
state.preferences={};
loadCatalog=async()=>({domains:[{id:"food",name:"Food"}],kinds:["fact"]});
projectApi=async(path,options,digest)=>{
  if(path==="preferences"){writes.push([digest,options.body]);return {};}
  return [];
};`,context);
const view=await context.recordsView();
const archived=nodes(view).find(n=>n.textContent==="Archived (0)");
archived.attrs.onclick();
const select=nodes(view).find(n=>n.tag==="label"&&text(n).trim().startsWith("Domain ")).children[1];
select.value="food";select.listeners.change();
const search=nodes(view).find(n=>n.attrs.type==="search");
search.value="private";search.listeners.input();
await vm.runInContext("preferenceWrites",context);
assert.deepEqual(JSON.parse(JSON.stringify(writes)),[
  ["project",{memoryTab:"archived",status:"",issue:""}],["project",{domain:"food"}]
]);
vm.runInContext('state.filters={};state.recordTab="active";restoreView({view:"memories"})',context);
assert.equal(vm.runInContext("state.recordTab",context),"archived");
assert.equal(vm.runInContext("state.filters.domain",context),"food");
assert.equal(vm.runInContext("state.filters.q",context),"private");
""")

    def test_live_health_view_keeps_the_current_search(self) -> None:
        self.run_frontend(r"""
context.location.hash="#/"+"a".repeat(64)+"/records?health=unused";
vm.runInContext(`
state.preferences={domain:"food",memoryTab:"archived"};
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async path=>{globalThis.path=path;return [];};
restoreView(parseHash());
`,context);
assert.equal(vm.runInContext("state.filters.domain",context),"");
assert.equal(vm.runInContext("state.recordTab",context),"active");
await vm.runInContext('state.filters.q="refund";recordsView()',context);
assert.match(context.path,/q=refund/);
""")

    def test_memory_tabs_counts_and_related_memory_navigation(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({domains:[],kinds:[]});
state.projects=[{digest:"project",records:{active:1,candidate:4,forgotten:1,superseded:1}}];
projectApi=async(path)=>{(globalThis.requests??=[]).push(path);return ["active","candidate","forgotten","superseded"].map((status,i)=>({id:i+1,status}));};
recordTable=(records)=>{globalThis.shown=records;return h("div");};
`,context);
const view=await vm.runInContext("recordsView()",context);
assert.deepEqual(Array.from(context.shown,r=>r.status),["active"]);
const tabs=nodes(view).find(n=>n.attrs?.["aria-label"]==="Memory views").children;
assert.deepEqual(tabs.map(n=>n.textContent),["Active (1)","To review (4)","Archived (2)","All (4)"]);
tabs[1].attrs.onclick();
assert.equal(context.location.hash,"#/project/review");
vm.runInContext("state.projects[0].records.candidate=3;state.repaintMemoryTabs()",context);
assert.equal(tabs[1].textContent,"To review (3)");
assert.deepEqual(Array.from(context.requests),["records?visibility=all"]);
const history=tabs[2];
history.attrs.onclick();await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(Array.from(context.shown,r=>r.status),["forgotten","superseded"]);
assert.equal(history.attrs["aria-pressed"],"true");
const status=nodes(view).find(n=>n.tag==="label"&&n.children[0].children[0]==="Status").children[1];
status.value="forgotten";status.listeners.change();
assert.deepEqual(Array.from(context.shown,r=>r.status),["forgotten"]);
assert.equal(context.requests.length,1);
assert.equal(vm.runInContext('recordStatusLabel("forgotten")',context),"Archived");
const link=vm.runInContext('recordReference(7)',context);
assert.equal(link.tag,"a");
assert.equal(link.attrs.href,"#/project/records?record=7");
context.location.hash=link.attrs.href;
vm.runInContext("render=()=>{ globalThis.rendered=true; }",context);
const event={button:0,preventDefault(){this.prevented=true;}};
link.attrs.onclick({...event,ctrlKey:true});
assert.equal(context.rendered,undefined);
link.attrs.onclick(event);
assert.equal(event.prevented,true);
assert.equal(context.rendered,true);
""")

    def test_record_link_opens_the_requested_record_with_filters_cleared(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
location.hash="#/"+"a".repeat(64)+"/records?record=7";
state.recordTab="archived";
state.filters={status:"forgotten",kind:"rule",domain:"food",q:"filter"};
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async(path)=>{globalThis.request=path;return [{id:7,status:"candidate"}];};
recordTable=(records)=>{globalThis.shown=records;return h("div");};
`,context);
await vm.runInContext("recordsView(parseHash().record)",context);
assert.equal(context.request,"records?visibility=all");
assert.equal(vm.runInContext("state.openRecord",context),7);
assert.deepEqual(Array.from(context.shown,r=>r.id),[7]);
""")

    def test_delete_requires_exact_phrase_and_bound_preview(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`api=async(path,options)=>{calls.push({path,body:options.body});return {memory:7,text:"Captured claim",record_version:"v1",effects:["Remove delivery history."],allowed:true,confirmation:"token",confirmation_text:"DELETE 7"};};`,context);
await vm.runInContext('deleteRecordDialog({id:7,record_version:"v1"},async()=>{})',context);
assert.match(text(context.dialog),/Captured claim/);
assert.match(text(context.dialog),/Remove delivery history/);
const input=nodes(context.dialog).find(n=>n.tag==="input");
const remove=nodes(context.dialog).find(n=>n.tag==="button"&&text(n)===" Delete permanently");
assert.equal(remove.disabled,true);
input.value="DELETE 8";input.listeners.input();assert.equal(remove.disabled,true);
input.value="DELETE 7";input.listeners.input();assert.equal(remove.disabled,false);
vm.runInContext('state.digest="another-project"',context);
await remove.attrs.onclick();
assert.equal(calls[1].path,"projects/project/records/7/delete");
assert.equal(calls[1].body.confirmation,"token");
assert.equal(calls[1].body.record_version,"v1");
assert.equal(calls[1].body.confirmation_text,"DELETE 7");
""")

    def test_blocked_deletion_cancel_and_failure_do_not_repeat_delete(self) -> None:
        self.run_frontend(r"""
let deletes=0;context.handler=async(path)=>{if(path.endsWith("/delete")){deletes++;throw Error("Network failure.");}return {memory:7,text:"Claim",record_version:"v1",effects:[],allowed:false,blockers:[8],confirmation:null,confirmation_text:"DELETE 7"};};
vm.runInContext('api=(...args)=>handler(...args)',context);
await vm.runInContext('deleteRecordDialog({id:7,record_version:"v1"},async()=>{})',context);
assert.match(text(context.dialog),/blocked by memories: #8/);
assert.equal(nodes(context.dialog).some(n=>n.tag==="button"&&text(n).includes("Delete permanently")),false);
nodes(context.dialog).find(n=>n.tag==="button").attrs.onclick();assert.equal(deletes,0);
context.handler=async(path)=>{if(path.endsWith("/delete")){deletes++;throw Error("Network failure.");}return {memory:7,text:"Claim",record_version:"v1",effects:[],allowed:true,blockers:[],confirmation:"token",confirmation_text:"DELETE 7"};};
await vm.runInContext('deleteRecordDialog({id:7,record_version:"v1"},async()=>{})',context);
const input=nodes(context.dialog).find(n=>n.tag==="input");
const remove=nodes(context.dialog).find(n=>n.tag==="button"&&text(n).includes("Delete permanently"));
input.value="DELETE 7";input.listeners.input();await remove.attrs.onclick();await remove.attrs.onclick();
assert.equal(deletes,1);assert.equal(remove.disabled,true);
assert.match(text(context.dialog),/refresh the memories before trying again/);
""")
