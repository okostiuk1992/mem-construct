"""Exercise Records navigation and destructive confirmation without a live store."""

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class RecordsHistoryFrontendTests(unittest.TestCase):
    def test_two_signals_for_one_memory_show_one_comparison(self) -> None:
        self.run_frontend(r"""
const matches = context.comparisons({text:"Refund after 7 days.",possible_duplicate:{id:5,similarity:0.87},
  related:[{id:5,relation:"conflict",text:"Refund after 9 days."}]}).filter(Boolean);
assert.equal(matches.length,1);
assert.match(text(matches[0]),/Possible conflict with #5/);
""")

    def test_inline_details_link_related_memories(self) -> None:
        self.run_frontend(r"""
const page=vm.runInContext(`
state.openRecord={id:2,tab:0};state.catalog={domains:[]};
globalThis.calls=0;projectApi=async()=>{calls++;return {};};

const sample={status:"active",scopes:'["r"]',text:"Refund"};
const rows=[{...sample,id:2},{...sample,id:3,text:"Related"},{...sample,id:4,scopes:'["s"]',text:"Unrelated"}];
const draw=()=>recordTable(rows,()=>{});
draw();draw()`,context);
await new Promise(resolve=>setImmediate(resolve));
// Memory details do not request the task outcome.
assert.equal(context.calls,0);
const rowsInTable=nodes(page).find(n=>n.tag==="tbody").children;
const panel=rowsInTable[1];
assert.equal(panel.tag,"tr");
assert.equal(panel.children[0].attrs.colspan,"2");
assert.equal(panel.attrs.id,"record-detail-2");
const toggle=nodes(page).find(n=>n.attrs.id==="record-toggle-2");
assert.equal(toggle.attrs["aria-expanded"],"true");
assert.equal(toggle.attrs["aria-controls"],panel.attrs.id);
assert.ok(nodes(panel).some(n=>n.attrs.href==="#/project/records?record=3"));
assert.doesNotMatch(text(panel),/passed|verdict/);
assert.doesNotMatch(text(panel),/Unrelated/);
assert.equal(rowsInTable.filter(n=>!n.attrs.hidden).length,4);
""")

    def test_suggest_domains_is_off_when_no_module_waits(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.view="aliases";state.preferences={autoModuleCheck:"off"};moduleChoices.clear();globalThis.opened=[];moduleDomainDialog=(...args)=>opened.push(args);',context);
const catalog={domains:[{id:"calls",name:"Calls"}]};
const draft={id:"rates",name:"Rates"};
const open=suggestions=>context.h("div",{},context.modulesTab({...NO_MAINTENANCE,count:2,uncovered_modules:["a.py","b.py"],suggestions},catalog,"project"));
const button=(page,label)=>nodes(page).find(n=>n.tag==="button"&&text(n).trim().startsWith(label));
// A module without a suggestion waits, so the button is on.
const waiting=open({"a.py":{domain:"calls",new_domain:null,reason:"It dials."}});
assert.equal(button(waiting,"Suggest domains").disabled,false);
assert.doesNotMatch(text(waiting),/Each file has a suggestion/);
assert.equal(button(waiting,"Review new domain").hidden,true);
// Each module has a domain or a draft of a new domain: nothing is left to ask.
vm.runInContext("moduleChoices.clear()",context);
const settled=open({"a.py":{domain:"calls",new_domain:null,reason:"It dials."},"b.py":{domain:null,new_domain:draft,reason:"It holds rates."}});
assert.equal(button(settled,"Suggest domains").disabled,true);
assert.match(text(settled),/Each file has a suggestion or a domain\./);
// One button opens the first draft, so the user does not look for its row.
const review=nodes(settled).find(n=>n.tag==="button"&&text(n).trim()==="Review new domain"&&!n.attrs["aria-label"]);
assert.equal(review.hidden,false);
review.attrs.onclick();
assert.deepEqual(JSON.parse(JSON.stringify(context.opened)),[["project","b.py",draft]]);
// With several drafts, the button names their count.
vm.runInContext("moduleChoices.clear()",context);
const two=open({"a.py":{domain:null,new_domain:draft,reason:"Rates."},"b.py":{domain:null,new_domain:{id:"fees",name:"Fees"},reason:"Fees."}});
assert.ok(button(two,"Review new domains (2)"));
// A choice that the user removes makes the module wait again.
const select=nodes(settled).find(n=>n.tag==="select");
select.value="";
select.attrs.onchange();
assert.equal(button(settled,"Suggest domains").disabled,false);
// During a run, an answer for one module does not turn the button on for the next one.
vm.runInContext("moduleChoices.clear();act=(_,work)=>work();",context);
let answer;
context.projectApi=()=>new Promise(resolve=>{answer=resolve;});
const run=open({});
const ask=button(run,"Suggest domains");
const asked=ask.attrs.onclick({currentTarget:{}});
answer({suggestion:{domain:"calls",new_domain:null,reason:"It dials."}});
await new Promise(resolve=>setImmediate(resolve));
assert.match(text(run),/It dials\./);
assert.equal(ask.disabled,true);
answer({suggestion:{domain:"calls",new_domain:null,reason:"It dials too."}});
await asked;
assert.equal(ask.disabled,true);
assert.match(text(run),/Each file has a suggestion or a domain\./);
""")

    def test_a_module_row_shows_the_closest_other_domain(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.view="aliases";state.preferences={autoModuleCheck:"off"};moduleChoices.clear();',context);
const catalog={domains:[{id:"calls",name:"Calls"},{id:"hours",name:"Clinic hours"}]};
const also_considered={domain:"hours",reason:"It has no hours rules."};
const open=suggestion=>{
  vm.runInContext("moduleChoices.clear()",context);
  return context.h("div",{},context.modulesTab({...NO_MAINTENANCE,count:1,uncovered_modules:["a.py"],suggestions:{"a.py":suggestion}},catalog,"project"));
};
const page=open({domain:"calls",new_domain:null,reason:"It dials.",also_considered});
assert.match(text(page),/It dials\.[\s\S]*Also considered: Clinic hours\.\s+It has no hours rules\./);
// The note explains the suggestion, so it leaves with the choice of another domain.
const select=nodes(page).find(n=>n.tag==="select");
select.value="hours";
select.attrs.onchange();
assert.doesNotMatch(text(page),/Also considered/);
assert.match(text(open({domain:null,new_domain:{id:"rates",name:"Rates"},reason:"Rates.",also_considered})),/Also considered: Clinic hours\./);
// A suggestion from an earlier version has no other domain.
assert.doesNotMatch(text(open({domain:"calls",new_domain:null,reason:"It dials."})),/Also considered/);
""")

    # Three overlaps in two pairs of domains: Calls and Usage with two tasks, Sign in and Calls with none.
    OVERLAPS_TAB = r"""
vm.runInContext('state.catalog={domains:[{id:"calls",name:"Calls"},{id:"usage",name:"Usage"},{id:"auth",name:"Sign in"}]};act=(_,work)=>work();overlapSuggestions.clear();say=message=>said.push(message);globalThis.said=[];',context);
const overlaps=[{domain:"calls",alias:"nextiva",also_labels:"usage"},{domain:"usage",alias:"sync_nextiva",also_labels:"calls"},
 {domain:"auth",alias:"record",also_labels:"calls"}];
const task=(id,title=id)=>({id,title});
const local=(kept,tasks=[[task("t 1","Sync the calls"),task("t2")],[task("t2")],[]])=>({tasks:2,overlap_window:200,kept_overlaps:kept,
 usage:{auth:{overlaps:[overlaps[2]]},calls:{overlaps:[overlaps[0]]},usage:{overlaps:[overlaps[1]]}},
 overlap_tasks:overlaps.map((row,i)=>({...row,tasks:tasks[i]}))});
const calls=[];
let shown=true, answer;
context.projectApi=async(path,options)=>{
  if(path==="catalog/domains/change"){
    const {operation,id,aliases,modules}=options.body;
    calls.push([operation,id,aliases,modules]);
    if(context.refused?.[operation]){throw new Error(context.refused[operation]);}
    return context.preview;
  }
  calls.push([path,(options.body.overlaps||[]).map(row=>row.alias)]);
  if(path.endsWith("/suggest")){context.asked=options.body;return new Promise(resolve=>{answer=resolve;});}
  if(path.endsWith("/share")){return {shared:2,kept_overlaps:overlaps.slice(0,2).map(row=>({...row,shared:true}))};}
  return {kept_overlaps:path.endsWith("/keep")?options.body.overlaps:[]};
};
const open=data=>{
  const tab=context.overlapsTab(data,{digest:"p",judge:"Codex",
   editDomain:id=>calls.push(["edit",id]),reviewChange:suggestion=>calls.push(["review",suggestion.id]),
   catalog:{version:"1",domains:[{id:"calls",name:"Calls",description:"",aliases:["dialer","nextiva"]}]},localAliases:context.localAliases||[],
   changed:message=>{context.said.push(message);},
   repaint:()=>{tab.page=context.h("div",{},tab.nodes());},stillShown:()=>shown});
  tab.page=context.h("div",{},tab.nodes());
  return tab;
};
const rows=page=>nodes(page).filter(n=>n.attrs?.class==="overlap-row");
const lists=page=>nodes(page).filter(n=>n.attrs?.class==="module-rows").map(n=>n.attrs["aria-label"]);
const button=(root,label)=>nodes(root).find(n=>n.tag==="button"&&text(n).trim()===label);
const keptList=root=>nodes(root).find(n=>n.attrs?.class==="section-disclosure");
"""

    def test_alias_overlaps_lists_each_pair_of_domains_once(self) -> None:
        self.run_frontend(
            self.OVERLAPS_TAB
            + r"""
// The two sides of one pair are one row, with the terms of each domain. The pair with the most tasks is first.
const tab=open(local([]));
assert.equal(rows(tab.page).length,2);
const [pair,single]=rows(tab.page);
assert.match(text(pair),/Calls[^]*nextiva[^]*Usage[^]*sync_nextiva/);
// A domain without a term of its own is named too. Each domain has the link to its dialog after its name.
assert.match(text(single),/Domain:\s+Sign in[^]*Terms:\s+record[^]*Domain:\s+Calls[^]*Terms:\s+None of its own/);
// Each term is one piece of text, and the headings above the rows name the two parts of a line.
assert.deepEqual(nodes(pair).filter(n=>n.attrs?.class==="term").map(n=>text(n).trim()),["nextiva","sync_nextiva"]);
const head=nodes(tab.page).find(n=>n.attrs?.class==="overlap-head");
assert.match(text(head),/Domain\s+Terms that also match the other domain/);
assert.equal(head.attrs["aria-hidden"],"true");
assert.deepEqual(nodes(single).filter(n=>n.attrs?.class==="domain-edit").map(n=>n.attrs["aria-label"]),["Edit Sign in","Edit Calls"]);
nodes(pair).find(n=>n.attrs?.["aria-label"]==="Edit Usage").attrs.onclick();
assert.deepEqual(calls.splice(0),[["edit","usage"]]);
// A task of two terms of one pair counts once. The server names each task.
assert.match(text(pair),/2 recent tasks/);
assert.deepEqual(nodes(pair).filter(n=>n.tag==="a").map(n=>[n.attrs.href,text(n).trim()]),[["#/p/tasks?task=t%201","Sync the calls"],["#/p/tasks?task=t2","t2"]]);
assert.ok(nodes(pair).some(n=>n.attrs["aria-label"]==="2 recent tasks of Calls and Usage"));
assert.doesNotMatch(text(single),/recent task/);
// The pairs with a recent task are a group of their own, before the pairs without one.
assert.deepEqual(lists(tab.page),["Overlaps with an effect","Overlaps without an effect"]);
assert.match(text(tab.page),/Had an effect\s+1[^]*No effect in the last 200 tasks\s+1/);
// The rows are items of a list, and the buttons follow the details, as the row shows them.
assert.equal(nodes(tab.page).find(n=>n.attrs?.class==="module-rows").tag,"ul");
assert.equal(pair.children.filter(n=>!n.attrs?.hidden&&!n.hidden).at(-1).attrs.class,"actions");
assert.ok(!keptList(tab.page));
// Without an overlap, the page says so.
vm.runInContext("emptyLocal={tasks:0,kept_overlaps:[],usage:{},overlap_tasks:[]}",context);
assert.match(text(context.h("div",{},context.overlapsTab(context.emptyLocal,{digest:"p",judge:"Codex"}).nodes())),/No names or terms match unrelated domains\./);
"""
        )

    def test_alias_overlaps_shows_the_suggestion_of_the_judge(self) -> None:
        self.run_frontend(
            self.OVERLAPS_TAB
            + r"""
context.preview={impact:{tasks:20,changed:2,lost:0},uncovered_modules:[],placed_modules:["calls_sync.py"]};
const settled=()=>new Promise(resolve=>setImmediate(resolve));
const tab=open(local([]));
let [pair,single]=rows(tab.page);
// The judge suggests on request. The row shows that it reads, then its answer, without a repaint.
const ask=button(pair,"Suggest a fix");
assert.equal(ask.attrs["aria-label"],"Suggest a fix: Calls and Usage");
const asking=ask.attrs.onclick({currentTarget:{}});
assert.match(text(pair),/Codex is reading the two domains/);
assert.deepEqual(JSON.parse(JSON.stringify(context.asked)),{overlaps:overlaps.slice(0,2),agent:"Codex"});
// A repaint during the run keeps the button of that pair off.
tab.page=context.h("div",{},tab.nodes());
[pair,single]=rows(tab.page);
assert.deepEqual([button(pair,"Suggest a fix").disabled,button(single,"Suggest a fix").disabled],[true,false]);
answer({suggestion:{action:"aliases",id:"calls",add_aliases:["nextiva calls"],drop_aliases:["nextiva"],reason:"It names the vendor."}});
await asking;
// The buttons come with the effect, so no repaint takes the focus from them.
assert.match(text(pair),/Checking the recent tasks/);
assert.ok(!button(pair,"Replace terms")&&!button(pair,"Adjust"));
await settled();
assert.match(text(pair),/Codex suggests:\s+Change the terms of the\s+Calls\s+domain[^]*−\s+nextiva[^]*\+\s+nextiva calls[^]*It names the vendor\./);
assert.match(text(pair),/Effect:\s+2 of 20 recent tasks would change domains\. No task would lose all matches\. An added term also places calls_sync\.py in Calls\./);
assert.doesNotMatch(text(pair),/is reading/);
// The run ends on the rows that show: the button of the repainted row is on again.
assert.equal(button(pair,"Ask again").disabled,false);
assert.deepEqual(context.said.splice(0),["Codex is reading Calls and Usage…","Codex gave a suggestion for Calls and Usage."]);
button(pair,"Adjust").attrs.onclick();
assert.deepEqual(calls.splice(0),[["catalog/overlaps/suggest",["nextiva","sync_nextiva"]],["preview","calls",["dialer","nextiva calls"],undefined],["review","calls"]]);
// One click saves the change with the files that its effect names.
const replace=button(pair,"Replace terms");
assert.deepEqual([replace.attrs.class,replace.attrs["aria-label"]],["primary","Replace terms of Calls: nextiva, nextiva calls"]);
await replace.attrs.onclick({currentTarget:{}});
assert.deepEqual(JSON.parse(JSON.stringify(calls.splice(0))),[["apply","calls",["dialer","nextiva calls"],["calls_sync.py"]]]);
assert.equal(context.said.splice(0).at(-1),"Removed nextiva from Calls and added nextiva calls. Commit the catalog file to share the change.");
// A refused save loads the effect again, because the catalog or the files changed after it.
context.refused={apply:"The change also places new.py. Look at the change again."};
await assert.rejects(button(pair,"Replace terms").attrs.onclick({currentTarget:{}}),/also places new\.py/);
context.refused=null;
await settled();
assert.deepEqual(calls.splice(0).map(call=>call[0]),["apply","preview"]);
assert.ok(button(pair,"Replace terms"));
// A judge that answers an earlier view of the page changes the suggestion of the shown view. The effect of
// the earlier suggestion must not stay with the new one.
const shownView=open(local([]));
await settled();
const late=button(pair,"Ask again").attrs.onclick({currentTarget:{}});
answer({suggestion:{action:"aliases",id:"calls",add_aliases:[],drop_aliases:["nextiva"],reason:"Too broad."}});
await late;
shownView.page=context.h("div",{},shownView.nodes());
assert.match(text(shownView.page),/Too broad\.[^]*Checking the recent tasks/);
assert.ok(!button(shownView.page,"Remove term"));
await settled();
assert.ok(button(shownView.page,"Remove term"));
// A term that is only on this computer is not in the catalog file, so there is nothing to commit.
context.localAliases=[{domain:"calls",alias:"nextiva"}];
const own=open(local([]));
await settled();
assert.match(text(own.page),/Changes only this computer\./);
context.said.splice(0);
await button(own.page,"Remove term").attrs.onclick({currentTarget:{}});
assert.deepEqual(context.said.splice(0),["Removed nextiva from Calls."]);
context.localAliases=[];
// A removal that leaves a task or a file without a domain says so, and its button has no highlight.
vm.runInContext('overlapSuggestions.set(overlapGroupKey("p",{overlaps:[{domain:"calls",alias:"nextiva",also_labels:"usage"},{domain:"usage",alias:"sync_nextiva",also_labels:"calls"}]}),{judge:"Codex",action:"aliases",id:"calls",add_aliases:[],drop_aliases:["nextiva"],reason:"Vendor."})',context);
context.preview={impact:{tasks:20,changed:2,lost:1},uncovered_modules:["nextiva.py"],placed_modules:[]};
const losing=open(local([]));
await settled();
assert.match(text(rows(losing.page)[0]),/1 task would lose all matches\. nextiva\.py would have no domain\./);
assert.equal(button(losing.page,"Remove term").attrs.class,"");
// A change that the server refuses has no button to save it, and shows why.
context.refused={preview:"The catalog changed. Reload the page."};
const refused=open(local([]));
await settled();
assert.match(text(rows(refused.page)[0]),/Effect:\s+The catalog changed\. Reload the page\./);
assert.ok(!button(refused.page,"Remove term")&&button(refused.page,"Adjust"));
calls.splice(0);
// A suggestion to keep needs no other button. An answer for a page that the user left is not announced.
shown=false;
const second=button(single,"Suggest a fix").attrs.onclick({currentTarget:{}});
answer({suggestion:{action:"keep",id:null,add_aliases:[],drop_aliases:[],reason:"Both apply."}});
await second;
assert.match(text(single),/Codex suggests:\s+Keep both domains\s+Both apply\./);
assert.ok(!button(single,"Adjust"));
assert.deepEqual(context.said.splice(0),["Codex is reading Sign in and Calls…"]);
// A failed request leaves the earlier answer and turns the button on again.
context.projectApi=async()=>{throw new Error("The judge did not answer.");};
await button(single,"Ask again").attrs.onclick({currentTarget:{}}).catch(error=>error);
assert.equal(button(single,"Ask again").disabled,false);
assert.match(text(single),/Keep both domains/);
assert.doesNotMatch(text(single),/is reading/);
"""
        )

    def test_alias_overlaps_keeps_and_shares_a_pair(self) -> None:
        self.run_frontend(
            self.OVERLAPS_TAB
            + r"""
const tab=open(local([]));
// Keep moves the pair to its own list, and the tab lists only the other pairs as waiting.
await button(rows(tab.page)[0],"Keep").attrs.onclick({currentTarget:{}});
assert.deepEqual(calls.splice(0),[["catalog/overlaps/keep",["nextiva","sync_nextiva"]]]);
assert.match(text(tab.page),/No effect in the last 200 tasks\s+1/);
assert.equal(context.said.at(-1),"Kept the overlap of Calls and Usage.");
const details=keptList(tab.page);
assert.match(text(details),/Kept\s+1[^]*Calls[^]*nextiva[^]*2 recent tasks/);
assert.deepEqual(lists(tab.page),["Overlaps without an effect","Kept overlaps"]);
// A kept pair has no link to change a domain and needs no suggestion.
assert.ok(!nodes(details).some(n=>n.attrs?.class==="domain-edit"));
assert.ok(!button(details,"Suggest a fix"));
// The list stays open for the next decision.
assert.equal(details.attrs.open,false);
details.attrs.ontoggle({target:{open:true}});
// The pair is kept on this computer until the user shares it in the catalog file.
assert.match(text(details),/Only on this computer/);
await button(details,"Share in the catalog file").attrs.onclick({currentTarget:{}});
assert.deepEqual(calls.splice(0),[["catalog/overlaps/share",[]]]);
assert.equal(context.said.at(-1),"Saved 2 kept terms in the catalog file. Commit the file to share them.");
const shared=keptList(tab.page);
assert.equal(shared.attrs.open,true);
assert.match(text(shared),/In the catalog file/);
assert.ok(!button(shared,"Share in the catalog file"));
await button(shared,"List again").attrs.onclick({currentTarget:{}});
assert.match(text(tab.page),/Had an effect\s+1/);
assert.equal(context.said.at(-1),"Listed the overlap of Calls and Usage again. Commit the catalog file to share the change.");
// A pair with one shared term is partly in the file. Without a term to share, the list stays as it is.
const partly=open(local([{...overlaps[0],shared:true},overlaps[1]]));
assert.match(text(keptList(partly.page)),/Partly in the catalog file/);
const kept=partly.page;
context.projectApi=async()=>({shared:0,kept_overlaps:[{...overlaps[0],shared:true},overlaps[1]]});
await button(kept,"Share in the catalog file").attrs.onclick({currentTarget:{}});
assert.equal(partly.page,kept);
assert.match(context.said.at(-1),/Nothing to share yet\./);
// Without an open overlap, the page says so and still shows the kept ones with the task window.
const allKept=open(local(overlaps));
assert.match(text(allKept.page),/No overlap waits for your decision\.[^]*Kept\s+2/);
"""
        )

    def test_alias_overlaps_keeps_all_pairs_without_an_effect(self) -> None:
        self.run_frontend(
            self.OVERLAPS_TAB
            + r"""
const keepAll=page=>nodes(page).find(n=>n.tag==="button"&&/^Keep all/.test(text(n).trim()));
// One pair without an effect needs no button for all of them.
assert.ok(!keepAll(open(local([])).page));
// Several pairs without an effect get one button. The tab reads the whole evidence window, so it has no choice of tasks.
const quiet=local([],[[],[],[]]);
const all=open(quiet);
assert.match(text(all.page),/No effect in the last 200 tasks\s+2/);
assert.ok(!nodes(all.page).some(n=>n.tag==="select"));
assert.doesNotMatch(text(all.page),/Had an effect/);
await keepAll(all.page).attrs.onclick({currentTarget:{}});
const [[path,aliases]]=calls.splice(0);
assert.deepEqual([path,aliases.sort()],["catalog/overlaps/keep",["nextiva","record","sync_nextiva"]]);
assert.match(text(all.page),/No overlap waits for your decision\./);
assert.equal(context.said.at(-1),"Kept 2 overlaps without an effect.");
// The server takes a limited number of overlaps in one request, so many overlaps go in several requests.
vm.runInContext("manyLocal={tasks:0,overlap_window:200,kept_overlaps:[],usage:{},overlap_tasks:[]}",context);
const rowsOf=n=>Array.from({length:n},(_,i)=>({domain:"d"+i,alias:"a"+i,also_labels:"calls"}));
context.manyLocal.usage={calls:{overlaps:rowsOf(450)}};
context.manyLocal.overlap_tasks=rowsOf(450).map(row=>({...row,tasks:[]}));
calls.splice(0);
await keepAll(open(context.manyLocal).page).attrs.onclick({currentTarget:{}});
assert.deepEqual(calls.map(([path,aliases])=>aliases.length),[200,200,50]);
"""
        )

    def test_the_page_names_a_review_agent_that_changed_elsewhere(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.view="records";state.digest="p";state.judge="Codex";
globalThis.painted=0;globalThis.asked=[];globalThis.agent="Claude";globalThis.said=[];
document.visibilityState="visible";
projectApi=async(path,options,digest)=>{asked.push([path,digest]);if(agent===null){throw new Error("Down.");}return {agent};};
canRepaint=()=>true;render=async()=>{painted+=1;};say=(message,bad)=>said.push([message,Boolean(bad)]);
`,context);
const state=()=>vm.runInContext("[state.judge,painted,asked.length]",context);
// The user comes back to the page after another window changed the agent.
await context.refreshJudge();
assert.deepEqual(JSON.parse(JSON.stringify(state())),["Claude",1,1]);
assert.deepEqual(JSON.parse(JSON.stringify(context.asked[0])),["judge","p"]);
// The same agent paints nothing.
await context.refreshJudge();
assert.deepEqual(JSON.parse(JSON.stringify(state())),["Claude",1,2]);
// A page that the user edits takes the name and keeps its text.
vm.runInContext('agent="Codex";canRepaint=()=>false',context);
await context.refreshJudge();
assert.deepEqual(JSON.parse(JSON.stringify(state())),["Codex",1,3]);
// A hidden page, a page of all projects and a page before its first load ask nothing.
vm.runInContext('document.visibilityState="hidden"',context);
await context.refreshJudge();
vm.runInContext('document.visibilityState="visible";state.view="projects"',context);
await context.refreshJudge();
vm.runInContext('state.view="records";state.judge=null',context);
await context.refreshJudge();
assert.equal(context.asked.length,3);
// A failed request is said, and the name stays.
vm.runInContext('state.judge="Codex";agent=null',context);
await context.refreshJudge();
assert.deepEqual(JSON.parse(JSON.stringify([state()[0],context.said])),["Codex",[["Down.",true]]]);
// An answer for a project that the user left changes nothing.
vm.runInContext('agent="Claude";projectApi=async()=>{state.digest="q";return {agent};}',context);
await context.refreshJudge();
assert.equal(state()[0],"Codex");
""")

    def test_the_tidy_up_tab_shows_one_plan_and_applies_the_selected_changes(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext('state.catalog={domains:[{id:"calls",name:"Calls"},{id:"usage",name:"Usage"},{id:"old",name:"Old calls"}]};act=(_,work)=>work();tidyRuns.clear();say=(message,bad)=>said.push([message,Boolean(bad)]);globalThis.said=[];',context);
const item=(id,kind,risk,fields)=>({id,kind,risk,reason:"Reason of "+id+".",...fields});
const plan={token:"k1",created:"2026-01-02T03:04:05+00:00",judge:"Codex",recent:200,catalog_version:"v1",tasks:9,problems:["Old calls: The catalog no longer has this domain."],refused:[],unanswered:["The judge did not answer for one pair."],unread_pairs:2,items:[
 item("t1","aliases","review",{domain:"calls",add_aliases:["phone call"],drop_aliases:["nextiva"]}),
 item("t2","merge","review",{domain:"old",merge_into:"calls",memories:3}),
 item("t3","split","advice",{domain:"usage"}),
 item("t4","keep_overlap","safe",{overlaps:[{domain:"calls",alias:"nextiva",also_labels:"usage"}]}),
 item("t5","place_module","review",{domain:"usage",module:"src/sync.py"}),
 item("t6","aliases","safe",{domain:"usage",add_aliases:["meter"],drop_aliases:[]})]};
const idle={wait:0,running:false,error:null,done:0,total:0,stopping:false};
const calls=[];
let answer, shown=true, reloads=0, refreshed=0;
// The test runs each timer of the page itself.
const timers=[];
context.setTimeout=work=>{timers.push(work);};
const tick=async()=>{timers.shift()();await new Promise(resolve=>setImmediate(resolve));};
let tidyReply;
context.projectApi=async(path,options)=>{
  if(path==="catalog/tidy"){return tidyReply;}
  calls.push([path,options.body]);
  if(path.endsWith("/prepare")){return new Promise(resolve=>{answer=resolve;});}
  return applyReply;
};
let applyReply={applied:2,failed:[{id:"t5",error:"The module has a domain."}],plan};
const reviewed=[];
const open=(saved,version="v1",run=idle,rest={})=>{
  // A page that loads again keeps the selection. Each case starts without one.
  if(!rest.keep){vm.runInContext("tidyChoices.clear()",context);}
  const tab=context.tidyTab({plan:saved,run,...rest},{digest:"p",judge:"Codex",catalogVersion:version,
   tasks:new Map([["k1",{id:"k1",title:"Fix the meter"}]]),reviewChange:(item,token)=>reviewed.push([item.id,token]),
   repaint:()=>{tab.page=context.h("div",{},tab.nodes());},reload:async()=>{reloads+=1;},memoriesChecked:async()=>{reloads+=1;},refreshModules:async()=>{refreshed+=1;},stillShown:()=>shown});
  tab.page=context.h("div",{},tab.nodes());
  return tab;
};
const button=(root,label)=>nodes(root).find(n=>n.tag==="button"&&text(n).trim().startsWith(label));
// The box of a change names its details. The box of the row with the safe changes has none.
const boxes=page=>nodes(page).filter(n=>n.attrs?.type==="checkbox"&&String(n.attrs["aria-describedby"]).startsWith("tidy-details-"));
const safeBox=page=>nodes(page).find(n=>n.attrs?.type==="checkbox"&&!n.attrs["aria-describedby"]);

// Without a plan, the tab has one action and no count.
const first=open(null);
assert.equal(first.count(),0);
assert.ok(button(first.page,"Prepare a plan with Codex"));
assert.ok(!button(first.page,"Apply"));
// Each plan reads the same tasks, so the tab has no choice of a task window.
assert.ok(!nodes(first.page).some(n=>n.tag==="select"));
// The tab names the setting of the plan in the background, with the link to it.
assert.match(text(first.page),/Automatic plans: off\.\s+Change/);
assert.ok(nodes(first.page).some(n=>n.tag==="a"&&n.attrs.href==="#/p/settings/automation"));
vm.runInContext('state.preferences={autoTidyPlan:"on"}',context);
assert.match(text(context.h("div",{},first.nodes())),/Automatic plans: on\.\s+Change/);
assert.equal(context.catalogChangeRows().flatMap(nodes).find(n=>n.attrs?.name==="autoTidyPlan"&&n.checked).attrs.value,"on");
vm.runInContext('state.preferences={}',context);
// A page that comes back during the run asks for the progress, although the document does not hold it yet.
vm.runInContext('tidyRuns.add("p");state.judge="Codex"',context);
shown=false;
const early=open(null,"v1",{...idle,running:true,done:2,total:9});
shown=true;
tidyReply={plan:null,run:{...idle,running:true,done:3,total:9}};
await tick();
assert.match(text(early.page),/Codex checked 3 of 9 modules in the background\./);
vm.runInContext('tidyRuns.clear()',context);
await tick();
assert.equal(timers.length,0);
// While the judge reads, the tab says so and the action is off.
const run=button(first.page,"Prepare a plan with Codex").attrs.onclick({currentTarget:{}});
assert.match(text(first.page),/Codex is reading the catalog/);
assert.equal(button(first.page,"Prepare a plan with Codex").disabled,true);
assert.deepEqual(JSON.parse(JSON.stringify(calls.splice(0))),[["catalog/tidy/prepare",{agent:"Codex"}]]);
// The tab asks for the progress until the plan is ready.
tidyReply={plan:null,run:{...idle,running:true,done:2,total:9}};
vm.runInContext('state.judge="Codex"',context);
await tick();
assert.match(text(first.page),/Codex checked 2 of 9 modules in the background\./);
// The user leaves the page and comes back. The new tab shows the same progress.
assert.ok(button(open(null,"v1",{...idle,running:true,done:2,total:9}).page,"Stop"));
applyReply={...idle,running:true,done:2,total:9,stopping:true};
await button(first.page,"Stop").attrs.onclick({currentTarget:{}});
assert.deepEqual(calls.splice(0).map(([path])=>path),["catalog/tidy/stop"]);
assert.match(text(first.page),/Stops after this module/);
applyReply={applied:2,failed:[{id:"t5",error:"The module has a domain."}],plan};
answer({plan,run:idle});
await run;
await tick();
await tick();
assert.equal(timers.length,0);
// The Modules tab gets the suggestions of the plan. The page does not load again for them.
assert.deepEqual([refreshed,reloads],[1,0]);
// A part without an answer is said with the count.
assert.deepEqual(context.said.splice(0),[["The plan has 5 changes. Codex did not answer each part.",true]]);

// The plan lists its changes by risk. The safe changes are selected, and advice has no box.
const tab=first;
assert.equal(tab.count(),5);
assert.match(text(tab.page),/Plan of[^]*Codex prepared this plan for the last 200 tasks\./);
assert.match(text(tab.page),/The judge did not answer for one pair\./);
// A change that the catalog refused has its own line, and so have the pairs that the judge did not read.
assert.match(text(tab.page),/Old calls: The catalog no longer has this domain\./);
assert.match(text(tab.page),/2 more pairs of overlapping domains changed recent tasks\. Codex reads the pairs that wait before the kept pairs, and the pairs with the most tasks first\./);
// Only a change that takes nothing away is safe. A removed term and the place of a module need a look.
assert.match(text(tab.page),/2 safe changes\s+Nothing is removed or moved\.[^]*Usage\s+domain\s+Terms:\s+Add:\s+\+\s+meter[^]*A prompt with an added term can get the memories of Usage\.[^]*Keep\s+the\s+shared\s+terms\s+of\s+Calls\s+and\s+Usage[^]*Shared terms:\s+nextiva[^]*Effect:\s+The matching stays as it is[^]*Why:\s+Reason of t4\./);
assert.match(text(tab.page),/Needs a look\s+3[^]*Merge\s+the\s+Old\s+calls\s+domain\s+into\s+Calls[^]*Calls takes its name and terms\. Its memories move too: 3 active or waiting memories at the time of the plan\.[^]*Calls\s+domain\s+Terms:\s+Remove:\s+−\s+nextiva[^]*Add:\s+\+\s+phone call[^]*Reason of t1\.[^]*Place src\/sync\.py in the\s+Usage\s+domain[^]*Advice\s+1[^]*Split the\s+Usage\s+domain[^]*What to do:/);
assert.deepEqual(boxes(tab.page).map(box=>box.checked),[true,true,false,false,false]);
// A screen reader reads the effect and the reason of a change with its box.
assert.equal(boxes(tab.page)[1].attrs["aria-describedby"],"tidy-details-t4");
assert.ok(nodes(tab.page).some(n=>n.attrs?.id==="tidy-details-t4"&&/Reason of t4/.test(text(n))));
assert.match(text(button(tab.page,"Apply")),/Apply 2 changes/);
// The rows come by kind: whole domains, then terms, then modules. Each row is one line. Its terms and what else it moves show without the details.
const lines=nodes(tab.page).filter(n=>n.attrs?.class==="tidy-line").map(n=>text(n).trim().replace(/\s+/g," "));
assert.deepEqual(lines,["2 safe changes","Usage domain Terms: Add: + meter","Keep the shared terms of Calls and Usage Shared terms: nextiva",
  "Merge the Old calls domain into Calls 3 memories move","Calls domain Terms: Remove: − nextiva Add: + phone call","Place src/sync.py in the Usage domain","Split the Usage domain"]);
assert.ok(nodes(tab.page).filter(n=>n.attrs?.class==="tidy-more").every(n=>n.tag==="details"&&!n.attrs.open));
// The row shows its reason before the user opens the details. A box with a short title keeps its whole name.
assert.deepEqual(nodes(tab.page).filter(n=>String(n.attrs?.class).startsWith("tidy-why")).map(n=>text(n).trim()),["Nothing is removed or moved.",...["t6","t4","t2","t1","t5","t3"].map(id=>`Reason of ${id}.`)]);
assert.equal(boxes(tab.page)[3].attrs["aria-label"],"Change the terms of the Calls domain");
// A change of terms, a merge or a removal opens in the dialog of its domain. The other kinds have no dialog.
const reviews=nodes(tab.page).filter(n=>n.tag==="button"&&text(n).trim()==="Review change");
assert.deepEqual(reviews.map(n=>n.attrs["aria-label"]),["Review the change: Add 1 term to the Usage domain, meter",
  "Review the change: Merge the Old calls domain into Calls","Review the change: Change the terms of the Calls domain, nextiva, phone call"]);
assert.equal(reviews[2].attrs["aria-describedby"],"tidy-details-t1");
reviews[1].attrs.onclick();
assert.deepEqual(reviewed.splice(0),[["t2","k1"]]);
// A change of the priority shows its effect on the recent tasks, with the tasks that change.
const impact={tasks:9,skipped:0,current:{matching_tasks:4,average_domains:1.5,unmatched_tasks:0},background:{matching_tasks:2,average_domains:1,unmatched_tasks:0},changed:2,lost:0,
  examples:[{task:"k1",current:["usage","calls"],proposed:["calls"],historical:["usage"],delivered:[]}]};
const quiet=open({...plan,items:[item("t7","background","review",{domain:"usage",impact,confidence:{level:"High",reason:"The replay removed this domain from 2 of 4 matching tasks."}}),item("t8","foreground","review",{domain:"calls"})]});
const effects=nodes(quiet.page).filter(n=>n.attrs?.class==="section-disclosure"&&/Effect on recent tasks/.test(text(n)));
assert.equal(effects.length,1);
// The row names the effect on the recent tasks, and where a module goes.
const lineOf=page=>text(nodes(page).find(n=>n.attrs?.class==="tidy-line")).trim().replace(/\s+/g," ");
assert.equal(lineOf(quiet.page),"Make Usage a background domain 2 recent tasks change domains");
assert.equal(lineOf(open({...plan,items:[item("t9","aliases","review",{domain:"calls",add_aliases:[],drop_aliases:["dialer"],moved_modules:{"src/dialer.py":"usage","src/ring.py":null}})]}).page),
  "Calls domain Terms: Remove: − dialer dialer.py moves to Usage and 1 more module moves");
assert.match(text(effects[0]),/High confidence in fewer overlapping matches\s*\. The replay removed this domain from 2 of 4/);
assert.match(text(effects[0]),/2 of 9 recent tasks would change domains\.[^]*Affected tasks \(1\)[^]*Usage, Calls\s+→\s+Calls/);
assert.ok(!nodes(quiet.page).some(n=>n.tag==="button"&&text(n).trim()==="Review change"));
// The user selects the merge and leaves one safe change out.
const [,keep,merge]=boxes(tab.page);
merge.checked=true;merge.attrs.onchange();
keep.checked=false;keep.attrs.onchange();
assert.match(text(button(tab.page,"Apply")),/Apply 2 changes/);
// A decision beside the plan loads the page again, and the selection stays.
assert.deepEqual(boxes(open(plan,"v1",idle,{keep:true}).page).map(box=>box.checked),[true,false,true,false,false]);
// A change with a new effect needs a new look, so its selection ends.
const placing2={...plan,items:plan.items.map(i=>i.id==="t6"?{...i,risk:"review",placed_modules:["meter.py"]}:i)};
assert.deepEqual(boxes(open(placing2,"v1",idle,{keep:true}).page).filter(box=>box.checked).map(box=>box.attrs["aria-describedby"]),["tidy-details-t2"]);
assert.deepEqual(boxes(open({...plan,created:"2026-01-03T00:00:00+00:00"},"v1",idle,{keep:true}).page).map(box=>box.checked),[true,true,false,false,false]);
await button(tab.page,"Apply").attrs.onclick({currentTarget:{}});
assert.deepEqual(JSON.parse(JSON.stringify(calls.splice(0))),[["catalog/tidy/apply",{token:"k1",items:["t6","t2"],modules:{}}]]);
// The catalog changed, so the page loads again. A refused change is named.
assert.equal(reloads,1);
assert.deepEqual(context.said.splice(0),[["Applied 2 changes. 1 change failed: The module has a domain.",true]]);

// A reason names each domain that it gives by ID. A term, a module and a word that is an ID too stay as they are.
vm.runInContext('state.catalog.domains.push({id:"sign_in",name:"Sign in"})',context);
const why=reason=>text(nodes(open({...plan,items:[{...item("r1","split","advice",{domain:"calls"}),reason}]}).page).find(n=>n.attrs?.class==="tidy-why muted")).trim();
assert.equal(why("It overlaps with sign_in, and sign_in's calls."),"It overlaps with Sign in, and Sign in's calls.");
const terms="The alias 'sign_in' of src/sign_in.py, sign_in.py, sign_in_form and old_domain matches calls.";
assert.equal(why(terms),terms);
vm.runInContext('state.catalog.domains.pop()',context);

// Each kind says its effect as the server applies it.
const effect=(kind,fields)=>text(open({...plan,items:[item("e1",kind,"review",fields)]}).page);
assert.match(effect("remove",{domain:"old"}),/The removal fails if an active or waiting memory uses the domain\./);
assert.match(effect("background",{domain:"usage"}),/gives Usage to a prompt only when no foreground domain matches\./);
assert.match(effect("foreground",{domain:"usage"}),/A prompt with a term of Usage can get it also when another domain matches\./);
assert.match(effect("place_module",{domain:"usage",module:"src/sync.py"}),/The module name becomes a term of Usage/);
assert.match(effect("aliases",{domain:"calls",add_aliases:[],drop_aliases:["dialer"]}),/Calls\s+domain\s+Terms:\s+Remove:\s+−\s+dialer[^]*Calls no longer uses a removed term\./);
const placing={domain:"calls",add_aliases:["dialer"],drop_aliases:[]};
assert.match(effect("aliases",{...placing,placed_modules:["dialer.py"]}),/It places dialer\.py in Calls\./);
assert.match(effect("aliases",{...placing,placed_modules:["dialer/a.py","dialer/b.py","dialer/c.py"]}),/It places dialer\/a\.py and 2 more modules in Calls\./);
assert.doesNotMatch(effect("aliases",{...placing,placed_modules:[]}),/It places/);
const dropped={domain:"calls",add_aliases:[],drop_aliases:["dialer"]};
assert.match(effect("aliases",{...dropped,moved_modules:{"dialer.py":"usage","ring.py":null}}),/dialer\.py moves to Usage\. ring\.py becomes a shared module\./);
assert.match(effect("share_module",{module:"src/util.py"}),/Mark src\/util\.py as shared[^]*Its name becomes no term\./);
assert.match(effect("unshare_module",{module:"old_tools"}),/Remove old_tools from the shared modules/);
assert.match(effect("new_domain",{new_domain:{id:"staff",name:"Staff pay",description:"Pay of the staff."},modules:["payroll.py","wages.py"]}),
  /Create\s+the\s+Staff\s+pay\s+domain\s+for payroll\.py and 1 more module[^]*wages\.py[^]*Pay of the staff\./);
assert.match(effect("aliases",{...dropped,drops_kept:true}),/You or your team decided earlier to keep a removed term\./);
assert.doesNotMatch(effect("aliases",dropped),/decided earlier/);
// A background domain can lose each shared term to the other domain, so the row does not promise both.
assert.doesNotMatch(effect("keep_overlap",{overlaps:plan.items[3].overlaps}),/both domains/);
// The row of the safe changes applies the ones that stay selected, also after a repaint.
const pairs=[["p1","calls","usage"],["p2","calls","old"],["p3","usage","old"]].map(([id,domain,also_labels])=>item(id,"keep_overlap","safe",{overlaps:[{domain,alias:"nextiva",also_labels}]}));
applyReply={applied:2,failed:[],plan};
const grouped=open({...plan,items:pairs});
const second=boxes(grouped.page)[1];
second.checked=false;second.attrs.onchange();
assert.equal(safeBox(grouped.page).indeterminate,true);
grouped.page=context.h("div",{},grouped.nodes());
assert.deepEqual(boxes(grouped.page).map(box=>box.checked),[true,false,true]);
assert.deepEqual([safeBox(grouped.page).checked,safeBox(grouped.page).indeterminate],[false,true]);
await button(grouped.page,"Apply").attrs.onclick({currentTarget:{}});
assert.deepEqual(JSON.parse(JSON.stringify(calls.splice(0))),[["catalog/tidy/apply",{token:"k1",items:["p1","p3"],modules:{}}]]);
// The request names the modules that the selected terms place, as the page showed them.
const placer=open({...plan,items:[{...item("m1","aliases","safe",{domain:"usage",add_aliases:["meter"],drop_aliases:[]}),placed_modules:["meter.py"]},
  {...item("m2","aliases","review",{domain:"calls",add_aliases:["dial"],drop_aliases:[]}),placed_modules:["dial.py"]}]});
await button(placer.page,"Apply").attrs.onclick({currentTarget:{}});
assert.deepEqual(JSON.parse(JSON.stringify(calls.splice(0))),[["catalog/tidy/apply",{token:"k1",items:["m1"],modules:{m1:["meter.py"]}}]]);
context.said.splice(1);
assert.deepEqual(context.said.splice(0),[["Applied 2 changes.",false]]);

// The box of the safe changes and the button of the other group select only their own changes, and the boxes follow. Apply then starts the memory check when its box is on.
vm.runInContext('state.preferences={autoDomainCheck:"on"}',context);
const whole=open(plan);
const groupButton=name=>nodes(whole.page).find(n=>n.tag==="button"&&n.attrs["aria-label"]===name);
const pickSafe=value=>{const all=safeBox(whole.page);all.checked=value;all.attrs.onchange();};
pickSafe(false);
assert.deepEqual(boxes(whole.page).map(box=>box.checked),[false,false,false,false,false]);
groupButton("Select all: Needs a look").attrs.onclick();
assert.deepEqual(boxes(whole.page).map(box=>box.checked),[false,false,true,true,true]);
pickSafe(true);
assert.ok(boxes(whole.page).every(box=>box.checked));
applyReply={applied:5,failed:[],plan};
assert.match(text(button(whole.page,"Apply")),/Apply 5 and check memories/);
await button(whole.page,"Apply 5").attrs.onclick({currentTarget:{}});
assert.deepEqual(JSON.parse(JSON.stringify(calls.splice(0).map(([path])=>path))),["catalog/tidy/apply","catalog/tidy/memories"]);
assert.deepEqual(context.said.splice(0),[["Applied 5 changes. Codex checks the affected memories now.",false]]);
pickSafe(false);
groupButton("Select none: Needs a look").attrs.onclick();
assert.ok(boxes(whole.page).every(box=>!box.checked));
// The choice of the box stays after the page loads again.
const box=()=>nodes(open(plan).page).find(n=>n.attrs?.id==="tidy-with-memories");
const cleared=box();
cleared.checked=false;
cleared.attrs.onchange();
assert.equal(box().attrs.checked,false);
vm.runInContext('tidyMemoryChoices.clear()',context);
assert.equal(box().attrs.checked,true);
// A project without the domain check starts with the box off.
vm.runInContext('state.preferences={}',context);
assert.equal(nodes(open(plan).page).find(n=>n.attrs?.id==="tidy-with-memories").attrs.checked,false);
applyReply={applied:2,failed:[],plan};
// The tab says what is left, or that nothing is.
const done={...plan,items:[],problems:[],unanswered:[],unread_pairs:0};
const nothing={modules:0,overlaps:0,memories:0,judged:2};
const settled=open(done,"v1",idle,{left:nothing,memory_run:idle});
assert.match(text(settled.page),/2 memories have domains from the judge\.[^]*All settled\.\s+The catalog, its modules and the memories need no change now\./);
// A stop leaves nothing open when no memory waits.
assert.match(text(open(done,"v1",idle,{left:nothing,memory_run:{...idle,error:"You stopped it."}}).page),/All settled/);
const pair=open(done,"v1",idle,{left:{...nothing,overlaps:1,modules:1},memory_run:idle});
assert.match(text(pair.page),/1 update to make in the domain catalog[^]*Open Modules[^]*1 pair of domains shares terms and waits for your decision\./);
assert.doesNotMatch(text(pair.page),/needs no tidy-up/);
assert.match(text(open({...done,unread_moves:1},"v1",idle,{left:nothing,memory_run:idle}).page),/1 suggested change is not complete, because a module needs another domain first and Codex did not read it\./);
for (const [state,saved,version] of [[{left:{...nothing,memories:1},memory_run:idle},done,"v1"],[{left:{...nothing,overlaps:1},memory_run:idle},done,"v1"],
  [{left:nothing,memory_run:idle},{...done,unread_moves:1},"v1"],[{left:{...nothing,modules:1},memory_run:idle},done,"v1"],
  [{left:{...nothing,memories:1},memory_run:{...idle,error:"You stopped it."}},done,"v1"],[{left:nothing,memory_run:idle},{...done,outdated:true},"v1"],
  [{left:nothing,memory_run:idle},{...done,items:[plan.items[2]]},"v1"],[{left:nothing,memory_run:idle},null,"v1"]]) {
  assert.doesNotMatch(text(open(saved,version,idle,state).page),/All settled/);
}
const waiting=open(done,"v1",idle,{left:{...nothing,memories:1},memory_run:idle});
// The button that sends the memories always has its text, also while a new plan replaces one with changes.
for(const busyRun of [idle,{...idle,running:true}]){
  const both=open(plan,"v1",busyRun,{left:{...nothing,memories:1},memory_run:idle}).page;
  assert.equal(button(both,"Check the memories").attrs["aria-describedby"],"tidy-check-text");
  assert.equal(nodes(both).filter(n=>/Codex receives the catalog, and the claim/.test(text(n))&&n.tag==="p").length,1);
}
timers.length=0;
assert.match(text(waiting.page),/1 memory waits for a check of its domains or for your decision\./);
// The button starts the check. The tab shows its progress, and it loads the page again after the end.
applyReply={...idle,running:true,done:1,total:4};
vm.runInContext('state.judge="Codex"',context);
await button(waiting.page,"Check the memories").attrs.onclick({currentTarget:{}});
assert.deepEqual(JSON.parse(JSON.stringify(calls.splice(0))),[["catalog/tidy/memories",{agent:"Codex"}]]);
assert.match(text(waiting.page),/Codex checked 1 of 4 memories in the background\./);
const loads=reloads;
tidyReply={plan:done,run:idle,left:nothing,memory_run:idle};
await tick();
assert.equal(reloads,loads+1);
reloads-=1;
applyReply={applied:2,failed:[],plan};

// The changes that the server saved by itself are listed apart, without a box.
const auto=open({...plan,items:[],problems:[],unanswered:[],applied:[plan.items[5]]});
assert.match(text(auto.page),/Applied by itself\s+1[^]*Add 1 term to the\s+Usage\s+domain[^]*meter[^]*Reason of t6\./);
assert.equal(boxes(auto.page).length,0);
assert.doesNotMatch(text(auto.page),/The plan has no change/);
assert.equal(context.catalogChangeRows().flatMap(nodes).find(n=>n.attrs?.name==="autoTidyApply"&&n.checked).attrs.value,"off");
// A plan for an earlier catalog keeps the changes that still fit, and the user can apply them.
const old=open({...plan,outdated:true});
assert.match(text(old.page),/The catalog changed after this plan\. These suggestions still fit\./);
assert.equal(boxes(old.page).length,5);
assert.equal(button(old.page,"Apply").disabled,false);
assert.equal(button(old.page,"Prepare a new plan").attrs.class,"");
// Without a change that fits, a new plan is the one step. The judge did not read this catalog, so nothing is settled.
const spent=open({...done,outdated:true},"v1",idle,{left:nothing,memory_run:idle}).page;
assert.match(text(spent),/The catalog changed after the plan of[^]*and no suggestion of it is left\. Prepare a new plan\./);
assert.doesNotMatch(text(spent),/The plan has no change|All settled/);
assert.equal(button(spent,"Prepare a new plan").attrs.class,"primary");
// A catalog that is newer than the page loads the page again after a decision on another tab.
const before2=reloads;
tidyReply={plan:{...plan,catalog_version:"v2"},left:nothing};
await open(plan).refresh();
assert.equal(reloads,before2+1);
reloads=before2;
// A plan without a change says so. A plan without an answer is not complete, and advice alone has no Apply.
assert.match(text(open({...plan,items:[],unanswered:[],problems:[],unread_pairs:0}).page),/The plan has no change\./);
assert.doesNotMatch(text(open({...plan,items:[],unanswered:[],problems:[]}).page),/The plan has no change/);
// A refused suggestion is no work for the user, so a closed note lists it and the plan can still be settled.
const refusing=open({...plan,items:[],unanswered:[],problems:[],unread_pairs:0,refused:["Usage: \"calls\" cannot be a new alias."]}).page;
const leftOut=nodes(refusing).find(n=>n.tag==="details"&&/Left out of the plan: 1 suggestion/.test(text(n)));
assert.match(text(leftOut),/You do not need to do anything\.[^]*"calls" cannot be a new alias\./);
assert.ok(!leftOut.attrs.open);
assert.ok(!nodes(refusing).some(n=>n.attrs?.class==="callout"));
assert.match(text(refusing),/The plan has no change\./);
// The modules that the judge did not read are work that is left.
assert.doesNotMatch(text(open({...plan,items:[],unanswered:[]}).page),/The plan has no change/);
const modules=open({...plan,items:[],problems:[],unanswered:[],unread_modules:2});
assert.match(text(modules.page),/2 modules have no domain and no suggestion\. Prepare a new plan to ask about them\./);
assert.ok(nodes(modules.page).some(n=>n.tag==="a"&&n.attrs.href==="#/p/aliases?tab=modules"));
assert.doesNotMatch(text(modules.page),/The plan has no change/);
assert.match(text(open({...plan,items:[],unread_modules:60,needs_more_domains:true}).page),/60 modules have no domain and no suggestion\. The catalog needs new domains/);
// The text names the source code that the button sends.
assert.match(text(modules.page),/what a new plan sends[^]*Codex gets the catalog and counts, and the path and first 200 lines of each committed module that has no domain or would lose it\. It gets no prompt and no memory\./);
assert.equal(button(modules.page,"Prepare a new plan").attrs["aria-describedby"],"tidy-sent");
// Without changes to apply, the tab names the work that its count holds, also before the first plan.
assert.match(text(open(null,"v1",idle,{left:{...nothing,modules:2},memory_run:idle}).page),/2 updates to make in the domain catalog[^]*Open Modules/);
assert.match(text(open({...plan,items:[]}).page),/The plan is not complete\. Prepare a new plan\./);
// The text says what changes by itself, as the two settings of the project allow.
assert.match(text(open(plan).page),/Nothing changes before you apply a change\./);
vm.runInContext('state.preferences={autoTidyPlan:"on",autoTidyApply:"on"}',context);
assert.match(text(open(plan).page),/MemConstruct saves the safe changes of a plan in the background by itself\. Each other change waits for you\.\s+Automatic plans: on\./);
vm.runInContext('state.preferences={autoTidyApply:"on"}',context);
assert.match(text(open(plan).page),/Nothing changes before you apply a change\.\s+Automatic plans: off\./);
vm.runInContext('state.preferences={}',context);
// While the server prepares a plan, the tab says so, and the user cannot start a second run.
const busy=open(plan,"v1",{...idle,running:true});
assert.match(text(busy.page),/MemConstruct prepares a plan in the background/);
assert.equal(button(busy.page,"Prepare a new plan").disabled,true);
// The tab asks until the run ends. The page and the selected boxes stay meanwhile.
const picked=boxes(busy.page)[3];
picked.checked=true;picked.attrs.onchange();
const before=reloads;
tidyReply={plan,run:{...idle,running:true}};
await tick();
assert.match(text(busy.page),/MemConstruct prepares a plan in the background/);
assert.equal(timers.length,1);
// A run that left the plan as it was changes only the state of the run.
tidyReply={plan,run:idle};
await tick();
assert.doesNotMatch(text(busy.page),/MemConstruct prepares a plan in the background/);
assert.match(text(button(busy.page,"Apply")),/Apply 3 changes/);
assert.equal(timers.length,0);
// A new plan for the same catalog shows in the tab, without a new page.
const fresh=open(plan,"v1",{...idle,running:true});
tidyReply={plan:{...plan,token:"k2",items:[plan.items[5]]},run:idle};
await tick();
assert.equal(fresh.count(),1);
assert.equal(reloads,before);
// A plan that saved changes by itself is for a newer catalog, so the page loads again.
open(plan,"v1",{...idle,running:true});
tidyReply={plan:{...plan,token:"k3",catalog_version:"v2"},run:idle};
await tick();
assert.equal(reloads,before+1);
// A tab that the user left asks no more.
shown=false;
open(plan,"v1",{...idle,running:true});
await tick();
assert.equal(timers.length,0);
shown=true;
// A plan for a newer catalog than the one of the page loads the page again.
const newer=open(null);
const pages=reloads;
const changing=button(newer.page,"Prepare a plan with Codex").attrs.onclick({currentTarget:{}});
answer({plan:{...plan,catalog_version:"v2"},run:idle});
await changing;
assert.equal(reloads,pages+1);
// The store can keep suggestions also when the plan fails.
const failing=open(null);
const refreshes=refreshed;
const failed=button(failing.page,"Prepare a plan with Codex").attrs.onclick({currentTarget:{}});
answer(Promise.reject(Object.assign(new Error("The catalog changed."),{status:400})));
await assert.rejects(failed,/The catalog changed/);
assert.equal(refreshed,refreshes+1);
// A connection that ends leaves the run of the server, so the page loads again and follows it.
const cut=button(failing.page,"Prepare a plan with Codex").attrs.onclick({currentTarget:{}});
const loadsBefore=reloads;
answer(Promise.reject(new TypeError("Failed to fetch")));
await assert.rejects(cut,/Failed to fetch/);
assert.deepEqual([reloads,refreshed],[loadsBefore+1,refreshes+1]);
// A run in the background that stopped names its reason. Without the setting, nothing tries again.
assert.doesNotMatch(text(open(plan,"v1",{...idle,error:"The judge has no quota."}).page),/tries again/);
vm.runInContext('state.preferences={autoTidyPlan:"on"}',context);
assert.match(text(open(plan,"v1",{...idle,error:"The judge has no quota."}).page),/The plan in the background stopped\. The judge has no quota\. MemConstruct tries again in an hour/);
assert.doesNotMatch(text(open(plan).page),/in the background stopped/);
assert.ok(!button(open({...plan,items:[plan.items[2]]}).page,"Apply"));
// A run that ends after the user left the page loads the page that shows now.
shown=false;
const late=open(null);
const loaded=reloads;
const leaving=button(late.page,"Prepare a plan with Codex").attrs.onclick({currentTarget:{}});
answer({plan,run:idle});
await leaving;
assert.equal(reloads,loaded+1);
""")

    def test_the_domains_page_opens_alias_overlaps_with_its_tasks(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.digest="p";state.view="aliases";
globalThis.requests=[];
const overlaps=[{domain:"calls",alias:"nextiva",also_labels:"usage"},{domain:"usage",alias:"sync_nextiva",also_labels:"calls"}];
loadCatalog=async()=>({catalog:"domains.json",domains:[{id:"calls",name:"Calls"},{id:"usage",name:"Usage"}]});
projectApi=async(path,options)=>{
  requests.push(path);
  if(path==="catalog/overlaps/keep"){return {kept_overlaps:options.body.overlaps};}
  return ({aliases:[],"aliases/local":[],"catalog/modules":{count:0},dashboard:{reviews:[],aliases:[],tasks:[]},
   "catalog/tidy":{plan:null,run:{wait:0,running:false,error:null,done:0,total:0,stopping:false}},
   "catalog/domains/health":{agent:"Codex",tasks:2,overlap_window:200,kept_overlaps:[],
    usage:{calls:{active:0,overlaps:[overlaps[0]]},usage:{active:0,overlaps:[overlaps[1]]}},
    overlap_tasks:[{...overlaps[0],tasks:[{id:"t1",title:"Sync the calls"}]},{...overlaps[1],tasks:[]}]},
  })[path];
};
`,context);
const page=await context.domainsView();
page.isConnected=true;
const tab=()=>nodes(page).find(n=>n.tag==="button"&&text(n).includes("Alias overlaps"));
// Tidy up counts the work, so this tab shows no count.
assert.equal(text(tab()).trim(),"Alias overlaps");
tab().attrs.onclick();
assert.match(text(page),/calls[^]*nextiva[^]*1 recent task[^]*Sync the calls/);
// The page needs no list of all tasks for the titles.
assert.ok(!context.requests.includes("tasks"));
// The tab reads the whole evidence window, so it has no choice of tasks.
const taskWindow=()=>nodes(page).filter(n=>n.attrs["aria-label"]==="Recent tasks").length;
assert.equal(taskWindow(),0);
// A decision paints this tab again, and it asks for the plan, which can hold the same decision.
vm.runInContext("act=(_,work)=>work();",context);
await nodes(page).find(n=>n.tag==="button"&&text(n).trim()==="Keep").attrs.onclick({currentTarget:{}});
assert.match(text(page),/No overlap waits for your decision\.[^]*Kept\s+1/);
assert.equal(context.requests.filter(path=>path==="catalog/tidy").length,2);
""")

    def run_frontend(self, assertions: str) -> None:
        source = (
            Path(__file__).parents[1] / "src/mem_construct/ui/interface/static/app.js"
        )
        harness = r"""
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const NO_MAINTENANCE={suggestions:{},errors:{},placed:[],uncovered_modules:[],stale_module_aliases:[],stale_shared_modules:[],count:0,needs_more_domains:false};
const context = vm.createContext({document:{addEventListener(){},body:{append(node){context.dialog=node;}}}, URLSearchParams, setTimeout, clearTimeout, location:{hash:""},
  history:{state:null,replaceState(state){this.state=state;}}});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
