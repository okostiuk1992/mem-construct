"""Exercise Records navigation and destructive confirmation without a live store."""

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class RecordsHistoryFrontendTests(unittest.TestCase):
    def run_frontend(self, assertions: str) -> None:
        source = Path(__file__).parents[1] / "src/mem_construct/ui-static/app.js"
        harness = r"""
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const context = vm.createContext({document:{addEventListener(){},body:{append(node){context.dialog=node;}}}, URLSearchParams, setTimeout, clearTimeout, location:{hash:""}});
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), context);
vm.runInContext(`
h = (tag, attrs={}, ...children) => ({tag,attrs,children:children.flat(Infinity).filter(x=>x!=null&&x!==false),value:attrs.value||"",disabled:!!attrs.disabled,listeners:{},classList:{toggle(){}},querySelector(){return null;},
 append(...nodes){this.children.push(...nodes.flat(Infinity));},replaceChildren(...nodes){this.children=nodes.flat(Infinity);},
 setAttribute(key,value){this.attrs[key]=value;},addEventListener(key,fn){this.listeners[key]=fn;},focus(){},showModal(){},close(){this.closed=true;},remove(){}});
textField=(label,value)=>{const input=h("input");return {input,label:h("label",{},label,input)};};
refreshChrome=()=>{};say=()=>{};render=()=>{};
state.digest="project";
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

    def test_current_history_counts_and_related_record_navigation(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`
loadCatalog=async()=>({domains:[],kinds:[]});
projectApi=async(path)=>{(globalThis.requests??=[]).push(path);return ["active","candidate","forgotten","superseded"].map((status,i)=>({id:i+1,status}));};
recordTable=(records)=>{globalThis.shown=records;return h("div");};
`,context);
const view=await vm.runInContext("recordsView()",context);
assert.deepEqual(Array.from(context.shown,r=>r.status),["active","candidate"]);
assert.deepEqual(Array.from(context.requests),["records?visibility=all"]);
const history=nodes(view).find(n=>n.tag==="button"&&n.textContent==="History (2)");
history.attrs.onclick();await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(Array.from(context.shown,r=>r.status),["forgotten","superseded"]);
assert.equal(history.attrs["aria-pressed"],"true");
const status=nodes(view).find(n=>n.tag==="label"&&n.children[0].children[0]==="Status").children[1];
status.value="forgotten";status.listeners.change();
assert.deepEqual(Array.from(context.shown,r=>r.status),["forgotten"]);
assert.equal(context.requests.length,1);
assert.equal(vm.runInContext('recordStatusLabel("forgotten")',context),"Archived");
vm.runInContext('recordReference(7).attrs.onclick()',context);
assert.equal(vm.runInContext('state.recordVisibility',context),"all");
assert.equal(vm.runInContext('state.openRecord',context),7);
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
assert.match(text(context.dialog),/blocked by records: #8/);
assert.equal(nodes(context.dialog).some(n=>n.tag==="button"&&text(n).includes("Delete permanently")),false);
nodes(context.dialog).find(n=>n.tag==="button").attrs.onclick();assert.equal(deletes,0);
context.handler=async(path)=>{if(path.endsWith("/delete")){deletes++;throw Error("Network failure.");}return {memory:7,text:"Claim",record_version:"v1",effects:[],allowed:true,blockers:[],confirmation:"token",confirmation_text:"DELETE 7"};};
await vm.runInContext('deleteRecordDialog({id:7,record_version:"v1"},async()=>{})',context);
const input=nodes(context.dialog).find(n=>n.tag==="input");
const remove=nodes(context.dialog).find(n=>n.tag==="button"&&text(n).includes("Delete permanently"));
input.value="DELETE 7";input.listeners.input();await remove.attrs.onclick();await remove.attrs.onclick();
assert.equal(deletes,1);assert.equal(remove.disabled,true);
assert.match(text(context.dialog),/refresh the records before trying again/);
""")
