"""Check the team sharing workflow without publishing a revision."""

import shutil
import unittest

import test_ui_records_history


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class SharingFrontendTests(unittest.TestCase):
    run_frontend = test_ui_records_history.RecordsHistoryFrontendTests.run_frontend

    def test_only_a_preview_with_conflicts_offers_decisions(self) -> None:
        self.run_frontend(r"""
const requests=[];
const record={text:"Retention policy",kind:"fact",scopes:[],evidence:"Handbook"};
const entry={status:"overlap",change:{lineage:"a",record},local:record,memory:7,reason:"Similar claims."};
let items=[];
context.request=(path,options)=>{
  requests.push(path);
  if(path==="sharing")return {branch:"main",activity:[],exports:[{memory:7,status:"new",change:{record}}]};
  if(path==="sharing/preview")return {items,token:"test",history:[],commit:"1234567"};
  throw Error(path);
};
vm.runInContext('teamIcon=()=>h("svg");loadCatalog=async()=>{};projectApi=request;state.catalog={domains:[]}',context);
const page=await context.sharingView();
const button=label=>nodes(page).find(n=>n.tag==="button"&&text(n).trim()===label);
async function click(label){
  const element=button(label);
  assert.ok(element,label);
  element.removeAttribute=key=>delete element.attrs[key];
  await element.attrs.onclick({currentTarget:element});
}
assert.doesNotMatch(text(page),/Conflicts|0 of 0|Export destination|Apply import|Pull preview/);
assert.match(text(page),/1 local change/);
await click("Choose memories");
assert.match(text(page),/Export destination/);
assert.doesNotMatch(text(page),/Preview from Git/);
assert.equal(button("Review export").disabled,true);
await click("Select all safe memories");
assert.equal(button("Review export").disabled,false);
const target=nodes(page).find(n=>n.attrs["data-team-field"]==="Export destination");
page.querySelectorAll=()=>[];
target.attrs.onchange({target:{value:"stage"}});
assert.match(text(page),/Git stages/);
assert.doesNotMatch(text(page),/GitHub opens|memc sync push/);
await click("Back to sharing");
await click("Preview from Git");
assert.match(text(page),/no memories/);
assert.doesNotMatch(text(page),/Conflicts|Show resolved|Apply import/);
await click("Back to sharing");
items=[1,2].map(n=>({...entry,status:"new",reason:"No local revision.",change:{lineage:String(n),record}}));
await click("Preview from Git");
assert.doesNotMatch(text(page),/Conflicts|Show resolved/);
assert.equal(text(page).split("No local revision.").length,2);
assert.equal(button("Apply import").disabled,false);
await click("Back to sharing");
items=[entry];
await click("Preview from Git");
assert.match(text(page),/0 of 1 resolved/);
assert.equal(button("Apply import").disabled,true);
assert.equal(nodes(page).filter(n=>n.tag==="h3"&&text(n).trim()==="Incoming").length,1);
await click("Keep both");
assert.equal(button("Apply import").disabled,false);
await click("Back to sharing");
await click("Resume preview");
assert.match(text(page),/1 of 1 resolved/);
await click("Undo");
assert.equal(button("Apply import").disabled,true);
assert.deepEqual(requests,["sharing","sharing/preview","sharing/preview","sharing/preview"]);
""")

    def test_export_reports_selections_that_are_no_longer_eligible(self) -> None:
        self.run_frontend(r"""
const record={text:"Refund policy",kind:"fact",scopes:[],evidence:"Handbook"};
const safe={memory:1,status:"new",local:record,change:{record}};
context.request=()=>({branch:"main",activity:[],exports:[
  safe,{...safe,memory:2,blocked:true},{...safe,memory:3,status:"retracted"}
]});
vm.runInContext(`
teamIcon=()=>h("svg");loadCatalog=async()=>{};projectApi=request;state.catalog={domains:[]};
exportSelections.set(state.digest,new Set([1,2,3,4]));
`,context);
const page=await context.sharingView();
assert.match(text(page),/skipped blocked or unavailable memories #2, #3, #4/);
assert.match(text(page),/1 selected/);
assert.match(text(page),/Refund policy/);
""")

    def test_selection_survives_filters_and_redaction_requires_review(self) -> None:
        self.run_frontend(r"""
const record={text:"Refund policy",kind:"fact",scopes:["r"],evidence:"Handbook"};
const local={...record,text:"See /Users/demo/file"};
const clean={...record,text:"See [redacted]"};
const safe={memory:1,status:"revised",local:record,previous:{...record,text:"Old policy"},change:{record}};
const warning={memory:2,status:"new",private:true,local,clean,change:{record:local},
  findings:[{field:"text",start:4,end:20,label:"Local path"}]};
let prepared, sent;
context.window={confirm:()=>false};
context.request=(path,options)=>{
  if(path==="sharing")return {branch:"main",activity:[],exports:[safe,warning]};
  if(path==="sharing/export"){sent=options.body;return {message:"Done."};}
  if(path==="sharing/inspect"){
    prepared=options.body;
    return {items:[safe,{...warning,change:{record:clean}}],token:"test",data:"raw output"};
  }
  throw Error(path);
};
vm.runInContext('teamIcon=()=>h("svg");loadCatalog=async()=>{};projectApi=request;state.catalog={domains:[]}',context);
const page=await context.sharingView();
page.querySelectorAll=()=>[];
const field=label=>nodes(page).find(n=>n.attrs["data-team-field"]===label);
const button=label=>nodes(page).find(n=>n.tag==="button"&&text(n).trim()===label);
async function click(label){
  const element=button(label);
  assert.ok(element,label);
  assert.ok(!element.disabled);
  element.removeAttribute=key=>delete element.attrs[key];
  await element.attrs.onclick({currentTarget:element});
}
await click("Choose memories");
await click("Select all safe memories");
assert.ok(field("memory-1").checked);
assert.ok(!field("memory-2").checked);
field("Change").attrs.onchange({target:{value:"new"}});
assert.match(text(page),/1 hidden by filters/);
field("memory-2").attrs.onchange({target:{checked:true}});
assert.equal(button("Review export").disabled,true);
assert.equal(text(nodes(page).find(n=>n.tag==="mark")).trim(),"/Users/demo/file");
await click("Redact and select");
await click("Review export");
assert.deepEqual(prepared.ids,[1,2]);
assert.deepEqual(prepared.redact_ids,[2]);
assert.match(text(page),/Old policy/);
assert.match(text(page),/See \[redacted\]/);
assert.doesNotMatch(text(page),/Users/);
assert.ok(button("Create draft pull request"));
assert.match(text(page),/memc sync push --redact 1 2/);
await click("Edit selection");
assert.ok(field("memory-2").checked);
assert.match(text(page),/2 selected/);
field("Export destination").attrs.onchange({target:{value:"direct"}});
await click("Review export");
await click("Push directly to main");
assert.equal(sent,undefined);
await click("Edit selection");
await click("Exclude");
assert.match(text(page),/1 selected/);
""")

    def test_privacy_guide_and_row_explanations(self) -> None:
        self.run_frontend(r"""
const record={text:"Shipping",kind:"fact",scopes:[],evidence:"Handbook"};
const entries=[
  {status:"new"}, {status:"retracted"},
  {status:"new",blocked:true,findings:[{label:"Key header"}]},
  {status:"new",private:true,findings:[{label:"Local path"},{label:"Possible credential"}]}
].map((item,i)=>({...item,memory:i+1,local:record,change:{record}}));
context.request=()=>({branch:"main",activity:[],exports:entries});
vm.runInContext('teamIcon=()=>h("svg");loadCatalog=async()=>{};projectApi=request;state.catalog={domains:[]}',context);
const page=await context.sharingView();
const choose=nodes(page).find(n=>n.tag==="button"&&text(n).trim()==="Choose memories");
choose.removeAttribute=()=>{};
await choose.attrs.onclick({currentTarget:choose});
const info=nodes(page).find(n=>n.attrs.class==="privacy-info");
const guide=nodes(page).find(n=>n.attrs.id===info.attrs["aria-controls"]);
assert.equal(info.attrs["aria-expanded"],"false");
info.attrs.onclick();
assert.equal(guide.hidden,false);
assert.equal(info.attrs["aria-expanded"],"true");
assert.match(text(guide),/Automatic checks can miss/);
assert.match(text(guide),/Needs review/);
assert.match(text(guide),/Redacted/);
info.attrs.onclick();
assert.equal(guide.hidden,true);
const tips=nodes(page).filter(n=>n.attrs.role==="tooltip");
assert.equal(tips.length,4);
for(const tip of tips){
  assert.ok(nodes(page).some(n=>n.tag==="button"&&n.attrs["aria-describedby"]===tip.attrs.id));
}
assert.match(text(tips[0]),/no sensitive patterns/);
assert.match(text(tips[1]),/revision metadata/);
assert.match(text(tips[2]),/cannot safely redact/);
assert.match(text(tips[3]),/file path.*password/);
const button=nodes(page).find(n=>n.attrs["aria-describedby"]===tips[0].attrs.id);
context.document.querySelector=()=>tips.find(tip=>tip.hidden===false);
tips[0].hidden=true;
tips[0].parentElement={getBoundingClientRect:()=>({top:300})};
button.attrs.onfocus();
assert.equal(tips[0].hidden,false);
context.hidePrivacyTip();
assert.equal(tips[0].hidden,true);
button.attrs.onfocus();
button.attrs.onblur();
assert.equal(tips[0].hidden,true);
""")

    def test_sharing_uses_detected_default_branch_in_labels(self) -> None:
        self.run_frontend(r"""
const record={text:"Refund policy",kind:"fact",scopes:[],evidence:"Handbook"};
const entry={memory:1,status:"new",local:record,change:{record}};
context.window={confirm:()=>false};
context.request=(path)=>{
  if(path==="sharing")return {branch:"feature",default_branch:"master",activity:[],exports:[entry]};
  if(path==="sharing/preview")return {items:[{status:"new",reason:"New.",change:{lineage:"1",record}}],token:"t",history:[],commit:"1234567",default_branch:"master"};
  if(path==="sharing/inspect")return {items:[entry],token:"t",data:"raw"};
  throw Error(path);
};
vm.runInContext('teamIcon=()=>h("svg");loadCatalog=async()=>{};projectApi=request;state.catalog={domains:[]}',context);
const page=await context.sharingView();
page.querySelectorAll=()=>[];
const button=label=>nodes(page).find(n=>n.tag==="button"&&text(n).trim()===label);
const field=label=>nodes(page).find(n=>n.attrs["data-team-field"]===label);
async function click(label){
  const el=button(label);
  assert.ok(el,label);
  el.removeAttribute=k=>delete el.attrs[k];
  await el.attrs.onclick({currentTarget:el});
}
assert.match(text(page),/origin\/master/);
await click("Choose memories");
await click("Select all safe memories");
field("Export destination").attrs.onchange({target:{value:"direct"}});
await click("Review export");
assert.ok(button("Push directly to master"));
await click("Edit selection");
await click("Back to sharing");
await click("Preview from Git");
assert.match(text(page),/origin\/master · 1234567/);
""")