vm.runInContext(`
h = (tag, attrs={}, ...children) => ({tag,attrs,children:children.flat(Infinity).filter(x=>x!=null&&x!==false),value:attrs.value||"",disabled:!!attrs.disabled,checked:!!attrs.checked,listeners:{},classList:{toggle(){},add(name){attrs.class=[attrs.class,name].filter(Boolean).join(" ");}},querySelector(){return null;},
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
            # An endless loop in the page then fails the test.
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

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

    def test_health_links_open_verification_for_checks_and_changed_sources(
        self,
    ) -> None:
        self.run_frontend(r"""
const record={id:1,status:"active",check_failed:true,source_removed:true,source_lines:[{state:"removed",commit:"abc123"}]};
context.projectApi=async()=>[record];
const signals=await context.healthView();
const links=nodes(signals).filter(n=>n.tag==="a");
for (const label of ["Review proof","Review claim"]) {
  const link=links.find(n=>text(n).trim()===label);
  assert.equal(link.attrs.href,"#/project/records?record=1&tab=verification");
}
// A failed check with a saved command offers its recheck.
const failedCheck={id:2,status:"active",check_failed:true,saved_check:["make","test"]};
context.projectApi=async()=>[failedCheck];
const health=text(await context.healthView());
assert.match(health,/memc recheck 2/);
// The page shows only the groups with memories, and always the check of the evidence files.
assert.match(health,/Check evidence files[^]*Failed checks[^]*Never recalled/);
assert.doesNotMatch(health,/Changed sources/);
// A decision waits in Needs attention, so it is not a signal.
const decided={...failedCheck,deliveries:1,check_verdict:"disproved",check_review_open:true,source_removed:true,proposal_ready:true,
  source_lines:[{state:"removed",commit:"abc123"}]};
context.projectApi=async()=>[decided];
assert.match(text(await context.healthView()),/No signals/);
// A long group folds its rest.
context.projectApi=async()=>[1,2,3,4,5,6,7].map(id=>({...decided,id,deliveries:0}));
assert.match(text(await context.healthView()),/Never recalled\s+7[^]*#5[^]*Show 2 more[^]*#6/);
context.projectApi=async()=>[record];
context.location.hash=links.find(n=>text(n).trim()==="Review proof").attrs.href;
context.loadCatalog=async()=>({domains:[],kinds:[]});
const view=await context.recordsView(1);
const panel=nodes(view).find(n=>n.attrs["aria-label"]==="Verification");
assert.equal(panel.hidden,false);
assert.match(text(panel),/Save my proof/);
""")

    def test_project_settings_show_the_saved_choice_of_the_domain_check(self) -> None:
        self.run_frontend(r"""
// Project settings holds both choices of the catalog change.
const chosen=key=>context.catalogChangeRows().flatMap(nodes).find(n=>n.attrs.name===key&&n.checked).attrs.value;
for(const [saved,shown] of [["{}","off"],['{autoDomainCheck:"off"}',"off"],['{autoDomainCheck:"on"}',"on"]]){
  vm.runInContext(`state.preferences=${saved}`,context);
  assert.equal(chosen("autoDomainCheck"),shown);
  assert.equal(chosen("autoDomainApply"),"off");
}
vm.runInContext('globalThis.saved=[];projectApi=async(path,options)=>{saved.push(options.body);return {};}',context);
context.catalogChangeRows().flatMap(nodes).find(n=>n.attrs.id==="autoDomainApply-on").attrs.onchange({target:{value:"on"}});
await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(JSON.parse(JSON.stringify(context.saved)),[{autoDomainApply:"on"}]);
// The banner of a catalog change names the choice and links to it.
const banner=context.domainIssueActions([{id:1,status:"active",scopes:"[]",scopes_catalog_changed:true}]);
assert.match(banner.map(text).join(" "),/The automatic check is on\..*Change it in Project settings/);
assert.equal(banner.flatMap(nodes).find(n=>n.tag==="a").attrs.href,"#/project/settings/automation");
""")

    def test_the_modules_tab_follows_the_background_check(self) -> None:
        self.run_frontend(r"""
const settle=async()=>{for(let i=0;i<5;i++){await new Promise(resolve=>setImmediate(resolve));}};
const catalog={domains:[{id:"calls",name:"Calls"}]};
const modules={...NO_MAINTENANCE,count:2,uncovered_modules:["a.py","b.py"]};
const idle={wait:0,running:false,error:null,done:0,total:0,stopping:false};
let run=idle, saved=modules;
context.timers=[];context.calls=[];
context.projectApi=async(path)=>{context.calls.push(path);return path==="catalog/modules"?saved:run;};
vm.runInContext('setTimeout=(fn,ms)=>timers.push([fn,ms]);state.digest="project";state.view="aliases";state.preferences={};moduleChoices.clear()',context);
const open=()=>context.h("div",{},context.modulesTab(modules,catalog,"project"));
const suggest=page=>nodes(page).find(n=>n.tag==="button"&&text(n).trim()==="Suggest domains");
const stop=page=>nodes(page).find(n=>n.attrs?.id==="stop-module-check");
const values=page=>nodes(page).filter(n=>n.tag==="select").map(n=>n.value);
// Before an answer, the page asks the question and no check. An answer is the saved setting.
const asks=open();
await settle();
assert.match(text(asks),/Let Codex suggest domains in the background\?[^]*the path and the first 200 lines of each committed file without a domain, and the domain catalog/);
assert.deepEqual(context.calls,[]);
vm.runInContext('globalThis.answers=[];rememberView=changes=>{answers.push(changes);Object.assign(state.preferences,changes);};preferenceWrites=Promise.resolve();render=()=>{}',context);
nodes(asks).find(n=>n.attrs?.["data-action"]==="module-check-off").attrs.onclick();
assert.deepEqual(JSON.parse(JSON.stringify(context.answers)),[{autoModuleCheck:"off"}]);
// With the setting off, the page asks for no check.
const off=open();
await settle();
assert.match(text(off),/The automatic check is off\./);
assert.deepEqual(context.calls,[]);

// The page shows the wait, the progress, and each new suggestion.
vm.runInContext('state.preferences={autoModuleCheck:"on"}',context);
run={...idle,wait:240};
const page=open();
await settle();
assert.match(text(page),/starts in about 4 minutes\./);
assert.equal(context.timers.at(-1)[1],240000);
run={...idle,running:true,done:1,total:2};
saved={...modules,suggestions:{"a.py":{domain:"calls",new_domain:null,reason:"It dials."}}};
context.timers.pop()[0]();
await settle();
assert.match(text(page),/checked 1 of 2 modules in the background\.[^]*It dials\./);
assert.deepEqual(values(page),["calls",""]);
assert.equal(suggest(page).disabled,true);
// Stop asks the server and shows its reply.
run={...run,stopping:true};
await stop(page).attrs.onclick({currentTarget:{}});
assert.ok(context.calls.includes("catalog/modules/auto-check/stop"));
assert.match(text(stop(page)),/Stops after this module/);
// The end of the run fills in the last answers. An error is no choice.
run={...idle,error:"You stopped it."};
saved={...saved,errors:{"b.py":"Codex timed out."}};
context.timers.pop()[0]();
await settle();
assert.match(text(page),/The background check stopped\. You stopped it\.[^]*Codex timed out\./);
assert.deepEqual(values(page),["calls",""]);
assert.equal(suggest(page).disabled,false);
assert.equal(context.timers.length,0);
// A later suggestion replaces the error, but not a choice of the user.
vm.runInContext('moduleChoices.set("project:a.py",{value:"\\0shared",reason:""})',context);
modules.suggestions={"a.py":saved.suggestions["a.py"],"b.py":{domain:"calls",new_domain:null,reason:"It rings."}};
assert.deepEqual(values(open()),["\0shared","calls"]);
// A newer suggestion replaces the earlier one that the user did not choose.
modules.suggestions={...modules.suggestions,"b.py":{domain:null,new_domain:null,reason:"Many use it."}};
assert.deepEqual(values(open()),["\0shared","\0shared"]);
// A whole run can pass between two questions. The page still shows its suggestions.
await settle();
vm.runInContext('moduleChoices.clear();timers.length=0',context);
modules.suggestions={};
run={...idle,wait:60};
const waiting=open();
await settle();
run=idle;
context.timers.pop()[0]();
await settle();
assert.deepEqual(values(waiting),["calls",""]);
// A late reply of an earlier page changes no choice of the newer one.
vm.runInContext('moduleChoices.clear()',context);
run={...idle,wait:60};
open();
await settle();
const late=context.timers.pop()[0], ask=context.projectApi;
let reply;
context.projectApi=path=>path==="catalog/modules"?new Promise(done=>{reply=()=>done(saved);}):ask(path);
run=idle;
late();
await settle();
context.projectApi=ask;
catalog.domains.push({id:"new",name:"New"});
const newer=open();
const picked=nodes(newer).find(n=>n.tag==="select");
picked.value="new";
picked.attrs.onchange();
reply();
await settle();
assert.equal(vm.runInContext('moduleChoices.get("project:a.py").value',context),"new");
// Another page ends the questions.
await settle();
context.calls.length=0;
run={...idle,running:true,total:2};
open();
await settle();
vm.runInContext('state.view="records"',context);
context.calls.length=0;
context.timers.pop()[0]();
await settle();
assert.deepEqual(context.calls,[]);
""")

    def test_a_tab_and_a_batch_review_drop_an_old_record_link(self) -> None:
        self.run_frontend(r"""
context.history.replaceState=(state,title,url)=>{if(url){context.location.hash=url;}};
const review={id:2,status:"active",scopes:"[]",source_removed:true,proposal_ready:true,source_lines:[{state:"removed",commit:"abc123"}]};
context.loadCatalog=async()=>({domains:[],kinds:[],source_batch_max:6});
context.projectApi=async()=>[review];
vm.runInContext('document.getElementById=()=>null;act=()=>{};',context);
const root="#/"+vm.runInContext("state.digest",context);
const press=async(hash,label)=>{
  context.location.hash=root+hash;
  const page=await context.recordsView();
  nodes(page).find(n=>n.tag==="button"&&text(n).trim().startsWith(label)).attrs.onclick({});
  return context.location.hash;
};
assert.equal(await press("/records?record=2","Needs attention"),root+"/records");
// Next item needs the inbox link.
assert.equal(await press("/records?record=2&from=inbox","Needs attention"),root+"/records?record=2&from=inbox");
vm.runInContext('state.recordTab="attention"',context);
context.location.hash=root+"/records";
const page=await context.recordsView();
context.location.hash=root+"/records?record=2&from=inbox";
nodes(page).find(n=>n.attrs.id==="source-review-abc123").attrs.onclick({});
assert.equal(context.location.hash,root+"/records");
// A Needs attention link keeps its tab.
context.location.hash=root+"/records?attention=1";
nodes(page).find(n=>n.attrs.id==="source-review-abc123").attrs.onclick({});
assert.equal(context.location.hash,root+"/records?attention=1");
context.location.hash=root+"/records?record=2";
// Back from To review opens the memory again.
context.history.replaceState=(state,title,url)=>{if(url){throw new Error("The record link is gone.");}};
nodes(page).find(n=>n.tag==="button"&&text(n).trim().startsWith("To review")).attrs.onclick({});
assert.equal(context.location.hash,root+"/review");
""")

    def test_needs_attention_reviews_source_changes_by_commit(self) -> None:
        self.run_frontend(r"""
const review={id:2,status:"active",scopes:"[]",source_removed:true,proposal_ready:true,source_lines:[{state:"removed",commit:"abc123"}]};
context.rows=[review,{id:3,status:"active",scopes:"[]",missing_domains:["gone"]}];
context.loadCatalog=async()=>({domains:[],kinds:[],source_batch_max:6});
context.projectApi=async()=>context.rows;
vm.runInContext('document.getElementById=()=>null;state.recordTab="attention"',context);
let page=await context.recordsView();
const include=()=>nodes(page).find(n=>n.attrs["aria-label"]==="Include memory #2");
const batches=()=>nodes(page).find(n=>n.attrs.class==="source-batches");
assert.match(text(batches()),/by commit \(1\)[^]*Review recommendations \(1\)/);
// A choice and the open section stay after a repaint.
batches().attrs.ontoggle({currentTarget:{open:true}});
include().checked=false;
include().attrs.onchange();
page=await context.recordsView();
assert.equal(include().checked,false);
assert.equal(batches().attrs.open,true);
// A repaint finds each control again by its ID.
for (const id of ["source-batches","source-abc123-2","source-review-abc123"]) { assert.ok(nodes(page).some(n=>n.attrs.id===id),id); }
// Another reason hides the batches.
nodes(page).find(n=>n.attrs.id==="attention-reason-missing").attrs.onclick();
assert.equal(batches(),undefined);
// The choice of a finished review goes. Active memories have no batches.
context.rows=[{...review,proposal_ready:false}];
await context.recordsView();
assert.equal(vm.runInContext("sourceChoices.size",context),0);
context.rows=[review];
vm.runInContext('state.recordTab="active";state.attentionReason=""',context);
page=await context.recordsView();
assert.equal(batches(),undefined);
""")

    def test_the_status_column_shows_only_with_a_status(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.catalog={domains:[]}',context);
const plain={id:1,status:"active",scopes:"[]",text:"Refund"};
const heads=rows=>nodes(context.recordTable(rows,()=>{})).filter(n=>n.tag==="th").map(n=>text(n).trim());
assert.deepEqual(heads([plain]),["Memory","Domains"]);
assert.deepEqual(heads([plain,{...plain,id:2,pinned:true}]),["Memory","Domains","Status"]);
// A row of a task names only the facts that it has.
const row=text(context.taskTable([{id:"t",scopes:[],delivered:[],created_count:0}],()=>{},()=>{}));
assert.doesNotMatch(row,/Unknown|recalled|created|Started/);
""")

    def test_candidates_that_revise_one_memory_name_each_other(self) -> None:
        self.run_frontend(r"""
context.loadCatalog=async()=>({catalog:"domains.json",domains:[]});
context.projectApi=async path=>path==="approvals"?{commands:[],suggestions:[]}:path==="candidates"
  ?[{id:4,status:"candidate",scopes:"[]",text:"A",revision_of:1},{id:5,status:"candidate",scopes:"[]",text:"B",revision_of:1}]:{id:1,scopes:"[]",text:"Old"};
const page=await context.reviewView();
assert.match(text(page),/Other candidates revise the same memory:\s+#5/);
""")

    def test_maintenance_saves_module_domains(self) -> None:
        self.run_frontend(r"""
const calls=[];
const maintenance={...NO_MAINTENANCE,count:2,uncovered_modules:["src/sync_nextiva.py","src/other.py"]};
vm.runInContext('state.projects=[{digest:"project",root:"/repo"}];state.preferences={};state.view="aliases";globalThis.renders=0;render=()=>{renders++;}',context);
context.projectApi=async (path,options)=>{
  if (options?.body&&path!=="catalog/domains/health") { calls.push([path,options.body]); }
  if (path==="catalog/modules") { return maintenance; }
  if (path==="aliases"||path==="aliases/local") { return []; }
  if (path==="catalog/domains/health") { return {agent:"Codex",tasks:0,usage:{calls:{active:0,lookups:0,hits:0,hidden:0,overlaps:[]}},kept_overlaps:[],overlap_tasks:[]}; }
  if (path==="catalog/tidy") { return {plan:null,run:{wait:0,running:false,error:null,done:0,total:0,stopping:false}}; }
  if (path==="catalog") { return {catalog:"/repo/domains.json",domains:[{id:"calls",name:"Calls"}]}; }
  if (path==="catalog/modules/suggest") { return {suggestion:{domain:"calls",new_domain:null,reason:"It syncs calls."}}; }
  if (path==="catalog/modules/assign"&&options.body.module===context.refused) { throw new Error("Refused."); }
  if (path==="catalog/modules/assign") { return {uncovered_modules:context.left||maintenance.uncovered_modules}; }
  return {};
};
const sent=()=>JSON.parse(JSON.stringify(calls.splice(0)));
const page=await context.domainsView();
const button=(root,label)=>nodes(root).find(n=>n.tag==="button"&&text(n).trim()===label);
const tabNamed=label=>nodes(page).find(n=>n.tag==="button"&&n.attrs["aria-pressed"]&&text(n).trim().startsWith(label));
// A gap in the catalog is work, so Tidy up counts it and opens first.
assert.equal(tabNamed("Tidy up").attrs["aria-pressed"],"true");
assert.match(text(tabNamed("Tidy up")),/2/);
assert.equal(text(tabNamed("Modules")).trim(),"Modules");
tabNamed("Modules").attrs.onclick();
// The tab keeps its rows while the user reads another tab.
const row=nodes(page).find(n=>n.attrs?.class==="module-row");
nodes(page).find(n=>n.tag==="button"&&text(n).includes("Alias overlaps")).attrs.onclick();
assert.ok(!button(page,"Save all"));
nodes(page).find(n=>n.tag==="button"&&/^\s*Modules\b/.test(text(n))).attrs.onclick();
assert.equal(nodes(page).find(n=>n.attrs?.class==="module-row"),row);
// Nothing is saved before the user confirms the suggestions.
assert.equal(button(page,"Save").disabled,true);
assert.equal(button(page,"Save all").disabled,true);
await button(page,"Suggest domains").attrs.onclick({currentTarget:{}});
assert.match(text(page),/It syncs calls\./);
assert.deepEqual(sent().map(([path])=>path),["catalog/modules/suggest","catalog/modules/suggest"]);
await button(page,"Save").attrs.onclick({currentTarget:{}});
assert.deepEqual(sent(),[["catalog/modules/assign",{module:"src/sync_nextiva.py",domain:"calls"}]]);
// A choice that the user makes while the judge reads stays.
const reading=button(page,"Suggest domains").attrs.onclick({currentTarget:{}});
const select=nodes(page).find(n=>n.tag==="select");
select.value="\0shared";
select.attrs.onchange();
await reading;
assert.equal(select.value,"\0shared");
sent();
// Save all sends each choice. A refused module keeps its choice, and the page shows what is left.
context.refused="src/other.py";
context.renders=0;
await button(page,"Save all").attrs.onclick({currentTarget:{}});
assert.deepEqual(sent(),[["catalog/modules/assign",{module:"src/sync_nextiva.py",domain:null}],
  ["catalog/modules/assign",{module:"src/other.py",domain:"calls"}]]);
assert.equal(context.renders,1);
assert.equal(vm.runInContext("[...moduleChoices.keys()].join()",context),"project:src/other.py");
// One saved name can place the next file too. Save all skips that file and goes on.
context.refused="";
context.left=["src/last.py"];
maintenance.uncovered_modules=["a/models.py","b/models.py","src/last.py"];
vm.runInContext('moduleChoices.clear();globalThis.said="";say=text=>{said=text;};for (const p of ["a/models.py","b/models.py","src/last.py"]) { moduleChoices.set("project:"+p,{value:"calls",reason:""}); }',context);
await button(await context.domainsView(),"Save all").attrs.onclick({currentTarget:{}});
assert.deepEqual(sent().map(([,body])=>body.module),["a/models.py","src/last.py"]);
assert.match(context.said,/also covers b\/models\.py/);
assert.equal(vm.runInContext("moduleChoices.size",context),0);
// Save on one row also ends the choice of the other file with that name.
vm.runInContext('for (const p of ["a/models.py","b/models.py","src/last.py"]) { moduleChoices.set("project:"+p,{value:"calls",reason:"",automatic:true}); }',context);
await button(await context.domainsView(),"Save").attrs.onclick({currentTarget:{}});
assert.equal(vm.runInContext("[...moduleChoices.keys()].join()",context),"project:src/last.py");
vm.runInContext("moduleChoices.clear()",context);
sent();
context.left=null;
// A choice of a removed domain is dropped, because the selector cannot show it.
vm.runInContext('moduleChoices.set("project:src/last.py",{value:"gone",reason:""})',context);
const listed=await context.domainsView();
assert.equal(button(listed,"Save all").disabled,true);
assert.equal(vm.runInContext("moduleChoices.size",context),0);
// The judge can name a domain that is newer than the page. The next render offers it.
const api=context.projectApi;
context.projectApi=(path,options)=>path==="catalog/modules/suggest"?{suggestion:{domain:"new",new_domain:null,reason:"It is new."}}:api(path,options);
await button(listed,"Suggest domains").attrs.onclick({currentTarget:{}});
assert.equal(button(listed,"Save all").disabled,true);
context.projectApi=api;
vm.runInContext("moduleChoices.clear()",context);
sent();
maintenance.uncovered_modules=["src/sync_nextiva.py","src/other.py"];
// A new domain that fits better waits in the row. Creating it selects it and saves no module.
vm.runInContext('moduleChoices.clear();globalThis.newDomainDialog=(...args)=>{globalThis.opened=args;}',context);
const fits=context.projectApi;
const draft={id:"nextiva",name:"Nextiva",description:"Calls"};
context.projectApi=(path,options)=>path==="catalog/modules/suggest"?{suggestion:{domain:null,new_domain:draft,reason:"It syncs."}}:fits(path,options);
const unplaced=await context.domainsView();
const offer=()=>button(unplaced,"Review new domain");
assert.equal(offer().hidden,true);
const suggesting=button(unplaced,"Suggest domains").attrs.onclick({currentTarget:{}});
assert.ok(offer().disabled&&button(unplaced,"New domain").disabled);
await suggesting;
assert.ok(!offer().disabled&&!button(unplaced,"New domain").disabled);
assert.equal(offer().hidden,false);
assert.match(text(unplaced),/New domain Nextiva: It syncs\./);
assert.equal(button(unplaced,"Save").disabled,true);
// A second run asks nothing about a draft that waits.
sent();
await button(unplaced,"Suggest domains").attrs.onclick({currentTarget:{}});
assert.deepEqual(sent(),[]);
offer().attrs.onclick();
const [,created,source]=context.opened;
assert.deepEqual(JSON.parse(JSON.stringify(source.draft)),draft);
// Another file with the same draft takes the created domain. A different draft no longer counts.
vm.runInContext('moduleChoices.set("project:src/third.py",{value:"",draft:{id:"other"},reason:""})',context);
created({id:"nextiva",name:"Nextiva"});
assert.equal(vm.runInContext('[...moduleChoices].map(([k,c])=>k+"="+c.value).join()',context),"project:src/sync_nextiva.py=nextiva,project:src/other.py=nextiva");
assert.deepEqual(sent(),[]);
context.projectApi=fits;
vm.runInContext("moduleChoices.clear()",context);
// The suggestions of an agent are filled in. A choice on the page has priority.
maintenance.suggestions={"src/sync_nextiva.py":{domain:"calls",new_domain:null,reason:"Agent reason."},
  "src/other.py":{domain:null,new_domain:null,reason:"Many use it."}};
vm.runInContext('moduleChoices.set("project:src/other.py",{value:"calls",reason:""})',context);
const filled=await context.domainsView();
assert.match(text(filled),/Agent reason\./);
assert.deepEqual(nodes(filled).filter(n=>n.tag==="select").map(n=>n.value),["calls","calls"]);
vm.runInContext("moduleChoices.clear()",context);
assert.deepEqual(nodes(await context.domainsView()).filter(n=>n.tag==="select").map(n=>n.value),["calls","\0shared"]);
assert.deepEqual(sent(),[]);
maintenance.suggestions={};
vm.runInContext("moduleChoices.clear()",context);
// A repaint while the judge reads shows the reply on the new row.
vm.runInContext("moduleChoices.clear()",context);
const old=button(await context.domainsView(),"Suggest domains").attrs.onclick({currentTarget:{}});
const repainted=await context.domainsView();
await old;
assert.match(text(repainted),/It syncs calls\./);
assert.equal(button(repainted,"Save").disabled,false);
// A live render that does not paint gives the hooks back. The shown page then gets the replies.
vm.runInContext("moduleChoices.clear()",context);
const shown=await context.domainsView();
const judged=button(shown,"Suggest domains").attrs.onclick({currentTarget:{}});
vm.runInContext("globalThis.hooks=pageHooks()",context);
await context.domainsView();
vm.runInContext("restorePageHooks(hooks)",context);
await judged;
assert.equal(button(shown,"Save").disabled,false);
// A live render that started before the tab opened has no hooks to give back. The run still reads each file.
vm.runInContext("moduleChoices.clear();state.modulePainters=null;restorePageHooks({modulePainters:null})",context);
const early=await context.domainsView();
const all=button(early,"Suggest domains").attrs.onclick({currentTarget:{}});
vm.runInContext("restorePageHooks({modulePainters:null})",context);
await all;
assert.deepEqual(nodes(early).filter(n=>n.tag==="select").map(n=>n.value),["calls","calls"]);
// New work in another tab does not move the page away from the tab that it opened.
context.history.state=null;
vm.runInContext("domainViews.clear()",context);
const quiet=context.projectApi;
context.projectApi=(path,options)=>path==="catalog/modules"?{...NO_MAINTENANCE,count:0}:quiet(path,options);
await context.domainsView();
context.projectApi=(path,options)=>path==="aliases"?[{id:1,alias:"prod logs",domain:"calls"}]:quiet(path,options);
const stays=await context.domainsView();
assert.match(text(nodes(stays).find(n=>n.tag==="button"&&n.attrs["aria-pressed"]==="true")),/All domains/);
context.projectApi=quiet;
context.history.state=null;
vm.runInContext('domainViews.set(state.digest,"Modules")',context);
// An earlier load that ends last does not take the hooks of the shown page.
const answer=context.projectApi;
context.projectApi=(path,options)=>path==="catalog/modules"?new Promise(done=>{context.finishHealth=()=>done(maintenance);}):answer(path,options);
const obsolete=context.domainsView();
vm.runInContext("state.renderCount++;globalThis.painters=state.modulePainters",context);
context.finishHealth();
await obsolete;
assert.equal(vm.runInContext("state.modulePainters===painters",context),true);
context.projectApi=answer;
// A page keeps no paint function of an earlier page.
maintenance.uncovered_modules=[];
maintenance.stale_shared_modules=["gone"];
maintenance.count=1;
await context.domainsView();
assert.equal(vm.runInContext("state.modulePainters.size",context),0);
// An alias of a removed module opens the dialog of its domain without the alias.
maintenance.stale_module_aliases=[{domain:"calls",alias:"old_calls"}];
vm.runInContext("globalThis.changeDialog=domainChangeDialog;domainChangeDialog=options=>{globalThis.change=options;}",context);
button(await context.domainsView(),"Review removal").attrs.onclick();
assert.equal(context.change.domain.id,"calls");
assert.equal(context.change.start.mode,"edit");
assert.deepEqual([...context.change.start.drop_aliases],["old_calls"]);
// The domain can be newer than the catalog of the page.
maintenance.stale_module_aliases=[{domain:"newer",alias:"old_calls"}];
context.change=null;
vm.runInContext("globalThis.sayBefore=say;say=(...args)=>{globalThis.said=args;}",context);
button(await context.domainsView(),"Review removal").attrs.onclick();
assert.equal(context.change,null);
assert.deepEqual([...context.said],["The catalog changed. Reload the page.",true]);
vm.runInContext("say=sayBefore;domainChangeDialog=changeDialog",context);
maintenance.stale_module_aliases=[];
// A catalog without enough domains asks for domains first. It lists no module.
Object.assign(maintenance,{uncovered_modules:Array(51).fill("src/a.py"),needs_more_domains:true});
const empty=await context.domainsView();
assert.match(text(empty),/Extend the domain catalog[^]*51 modules have no domain/);
assert.equal(nodes(empty).filter(n=>n.tag==="select").length,0);
""")

    def test_maintenance_shows_on_the_overview_and_in_the_sidebar(self) -> None:
        self.run_frontend(r"""
const project={digest:"p".repeat(64),name:"Demo",root:"/demo",available:true,changed:1,
  records:{candidate:0,active:3},pending_aliases:0,unshared_aliases:0,open_reviews:0,maintenance:2};
context.project=project;
const health=vm.runInContext("projectHealth(project)",context);
assert.equal(text(health).trim(),"Modules to review");
assert.match(health.attrs.href,/aliases\?tab=modules$/);
project.maintenance=0;
assert.equal(text(vm.runInContext("projectHealth(project)",context)).trim(),"All clear");
project.maintenance=2;
// A review is more urgent than maintenance.
project.records.candidate=1;
assert.equal(text(vm.runInContext("projectHealth(project)",context)).trim(),"Waiting for you");
project.records.candidate=0;
const panels=vm.runInContext("overviewPanels([project],new Map([[project.digest,{reviews:[],aliases:[],tasks:[],unshared_aliases:0}]]),false,null)",context);
assert.match(text(panels),/Waiting for you\s*1/);
assert.match(text(panels),/2 updates to make in the domain catalog/);
const row=nodes(panels).find(n=>n.attrs.class==="inbox-row");
assert.match(row.attrs.href,/aliases\?tab=modules&from=inbox$/);
// The Modules card shows only with work. It filters the projects, and the page of one project keeps the filter.
const cards=(projects,scope=null)=>{
  context.list=projects;
  context.scoped=scope;
  const page=vm.runInContext("state.projects=list;projectsView(new Map(),scoped)",context);
  return nodes(page).filter(n=>/^queue-card /.test(n.attrs?.class)).find(n=>n.attrs.id==="filter-modules");
};
const idle={...project,digest:"i".repeat(64),maintenance:0};
assert.equal(cards([idle]),undefined);
const card=cards([project,idle]);
assert.match(text(card),/Modules\s+2/);
card.attrs.onclick();
const chosen=()=>vm.runInContext("projectList.queue?.id",context);
assert.equal(chosen(),"modules");
assert.equal(cards([project,idle],idle),undefined);
assert.equal(chosen(),"modules");
assert.match(cards([project],project).attrs.href,/aliases\?tab=modules$/);
cards([idle]);
assert.equal(chosen(),undefined);
// Earlier links open the new tab and keep the other parameters.
const root="#/"+"a".repeat(64);
assert.equal(context.currentLink(root+"/health?tab=maintenance&from=inbox"),root+"/aliases?tab=modules&from=inbox");
assert.equal(context.currentLink(root+"/domain-health"),root+"/aliases?tab=health");
assert.equal(context.currentLink(root+"/health"),root+"/health");
assert.equal(context.currentLink(root+"/records?health=review"),root+"/records?attention=1");
// The badge of Domains counts the aliases and the modules. The tab shows the count on its own page.
project.pending_aliases=1;
const badge={dataset:{count:"aliases"}};
context.document.querySelectorAll=()=>[badge];
vm.runInContext('state.view="overview";updateNavigationCounts(project)',context);
assert.equal(badge.textContent,"3");
// A plan holds the modules too, so its changes replace their count.
project.tidy_changes=5;
vm.runInContext('updateNavigationCounts(project)',context);
assert.equal(badge.textContent,"6");
project.tidy_changes=0;
// The link opens the tab, also when the user chose another tab last.
const views=[["Tidy up",1],["All domains",4],["Modules",undefined]];
context.views=views;
const first=(query,remembered)=>vm.runInContext(`firstDomainsTab(views,new URLSearchParams("${query}"),null,${JSON.stringify(remembered)},false)`,context);
assert.equal(first("tab=modules","All domains"),"Modules");
assert.equal(first("tab=health","Modules"),"All domains");
assert.equal(first("",undefined),"Tidy up");
views[0][1]=0;
assert.equal(first("",undefined),"All domains");
""")

    def test_a_catalog_change_is_a_signal_that_links_to_its_editor(self) -> None:
        self.run_frontend(r"""
context.projectApi=async()=>[
  {id:1,status:"active",missing_domains:["gone"]},
  {id:2,status:"candidate",scopes_catalog_changed:true},
  {id:3,status:"candidate",scopes_catalog_changed:true,domain_review:{status:"differs"}},
  {id:4,status:"active",scopes_catalog_changed:true,domain_review:{status:"differs"}},
];
const page=await context.healthView();
// Needs attention leaves candidates out, so their domain checks show here.
const checked=nodes(page).find(n=>n.attrs.class==="health-group"&&text(n).includes("Candidate domains"));
assert.deepEqual(nodes(checked).filter(n=>n.tag==="a").map(n=>n.attrs.href),["#/project/records?record=3"]);
const changed=nodes(page).find(n=>n.attrs.class==="health-group"&&text(n).includes("Catalog changed"));
// A removed domain waits for a decision in Needs attention, so it is not a signal.
assert.deepEqual(nodes(changed).filter(n=>n.tag==="a").map(n=>n.attrs.href),["#/project/review?record=2"]);
""")

    def test_attention_reasons_filter_domain_issues_without_empty_reasons(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.preferences={memorySort:"id"};
loadCatalog=async()=>({domains:[],kinds:[]});
state.recordTab="attention";
projectApi=async()=>[
  {id:1,status:"active",scopes:'["gone"]',missing_domains:["gone"],scopes_catalog_changed:true},
  {id:2,status:"active",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:true,
   domain_review:{status:"differs",suggestions:[{id:"drink",reason:"Juice."}]}},
  // A catalog change alone needs no decision.
  {id:3,status:"active",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:true},
  {id:4,status:"forgotten",scopes:'["gone"]',missing_domains:["gone"],scopes_catalog_changed:true},
];
recordTable=(rows)=>{globalThis.rows=rows;return h("div");};
`,context);
const view=await vm.runInContext("recordsView()",context);
const reasons=nodes(view).find(n=>n.attrs["aria-label"]==="Attention reasons");
vm.runInContext("document.getElementById=()=>null",context);
const labels=()=>reasons.children.map(n=>text(n).trim());
const choose=label=>reasons.children.find(n=>text(n).trim()===label).attrs.onclick();
assert.deepEqual(labels(),["All reasons (2)","Removed domain (1)","Domain suggestions (1)"]);
assert.match(text(view),/Lookups for new domains cannot recall 1 memory/);
assert.doesNotMatch(text(view),/Domain status/);
assert.ok(nodes(view).find(n=>n.tag==="label"&&text(n).includes("Status")).hidden);
assert.deepEqual(Array.from(context.rows,r=>r.id),[1,2]);
choose("Removed domain (1)");
assert.deepEqual(Array.from(context.rows,r=>r.id),[1]);
choose("Domain suggestions (1)");
assert.deepEqual(Array.from(context.rows,r=>r.id),[2]);
assert.doesNotMatch(text(view),/Lookups for new domains/);
vm.runInContext('globalThis.saved=projectApi;projectApi=async()=>[]',context);
const kind=nodes(view).find(n=>n.tag==="label"&&text(n).trim().startsWith("Kind")).children[1];
kind.listeners.change();
await new Promise(resolve=>setImmediate(resolve));
assert.equal(reasons.hidden,false);
assert.deepEqual(labels(),["All reasons (0)","Domain suggestions (0)"]);
choose("All reasons (0)");
assert.equal(reasons.hidden,true);
vm.runInContext('projectApi=saved',context);
kind.listeners.change();
await new Promise(resolve=>setImmediate(resolve));
choose("Domain suggestions (1)");
choose("All reasons (2)");
assert.deepEqual(Array.from(context.rows,r=>r.id),[1,2]);
// One reason repeats All reasons, so the row hides.
vm.runInContext(`projectApi=async()=>[{id:1,status:"active",scopes:'["gone"]',missing_domains:["gone"]}]`,context);
kind.listeners.change();
await new Promise(resolve=>setImmediate(resolve));
assert.equal(reasons.hidden,true);
""")

    def test_needs_attention_links_to_the_domains_from_the_judge(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
document.getElementById=()=>null;
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async()=>[{id:1,text:"Claim.",kind:"fact",status:"active",scopes:'["b"]',automatic_domains:{previous:["s"],reasons:{}}}];
state.projects=[{digest:state.digest,records:{active:2},automatic_domains:2}];
state.recordTab="attention";
`,context);
const page=()=>vm.runInContext("recordsView()",context);
const link=view=>nodes(view).find(n=>n.attrs.class==="callout"&&!n.hidden)?.children[0];
let view=await page();
// The note counts the memories of the project, also when a filter hides some of them.
assert.match(text(link(view)),/^\s*2 memories have domains from the judge\. Undo or keep them\.\s*$/);
assert.equal(link(view).attrs.href,`#/${vm.runInContext("state.digest",context)}/records?judged=1`);
// The memories themselves do not need attention, so the tab does not list or count them.
assert.match(text(view),/No memory needs attention/);
assert.match(text(nodes(view).find(n=>n.attrs["aria-label"]==="Memory views")),/Needs attention\s+0\s/);
assert.ok(!nodes(view).some(n=>n.attrs.id==="undo-automatic-domains"));
// The Active tab has the decision itself in place of the note.
vm.runInContext('state.recordTab="active"',context);
view=await page();
assert.ok(!link(view));
assert.ok(nodes(view).some(n=>n.attrs.id==="undo-automatic-domains"));
vm.runInContext('state.recordTab="attention"',context);
view=await page();
// A poll repaints only the tabs while a memory is open, so the note follows the project count there.
const count=n=>vm.runInContext(`state.projects[0].automatic_domains=${n};state.repaintMemoryTabs()`,context);
const shown=link(view);
count(1);
assert.equal(link(view),shown);
assert.match(text(shown),/1 memory has domains from the judge\./);
count(0);
assert.ok(!link(view));
count(2);
assert.match(text(link(view)),/2 memories have/);
""")

    def test_a_late_filter_request_keeps_the_list_of_the_judge_link(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
document.getElementById=()=>null;
loadCatalog=async()=>({domains:[],kinds:["fact"]});
globalThis.replies=[];
projectApi=()=>new Promise(resolve=>replies.push(resolve));
const row={text:"Claim.",kind:"fact",status:"active",scopes:'["b"]'};
globalThis.all=[{...row,id:1,automatic_domains:{previous:["s"],reasons:{}}},{...row,id:2}];
recordTable=rows=>{globalThis.rows=rows;return h("div");};
state.recordTab="attention";
`,context);
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const open=async()=>{const view=vm.runInContext("recordsView()",context);await settle();return view;};
const first=open();
await settle();
context.replies.shift()(context.all);
const kind=nodes(await first).find(n=>n.tag==="label"&&text(n).trim().startsWith("Kind")).children[1];
// The user changes a filter, and opens the link of the note before the reply.
kind.listeners.change();
vm.runInContext('state.renderCount++;location.hash="#/project/records?judged=1";restoreView({view:"records"})',context);
const second=open();
await settle();
context.replies.shift()([context.all[1]]);
await settle();
context.replies.shift()(context.all);
await second;
assert.deepEqual(Array.from(context.rows,r=>r.id),[1]);
""")

    def test_a_failed_read_keeps_the_judge_note_on_its_tab(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
document.getElementById=()=>null;
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async()=>{throw new Error("The read failed.");};
state.projects=[{digest:state.digest,records:{active:2},automatic_domains:2}];
state.recordTab="attention";
`,context);
const view=await vm.runInContext("recordsView()",context);
const note=nodes(view).find(n=>n.attrs.class==="callout");
const paint=()=>vm.runInContext("state.repaintMemoryTabs()",context);
assert.equal(note.hidden,false);
vm.runInContext("state.projects[0].automatic_domains=1",context);
paint();
assert.match(text(note),/1 memory has/);
// The tabs keep their names without a count of the memories that the page could not read.
const tabs=nodes(view).find(n=>n.attrs["aria-label"]==="Memory views").children;
const tab=name=>tabs.find(n=>text(n).trim().startsWith(name));
for(const name of ["Active","Needs attention","Archived","All"]){assert.equal(text(tab(name)).trim(),name);}
assert.match(text(tab("To review")),/To review\s+0/);
assert.equal(tab("Needs attention").attrs["aria-pressed"],"true");
// The note also leaves with its tab.
tab("Active").attrs.onclick();
assert.equal(tab("Active").attrs["aria-pressed"],"true");
assert.equal(note.hidden,true);
""")

    def test_a_page_that_loads_late_leaves_the_tabs_of_the_next_page(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
document.getElementById=()=>null;
globalThis.replies=[];
loadCatalog=()=>new Promise(resolve=>replies.push(()=>resolve({domains:[],kinds:[]})));
projectApi=()=>new Promise(resolve=>replies.push(()=>resolve([])));
`,context);
for(const page of ["recordsView()","reviewView()"]){
  context.replies.length=0;
  vm.runInContext("state.repaintMemoryTabs=null",context);
  const late=vm.runInContext(page,context);
  // The next page registers its tabs while the first one still loads.
  vm.runInContext('state.renderCount++;state.repaintMemoryTabs="next"',context);
  let done=false;
  late.then(()=>{done=true;});
  for(let i=0;i<20&&!done;i++){
    context.replies.splice(0).forEach(reply=>reply());
    await new Promise(resolve=>setImmediate(resolve));
  }
  assert.ok(done,page);
  assert.equal(vm.runInContext("state.repaintMemoryTabs",context),"next",page);
}
""")

    def test_only_the_shown_page_ends_the_list_of_the_judge(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
document.getElementById=()=>null;
loadCatalog=async()=>({domains:[],kinds:[]});
globalThis.stored=[{id:2,text:"Claim.",kind:"fact",status:"active",scopes:'["b"]'}];
projectApi=async()=>stored;
recordTable=rows=>{globalThis.rows=rows;return h("div");};
state.recordTab="active";state.automaticOnly=state.digest;
`,context);
const only=()=>vm.runInContext("state.automaticOnly",context);
// A live render builds its page apart, and render() can still reject it.
const view=await vm.runInContext("recordsView()",context);
assert.equal(only(),"project");
// Without such a memory, the page lists all memories and not an empty table.
assert.deepEqual(Array.from(context.rows,r=>r.id),[2]);
// The page ends the list when render() accepts it. A later change of the judge then hides no memory.
context.view=view;
vm.runInContext(`document.querySelector=()=>({replaceChildren(node){node.isConnected=true;},querySelectorAll(){return [];}});
paintView(view,false,[]);`,context);
assert.equal(only(),null);
""")

    def test_a_domain_decision_refreshes_the_project_count(self) -> None:
        self.run_frontend(r"""
vm.runInContext('globalThis.calls=[];projectApi=async path=>{calls.push(path);};refreshChrome=()=>calls.push("count")',context);
await context.settleDomainChanges([{id:1}],"keep",()=>context.calls.push("records"));
assert.deepEqual(Array.from(context.calls),["records/1/domains/automatic/keep","count","records"]);
context.calls.length=0;
const suggested={id:2,status:"active",scopes:'["s"]',record_version:"v",domain_review:{status:"differs",suggestions:[{id:"b",reason:"Billing."}]}};
await context.applySuggestions([suggested],()=>context.calls.push("records"));
assert.deepEqual(Array.from(context.calls),["records/2/domains/apply","count","records"]);
""")

    def test_apply_all_reports_what_it_saved_and_why_it_stopped(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
globalThis.calls=[];globalThis.messages=[];
say=(message,error=false)=>messages.push([message,error]);
projectApi=async path=>{calls.push(path);if(path===refused){throw new Error("The memory changed.");}};
`,context);
const rows=[1,2,3].map(id=>({id,status:"active",scopes:'["s"]',record_version:"v",
  domain_review:{status:"differs",suggestions:[{id:"b",reason:"Billing."}]}}));
