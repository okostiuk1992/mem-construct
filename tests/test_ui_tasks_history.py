"""Test task and candidate history without changing a live store."""

import shutil
import unittest

import test_ui_records_history


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend tests.")
class TasksHistoryFrontendTests(unittest.TestCase):
    run_frontend = test_ui_records_history.RecordsHistoryFrontendTests.run_frontend

    def test_task_views_preserve_verdict_filter(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`projectApi=async()=>[{id:"current",dismissed:false},{id:"history",dismissed:true,verdict:{success:true}}];taskTable=rows=>{globalThis.rows=rows;return h("div");};state.taskFilter="all";`,context);
const view=await vm.runInContext("tasksView()",context);
assert.deepEqual(Array.from(context.rows,r=>r.id),["current"]);
const history=nodes(view).find(n=>n.tag==="button"&&text(n).includes("History (1)"));
history.attrs.onclick();await new Promise(resolve=>setImmediate(resolve));
assert.deepEqual(Array.from(context.rows,r=>r.id),["history"]);
assert.equal(vm.runInContext("state.taskFilter",context),"all");
assert.equal(context.rows[0].verdict.success,true);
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

    def test_review_history_restore_returns_to_current(self) -> None:
        self.run_frontend(r"""
const calls=[];context.calls=calls;
vm.runInContext(`loadCatalog=async()=>({});recordReviewHistory=()=>h("div");act=async(button,work)=>work();projectApi=async(path,options)=>{calls.push({path,body:options?.body});return path.endsWith("restore")?{}:path.includes("history")?[{id:9,text:"Archived candidate",evidence:"evidence",record_version:"v9"}]:[];};state.reviewVisibility="history";state.skipped.add(9);`,context);
const view=await vm.runInContext("reviewView()",context);
assert.match(text(view),/Archived candidate/);
const restore=nodes(view).find(n=>n.tag==="button"&&text(n).includes("Restore as candidate"));
await restore.attrs.onclick({currentTarget:restore});
assert.equal(calls[2].path,"records/9/restore");
assert.equal(calls[2].body.record_version,"v9");
assert.equal(vm.runInContext("state.reviewVisibility",context),"current");
assert.equal(vm.runInContext("state.skipped.has(9)",context),false);
""")

    def test_restored_task_preview_explains_dismissal_requirement(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`api=async()=>({task:"restored",title:"Restored task",dismissed:false,allowed:false,preserved_records:[7],effects:[],owned_counts:{},confirmation_text:"DELETE restored"});`,context);
await vm.runInContext('deleteTaskDialog({id:"restored"},async()=>{})',context);
assert.match(text(context.dialog),/This task is no longer dismissed/);
assert.doesNotMatch(text(context.dialog),/Delete permanently/);
assert.equal(nodes(context.dialog).some(n=>n.tag==="input"),false);
""")