const run=async refused=>{
  context.refused=refused;context.calls.length=0;context.messages.length=0;
  await context.applySuggestions(rows,()=>{});
  return JSON.parse(JSON.stringify([context.calls.length,context.messages]));
};
const saved=count=>`MemConstruct saved the suggested domains of ${count}. The Active tab can undo them.`;
assert.deepEqual(await run("records/2/domains/apply"),[2,[[saved("1 memory")+" Memory #2: The memory changed.",true]]]);
assert.deepEqual(await run("records/1/domains/apply"),[1,[["Memory #1: The memory changed.",true]]]);
assert.deepEqual(await run(null),[3,[[saved("3 memories"),false]]]);
""")

    def test_a_contradicted_row_names_the_domain_reason_that_lists_it(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.recordTab="attention";state.catalog={domains:[]};',context);
const record={id:1,text:"Sample",status:"contradicted",scopes:'["gone"]',missing_domains:["gone"]};
const reason=()=>text(nodes(context.recordTable([record],()=>{})).find(n=>n.attrs["data-label"]==="Reason"));
assert.match(reason(),/Contradicted\s+Removed domain/);
record.missing_domains=[];record.scopes_catalog_changed=true;
assert.match(reason(),/Contradicted\s+Catalog changed/);
assert.match(text(context.recordTable([],()=>{})),/No memory needs attention/);
vm.runInContext('state.filters.q="refund"',context);
assert.match(text(context.recordTable([],()=>{})),/clear the search/);
""")

    def test_memory_toolbar_revalidates_every_row_or_only_visible_selected_rows(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext(`
document.getElementById=()=>null;
state.recordTab="attention";
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async()=>Array.from({length:79},(_,id)=>({
  id,text:"Sample",kind:"rule",status:"active",scopes:'["a"]',missing_domains:id===78?[]:["a"],proposal_ready:id===78,
  domain_review:id===0?{status:"failed",error:"Timeout"}:null
}));
startRevalidation=(chosen)=>{globalThis.ids=chosen.map(row=>row.id);};
`,context);
const view=await vm.runInContext("recordsView()",context);
const button=label=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
const box=id=>nodes(view).find(n=>n.attrs.id==="record-select-"+id);
const select=id=>box(id).attrs.onchange({currentTarget:{checked:true}});
button("Revalidate 77 memories").attrs.onclick();
assert.equal(context.ids.length,77);
assert.ok(box(0).disabled);
const header=nodes(view).find(n=>n.tag==="thead");
assert.ok(nodes(header).includes(button("Select all (78)")));
button("Select all (78)").attrs.onclick();
assert.ok(!box(0).checked);
assert.ok(box(1).checked&&box(78).checked);
assert.match(text(view),/78 memories selected/);
assert.ok(!button("Revalidate 77 memories"));
button("Clear selection").attrs.onclick();
select(78);select(1);
button("Removed domain (78)").attrs.onclick();
assert.ok(!box(78));
assert.match(text(view),/1 memory selected/);
button("Revalidate selected").attrs.onclick();
assert.deepEqual(Array.from(context.ids),[1]);
vm.runInContext('state.recordTab="active"',context);
const active=await vm.runInContext("recordsView()",context);
// A catalog change stays out of Needs attention, so the Active tab offers the same check.
assert.ok(nodes(active).some(n=>n.tag==="button"&&text(n).trim()==="Revalidate 77 memories"));
""")

    def test_the_toolbar_shows_the_number_of_matching_memories(self) -> None:
        self.run_frontend(r"""
const bar=(rows,ids=[])=>context.memoryToolbar(rows,new Set(ids),false);
const rows=[{id:1,status:"active"},{id:2,status:"active"}];
assert.match(text(bar(rows)),/^\s*2 memories\s*$/);
assert.match(text(bar(rows,[1])),/1 memory selected/);
assert.doesNotMatch(text(bar(rows,[1])),/2 memories/);
// The empty table says that nothing matches, so the bar hides.
assert.equal(bar([]).children.length,0);
""")

    def test_a_link_to_the_active_memories_opens_the_active_tab(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
globalThis.saves=[];
state.preferences={memoryTab:"all",kind:"rule"};
rememberView=changes=>{saves.push(changes);Object.assign(state.preferences,changes);};
history.replaceState=(entry,title,hash)=>{location.hash=hash;};
loadCatalog=async()=>({domains:[{id:"api",name:"API"}],kinds:["rule","fact"]});
projectApi=async()=>[{id:1,status:"active",last_update:5},{id:2,status:"active",last_update:9},{id:3,status:"forgotten"}];
recordTable=rows=>{globalThis.shown=rows;return h("div");};
location.hash="#/project/records?health=active&domain=api";
restoreView({view:"records"});
`,context);
const view=await context.recordsView();
const tabs=nodes(view).find(n=>n.attrs?.["aria-label"]==="Memory views").children;
assert.equal(tabs[0].attrs["aria-pressed"],"true");
assert.doesNotMatch(text(view),/Clear health filter/);
// The memory with the latest update is first.
assert.deepEqual(Array.from(context.shown,r=>r.id),[2,1]);
assert.equal(vm.runInContext("saves.length",context),0);
// The first choice of the user ends the link and keeps its domain.
const kind=nodes(view).find(n=>n.tag==="label"&&n.children[0].children[0]==="Kind").children[1];
nodes(view).find(n=>n.tag==="search").attrs.oninput();
kind.value="fact";kind.listeners.change();
assert.equal(context.location.hash,"#/project/records");
vm.runInContext('restoreView({view:"records"})',context);
assert.deepEqual(vm.runInContext("[state.recordTab,state.filters.domain,state.filters.kind].join()",context),"active,api,fact");
// The other health links keep their own list.
vm.runInContext('location.hash="#/project/records?health=unused";restoreView({view:"records"})',context);
assert.match(text(await context.recordsView()),/Never recalled\s+Clear health filter/);
""")

    def test_selected_active_memories_can_be_exported_during_a_run(self) -> None:
        self.run_frontend(r"""
const shown=[{id:1,status:"active"},{id:2,status:"candidate"}];
const bar=ids=>context.memoryToolbar(shown,new Set(ids),true);
const button=(node,label)=>nodes(node).find(n=>n.tag==="button"&&text(n).trim()===label);
vm.runInContext('state.revalidation={digest:state.digest,done:0,total:2,agrees:new Map(),refused:new Map(),differs:0,failed:0}',context);
assert.ok(button(bar([1]),"Stop")&&!button(bar([1]),"Revalidate selected"));
assert.ok(!button(bar([]),"Export selected"));
assert.ok(button(bar([1,2]),"Export selected").disabled);
assert.match(text(bar([1,2])),/Select only active memories/);
button(bar([1]),"Export selected").attrs.onclick();
assert.equal(context.location.hash,"#/project/sharing");
assert.deepEqual(vm.runInContext("[...exportSelections.get(state.digest)].join()",context),"1");
""")

    def test_a_run_in_another_project_stops_the_first_run(self) -> None:
        self.run_frontend(r"""
const calls=[],finish=[];
context.api=path=>new Promise(resolve=>{calls.push(path.split("/").slice(1,4).join("/"));finish.push(resolve);});
const rows=()=>[1,2].map(id=>({id,status:"active"}));
const agree={review:{status:"agrees"}};
const first=context.startRevalidation(rows());
vm.runInContext('state.digest="other"',context);
const second=context.startRevalidation(rows());
finish[0](agree);
await first;
finish[1](agree);
await new Promise(resolve=>setImmediate(resolve));
finish[2](agree);
await second;
assert.deepEqual(calls,["project/records/1","other/records/1","other/records/2"]);
""")

    def test_revalidation_stops_after_failures_in_a_row_and_retry_continues(
        self,
    ) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.preferences={memorySort:"id"};
state.recordTab="attention";
loadCatalog=async()=>({domains:[],kinds:[]});
const rows=Array.from({length:8},(_,id)=>({
  id,text:"Sample",status:"active",scopes:'["a"]',missing_domains:["a"]
}));
projectApi=async()=>rows;
api=async path=>{
  const id=Number(path.split("/")[3]);
  calls.push(id);
  return {review:id===2?{status:"agrees"}:{status:"failed",error:"Not signed in"}};
};
`,context);
const view=await vm.runInContext("recordsView()",context);
const button=label=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
await button("Revalidate 8 memories").attrs.onclick();
assert.deepEqual(calls,[0,1,2,3,4,5]);
assert.match(text(view),/stopped because checks failed\. It skipped 2 memories/);
calls.length=0;
await button("Retry failed (5)").attrs.onclick();
assert.deepEqual(calls,[0,1,3,4,5]);
""")

    def test_retry_visible_failures_stops_when_node_is_missing(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.preferences={memorySort:"id"};
state.recordTab="attention";
loadCatalog=async()=>({domains:[],kinds:[]});
const failure={status:"failed",error:"Codex exited with status 127: env: node: No such file or directory"};
const rows=Array.from({length:24},(_,id)=>({
  id,text:"Sample",kind:"rule",status:"active",scopes:'["a"]',scopes_catalog_changed:id!==0,
  domain_review:id===1?null:failure
}));
projectApi=async()=>rows;
globalThis.missing=true;
api=async path=>{
  calls.push(Number(path.split("/")[3]));
  return {review:missing?failure:{status:"agrees"}};
};
`,context);
const view=await vm.runInContext("recordsView()",context);
const retry=()=>nodes(view).find(n=>n.tag==="button"&&text(n).trim().startsWith("Retry"));
assert.match(text(view),/could not find Node.js/);
assert.match(text(retry()),/Retry failed \(23\)/);
await retry().attrs.onclick();
assert.deepEqual(calls,[0]);
assert.match(text(view),/skipped 22 memories/);
context.missing=false;
calls.length=0;
await retry().attrs.onclick();
assert.deepEqual(calls,[0,...Array.from({length:22},(_,i)=>i+2)]);
assert.ok(!retry());
""")

    def test_memory_detail_checks_the_domains_of_one_memory(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
document.getElementById=()=>null;
state.digest="d";state.judge="Codex";state.catalog={domains:[]};
api=async(path)=>{calls.push(path);return {review:{status:"agrees",suggestions:[]}};};
projectApi=(path,options)=>api("projects/d/"+path,options);
`,context);
const record={id:7,text:"Claim.",status:"active",record_version:"v7",scopes:'["food"]',missing_domains:[],scopes_catalog_changed:true};
const check=value=>nodes(context.recordDetail(value,()=>{})).find(n=>n.tag==="button"&&/^Check domains/.test(text(n).trim()));
const button=check(record);
assert.equal(text(button).trim(),"Check domains with Codex");
assert.match(text(context.recordDetail(record,()=>{})),/The domain catalog changed after this memory was saved/);
assert.match(text(context.recordDetail({...record,missing_domains:["gone"]},()=>{})),/A domain of this memory was removed/);
await button.attrs.onclick();
assert.deepEqual(calls,["projects/d/records/7/domains/revalidate"]);
// A current catalog, a saved review, and an archived memory need no button.
for(const value of [{scopes_catalog_changed:false},{domain_review:{status:"failed"}},{status:"forgotten"}]){assert.equal(check({...record,...value}),undefined);}
// Another run blocks a second one.
vm.runInContext('state.revalidation={digest:"d",finished:false,steps:new Map()}',context);
assert.equal(check(record).attrs.disabled,true);
""")

    def test_records_page_revalidates_records_with_domain_issues(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`
state.preferences={memorySort:"id"};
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
`,context);
const view=await vm.runInContext('state.recordTab="all";recordsView()',context);
const button=(root,label)=>nodes(root).find(n=>n.tag==="button"&&text(n).trim()===label);
const review=id=>nodes(view).find(n=>n.attrs.id==="review-domains-"+id);
assert.match(text(view),/Domain check failed\s+Codex timed out\./);
calls.length=0;
assert.ok(!button(view,"Revalidate 2 memories"));
for(const id of [1,2]){nodes(view).find(n=>n.attrs.id==="record-select-"+id).attrs.onchange({currentTarget:{checked:true}});}
await button(view,"Revalidate selected").attrs.onclick();
assert.deepEqual(calls.map(([p])=>p).filter(p=>p.includes("revalidate")),["records/1/domains/revalidate","records/2/domains/revalidate"]);
assert.ok(!button(view,"Revalidate selected"));
assert.ok(!button(view,"Keep current")&&!button(view,"Apply suggested"));
assert.match(text(review(2)),/Review changes\s+\+1\s+−1/);
assert.ok(review(1)&&review(2));
assert.match(text(view),/Domain suggestions/);
calls.length=0;
let stopped=false;
review(2).attrs.onclick({stopPropagation(){stopped=true;},currentTarget:review(2)});
assert.ok(stopped);
assert.match(text(context.dialog),/Memory #2[\s\S]*Add\s+Training\s+Workouts\.[\s\S]*Remove\s+Food[\s\S]*Memory text\s+Older/);
await button(context.dialog,"Apply changes").onclick();
assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),
  ["records/2/scope",{scopes:["training"],expect:"candidate",record_version:"v2"}]);

calls.length=0;
const record=context.served[1];
record.domain_review={status:"differs",suggestions:[]};
await vm.runInContext("state.revalidation=null;state.repaintDomains()",context);
calls.length=0;
review(2).attrs.onclick({stopPropagation(){},currentTarget:review(2)});
assert.match(text(context.dialog),/Unclassified/);
await button(context.dialog,"Keep current").onclick();
assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),["records/2/domains/keep",{}]);
""")

    def test_domain_review_shows_unchanged_domains_and_retries_a_failed_save(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.catalog={domains:[]};
globalThis.record={id:7,status:"active",scopes:'["a","b"]',text:"Sample",
  domain_review:{status:"differs",suggestions:[{id:"b",reason:"Still valid."}]}};
api=async()=>{throw new Error("The record changed.");};
`,context);
const open=()=>{
  const button=context.revalidationResult(context.record,async()=>{});
  button.attrs.onclick({stopPropagation(){},currentTarget:button});
  return context.dialog;
};
vm.runInContext('state.judge="Claude"',context);
const dialog=open();
assert.doesNotMatch(text(dialog),/Claude/);
assert.match(text(dialog),/Remove\s+a\s+Keep\s+b\s+Still valid\./);
const apply=nodes(dialog).find(n=>n.tag==="button"&&text(n).trim()==="Apply changes");
await apply.onclick();
assert.match(text(dialog),/The record changed/);
assert.ok(!apply.disabled&&!dialog.closed);
context.record.domain_review.suggestions=[];
const empty=open();
context.api=async(path,{body})=>assert.deepEqual(Array.from(body.scopes),["unknown"]);
await nodes(empty).find(n=>n.tag==="button"&&text(n).trim()==="Make unclassified").onclick();
assert.ok(empty.closed);
// Keep current is the main action. Another worktree can have a domain that this catalog misses.
const primary=dialog=>text(nodes(dialog).find(n=>n.tag==="button"&&n.attrs.class==="primary")).trim();
assert.equal(primary(open()),"Keep current");
context.record.missing_domains=["a","b"];
assert.equal(primary(open()),"Keep current");
context.record.scopes='["unknown"]';
context.record.domain_review.suggestions=[{id:"a",reason:"New."}];
assert.doesNotMatch(text(open()),/Remove/);
assert.equal(primary(open()),"Apply changes");
""")

    def test_stopping_revalidation_finishes_only_the_current_memory(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.preferences={memorySort:"id"};
state.recordTab="attention";
loadCatalog=async()=>({domains:[],kinds:[]});
globalThis.rows=[1,2].map(id=>({id,status:"active",scopes:'["a"]',record_version:"v1",missing_domains:["a"]}));
projectApi=async()=>rows;
globalThis.requests=[];
api=path=>new Promise(resolve=>{requests.push(path);globalThis.finish=resolve;});
`,context);
const view=await context.recordsView();
const button=label=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
const run=button("Revalidate 2 memories").attrs.onclick();
assert.match(text(view),/Codex checked 0 of 2: 0 agreed/);
assert.match(text(view),/Waiting for Codex/);
button("Stop").attrs.onclick();
context.rows[0].missing_domains=[];
context.finish({review:{status:"agrees"}});
await run;
assert.equal(context.requests.length,1);
assert.ok(!button("Stop"));
assert.doesNotMatch(text(view),/Codex agrees/);
vm.runInContext('state.recordTab="active"',context);
assert.match(text(await context.recordsView()),/Codex agrees/);
vm.runInContext('state.recordTab="attention"',context);
context.rows[0].missing_domains=["a"];
const updated=await context.recordsView();
assert.doesNotMatch(text(updated),/Codex agrees/);
assert.match(text(updated),/Removed domain \(2\)/);
context.rows[0].missing_domains=[];
context.rows[0].record_version="v2";
assert.doesNotMatch(text(await context.recordsView()),/Codex agrees/);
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

    def edit_form(self, assertions: str) -> None:
        self.run_frontend(
            r"""
vm.runInContext(`
state.catalog={domains:[{id:"food",name:"Food"},{id:"training",name:"Training"}]};
loadCatalog=async()=>state.catalog;
const field=textField;
textField=(...args)=>{const f=field(...args);f.input.value=args[1]||"";f.label.attrs.title=args[0];return f;};
globalThis.calls=[];globalThis.reloads=0;globalThis.fail={};
projectApi=async(path,{body},digest)=>{
  const part=path.split("/").pop();
  if(fail[part]){throw fail[part];}
  calls.push([part,{...body},digest]);
  return part==="note"?{user_note:body.note}:{record_version:"after-"+part};
};
`,context);
const record={id:7,record_version:"v1",kind:"fact",status:"candidate",scopes:'["food"]',text:"Old claim.",evidence:"Seen.",
  proposed_example:"Proposed before.",example:"Verified before.",proposed_check:["make","old"],saved_check:["make","test"],user_note:"First",
  source_lines:[{path:"app/manifest.json",line:'"run_at": "document_idle"',state:"current",commit:null}]};
const open=change=>{context.calls.length=0;context.reloads=0;context.memoryEditDialog({...record,...change},()=>{context.reloads++;});return context.dialog;};
const input=title=>{const label=nodes(context.dialog).find(n=>n.attrs?.title===title);return label&&nodes(label).find(n=>n.tag==="input");};
const domain=id=>nodes(context.dialog).find(n=>n.attrs?.type==="checkbox"&&n.value===id);
const button=label=>nodes(context.dialog).find(n=>n.tag==="button"&&text(n).trim()===label);
const save=()=>button("Save changes").onclick();
const plain=value=>JSON.parse(JSON.stringify(value));
vm.runInContext('state.digest="project"',context);
"""
            + assertions
        )

    def test_one_form_saves_only_the_changed_parts_of_a_candidate(self) -> None:
        self.edit_form(r"""
let dialog=open();
assert.equal(input("Example (optional)").value,"Verified before.");
assert.equal(input("Check (optional)").value,'["make","test"]');
assert.equal(input("Source lines (optional)").value,'app/manifest.json: "run_at": "document_idle"');
assert.equal(input("Note for agents (optional)").maxLength,240);
await save();
assert.match(text(dialog),/Change at least one field/);

// Invalid text in one part stops every request.
input("Claim").value=" New claim. ";
input("Check (optional)").value="make test";
await save();
assert.match(text(dialog),/JSON array/);
input("Check (optional)").value="";
input("Source lines (optional)").value="no separator";
await save();
assert.match(text(dialog),/PATH: TEXT/);
assert.deepEqual(plain(context.calls),[]);

// Each request uses the version that the previous request returned.
input("Source lines (optional)").value='app/manifest.json: "run_at": "document_end"\n\n';
input("Note for agents (optional)").value="Second";
domain("food").checked=false;domain("training").checked=true;
vm.runInContext('state.digest="different"',context);
await save();
assert.deepEqual(plain(context.calls),[
  ["scope",{scopes:["training"],expect:"candidate",record_version:"v1"},"project"],
  ["edit",{text:"New claim.",evidence:"Seen.",example:"Verified before.",check:null,record_version:"after-scope"},"project"],
  ["note",{note:"Second",previous:"First",record_version:"after-edit"},"project"],
  ["source-lines",{lines:[{path:"app/manifest.json",line:'"run_at": "document_end"'}],
    previous:[{path:"app/manifest.json",line:'"run_at": "document_idle"'}],record_version:"after-edit"},"project"]]);
assert.ok(dialog.closed);
dialog.attrs.onclose();
assert.equal(context.reloads,0);
vm.runInContext('state.digest="project"',context);

// One change sends one request, and closing the form loads the new content.
dialog=open();
input("Note for agents (optional)").value="";
await save();
assert.deepEqual(plain(context.calls),[["note",{note:"",previous:"First",record_version:"v1"},"project"]]);
dialog.attrs.onclose();
assert.equal(context.reloads,1);
""")

    def test_a_partial_save_names_the_failed_part_and_retries_only_that_part(
        self,
    ) -> None:
        self.edit_form(r"""
const dialog=open();
domain("training").checked=true;
input("Claim").value="New claim.";
context.fail.edit=new Error("Use a shorter claim.");
await save();
assert.match(text(dialog),/Saved: domains\. Not saved: content\. Use a shorter claim\./);
assert.equal(input("Claim").value,"New claim.");
assert.equal(input("Claim").disabled,false);
assert.ok(!dialog.closed);
context.calls.length=0;
delete context.fail.edit;
await save();
assert.deepEqual(plain(context.calls.map(([part,body])=>[part,body.record_version])),[["edit","after-scope"]]);
assert.ok(dialog.closed);

// After a refusal of an old version, closing the form loads the current memory.
const refused=open();
input("Claim").value="Other.";
context.fail.edit=Object.assign(new Error("The record changed."),{code:"record_changed"});
await save();
assert.match(text(refused),/The record changed/);
refused.attrs.onclose();
assert.equal(context.reloads,1);
""")

    def test_a_save_keeps_text_and_choices_made_around_it(self) -> None:
        self.edit_form(r"""
const drafts=vm.runInContext("verificationDrafts",context);
drafts.set("project/7/v1","Read the source.");
let dialog=open();
domain("training").checked=true;
input("Note for agents (optional)").value="Second";
input("Source lines (optional)").value="app/a.py: x = 1";
context.fail["source-lines"]=new Error("No worktree contains this line.");
await save();
assert.match(text(dialog),/Saved: domains, note\. Not saved: source lines\./);
// The domains changed, and the claim did not, so the typed proof stays.
assert.deepEqual([...drafts],[["project/7/after-scope","Read the source."]]);

// The store has the note of the first attempt.
delete context.fail["source-lines"];
input("Note for agents (optional)").value="Third";
await save();
assert.deepEqual(plain(context.calls.filter(([part])=>part==="note").map(([,body])=>[body.previous,body.note])),[["First","Second"],["Second","Third"]]);
assert.ok(dialog.closed);

// A domain that changes during the request is not reported as saved.
dialog=open();
domain("training").checked=true;
const send=context.projectApi;
context.projectApi=async(...args)=>{domain("food").checked=false;return send(...args);};
await save();
context.projectApi=send;
assert.ok(!dialog.closed);
assert.match(text(dialog),/You changed the form during the save/);
context.calls.length=0;
await save();
assert.deepEqual(plain(context.calls.map(([part,body])=>[part,body.scopes])),[["scope",["training"]]]);
assert.ok(dialog.closed);

// New content needs a new proof.
drafts.clear();drafts.set("project/7/v1","Read the source.");
context.say=message=>{context.said=message;};
open();
input("Claim").value="New claim.";
await save();
assert.equal(drafts.size,0);
assert.match(context.said,/Enter your proof again/);
""")

    def test_the_form_of_an_active_memory_keeps_the_verified_content(self) -> None:
        self.edit_form(r"""
open({status:"active",suggested_domains:["training"]});
for(const title of ["Claim","Evidence","Example (optional)","Check (optional)"]){assert.equal(input(title),undefined);}
button("Use suggested: Training").attrs.onclick();
assert.doesNotMatch(text(context.dialog),/Domain ID|Add to the project catalog/);
const editor=context.dialog;
button("+ New domain").attrs.onclick();
input("Domain ID").value="discarded";
button("Cancel").attrs.onclick();
assert.ok(context.dialog.closed);
context.dialog=editor;
assert.ok(!editor.closed);
await save();
assert.deepEqual(plain(context.calls),[["scope",{scopes:["food","training"],expect:"active",record_version:"v1"},"project"]]);
""")

    def test_a_module_draft_fills_the_dialog(self) -> None:
        self.edit_form(r"""
const requests=[];
context.projectApi=async(path,{body})=>{requests.push([path,body]);return body;};
vm.runInContext('globalThis.said="";say=text=>{said=text;};globalThis.renders=0;render=()=>{renders++;};moduleChoices.set("project:b.py",{value:"",draft:{id:"x"}});moduleChoices.set("other:b.py",{value:"",draft:{id:"x"}})',context);
context.moduleDomainDialog("project","a.py",{id:"nextiva",name:"Nextiva",description:"Calls"});
// The draft is already here, so nothing goes to the judge.
assert.deepEqual(requests,[]);
assert.equal(button("Propose new domain"),undefined);
assert.equal(input("Domain ID").value,"nextiva");
input("Domain name").value="Nextiva calls";
await button("Create domain").onclick();
assert.deepEqual(plain(requests.splice(0)),[["catalog/domains",{id:"nextiva",name:"Nextiva calls",description:"Calls"}]]);
assert.ok(context.dialog.closed);
assert.equal(vm.runInContext('[...moduleChoices].map(([key,choice])=>key+"="+choice.value).join()',context),"other:b.py=,project:a.py=nextiva");
assert.equal(context.renders,1);
assert.match(context.said,/Added Nextiva calls/);
context.moduleDomainDialog("project");
assert.equal(input("Domain ID").value,"");
assert.deepEqual(requests,[]);
""")

    def test_new_domain_uses_saved_evidence_and_waits_for_memory_save(self) -> None:
        self.edit_form(r"""
const editor=open({scopes:'["unknown"]'});
input("Claim").value="Unsaved claim.";
const shortcut=button("+ New domain");
assert.ok(!nodes(editor).find(n=>n.tag==="details"&&n.contains(shortcut)));
shortcut.attrs.onclick();
const draft=context.dialog;
const create=button("Create domain");
const propose=button("Propose new domain");
const requests=[];
let release;
const send=context.projectApi;
context.projectApi=async(path,{body},digest)=>{
  requests.push([path,body,digest]);
  if(path.endsWith("/propose")){
    return {draft:{id:"audit",name:"Audit",description:"Logs",reason:"The evidence mentions logs."}};
  }
  return new Promise(resolve=>{release=resolve;});
};
await propose.onclick();
assert.equal(input("Domain name").value,"Audit");
assert.match(text(draft),/evidence mentions logs/);
input("Domain name").value="Audit logs";
const creating=create.onclick();
assert.ok(create.disabled && propose.disabled && button("Cancel").disabled);
assert.ok(input("Domain ID").readOnly);
let prevented=false;
draft.oncancel({preventDefault(){prevented=true;}});
assert.ok(prevented);
await create.onclick();
const entry={id:"audit",name:"Audit logs",description:"Logs"};
release(entry);
await creating;
assert.deepEqual(plain(requests),[
  ["catalog/domains/propose",{record:7},"project"],["catalog/domains",entry,"project"]]);
assert.ok(draft.closed && !editor.closed);
context.dialog=editor;
assert.equal(input("Claim").value,"Unsaved claim.");
assert.ok(domain("audit").checked && !domain("unknown").checked);
assert.deepEqual(plain(context.calls),[]);
context.projectApi=send;
const saving=save();
assert.ok(shortcut.disabled);
await saving;
assert.deepEqual(plain(context.calls.map(([part,body])=>[part,body.scopes||body.text])),
  [["scope",["audit"]],["edit","Unsaved claim."]]);
assert.ok(editor.closed);
""")

    def test_domain_health_creates_a_domain_without_a_memory_and_refreshes(
        self,
    ) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.view="aliases";
globalThis.entries=[];
globalThis.writes=[];
globalThis.refreshes=0;
render=async()=>{refreshes++;globalThis.page=await domainsView();};
projectApi=async(path,options,digest)=>{
  if(path==="catalog"){return {version:String(entries.length),domains:[...entries]};}
  if(path==="aliases"||path==="aliases/local"){return [];}
  if(path==="catalog/modules"){return {count:0};}
  if(path==="dashboard"){return {};}
  if(path==="catalog/tidy"){return {plan:null,run:{wait:0,running:false,error:null,done:0,total:0,stopping:false}};}
  if(path==="catalog/domains/health"){
    return {agent:"Codex",version:String(entries.length),tasks:0,usage:{audit:{active:0,overlaps:[]}},kept_overlaps:[],overlap_tasks:[]};
  }
  writes.push([path,options.body,digest]);
  if(writes.length===1){throw new Error("Invalid domain ID.");}
  entries.push(options.body);
  return options.body;
};
`,context);
const page=await context.domainsView();
const button=(root,label)=>nodes(root).find(n=>n.tag==="button"&&text(n).trim()===label);
button(page,"+ New domain").attrs.onclick();
const dialog=context.dialog;
assert.doesNotMatch(text(dialog),/Propose new domain|Codex/);
const [id,name,description]=nodes(dialog).filter(n=>n.tag==="input");
id.value="bad id";name.value="Audit";description.value="Logs";
const create=button(dialog,"Create domain");
await create.onclick();
assert.match(text(dialog),/Invalid domain ID/);
assert.ok(!dialog.closed && !create.disabled);
assert.equal(context.refreshes,0);
id.value=" audit ";
await create.onclick();
assert.ok(dialog.closed);
assert.equal(context.refreshes,1);
assert.deepEqual(JSON.parse(JSON.stringify(context.writes[1])),
  ["catalog/domains",{id:"audit",name:"Audit",description:"Logs"},"project"]);
assert.match(text(context.page),/Audit/);
""")

    def test_a_domain_change_needs_a_new_preview_after_each_edit(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
const element=h;
h=(tag,...rest)=>Object.assign(element(tag,...rest),tag==="select"?{selectedOptions:[]}:{});
textField=(label,value)=>{const input=h("input",{value});return {input,label:h("label",{},label,input)};};
globalThis.sent=[];
projectApi=async(path,options,digest)=>{
  sent.push([path,options.body,digest]);
  if(sent.length===1){throw new Error('"refund" cannot be a new alias because it overlaps domain billing.');}
  return options.body.operation==="apply"?{version:"2"}:{memories:{active:0,waiting:0,shared:0},uncovered_modules:["csv_writer.py"],placed_modules:["report_file.py"],impact:{tasks:0,skipped:0,examples:[]}};
};
`,context);
const domain={id:"x",name:"Exports",description:"",aliases:["csv","old name"]};
const saved=[];
context.domainChangeDialog({digest:"project",domain,catalog:{version:"1",domains:[domain,{id:"r",name:"Returns",aliases:[]}]},
  recent:50,tasks:new Map(),onSaved:message=>{saved.push(message);},start:{mode:"edit",add_aliases:["report file"],drop_aliases:["old name"]}});
const dialog=context.dialog;
dialog.querySelector=()=>nodes(dialog).find(n=>n.attrs?.class==="dialog-body");
const button=label=>nodes(dialog).find(n=>n.tag==="button"&&text(n).trim()===label);
const aliases=nodes(dialog).filter(n=>n.tag==="textarea"||n.tag==="input").at(-1);
assert.equal(aliases.value,"csv\nreport file");
// The form names the terms that go, because the field shows only the terms that stay.
assert.match(text(dialog),/Remove:\s+−\s+old name[^]*Add:\s+\+\s+report file/);
assert.ok(button("Save changes").disabled);
await button("Preview").onclick();
assert.match(text(dialog),/it overlaps domain billing/);
assert.ok(button("Save changes").disabled&&!button("Preview").disabled);
await button("Preview").onclick();
assert.match(text(dialog),/1 file without a domain:.*csv_writer\.py/);
assert.match(text(dialog),/It places 1 module in Exports:.*report_file\.py/);
assert.ok(!button("Save changes").disabled);
aliases.value="csv";
aliases.oninput();
assert.ok(button("Save changes").disabled);
assert.doesNotMatch(text(dialog),/csv_writer/);
await button("Preview").onclick();
await button("Save changes").onclick();
assert.deepEqual(saved,["Saved Exports."]);
assert.ok(dialog.closed);
assert.deepEqual(JSON.parse(JSON.stringify(context.sent.at(-1))),["catalog/domains/change",
  {operation:"apply",action:"edit",id:"x",version:"1",recent:50,name:"Exports",description:"",shown:["csv","old name"],aliases:["csv"],modules:["report_file.py"]},"project"]);
// A dialog that a change of a tidy-up plan opened names that change when it saves, and only then.
context.sent.length=0;
context.domainChangeDialog({digest:"project",domain,catalog:{version:"1",domains:[domain,{id:"r",name:"Returns",aliases:[]}]},
  recent:50,tasks:new Map(),onSaved:()=>{},start:{mode:"edit",add_aliases:["report file"]},tidy:{token:"k1",item:"t2"}});
const reviewed=context.dialog;
reviewed.querySelector=()=>nodes(reviewed).find(n=>n.attrs?.class==="dialog-body");
const press=label=>nodes(reviewed).find(n=>n.tag==="button"&&text(n).trim()===label).onclick();
await press("Preview");
await press("Preview");
await press("Save changes");
const bodies=JSON.parse(JSON.stringify(context.sent)).filter(([path])=>path==="catalog/domains/change").map(([,body])=>[body.operation,body.tidy]);
assert.deepEqual(bodies.at(-1),["apply",{token:"k1",item:"t2"}]);
assert.ok(bodies.slice(0,-1).every(([operation,tidy])=>operation==="preview"&&tidy===undefined));
""")

    def test_a_check_review_reaches_needs_attention_and_the_overview(self) -> None:
        self.run_frontend(r"""
const record={id:3,kind:"rule",scopes:"[]",status:"active",deliveries:0,text:"Ship in one box.",check_failed:true,check_review_open:true};
assert.ok(context.needsAttention(record));
assert.ok(!context.needsAttention({...record,check_review_open:false}));
vm.runInContext('state.recordTab="attention"',context);
assert.match(text(context.recordTable([record],()=>{})),/Review check verdict/);
const project={digest:"p",name:"P",root:"/p",records:{active:1}};
const feeds=new Map([["p",{aliases:[],tasks:[],reviews:[{id:3,status:"active",text:"Claim.",created:null,review:"check"}]}]]);
assert.match(text(context.overviewPanels([project],feeds,true,null)),/Check review/);
// A domain suggestion opens the memory, where its suggestion waits.
feeds.get("p").reviews[0].review="domains";
const panel=context.overviewPanels([project],feeds,true,null);
assert.match(text(panel),/Domain suggestion/);
assert.ok(nodes(panel).some(n=>n.attrs.href==="#/p/records?record=3&from=inbox"));
""")

    def test_a_catalog_change_asks_the_server_for_the_background_check(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
globalThis.bodies=[];globalThis.timers=[];globalThis.renders=[];
setTimeout=(fn,ms)=>timers.push([fn,ms]);render=(...args)=>renders.push(args);
globalThis.reply={wait:0,running:true,error:null};
projectApi=async(path,options,digest)=>{bodies.push(path);return reply;};
`,context);
const rows=[1,2].map(id=>({id,status:"active",scopes:"[]",scopes_catalog_changed:true}));
let reloads=0,repaints=0;
const run=()=>context.autoCheckDomains(rows,()=>reloads++,()=>repaints++);
// The server runs the judge. The page shows the run, and asks only for the run while it works.
await run();
assert.deepEqual(JSON.parse(JSON.stringify(context.bodies)),["catalog/auto-check"]);
assert.deepEqual([reloads,repaints],[0,1]);
assert.equal(context.timers[0][1],5000);
assert.match(context.domainIssueActions(rows).map(text).join(" "),/in the background/);
context.timers[0][0]();
await new Promise(resolve=>setImmediate(resolve));
assert.equal(context.bodies.length,2);
assert.deepEqual([reloads,repaints],[0,1]);
// A finished memory changed the store, so the page reads the records.
vm.runInContext('reply={wait:0,running:true,error:null,done:1,total:2}',context);
await run();
assert.deepEqual([reloads,repaints],[1,1]);
// The end of the run reads the records once, and a reason for an early stop shows.
vm.runInContext('reply={wait:0,running:false,error:"Codex timed out."}',context);
await run();
assert.deepEqual([reloads,repaints],[2,1]);
await run();
assert.deepEqual([reloads,repaints],[2,1]);
assert.match(context.domainIssueActions(rows).map(text).join(" "),/Revalidate 2 memories.*The background check stopped\. Codex timed out\./);
// A catalog that changed recently makes the page ask again once it is quiet.
vm.runInContext('timers=[];reply={wait:41.5,running:false,error:"Codex timed out."}',context);
await run();
// The banner names the wait, so its start repaints once.
assert.deepEqual([reloads,repaints],[2,2]);
await run();
assert.deepEqual([reloads,repaints],[2,2]);
assert.equal(context.timers[0][1],42000);
vm.runInContext("state.renderCount+=1",context);
// The live render waits for its turn. It does not start during a navigation or for another project.
vm.runInContext("globalThis.view={inert:true};document.querySelector=()=>view",context);
const ask=async()=>{context.timers[0][0]();await new Promise(resolve=>setImmediate(resolve));return context.renders.length;};
assert.equal(await ask(),0);
vm.runInContext('view.inert=false;globalThis.shown=state.digest;state.digest="other"',context);
assert.equal(await ask(),0);
vm.runInContext("state.digest=shown",context);
assert.equal(await ask(),1);
assert.equal(context.renders[0][1],true);
// A reply that arrives after the user opened another project changes nothing there.
vm.runInContext(`state.digest="first";
projectApi=async(path,options,digest)=>{state.digest="second";return {wait:0,running:true,error:null};};`,context);
await run();
assert.deepEqual([reloads,repaints],[2,2]);
// A reply without the fields of a run changes nothing.
vm.runInContext('state.digest="third";projectApi=async()=>[]',context);
await run();
assert.deepEqual([reloads,repaints],[2,2]);
""")

    def test_the_background_check_hides_the_catalog_flag_and_offers_undo(self) -> None:
        self.run_frontend(r"""
const record={id:1,status:"active",scopes:'["b"]',scopes_catalog_changed:true,text:"Claim."};
const tags=()=>context.statusTags(record,false).map(text).join("|");
vm.runInContext('state.recordTab="active";state.preferences={}',context);
assert.match(tags(),/Catalog changed/);
// The background check reads the memory, so the user has nothing to decide yet.
vm.runInContext('state.preferences={autoDomainCheck:"on"}',context);
assert.doesNotMatch(tags(),/Catalog changed/);
// While the catalog settles, the banner names the wait of the automatic check.
const banner=wait=>{
  vm.runInContext(`state.catalogRun={digest:state.digest,running:false,error:"",wait:${wait}}`,context);
  return context.domainIssueActions([record]).map(text).join(" ");
};
vm.runInContext('state.preferences={}',context);
assert.doesNotMatch(banner(240),/starts in about/);
assert.match(banner(240),/Revalidate 1 memory/);
// Before the wait ends, no memory counts as affected, so the banner does not ask for a check of all.
assert.match(banner(240),/In about 4 minutes, MemConstruct finds the memories that the change can affect\./);
assert.doesNotMatch(banner(240),/after you saved/);
assert.match(banner(0),/changed after you saved 1 memory\./);
// With the automatic check, the manual start is a side way until that check stops early.
vm.runInContext('state.preferences={autoDomainCheck:"on"}',context);
assert.match(banner(240),/Check now/);
assert.doesNotMatch(banner(240),/Revalidate/);
vm.runInContext('state.catalogRun={digest:state.digest,running:false,error:"Codex timed out.",wait:0}',context);
assert.match(context.domainIssueActions([record]).map(text).join(" "),/Revalidate 1 memory.*The background check stopped/);
// A suggestion is the result of the check, so it replaces the catalog flag.
const suggested={...record,domain_review:{status:"differs",suggestions:[{id:"b",reason:"Billing."}]}};
vm.runInContext('state.preferences={}',context);
assert.deepEqual(context.statusTags(suggested,true).map(text).map(s=>s.trim()),["Domain suggestions"]);
vm.runInContext('state.preferences={autoDomainCheck:"on"}',context);
assert.match(banner(240),/The automatic check starts in about 4 minutes\./);
assert.doesNotMatch(banner(0),/starts in about/);
// A running check shows its progress, and Stop asks the server once.
vm.runInContext(`state.catalogRun={digest:state.digest,running:true,error:"",wait:0,done:2,total:5,stopping:false};
globalThis.calls=[];projectApi=async(path)=>{calls.push(path);return {running:true,done:2,total:5,stopping:true};};
state.repaintDomains=()=>calls.push("repaint");`,context);
const running=()=>context.domainIssueActions([record]);
assert.match(running().map(text).join(" "),/Codex checked 2 of 5 memories in the background\./);
assert.doesNotMatch(running().map(text).join(" "),/Revalidate/);
const stop=()=>running().flatMap(nodes).find(n=>n.attrs.id==="stop-catalog-check");
assert.equal(stop().disabled,false);
await stop().attrs.onclick();
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),["catalog/auto-check/stop","repaint"]);
assert.equal(stop().disabled,true);
assert.match(text(stop()),/Stops after this memory/);
// A memory with automatic domains shows the change, the reason of the judge, and Undo.
record.scopes_catalog_changed=false;record.automatic_domains={previous:["s"],reasons:{b:"It is about billing."}};
assert.deepEqual(context.statusTags(record,false),[]);
vm.runInContext('globalThis.calls=[];projectApi=async(path)=>{calls.push(path);return {};}',context);
let reloads=0;
const change=item=>context.h("td",{},context.domainChange(item,()=>reloads++));
const result=change(record);
assert.match(text(result),/\+\s+Added:\s+b\s+−\s+Removed:\s+s/);
assert.match(text(result),/Changed by the judge\s+b\s+It is about billing\./);
await nodes(result).find(n=>n.attrs.id==="undo-domains-1").attrs.onclick();
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),["records/1/domains/undo"]);
assert.equal(reloads,1);
// Keep drops only the Undo.
await nodes(result).find(n=>n.attrs.id==="keep-domains-1").attrs.onclick();
// A change of an earlier version has no reason. A later check result replaces the marks.
assert.equal(nodes(change({...record,automatic_domains:{previous:["s"],reasons:{}}})).some(n=>n.tag==="details"),false);
assert.equal(nodes(change({...record,scopes:'["constructor"]',automatic_domains:{previous:["s"],reasons:{}}})).some(n=>n.tag==="details"),false);
assert.equal(context.showsDomainChange(record),true);
assert.equal(context.showsDomainChange({...record,domain_review:{status:"differs",suggestions:[]}}),false);
// A check that waits or runs also replaces them, so the row has no marks without Undo.
for(const step of ["waiting","running"]){
  vm.runInContext(`state.revalidation={digest:state.digest,steps:new Map([[1,"${step}"]]),agrees:new Map()}`,context);
  assert.equal(context.showsDomainChange(record),false);
}
vm.runInContext("state.revalidation=null",context);
assert.equal(context.calls[1],"records/1/domains/automatic/keep");
// The Active tab counts these memories, and offers one decision for all of them.
const changed=[record,{...record,id:2}];
let repaints=0;
const bar=()=>context.automaticDomainActions(changed,()=>reloads++,()=>repaints++);
assert.equal(context.automaticDomainActions([],()=>0,()=>0),null);
assert.match(text(bar()),/2 memories have domains from the judge\..*Show them.*Undo all 2.*Keep all 2/);
const press=id=>nodes(bar()).find(n=>n.attrs.id===id).attrs.onclick();
press("show-automatic-domains");
assert.equal(repaints,1);
assert.match(text(bar()),/Show all memories/);
// A decision for more than one memory asks first.
const questions=[];
context.window={confirm:question=>{questions.push(question);return false;}};
vm.runInContext("calls=[]",context);
await press("keep-automatic-domains");
await press("undo-automatic-domains");
assert.deepEqual(questions,["Keep the new domains of 2 memories? You cannot undo them after this.","Restore the earlier domains of 2 memories?"]);
assert.equal(context.calls.length,0);
context.window={confirm:()=>true};
await press("keep-automatic-domains");
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),["records/1/domains/automatic/keep","records/2/domains/automatic/keep"]);
await press("undo-automatic-domains");
assert.equal(context.calls.length,4);
assert.equal(reloads,4);
// The link of the Overview opens the Active tab with only these memories.
vm.runInContext('location.hash="#/"+"a".repeat(64)+"/records?judged=1";state.automaticOnly=null;restoreView({view:"records"})',context);
assert.equal(vm.runInContext("state.recordTab",context),"active");
assert.equal(vm.runInContext("state.automaticOnly===state.digest",context),true);
// The Overview names the work of the judge as notes. They do not count as items that wait.
vm.runInContext('location.hash="";globalThis.shop={digest:"p",name:"P",root:"/p",records:{active:2},pending_aliases:0,automatic_domains:2,catalog_check_error:"Codex timed out.",module_check_error:"Codex failed."}',context);
const overview=vm.runInContext("overviewPanels([shop],new Map([[shop.digest,{reviews:[],aliases:[],tasks:[],unshared_aliases:0}]]),true,null)",context);
assert.match(text(overview),/2 memories have domains from the judge\. Undo or keep them\./);
assert.match(text(overview),/The background domain check stopped\. Codex timed out\./);
assert.match(text(overview),/The background module check stopped\. Codex failed\./);
assert.match(text(overview),/Nothing waits for you/);
assert.equal(nodes(overview).find(n=>n.tag==="a"&&/from the judge/.test(text(n))).attrs.href,"#/p/records?judged=1");
// Another link to Memories shows all memories again.
vm.runInContext('restoreView({view:"records"})',context);
assert.equal(vm.runInContext("state.automaticOnly",context),null);
""")

    def test_the_overview_names_an_active_memory_a_source_review(self) -> None:
        self.run_frontend(r"""
const project={digest:"p",name:"P",root:"/p",records:{active:1}};
const review={id:1,status:"active",text:"Claim.",created:null,review:"source"};
const feeds=new Map([["p",{aliases:[],tasks:[],reviews:[
  review,{...review,id:2}]}]]);
const all=context.overviewPanels([project],feeds,true,null);
assert.match(text(all),/Source review/);
const links=nodes(all).filter(n=>n.attrs["data-queue-link"]).map(n=>n.attrs.href);
assert.deepEqual(links,["#/p/records?record=1&tab=verification&from=inbox","#/p/records?record=2&tab=verification&from=inbox"]);
context.location.hash=links[0];
assert.equal(context.advanceInbox(links[0]),true);
assert.equal(context.location.hash,links[1]);
const sources=nodes(context.overviewPanels([project],feeds,true,{id:"open"})).filter(n=>n.attrs?.class==="inbox-row");
assert.equal(sources.length,2);
""")

    def test_the_domains_page_and_the_overview_show_work_on_aliases(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.digest="p";
state.view="aliases";
state.projects=[{digest:"p",root:"/p"}];
loadCatalog=async()=>({catalog:"/p/.memory/domains.json",domains:[]});
projectApi=async(path)=>({
  aliases:[{id:1,alias:"prod logs",domain:"observability"}],
  "aliases/local":[{id:2,alias:"chairs",domain:"rooms"},{id:3,alias:"desk",domain:"rooms"}],
  "catalog/modules":{count:0},
  "catalog/tidy":{plan:null,run:{wait:0,running:false,error:null,done:0,total:0,stopping:false}},
  "catalog/domains/health":{agent:"Codex",tasks:0,usage:{},kept_overlaps:[],overlap_tasks:[]},
  dashboard:{reviews:[],aliases:[],tasks:[],unshared_aliases:2,domain_decisions:2},
})[path];
`,context);
const page=await context.domainsView();
const tabs=nodes(page).find(n=>n.attrs.class==="page-tabs");
assert.match(text(tabs),/^\s*Tidy up\s*3\s*All domains\s*0\s*Modules\s*Alias overlaps\s*$/);
// The memory decisions are on the Memories page.
assert.deepEqual(nodes(page).filter(n=>n.tag==="a").map(n=>n.attrs.href),["#/p/records?attention=1","#/p/settings/automation"]);
assert.match(text(page),/2 domain decisions in Needs attention/);
// Tidy up holds each decision: the proposals, the aliases to promote, and the plan. The path is short.
assert.match(text(page),/Alias proposals\s+1[^]*prod logs[^]*Aliases to promote\s+2[^]*on this machine only[^]*\s\.memory\/domains\.json[^]*chairs[^]*desk[^]*Suggested catalog changes/);
const taskWindow=()=>nodes(page).some(n=>n.attrs["aria-label"]==="Recent tasks");
assert.equal(taskWindow(),false);
// An action bar shows only while rows are selected.
const bar=()=>nodes(page).find(n=>n.attrs.class==="domain-bar actions");
assert.equal(bar().hidden,true);
const box=nodes(page).find(n=>n.attrs.id==="alias-1");
box.checked=true;
box.attrs.onchange();
assert.equal(bar().hidden,false);
assert.match(text(bar()),/1 alias selected[^]*Accept selected[^]*Reject selected/);
const tab=label=>nodes(tabs).find(n=>n.tag==="button"&&text(n).includes(label));
tab("All domains").attrs.onclick();
assert.match(text(page),/New domain/);
assert.ok(!box.isConnected||!nodes(page).includes(box));
// Tidy up keeps the selected alias while the user reads another tab.
tab("Tidy up").attrs.onclick();
assert.equal(nodes(page).find(n=>n.attrs.id==="alias-1"),box);
tab("All domains").attrs.onclick();
// All domains sets its lookup columns with the task window.
assert.equal(taskWindow(),true);
assert.match(text(page),/Lookups in the last[^]*10 tasks[^]*0 tasks, all of this project/);
// The plan of Tidy up holds the suggestions of the judge, so the page has no tab for an analysis.
assert.ok(!nodes(page).some(n=>n.tag==="button"&&/Analyze with|Recommendations/.test(text(n))));
tab("Alias overlaps").attrs.onclick();
// Alias overlaps reads the whole evidence window, so it has no task window.
assert.ok(!taskWindow());
tab("All domains").attrs.onclick();
// A repaint keeps the chosen tab of the history entry, and the link stays for the inbox.
assert.equal(context.history.state.aliasesTab,"All domains");
const linkHash=context.location.hash;
vm.runInContext("domainViews.clear()",context);
assert.match(text(await context.domainsView()),/New domain/);
assert.equal(context.location.hash,linkHash);
vm.runInContext('domainViews.set("p","All domains")',context);
// A new entry, such as a link, has no chosen tab. The page then opens the tab the user chose last.
context.history.state=null;
assert.match(text(await context.domainsView()),/New domain/);
vm.runInContext("domainViews.clear()",context);
const views=[["Tidy up",1],["All domains",3],["Modules",undefined],["Alias overlaps",undefined]];
const first=(query,remembered)=>context.firstDomainsTab(views,new URLSearchParams(query),
  new URLSearchParams(query).get("alias"),remembered);
assert.equal(first("",undefined),"Tidy up");
assert.equal(first("tab=health","Tidy up"),"All domains");
assert.equal(first("tab=health","Alias overlaps"),"Alias overlaps");
assert.equal(first("alias=4","All domains"),"Tidy up");
assert.equal(first("tab=promote","All domains"),"Tidy up");
assert.equal(first("tab=tidy","All domains"),"Tidy up");
// A tab of an earlier version of the page is gone. The page then chooses as on a first visit.
assert.equal(first("","Proposals"),"Tidy up");
vm.runInContext('history.state={entry:"e",aliasesTab:"Recommendations"};domainViews.set("p","Recommendations")',context);
assert.match(text(await context.domainsView()),/Domains/);
// A choice that ends after the user opened another entry changes only the next visit.
vm.runInContext('history.state=null;location.hash="#/p/aliases?alias=2";choosePageTab("aliases",domainViews,"p","All domains","#/p/aliases")',context);
assert.equal(context.history.state,null);
assert.equal(vm.runInContext('domainViews.get("p")',context),"All domains");
// A failure that the store keeps no copy of stays in the run for its row and a retry.
vm.runInContext('api=async()=>({review:{status:"failed",suggestions:[],error:"Down."}})',context);
await context.startRevalidation([{id:5,record_version:"v5"}]);
assert.equal(vm.runInContext('revalidationJob().refused.get(5).review.error',context),"Down.");
vm.runInContext('state.revalidation=null;domainViews.clear()',context);
// The alias card of the Overview names aliases that are not shared yet.
const overview=vm.runInContext(`state.projects=[{digest:"p",name:"P",root:"/p",available:true,
  records:{active:1,candidate:0},pending_aliases:0,changed:1}];
projectsView(new Map([["p",{aliases:[],tasks:[],reviews:[],unshared_aliases:2}]]))`,context);
const aliasCard=nodes(overview).find(n=>n.attrs.id==="filter-aliases");
assert.match(text(aliasCard),/Aliases\s*2[^]*2 aliases not shared/);
// A filter by the alias card lists the aliases to promote.
aliasCard.attrs.onclick();
assert.match(text(overview),/Alias to promote[^]*2 accepted aliases not in the shared catalog/);
// The row opens the aliases to promote.
assert.ok(nodes(overview).some(n=>n.attrs.href==="#/p/aliases?tab=promote&from=inbox"));
// A feed that did not load makes the number unknown, not zero.
const failed=vm.runInContext(`projectsView(new Map([["p",{error:"Store locked."}]]))`,context);
assert.match(text(nodes(failed).find(n=>n.attrs.id==="filter-aliases")),/some projects did not load/);
// A summary that did not load keeps the alias controls.
vm.runInContext(`const listing=projectApi;projectApi=async(path)=>{if(path==="dashboard"){throw new Error("Git failed.");}return listing(path);};`,context);
const partial=await context.domainsView();
assert.match(text(partial),/could not be counted\. Git failed\.[^]*Aliases to promote\s*2/);
""")

    def test_an_alias_link_lists_every_proposal_and_skips_decided_ones(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.view="aliases";
globalThis.pending=[{id:1,alias:"production logs",domain:"observability"},{id:2,alias:"ship prod",domain:"deployment"},
  {id:3,alias:"dark mode",domain:"ui"}];
loadCatalog=async()=>({catalog:"domains.json",domains:[]});
parseHash=()=>({view:"aliases",digest:"project"});
projectApi=async(path,options)=>{
  if(path==="aliases"){return [...pending];}
  if(path==="aliases/local"){return [];}
  if(path==="catalog/modules"){return {count:0};}
  if(path==="catalog/tidy"){return {plan:null,run:{wait:0,running:false,error:null,done:0,total:0,stopping:false}};}
  if(path==="catalog/domains/health"){return {agent:"Codex",tasks:0,usage:{},kept_overlaps:[],overlap_tasks:[]};}
  if(path==="dashboard"){return {reviews:[],aliases:[],tasks:[],unshared_aliases:0};}
  return options.body.ids.map(id=>{
    if(id===3){return {id,error:"The alias names another domain."};}
    pending=pending.filter(p=>p.id!==id);
    return {id,status:"accepted"};
  });
};
`,context);
const project={digest:"project",name:"P",root:"/p",records:{active:1}};
const other={...project,digest:"other"};
const feeds=new Map([["project",{aliases:context.pending,tasks:[],reviews:[]}],
  ["other",{aliases:[context.pending[1]],tasks:[],reviews:[]}]]);
const overview=nodes(context.overviewPanels([project,other],feeds,false,null));
const links=overview.filter(n=>n.attrs["data-queue-link"]).map(n=>n.attrs.href);
assert.equal(links.length,4);
context.location.hash=links[0];
const page=await context.domainsView();
page.isConnected=true;
const rows=nodes(page).find(n=>n.tag==="tbody").children;
assert.deepEqual(rows.map(row=>text(row).trim().split(/\s{2,}/)[0]),["production logs","ship prod","dark mode"]);
assert.deepEqual(rows.map(row=>row.attrs["aria-current"]),["true",undefined,undefined]);
const decide=async (ids,page)=>{
  const accept=nodes(page).find(n=>n.tag==="button"&&/Accept selected/.test(text(n)));
  for(const id of [1,2,3]){
    const box=nodes(page).find(n=>n.attrs.id==="alias-"+id);
    box.checked=ids.includes(id);
    box.attrs.onchange();
  }
  await accept.attrs.onclick({currentTarget:accept});
};
// The failed alias and the same ID in another project stay in the queue.
await decide([2,3],page);
assert.equal(context.location.hash,links[0]);
// A new order of the loaded rows keeps the decisions.
overview.find(n=>n.attrs["aria-label"]==="Group pending items by").attrs.onchange();
assert.equal(context.advanceInbox(links[0]),true);
assert.equal(context.location.hash,links[2]);
assert.equal(context.advanceInbox(links[2]),true);
assert.equal(context.location.hash,links[3]);
// The page of a decided alias keeps its place after the browser goes back.
context.location.hash=links[1];
assert.equal(context.advanceInbox(links[1]),true);
assert.equal(context.location.hash,links[2]);
context.location.hash=links[0];
await decide([1],page);
assert.equal(context.location.hash,links[2]);
context.location.hash=links[0];
assert.match(text(await context.domainsView()),/no longer needs a decision[^]*dark mode/);
// The user goes back to alias 1 while the page of alias 2 saves its decision. Fresh data clears old decisions.
vm.runInContext('state.view="projects";state.projects=[];',context);
await context.dashboardView();
assert.equal(vm.runInContext("decidedRoutes.size",context),0);
context.pending=feeds.get("project").aliases;
context.location.hash=links[1];
const second=await context.domainsView();
const save=context.projectApi;
context.projectApi=(path,options)=>{
  if(options){context.location.hash=links[0];}
  return save(path,options);
};
await decide([2],second);
assert.equal(context.location.hash,links[0]);
assert.equal(context.advanceInbox(links[0]),true);
assert.equal(context.location.hash,links[2]);
""")

    def test_a_removed_source_line_is_flagged_in_both_views(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.catalog={domains:[]};',context);
const current={path:"app/manifest.json",line:'"run_at": "document_idle"',state:"current",commit:null};
const removed={...current,state:"removed",commit:"abcdef0123456789"};
const record={id:7,record_version:"v1",kind:"fact",status:"candidate",scopes:"[]",text:"Claim.",evidence:"Seen.",
  source_lines:[removed],source_removed:true};
for(const view of [context.candidateCard(record,()=>{},()=>{}),context.recordDetail({...record,status:"active"},()=>{})]){
  assert.match(text(view),/Source changed/);
  assert.match(text(view),/Removed in abcdef0123/);
}
const card=change=>text(context.candidateCard({...record,source_removed:false,...change},()=>{},()=>{}));
assert.doesNotMatch(card({source_lines:[current]}),/Source changed|Removed in/);
assert.doesNotMatch(card({source_lines:[]}),/Source lines/);
const active={...record,status:"active"};
assert.equal(context.needsAttention(active),false);
assert.equal(context.needsAttention({...active,proposal_ready:true}),true);
""")

    def test_source_review_previews_before_sending_and_prefills_without_saving(
        self,
    ) -> None:
        self.edit_form(r"""
const removed={...record.source_lines[0],state:"removed",commit:"abc123"};
const other={path:"README.md",line:"Keep this line.",state:"current",commit:null};
const replacement={path:removed.path,line:'"run_at": "document_end"'};
const sources={head:"current123",lines:[removed,other],changes:[{...removed,
  diff:["-"+removed.line,"+"+replacement.line],suggestions:[replacement]}]};
const active={...record,status:"active",source_lines:sources.lines,source_removed:true};
const post=context.projectApi;
let confirm=false;
context.confirmRequest=async preview=>{assert.equal(preview.expand,true);return confirm;};
context.projectApi=async(path,options,digest)=>{
  assert.equal(digest,"project");
  if(path.endsWith("source-lines")){return post(path,options,digest);}
  context.calls.push(path);
  if(path.endsWith("/source-changes")){return sources;}
  if(path.endsWith("/preview")){
    assert.equal(options.body.source_head,sources.head);
    assert.deepEqual(options.body.source_lines,sources.lines);
    assert.equal(options.body.include_repository,true);
    assert.equal(options.body.include_note,false);
    return {agent:"Codex",review_head:sources.head,token:"token"};
  }
  assert.deepEqual(plain(options.body),{token:"token"});
  return {review:{reason:"The claim still holds.",accept:true},review_head:sources.head,
    original:active,proposal:null};
};
const view=context.recordDetail(active,()=>{});
const find=label=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
assert.equal(context.calls.length,0);
await find("Verification").attrs.onclick();
assert.match(text(view),/document_end/);
assert.doesNotMatch(text(view),/Get a second opinion/);
assert.ok(find("Verify against code")&&!find("Inspect evidence only")&&!find("Review source change"));
const candidate={...active,status:"candidate"};
context.recordAssistanceDialog(candidate,()=>false,{reload(){},sources});
await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(plain(context.calls),["records/7/source-changes","records/7/assistance/preview"]);
assert.match(text(context.dialog),/Request cancelled/);
confirm=true;
const ask=button("Ask Codex");
await ask.onclick();
assert.equal(context.calls.at(-1),"records/7/assistance/generate");
assert.match(text(context.dialog),/The claim still holds/);
await button("Ask again").onclick();
await ask.onclick();
assert.match(text(context.dialog),/The candidate still needs verification/);
find("Use in editor").attrs.onclick();
assert.equal(input("Source lines (optional)").value,replacement.path+": "+replacement.line+"\nREADME.md: Keep this line.");
assert.equal(context.calls.length,6);
await save();
assert.deepEqual(plain(context.calls.at(-1)),["source-lines",{source_head:sources.head,record_version:"v1",
  previous:[{path:removed.path,line:removed.line},{path:other.path,line:other.line}],
  lines:[replacement,{path:other.path,line:other.line}]},"project"]);
""")

    def test_manual_steps_replace_the_suggested_command_in_both_views(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.catalog={domains:[]};const field=textField;textField=(...args)=>{const f=field(...args);f.input.setSelectionRange=()=>{};f.input.value=args[1];return f;};',context);
const manual="Run the resolver test with `mode=mixed`.";
const record={id:7,kind:"fact",status:"candidate",scopes:"[]",proposed_check:[manual],
  manual_check:manual,proposed_example:"Use `test@example.com`."};
assert.equal(context.automatedCheckLabel(record),"Manual verification");
for(const view of [context.candidateCard(record,()=>{},()=>{}),context.recordDetail(record,()=>{})]){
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
const order=["Fix refunds","The claim.","Similar to #5","1 gives 2.","The evidence.","Check with agent"].map(part=>shown.indexOf(part));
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

    def test_claims_remain_readable_without_sentence_segmentation(self) -> None:
        self.run_frontend(r"""
const browser=vm.createContext({Intl:{},document:{addEventListener(){}}});
vm.runInContext(fs.readFileSync(process.argv[1],"utf8"),browser);
browser.h=context.h;
const claim="Keep this claim. Include this detail.";
const record={id:1,text:claim,status:"active",scopes:"[]"};
assert.match(text(browser.recordTable([record],()=>{})),/Keep this claim. Include this detail./);
""")

    def test_memory_titles_keep_the_rule_and_surface_warnings(self) -> None:
        self.run_frontend(r"""
const sample={id:1,kind:"rule",scopes:"[]",status:"active",deliveries:1,check_failed:true,pinned:true};
const row=value=>context.recordTable([{...sample,text:value}],()=>{});
const title=value=>text(nodes(row(value)).find(n=>n.attrs.class==="record-claim")).trim();
assert.equal(title("Save the file. Then close it."),"Save the file.");
assert.equal(title("Applies when the cache expires. Refresh the cache."),"Refresh the cache.");
assert.equal(title("Applies when the cache expires."),"Applies when the cache expires.");
// A failed check alone is no review for the user.
const step=table=>nodes(table).find(n=>n.attrs?.class==="row-hint");
assert.equal(step(row("Save the file.")),undefined);
const reviewed=text(context.recordTable([{...sample,text:"Save the file.",check_reviewed:true}],()=>{}));
assert.match(reviewed,/1 recall/);
// A failed check opens the Verification tab. A reviewed one opens the Summary.
context.document.getElementById=()=>null;
for(const [extra,tab] of [[{},1],[{check_reviewed:true},0]]){
  vm.runInContext("state.openRecord=null",context);
  const table=context.recordTable([{...sample,...extra,text:"Save the file."}],()=>{});
  nodes(table).find(n=>n.tag==="button"&&n.attrs.class==="row-expand").attrs.onclick({stopPropagation(){}});
  assert.equal(vm.runInContext("state.openRecord.tab",context),tab);
}
assert.doesNotMatch(text(row("Save the file.")),/Active/);
assert.match(text(row("Save the file.")),/Pinned\s+Check failed/);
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
assert.match(text(card({suggested_domains:["refunds"]})),/Check the domains\.\s+Suggested: refunds/);
assert.doesNotMatch(text(card({})),/Check the domains/);
const stale=nodes(card({proposed_review:{...review,stale:true}})).find(n=>n.tag==="details"&&text(n).includes("Earlier Codex recommendation"));
assert.ok(!stale.attrs.open);
""")

    def test_replaced_memories_are_retired_only_when_selected(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
state.catalog={domains:[]};
const field=textField;
textField=(...args)=>{const entry=field(...args);entry.input.setSelectionRange=()=>{};entry.input.focus=()=>{};entry.input.value="";return entry;};
act=(_,work)=>work();
globalThis.calls=[];
projectApi=async(path,options)=>{calls.push(options.body);return {id:7,status:"active"};};
`,context);
const record={id:7,kind:"fact",status:"candidate",scopes:"[]",record_version:"v1",text:"Retry 3 times.",evidence:"Seen.",
  approval_needs_proof:false,related:[{id:2,relation:"conflict",text:"Retry 4 times."}],
  replaces:[{id:2,text:"Retry 4 times.",status:"active",reason:"The limit changed.",record_version:"a",changed:false},
    {id:3,text:"Wait.",status:"active",reason:"Moved.",record_version:"b",changed:true}]};
const card=(change={})=>context.candidateCard({...record,...change},()=>{},()=>{});
const boxes=view=>nodes(view).filter(n=>n.tag==="input"&&n.attrs?.type==="checkbox");
const states=view=>boxes(view).map(box=>Boolean(box.checked??box.attrs.checked));
const toggle=(box,on)=>{box.checked=on;box.attrs.onchange();};
const approve=view=>nodes(view).find(n=>n.attrs?.["data-approve"]==="").attrs.onclick({});
const plain=value=>JSON.parse(JSON.stringify(value));

let view=card();
assert.deepEqual(states(view),[true,false]);
assert.match(text(view),/Possible conflict with #2/);
assert.match(text(view),/Memory #3 changed after this proposal/);
await approve(view);
assert.deepEqual(plain(context.calls.pop().retire),[{id:2,record_version:"a"}]);

toggle(boxes(view)[0],false);
toggle(boxes(view)[1],true);
const checks=nodes(view).find(n=>n.tag==="details"&&text(n).includes("Check the claim first"));
assert.equal(checks.open,true);
await assert.rejects(approve(view),/Enter what you checked/);
// A repaint keeps both choices. After an edit, only the choice to keep a memory stays.
view=card();
assert.deepEqual(states(view),[false,true]);
assert.deepEqual(states(card({record_version:"v2"})),[false,false]);
toggle(boxes(view)[0],true);
assert.deepEqual(states(card()),[true,true]);
""")

    def test_automatic_approval_saves_commands_and_an_approval_can_return(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
globalThis.calls=[];
act=(_,work)=>work();
projectApi=async(path,options)=>{calls.push([path,options.body]);return path==="approvals"?{enabled:true,commands:options.body.commands,suggestions:[]}:{};};
state.skipped=new Set([7]);
`,context);
const approval=(commands,suggestions,enabled=true)=>context.automaticApproval({enabled,commands,suggestions});
const plain=value=>JSON.parse(JSON.stringify(value));
const click=(view,name)=>nodes(view).find(n=>n.tag==="button"&&text(n).trim().replace(/\s+/g," ")===name).attrs.onclick({});
assert.match(text(approval(["make test"],[])),/Automatic approval: on for 1 command/);
assert.match(text(approval(["make test"],[],false)),/Automatic approval: off/);
const view=approval([],["poetry run pytest"]);
assert.match(text(view),/Automatic approval: on for standard test commands/);
click(view,"Add poetry run pytest");
await click(view,"Save");
assert.deepEqual(plain(context.calls.pop()),["approvals",{commands:["poetry run pytest"]}]);
assert.match(text(view),/Automatic approval: on for 1 command/);

const notice=check=>text(context.automaticCheckNotice(check));
assert.equal(context.automaticCheckNotice(null),null);
assert.match(notice({exit_code:2,output:"boom"}),/failed with exit code 2[\s\S]*boom/);
assert.match(notice({exit_code:null,output:null}),/did not finish/);
assert.match(notice({exit_code:0,output:"ok"}),/needs your decision/);

const record={id:7,kind:"fact",status:"active",scopes:"[]",record_version:"v1",text:"Claim.",evidence:"Seen.",auto_approved:true};
await click(context.recordDetail(record,()=>{}),"Undo approval");
assert.deepEqual(plain(context.calls.pop()),["records/7/reopen",{record_version:"v1"}]);
assert.equal(context.location.hash,"#/project/review?record=7");
assert.doesNotMatch(text(context.recordDetail({...record,auto_approved:false},()=>{})),/Undo approval/);
""")

    def test_memory_tabs_load_comparisons_only_on_demand(self) -> None:
        self.run_frontend(r"""
const calls=[];
context.projectApi=async path=>{
  calls.push(path);
  if(calls.length===1){throw Error("Unavailable");}
  return {text:"Claim.",record_version:"v1",related:[{id:2,relation:"conflict",text:"Other."}]};
};
const record={id:1,text:"Claim.",evidence:"File.",proof:"Verified.",status:"active",scopes:"[]",
  record_version:"v1",review_history:[{event:"accepted",evidence:"Tested."}]};
const detail=context.recordDetail(record,()=>{});
const select=label=>nodes(detail).find(n=>n.tag==="button"&&text(n).trim()===label).attrs.onclick();
const panel=label=>nodes(detail).find(n=>n.tag==="section"&&n.attrs["aria-label"]===label);
assert.equal(panel("Summary").hidden,false);
assert.match(text(panel("Summary")),/Claim.*File/);
assert.doesNotMatch(text(panel("Summary")),/Verified|Tested/);
await select("Verification");
assert.equal(panel("Summary").hidden,true);
assert.match(text(panel("Verification")),/Verified/);
await select("History");
assert.match(text(panel("History")),/Memory accepted.*Tested/);
assert.deepEqual(calls,[]);
await select("Related");
assert.match(text(panel("Related")),/Unavailable/);
await select("Retry");
assert.match(text(panel("Related")),/Possible conflict with #2/);
await select("Summary");
await select("Related");
assert.deepEqual(calls,["records/1/review","records/1/review"]);
""")

    def test_memory_details_show_only_the_actions_of_the_status(self) -> None:
        self.run_frontend(r"""
vm.runInContext('state.catalog={domains:[]};act=(_,work)=>work();',context);
const copied=[];
context.navigator={clipboard:{writeText:async value=>copied.push(value)}};
const base={id:7,kind:"fact",scopes:"[]",text:"The claim.",evidence:"Seen.",task:"t",source_lines:[]};
const detail=change=>context.recordDetail({...base,...change},()=>{});
const bar=view=>nodes(nodes(view).find(n=>n.attrs?.class==="actions memory-actions"))
  .filter(n=>n.tag==="button"&&!n.attrs.hidden).map(n=>text(n).trim());
const section=(view,label)=>nodes(view).find(n=>n.tag==="section"&&n.attrs["aria-label"]===label);
const verify=view=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()==="Verify again");
assert.deepEqual(bar(detail({status:"active"})),["Edit","Archive"]);
assert.deepEqual(bar(detail({status:"candidate"})),["Review"]);
assert.deepEqual(bar(detail({status:"forgotten",previous:"active"})),["Restore"]);
for(const status of ["candidate","forgotten"]){assert.equal(verify(detail({status,source_removed:true})),undefined);}
assert.equal(verify(detail({status:"active"})),undefined);
const changed=detail({status:"active",source_removed:true});
assert.equal(verify(changed),undefined);
assert.match(text(changed),/I checked this myself[\s\S]*Save my proof/);
assert.ok(verify(detail({status:"contradicted",source_removed:true})));
assert.ok(verify(detail({status:"active",check_failed:true})));
assert.match(text(section(detail({status:"active"}),"Verification")),/Get a second opinion from Codex/);
assert.doesNotMatch(text(section(detail({status:"candidate"}),"Verification")),/second opinion/);
assert.match(text(section(detail({status:"active"}),"Summary")),/Copy as Markdown/);
assert.match(text(section(detail({status:"forgotten"}),"History")),/Permanent removal/);
assert.doesNotMatch(text(detail({status:"active"})),/Permanent removal/);
for(const view of [detail({status:"active",missing_domains:["old"]}),context.candidateCard({...base,status:"candidate",missing_domains:["old"]},()=>{},()=>{})]){
  assert.match(text(view),/Check the domains\.\s+Removed from the catalog: old/);
}
assert.doesNotMatch(text(detail({status:"forgotten",missing_domains:["old"]})),/Check the domains/);

const chat=view=>nodes(view).find(n=>n.tag==="button"&&/^Open in/.test(text(n).trim()));
vm.runInContext('globalThis.said=[];say=(...args)=>said.push(args);projectApi=async(path,options)=>{globalThis.sent=[path,options.body];return reply;};',context);
for(const [agent,app] of [["claude","Claude"],["codex","Codex"]]){
  for(const view of [detail({status:"active",chat:{agent,session:"s-1"}}),detail({status:"candidate",chat:{agent,session:"s-1"}})]){
    assert.equal(text(chat(view)).trim(),"Open in "+app);
    for(const [where,message] of [["app",`Opened the chat in ${app}.`],["terminal",`Resumed the ${app} chat in Terminal.`]]){
      context.reply={where,command:"resume"};
      await chat(view).attrs.onclick({});
      assert.deepEqual([...context.sent.map(value=>JSON.stringify(value))],['"records/7/open-chat"',"{}"]);
      assert.equal(context.said.pop()[0],message);
      assert.deepEqual(copied,[]);
    }
    context.reply={where:null,command:"codex resume s-1"};
    await chat(view).attrs.onclick({});
    assert.equal(copied.pop(),"codex resume s-1");
    assert.match(context.said.pop()[0],/did not open/);
  }
}
for(const value of [null,{agent:"agy",session:"1"}]){assert.equal(chat(detail({status:"active",chat:value})),undefined);}
""")

    def test_the_review_card_has_one_way_to_check_and_one_text_field(self) -> None:
        self.run_frontend(r"""
const copied=[];
context.navigator={clipboard:{writeText:async value=>copied.push(value)}};
vm.runInContext('state.catalog={domains:[]};act=(_,work)=>work();',context);
const record={id:7,kind:"rule",status:"candidate",scopes:'["unknown"]',text:"The claim.",evidence:"The evidence.",
  proposed_check:["make","test"],proposed_example:"1 isn't 2."};
let reloads=0;
const card=context.candidateCard(record,()=>{},()=>{},()=>{reloads++;});
const buttons=view=>nodes(view).filter(n=>n.tag==="button").map(n=>text(n).trim());
const button=(view,label)=>nodes(view).find(n=>n.tag==="button"&&text(n).trim()===label);
const bar=nodes(card).find(n=>n.attrs.class==="actions review-actions");
assert.deepEqual(buttons(bar),["Edit","Reload memory","Later","Reject","Approve"]);
assert.equal(button(card,"Approve").attrs.class,"primary");
const checks=nodes(card).find(n=>n.tag==="details");
assert.deepEqual(buttons(checks),["Check with agent","Get a second opinion from Codex"]);
assert.equal(nodes(card).filter(n=>n.tag==="input").length,1);

const update=button(card,"Reload memory");
assert.equal(update.attrs.hidden,true);
await button(card,"Check with agent").attrs.onclick({});
for(const part of ["## Claim\nThe claim.","## Example\n1 isn't 2.","## Suggested check\nmake test"]){assert.ok(copied[0].includes(part),part);}
assert.equal(update.hidden,false);
await update.attrs.onclick({});
assert.equal(reloads,1);

// A rule without an example opens the form. The server needs an example to verify a rule.
context.memoryEditDialog=edited=>{context.edited=edited;};
const bare=context.candidateCard({...record,proposed_example:null},()=>{},()=>{});
await assert.rejects(button(bare,"Approve").attrs.onclick({}),/This rule needs an example/);
assert.equal(context.edited.id,7);

// An active memory without a saved check offers its suggestion.
assert.match(text(context.recordDetail({...record,status:"active"},()=>{})),/memc check 7 -- make test/);
const active=context.recordDetail({...record,status:"active",saved_check:["make","old"]},()=>{});
assert.match(text(active),/memc recheck 7/);
assert.match(text(active),/make old/);
assert.doesNotMatch(text(active),/memc check 7|Suggested check/);
// The agent task names the saved check, not the suggestion that it replaced.
const task=context.agentTask({...record,status:"active",saved_check:["make","old"]});
assert.ok(task.includes("## Saved check\nmake old"));
assert.ok(!task.includes("## Suggested check"));
// A saved check replaces the suggestion, also when the commands differ.
const failed=context.recordDetail({...record,status:"active",saved_check:["make","fixed"],check_failed:true,proof:"Passed."},()=>{});
assert.doesNotMatch(text(failed),/memc check 7 -- make test|Suggested check/);
assert.match(text(failed),/make fixed/);
assert.match(text(failed),/Proof before the failure/);
assert.match(text(failed),/memc recheck 7.*A pass ends the warning/s);
// A failure saved before exit codes names no code.
assert.doesNotMatch(text(failed),/exited with code|End of the failed output/);
const coded=text(context.recordDetail({...record,status:"active",saved_check:["make","fixed"],check_failed:true,check_exit_code:2,check_output:"FAILED t.py::test_total\n"},()=>{}));
assert.match(coded,/exited with code 2\. Run the command.*A pass ends the warning/s);
assert.match(coded,/End of the failed output.*FAILED t\.py::test_total/s);
// The judge sorts a failure that kept its output.
assert.match(coded,/Judge verdict.*why it failed/s);
const judged=text(context.recordDetail({...record,status:"active",saved_check:["make","fixed"],check_failed:true,check_exit_code:4,
  check_verdict:{verdict:"broken",reason:"The test moved.",command:["pytest","t.py::new"],checked:1}},()=>{}));
assert.match(judged,/Check broken\s+The test moved\..*memc check 7 -- pytest t\.py::new.*Ask Codex again/s);
// A disproved verdict that waits for the user offers Contradict.
const disproved={...record,status:"active",saved_check:["make","fixed"],check_failed:true,check_exit_code:1,check_review_open:true,
  check_verdict:{verdict:"disproved",reason:"The total is 3.",command:null,checked:1}};
const writes=[];
vm.runInContext("projectApi=async(path,options)=>{globalThis.lastWrite=[path,options.body];return {};}",context);
const decision=context.recordDetail(disproved,()=>writes.push("reload"));
assert.match(text(decision),/Claim disproved\s+The total is 3\..*Contradict suspends recall/s);
await nodes(decision).find(n=>n.tag==="button"&&text(n).trim()==="Contradict").attrs.onclick({currentTarget:{disabled:false,replaceChildren(){}}});
assert.equal(context.lastWrite[0],"records/7/check/contradict");
assert.equal(context.lastWrite[1].verdict_checked,1);
assert.deepEqual(writes,["reload"]);
// An older failure has no output for the judge.
assert.doesNotMatch(text(failed),/Judge verdict/);
assert.match(text(failed),/If the test moved, run memc check 7 -- COMMAND/);
// An outdated check explains the usage error and how to replace the command.
const outdated=text(context.recordDetail({...record,status:"active",saved_check:["pytest","t.py::gone"],check_failed:true,check_outdated:true,check_exit_code:4},()=>{}));
assert.match(outdated,/Check out of date/);
assert.match(outdated,/memc recheck 7.*exited with code 4\. Pytest reported a usage error.*run memc check 7 -- COMMAND/s);
assert.doesNotMatch(outdated,/A pass ends the warning/);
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
// Memory details link to the review card for a candidate.
assert.equal(button(context.recordDetail(record,()=>{})),undefined);
for(const change of [{accept:false},{stale:true},{record_version:null}]){
  for(const view of views({...record,proposed_review:{...review,...change}})){assert.equal(button(view),undefined);}
}
for(const view of views({...record,proposed_review:null})){assert.equal(button(view),undefined);}

assert.match(text(card),/saves this evidence as its proof/);
assert.match(text(views({...record,proposed_review:{...review,stale:true}})[0]),/Get a second opinion again/);
assert.match(text(context.proposedReview(review)),/Close this dialog to accept the recommendation/);

context.recordAssistanceDialog=(_,reviewed)=>reviewed({...record});
const asked=context.candidateCard({...record,proposed_review:null},()=>{},()=>{});
nodes(asked).find(n=>n.tag==="button"&&text(n).trim()==="Get a second opinion from Codex").attrs.onclick();
assert.ok(button(asked));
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
const archived=nodes(view).find(n=>text(n).replace(/\s+/g," ").trim()==="Archived 0");
archived.attrs.onclick();
const select=nodes(view).find(n=>n.tag==="label"&&text(n).trim().startsWith("Domain ")).children[1];
select.value="food";select.listeners.change();
const search=nodes(view).find(n=>n.attrs.type==="search");
search.value="private";search.listeners.input();
await vm.runInContext("preferenceWrites",context);
assert.deepEqual(JSON.parse(JSON.stringify(writes)),[
  ["project",{memoryTab:"archived",status:""}],["project",{domain:"food"}]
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
// The automatic domain check also calls the API after the records load.
projectApi=async path=>{if(path.startsWith("records"))globalThis.path=path;return [];};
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
assert.deepEqual(tabs.map(n=>text(n).replace(/\s+/g," ").trim()),["Active 1","Needs attention 0","To review 4","Archived 2","All 4"]);
tabs[2].attrs.onclick();
assert.equal(context.location.hash,"#/project/review");
vm.runInContext("state.projects[0].records.candidate=3;state.repaintMemoryTabs()",context);
assert.match(text(tabs[2]),/To review\s+3/);
assert.deepEqual(Array.from(context.requests),["records?visibility=all"]);
const history=tabs[3];
history.attrs.onclick();await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(Array.from(context.shown,r=>r.status),["superseded","forgotten"]);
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
assert.deepEqual({...vm.runInContext("state.openRecord",context)},{id:7,tab:0});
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
