"""Change the settings of all projects and of one project."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_ui_records_history
from commands import run_cli
from test_judge import FAKE_CLAUDE, FAKE_CODEX
from test_ui import ServerFixture


from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.settings import (
    CHOICES,
    MODEL_NAME_PATTERN,
    MODEL_SETTINGS,
    SETTINGS_FILE,
    apply_settings,
    automatic_approval_setting,
    current_choice,
    judge_agent_setting,
    read_settings,
    settings_text,
)

AUTO = "MEMORY_AUTO_APPROVE"


class ChoiceTests(ServerFixture):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in CHOICES:
            os.environ.pop(key, None)
        self.calls = self.s.root.parent / "judge-call.json"
        for name, script in (("CODEX", FAKE_CODEX), ("CLAUDE", FAKE_CLAUDE)):
            command = self.s.root.parent / f"fake-{name.lower()}"
            command.write_text(
                script.format(python=sys.executable, log=str(self.calls))
            )
            command.chmod(0o700)
            os.environ[f"MEMORY_JUDGE_{name}"] = str(command)

    def save(self, key: str, value: str | None, projects: list[str] | None):
        body = {"key": key, "value": value, "projects": projects}
        return self.request("POST", "api/settings", body)

    def applied(self) -> dict[str, str]:
        with patch.dict(os.environ):
            return apply_settings(self.s.root, self.server.state)

    def test_a_project_wins_over_the_default_and_the_environment_over_both(self):
        self.assertTrue(automatic_approval_setting())
        self.assertEqual(self.save(AUTO, "off", None).status, 200)
        self.assertEqual(self.applied()[AUTO], "off")
        self.save(AUTO, "on", [self.digest])
        self.assertEqual(self.applied()[AUTO], "on")
        with patch.dict(os.environ, {AUTO: "off"}):
            self.assertNotIn(AUTO, self.applied())
            choice = self.request("GET", "api/settings").json()["choices"][0]
        self.assertEqual((choice["value"], choice["environment"]), ("off", "off"))
        self.save(AUTO, None, [self.digest])
        self.assertEqual(self.applied()[AUTO], "off")
        self.save(AUTO, None, None)
        self.assertNotIn(AUTO, self.applied())

    def test_a_change_keeps_the_other_settings_and_the_profile(self):
        folder = self.s.folder
        atomic(
            folder / SETTINGS_FILE,
            settings_text(
                "guarded", {"MEMORY_CATALOG": "c.json", "MEMORY_TASK_SUMMARIES": "on"}
            ),
        )
        reply = self.save("MEMORY_JUDGE_PROVIDER", "claude", [self.digest]).json()
        self.assertEqual(
            reply["projects"][self.digest]["values"],
            {"MEMORY_JUDGE_PROVIDER": "claude"},
        )
        self.assertEqual(self.api("GET", "judge").json(), {"agent": "Claude"})
        self.assertEqual(
            read_settings(folder),
            {
                "profile": "guarded",
                "settings": {
                    "MEMORY_CATALOG": "c.json",
                    "MEMORY_JUDGE_PROVIDER": "claude",
                    "MEMORY_TASK_SUMMARIES": "on",
                },
            },
        )

    def test_a_project_changes_the_model_of_all_projects(self):
        key = "MEMORY_JUDGE_CODEX_MODEL"
        self.assertEqual(self.save(key, "gpt-6", None).status, 200)
        self.assertEqual(self.save("MEMORY_JUDGE_EFFORT", "low", None).status, 200)
        for value, model in ((None, "gpt-6"), ("o9/x", "o9/x"), ("default", None)):
            reply = self.save(key, value, [self.digest]).json()
            self.assertIsNone(reply["projects"][self.digest]["problem"])
            with patch.dict(os.environ):
                apply_settings(self.s.root, self.server.state)
                judge = judge_agent_setting()
            self.assertEqual((judge.model, judge.effort), (model, "low"))

    def test_a_model_name_is_checked_before_the_save(self):
        key = "MEMORY_JUDGE_CLAUDE_MODEL"
        for projects in (None, [self.digest]):
            self.calls.unlink(missing_ok=True)
            self.assertEqual(self.save(key, "opus", projects).status, 200)
            call = json.loads(self.calls.read_text())
            self.assertEqual(call["args"][call["args"].index("--model") + 1], "opus")
            self.assertEqual(call["prompt"], "Answer with ok set to true.")
        # The default of the agent needs no check.
        self.calls.unlink()
        for value in ("default", None):
            self.assertEqual(self.save(key, value, None).status, 200)
        self.assertFalse(self.calls.exists())

    def test_a_model_that_the_agent_refuses_is_not_saved(self):
        codex, claude = (f"MEMORY_JUDGE_{p}_MODEL" for p in ("CODEX", "CLAUDE"))
        self.assertEqual(self.save(codex, "gpt-6", None).status, 200)
        failures = {
            codex: ({"FAKE_CODEX_FAIL": "1"}, "Codex exited with status 3"),
            claude: (
                {"FAKE_CLAUDE_REPLY": '{"is_error": true, "result": "No such model"}'},
                "No such model",
            ),
        }
        for key, (env, reason) in failures.items():
            for projects in (None, [self.digest]):
                with patch.dict(os.environ, env):
                    reply = self.save(key, "gone", projects)
                self.assertEqual(reply.status, 400)
                self.assertIn("gone was not saved", reply.json()["error"])
                self.assertIn(reason, reply.json()["error"])
        with patch.dict(os.environ, {"MEMORY_JUDGE_CODEX": "/no/codex"}):
            reply = self.save(codex, "gone", None)
        self.assertIn("did not start", reply.json()["error"])
        self.assertEqual(self.applied()[codex], "gpt-6")
        self.assertNotIn(claude, self.applied())
        self.assertFalse((self.s.folder / SETTINGS_FILE).exists())

    def test_a_wrong_answer_of_the_agent_refuses_the_model(self) -> None:
        wrong = {"is_error": False, "structured_output": {"decision": "accept"}}
        env = {
            "FAKE_CODEX_ANSWER": '{"ok": false}',
            "FAKE_CLAUDE_REPLY": json.dumps(wrong),
        }
        for name in ("CLAUDE", "CODEX"):
            with patch.dict(os.environ, env):
                reply = self.save(f"MEMORY_JUDGE_{name}_MODEL", "odd", None)
            self.assertEqual(reply.status, 400)
            self.assertIn("requested answer", reply.json()["error"])
        self.assertFalse((self.server.state / SETTINGS_FILE).exists())

    def slow_agent(self) -> tuple[Path, Path]:
        """Make Codex wait for a file. Return the file of its start and that file."""
        folder = self.s.root.parent
        started, release = folder / "started", folder / "release"
        command = folder / "slow-codex"
        command.write_text(
            f"#!/bin/sh\n: > '{started}'\n"
            f"while [ ! -e '{release}' ]; do sleep 0.05; done\nexit 3\n"
        )
        command.chmod(0o700)
        os.environ["MEMORY_JUDGE_CODEX"] = str(command)
        self.addCleanup(release.touch)
        return started, release

    def test_a_model_check_does_not_hold_the_server(self) -> None:
        for projects in (None, [self.digest]):
            started, release = self.slow_agent()
            started.unlink(missing_ok=True)
            release.unlink(missing_ok=True)
            replies = []
            check = threading.Thread(
                target=lambda: replies.append(
                    self.save("MEMORY_JUDGE_CODEX_MODEL", "slow", projects)
                )
            )
            check.start()
            deadline = time.monotonic() + 20
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(started.exists())
            self.assertFalse(self.server.store_lock.locked())
            self.assertEqual(self.save(AUTO, "off", None).status, 200)
            self.assertEqual(replies, [])
            release.touch()
            check.join(20)
            self.assertEqual([reply.status for reply in replies], [400])

    def test_a_model_check_ends_after_its_time_limit(self) -> None:
        self.slow_agent()
        limit = "mem_construct.agents.infrastructure.judge.MODEL_CHECK_TIMEOUT_SECONDS"
        with patch(limit, 0.2):
            reply = self.save("MEMORY_JUDGE_CODEX_MODEL", "slow", None)
        self.assertEqual(reply.status, 400)
        self.assertIn("did not answer in 0.2 seconds", reply.json()["error"])
        self.assertFalse((self.server.state / SETTINGS_FILE).exists())

    def test_a_wrong_change_writes_nothing(self):
        for key, value, projects in (
            ("MEMORY_CATALOG", "x", None),
            (AUTO, "maybe", None),
            (AUTO, "off", ["0" * 64]),
            (AUTO, "off", [self.digest, "../x"]),
            (AUTO, "off", self.digest),
            (AUTO, True, None),
            ("MEMORY_JUDGE_CODEX_MODEL", "--sandbox", None),
            ("MEMORY_JUDGE_CODEX_MODEL", "", None),
            ("MEMORY_JUDGE_EFFORT", "huge", None),
        ):
            self.assertEqual(self.save(key, value, projects).status, 400, value)
        self.assertFalse((self.server.state / SETTINGS_FILE).exists())
        self.assertFalse((self.s.folder / SETTINGS_FILE).exists())
        # The agent gets no name with a wrong format.
        self.assertFalse(self.calls.exists())

    def test_a_default_file_holds_only_choices(self):
        data = {"MEMORY_CATALOG": "x"}
        atomic(self.server.state / SETTINGS_FILE, settings_text("custom", data))
        with self.assertRaisesRegex(ValueError, "MEMORY_CATALOG"):
            self.applied()

    def test_one_unreadable_project_stops_the_change_of_all(self):
        other = self.server.state / ("0" * 64)
        other.mkdir()
        (other / "store.sqlite3").touch()
        (self.s.folder / SETTINGS_FILE).write_text("{")
        reply = self.save(AUTO, "off", [other.name, self.digest])
        self.assertEqual(reply.status, 400)
        self.assertFalse((other / SETTINGS_FILE).exists())

    def test_the_page_names_a_defaults_file_that_cannot_load(self):
        (self.server.state / SETTINGS_FILE).write_text("{")
        reply = self.request("GET", "api/settings")
        self.assertEqual(reply.status, 200)
        self.assertIn(str(self.server.state / SETTINGS_FILE), reply.json()["problem"])

    def test_an_unsupported_project_file_or_value_shows_as_a_problem(self):
        (self.s.folder / SETTINGS_FILE).write_text(json.dumps({"version": 2}))
        project = self.request("GET", "api/settings").json()["projects"][self.digest]
        self.assertIn("version 1", project["problem"])
        data = {AUTO: "false"}
        atomic(self.s.folder / SETTINGS_FILE, settings_text("custom", data))
        project = self.request("GET", "api/settings").json()["projects"][self.digest]
        self.assertEqual(project["values"], data)
        self.assertIn("MEMORY_AUTO_APPROVE=false", project["problem"])
        self.assertEqual(self.save(AUTO, None, [self.digest]).status, 200)

    def test_an_open_store_removes_the_defaults_from_the_environment(self):
        self.save(AUTO, "off", None)
        with self.server.open_store(self.digest, vectors=False):
            self.assertEqual(os.environ[AUTO], "off")
        self.assertNotIn(AUTO, os.environ)

    def test_doctor_names_the_source_of_a_default(self):
        self.save(AUTO, "off", None)
        run = run_cli(
            "--project",
            str(self.s.root),
            "doctor",
            env=os.environ | {"MEMORY_STATE": str(self.server.state)},
        )
        self.assertEqual(
            json.loads(run.stdout)["settings"]["values"][AUTO],
            {"value": "off", "source": "defaults for all projects"},
        )

    def test_a_long_process_reads_the_choice_again(self):
        key = "MEMORY_PLACE_MODULES"
        os.environ["MEMORY_STATE"] = str(self.server.state)
        self.assertEqual(current_choice(key, {}, self.s.root), "on")
        self.save(key, "on", None)
        applied = apply_settings(self.s.root)
        self.assertEqual(current_choice(key, applied, self.s.root), "on")
        self.save(key, "off", [self.digest])
        self.assertEqual(current_choice(key, applied, self.s.root), "off")
        # A variable of the user wins.
        self.assertEqual(current_choice(key, {}, self.s.root), "on")

    def test_the_page_undoes_a_placed_module(self):
        (self.s.root / "ledger.py").write_text("RATE = 1\n")
        subprocess.run(["git", "-C", str(self.s.root), "add", "."], check=True)
        self.s.assign_module("ledger.py", "r")
        suggestion = {"domain": "r", "new_domain": None, "reason": "Rates."}
        with self.s.db:
            self.s.db.execute(
                "INSERT INTO module_suggestions VALUES('ledger.py','old',?)",
                (json.dumps({**suggestion, "state": "placed"}),),
            )
        [placed] = self.api("GET", "catalog/modules").json()["placed"]
        self.assertEqual(placed["name"], "ledger")
        body = {"module": "ledger.py"}
        self.assertEqual(self.api("POST", "catalog/modules/undo", body).status, 200)
        page = self.api("GET", "catalog/modules").json()
        self.assertEqual(page["placed"], [])
        self.assertEqual(page["suggestions"]["ledger.py"]["domain"], "r")
        self.assertEqual(self.api("POST", "catalog/modules/undo", body).status, 400)


class ChoicePageTests(unittest.TestCase):
    run_frontend = test_ui_records_history.RecordsHistoryFrontendTests.run_frontend

    def test_the_modules_tab_lists_and_undoes_a_placed_module(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`globalThis.calls=[];act=(_,work)=>work();render=()=>{};
projectApi=async(path,options,digest)=>{calls.push([path,options.body,digest]);return {};};`,context);
vm.runInContext(`globalThis.focused=[];render=focus=>focused.push(focus);state.digest="d";state.view="aliases";`,context);
const tab=placed=>({childNodes:context.modulesTab({...NO_MAINTENANCE,placed},{domains:[{id:"r",name:"Rates"},{id:"b",name:"Billing"}]},"d")});
assert.equal(tab([]).childNodes.length,1);
const [,section]=tab([{path:"src/ledger.py",name:"ledger",domain:"r",reason:"It holds rates.",also_considered:{domain:"b",reason:"It sends no bill."}},
 {path:"tax.py",name:"tax",domain:"b",reason:"It holds taxes."},
 {path:"src/fees.py",name:"fees",domain:"r",reason:"It holds fees."}]).childNodes;
const groups=nodes(section).filter(n=>n.tag==="h3").map(n=>text(n).replace(/\s+/g," ").trim());
assert.deepEqual([...groups],["Billing 1 file","Rates 2 files"]);
const uls=nodes(section).filter(n=>n.tag==="ul");
assert.deepEqual([...uls.map(n=>n.attrs.role+": "+n.attrs["aria-label"])],["list: Files in Billing","list: Files in Rates"]);
const lists=uls.map(text);
assert.match(lists[1],/Also considered: Billing\.\s+It sends no bill\./);
assert.doesNotMatch(lists[0],/Also considered/);
assert.match(lists[0],/tax\.py[\s\S]*It holds taxes/);
assert.match(lists[1],/src\/\s*ledger\.py[\s\S]*It holds rates[\s\S]*fees\.py/);
await nodes(section).find(n=>n.attrs?.["aria-label"]==="Undo the domain of src/ledger.py").attrs.onclick({});
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),[["catalog/modules/undo",{module:"src/ledger.py"},"d"]]);
// The repaint removes the button, so the pressed tab gets the focus.
assert.deepEqual([...context.focused],['.page-tabs [aria-pressed="true"]']);
""")

    def test_the_modules_tab_removes_the_names_of_removed_modules(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`globalThis.calls=[];act=(_,work)=>work();render=()=>{};
projectApi=async(path,options,digest)=>{calls.push([path,options.body,digest]);return {};};`,context);
vm.runInContext(`globalThis.focused=[];render=focus=>focused.push(focus);state.digest="d";state.view="aliases";`,context);
const reviewed=[];
const removed={...NO_MAINTENANCE,count:2,stale_module_aliases:[{domain:"r",alias:"tab_rates"}],stale_shared_modules:["gone"]};
const tab={children:context.modulesTab(removed,{domains:[{id:"r",name:"Rates"}]},"d",undefined,item=>reviewed.push(item))};
assert.match(text(tab),/tab_rates\s+Alias of Rates[^]*gone\s+Shared by many domains/);
const press=label=>nodes(tab).find(n=>n.attrs?.["aria-label"]===label).attrs.onclick({});
// An alias opens its review and saves nothing. A shared module has no effect to review.
await press("Review removal of tab_rates from Rates");
assert.deepEqual(reviewed,[{domain:"r",alias:"tab_rates"}]);
assert.equal(context.calls.length,0);
await press("Remove gone from the shared modules");
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),[["catalog/modules/unshare",{module:"gone"},"d"]]);
// The repaint removes the button, so the pressed tab gets the focus.
assert.deepEqual([...context.focused],['.page-tabs [aria-pressed="true"]']);
""")

    def test_the_page_changes_a_default_and_resets_a_project(self) -> None:
        self.run_frontend(r"""
const D="d".repeat(64);
const settings={choices:[{key:"MEMORY_AUTO_APPROVE",options:["on","off"],value:"on",environment:null},
 {key:"MEMORY_JUDGE_PROVIDER",options:["codex","claude"],value:"codex",environment:"claude"}],
 projects:{[D]:{values:{MEMORY_AUTO_APPROVE:"off"},problem:null}},problem:"Bad file.",standard_commands:["pytest"],state:"/state",version:"1.2.3",commit:null};
context.settings=settings;context.D=D;
vm.runInContext(`globalThis.calls=[];act=(_,work)=>work();
document.documentElement={dataset:{}};
state.projects=[{digest:D,name:"Demo",available:true}];
api=async(path,options)=>{if(options)calls.push(options.body);return settings;};`,context);
const plain=value=>JSON.parse(JSON.stringify(value));
const page=await context.workspaceSettingsView();
assert.match(text(page),/1 project has its own value/);
assert.match(text(page),/Demo/);
assert.match(text(page),/Bad file\.\s+Correct or delete/);
const row=nodes(page).find(n=>n.attrs?.class==="choice-row segment-row"&&/^\s*Review agent/.test(text(n)));
assert.match(text(row),/In use on this server: Claude[\s\S]*MEMORY_JUDGE_PROVIDER[\s\S]*Agents without this variable use your choice/);
assert.equal(text(page).match(/In use on this server:/g).length,1);
assert.match(text(page),/Package version\s+1\.2\.3/);
const radio=(node,id)=>nodes(node).find(n=>n.attrs?.id===id);
const press=async(node,id)=>{const target=radio(node,id);target.checked=true;await target.attrs.onchange({target});};
context.shown=[];
vm.runInContext(`document.getElementById=id=>id.endsWith("-odd")?null:{focus(){shown.push([id,this.checked]);}};`,context);
await press(page,"MEMORY_AUTO_APPROVE-off");
// The repaint replaces the buttons, so the new one gets the focus.
assert.deepEqual(plain(context.shown.pop()),["MEMORY_AUTO_APPROVE-off",true]);
// A user who moved to another setting during the save stays there.
context.document.activeElement={id:"MEMORY_JUDGE_PROVIDER-codex"};
await press(page,"MEMORY_AUTO_APPROVE-off");
assert.deepEqual(plain(context.shown.pop()[0]),"MEMORY_JUDGE_PROVIDER-codex");
context.document.activeElement=context.document.body;
context.calls.pop();
// The repaint finds these controls again by their IDs.
for (const control of nodes(row).filter(n=>["summary","button","input"].includes(n.tag))) assert.ok(control.attrs.id);
assert.equal(nodes(page).find(n=>n.tag==="a"&&text(n).trim()==="Demo").attrs.id,"own-MEMORY_AUTO_APPROVE-"+D);
const resets=nodes(page).filter(n=>n.tag==="button"&&/^\s*Use (the )?default/.test(text(n))).map(n=>n.attrs.id);
assert.deepEqual(resets,["reset-MEMORY_AUTO_APPROVE","reset-MEMORY_AUTO_APPROVE-"+D]);
// While another save runs, that save sets the focus.
vm.runInContext("state.actions=1",context);
await press(page,"MEMORY_AUTO_APPROVE-off");
assert.equal(context.shown.length,0);
vm.runInContext("state.actions=0",context);
context.calls.pop();
assert.deepEqual(plain(context.calls.pop()),{key:"MEMORY_AUTO_APPROVE",value:"off",projects:null});
await nodes(page).find(n=>n.tag==="button"&&text(n).trim()==="Use default").attrs.onclick({});
assert.deepEqual(plain(context.calls.pop()),{key:"MEMORY_AUTO_APPROVE",value:null,projects:[D]});

const own=context.projectChoices(settings,D);
assert.match(text(own),/Automatic approval\s+Changed/);
assert.doesNotMatch(text(own),/Review agent\s+Changed/);
const id="MEMORY_AUTO_APPROVE-"+D;
assert.deepEqual(["-","-on","-off"].map(value=>radio(own,id+value).checked),[false,false,true]);
assert.match(text(own),/Default \(On\)\s+On\s+Off/);
await press(own,id+"-");
assert.deepEqual(plain(context.calls.pop()),{key:"MEMORY_AUTO_APPROVE",value:null,projects:[D]});
// After a failure, the page shows the saved value again.
vm.runInContext(`act=async()=>undefined;`,context);
await press(own,id+"-on");
assert.equal(radio(own,id+"-on").checked,false);
assert.deepEqual(plain(context.shown.pop()),[id+"-off",true]);
// A saved value without a button leaves the focus on the pressed one.
settings.projects[D].values.MEMORY_AUTO_APPROVE="odd";
const odd=context.projectChoices(settings,D);
let kept=false;
radio(odd,id+"-on").focus=()=>{kept=true;};
await press(odd,id+"-on");
assert.deepEqual([kept,radio(odd,id+"-on").checked],[true,false]);
""")

    def test_both_pages_group_the_choices_under_headings(self) -> None:
        choices = [
            {
                "key": key,
                "options": options,
                "pattern": MODEL_NAME_PATTERN if key in MODEL_SETTINGS else None,
                "value": options[0],
                "environment": None,
            }
            for key, options in CHOICES.items()
        ]
        self.run_frontend(
            f"const choices={json.dumps(choices)};"
            + r"""
context.settings={choices,projects:{},problem:null,standard_commands:[],state:"/state"};
vm.runInContext(`document.documentElement={dataset:{}};api=async()=>settings;`,context);
const outline=page=>nodes(page).filter(n=>n.tag==="h3"||n.tag==="strong").map(n=>(n.tag==="h3"?"# ":"")+text(n).trim());
const groups=["# Memories","Automatic approval","Reminder to submit a memory",
 "# Domains","Domain suggestions from agents","Add new modules to the catalog",
 "# Reviews and summaries","Review agent","Codex model","Claude model","Reasoning","Task summary after a push"];
assert.deepEqual(outline(context.projectChoices(context.settings,"d")),groups);
const all=outline(await context.workspaceSettingsView());
const start=all.indexOf(groups[0]);
assert.deepEqual(all.slice(start,start+groups.length),groups);
"""
        )

    def test_a_model_field_saves_its_text_and_keeps_a_draft(self) -> None:
        self.run_frontend(r"""
const D="d".repeat(64),KEY="MEMORY_JUDGE_CODEX_MODEL",id=KEY+"-"+D;
const settings={choices:[{key:KEY,options:["default"],pattern:"[a-z]+",value:"gpt-6",environment:null},
 {key:"MEMORY_JUDGE_CLAUDE_MODEL",options:["default"],pattern:"[a-z]+",value:"default",environment:null},
 {key:"MEMORY_JUDGE_EFFORT",options:["default","low"],pattern:null,value:"default",environment:null}],projects:{[D]:{values:{},problem:null}}};
context.settings=settings;
vm.runInContext(`globalThis.calls=[];act=(_,work)=>work();document.getElementById=()=>null;
globalThis.said=[];say=message=>said.push(message);
api=async(path,options)=>{if(options)calls.push(options.body);return settings;};`,context);
const plain=value=>JSON.parse(JSON.stringify(value));
const own=context.projectChoices(settings,D);
const field=()=>nodes(own).find(n=>n.attrs?.id===id);
const form=()=>nodes(own).find(n=>n.tag==="form");
const save=()=>nodes(form()).find(n=>n.tag==="button");
assert.equal(field().attrs.placeholder,"Default (gpt-6)");
assert.equal(save().disabled,true);
field().value=" o9 ";field().attrs.oninput();
assert.equal(save().disabled,false);
// A save of another setting paints the rows again and keeps the text.
const low=nodes(own).find(n=>n.attrs?.id==="MEMORY_JUDGE_EFFORT-"+D+"-low");
await low.attrs.onchange({target:low});
assert.equal(field().value," o9 ");
context.calls.length=0;
settings.projects[D].values[KEY]="o9";
await form().attrs.onsubmit({preventDefault(){}});
assert.deepEqual(plain(context.calls),[{key:KEY,value:"o9",projects:[D]}]);
assert.equal(field().value,"o9");
assert.equal(save().disabled,true);
// The button shows the check while it runs, and its name again after a refusal.
field().value="bad";field().attrs.oninput();
vm.runInContext(`globalThis.goodApi=api;act=(_,work)=>work().catch(()=>undefined);
api=async()=>{calls.push(checking());throw new Error("Refused.");};`,context);
context.checking=()=>save().textContent;
await form().attrs.onsubmit({preventDefault(){}});
assert.deepEqual([context.calls.pop(),save().textContent,field().value],["Checking…","Save","bad"]);
vm.runInContext("api=goodApi;act=(_,work)=>work();",context);
// A user who moved to another Save button during the save stays there. The repaint finds it by its ID.
const other=nodes(own).filter(n=>n.tag==="button").at(-1);
context.focused=[];
vm.runInContext(`document.getElementById=id=>id?{focus(){focused.push(id);}}:null;`,context);
context.document.activeElement={id:other.attrs.id};
field().value="o8";field().attrs.oninput();
await form().attrs.onsubmit({preventDefault(){}});
assert.deepEqual(plain(context.focused),["MEMORY_JUDGE_CLAUDE_MODEL-"+D+"-save"]);
context.document.activeElement=context.document.body;
// An empty field uses the default again.
field().value="";field().attrs.oninput();
await form().attrs.onsubmit({preventDefault(){}});
assert.equal(plain(context.calls.pop()).value,null);
// The server does not check the default of the agent, so the page names no check.
context.said.length=0;
field().value="default";field().attrs.oninput();
await form().attrs.onsubmit({preventDefault(){}});
assert.equal(plain(context.calls.pop()).value,"default");
assert.doesNotMatch(context.said.join(" "),/Checking/);
""")

    def test_a_model_check_does_not_hold_the_other_settings(self) -> None:
        self.run_frontend(r"""
const D="d".repeat(64),KEY="MEMORY_JUDGE_CODEX_MODEL",id=KEY+"-"+D;
const settings={choices:[{key:KEY,options:["default"],pattern:"[a-z]+",value:"default",environment:null},
 {key:"MEMORY_JUDGE_EFFORT",options:["default","low"],pattern:null,value:"default",environment:null}],projects:{[D]:{values:{},problem:null}}};
context.settings=settings;context.focused=[];context.checks=[];
vm.runInContext(`globalThis.calls=[];
act=async(_,work)=>{state.actions+=1;try{return await work();}catch(error){return undefined;}finally{state.actions-=1;}};
document.getElementById=id=>({focus(){focused.push(id);}});
api=async(path,options)=>{
  if(!options)return settings;
  calls.push(options.body.key);
  if(options.body.key.endsWith("_MODEL"))await new Promise((resolve,reject)=>checks.push({resolve,reject}));
  return settings;
};`,context);
const own=context.projectChoices(settings,D);
const field=()=>nodes(own).find(n=>n.attrs?.id===id);
const form=()=>nodes(own).find(n=>n.tag==="form");
const save=()=>nodes(form()).find(n=>n.tag==="button");
const low=async()=>{const input=nodes(own).find(n=>n.attrs?.id==="MEMORY_JUDGE_EFFORT-"+D+"-low");await input.attrs.onchange({target:input});};
const view=()=>[save().textContent,save().disabled,field().readOnly,field().value];
const start=()=>{field().value="o9";field().attrs.oninput();return form().attrs.onsubmit({preventDefault(){}});};
const refused=start();
const first=field();
await low();
assert.deepEqual(Array.from(context.calls),[KEY,"MEMORY_JUDGE_EFFORT"]);
assert.deepEqual(Array.from(context.focused),["MEMORY_JUDGE_EFFORT-"+D+"-low"]);
// The other save painted a new field, and it still shows the check.
assert.notEqual(field(),first);
assert.deepEqual(view(),["Checking…",true,true,"o9"]);
context.checks.shift().reject(new Error("Refused."));
await refused;
assert.deepEqual(view(),["Save",false,false,"o9"]);
const accepted=start();
settings.projects[D].values[KEY]="o9";
context.checks.shift().resolve();
await accepted;
assert.deepEqual(view(),["Save",true,false,"o9"]);
""")

    MODEL_PAGES = r"""
const D="d".repeat(64),KEY="MEMORY_JUDGE_CODEX_MODEL",id=KEY+"-"+D;
const plain=value=>JSON.parse(JSON.stringify(value));
const settings={choices:[{key:KEY,options:["default"],pattern:"[a-z]+",value:"default",environment:null}],
 projects:{[D]:{values:{[KEY]:"old"},problem:null}},standard_commands:[],state:"/state",version:null,commit:null};
context.server=settings;context.writes=[];
vm.runInContext(`document.documentElement={dataset:{}};document.getElementById=()=>null;globalPage=()=>true;
state.projects=[{digest:"${"d".repeat(64)}",name:"Demo",available:true}];
act=async(_,work)=>{state.actions+=1;try{return await work();}catch(error){return undefined;}finally{state.actions-=1;}};
api=(path,options)=>options?new Promise((resolve,reject)=>writes.push({body:options.body,resolve,reject})):Promise.resolve(server);`,context);
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const open=()=>{context.dropModelDrafts();return context.projectChoices(context.server,D);};
const find=(page,id)=>nodes(page).find(n=>n.attrs?.id===id);
const view=page=>[find(page,id+"-save").textContent,find(page,id).readOnly,find(page,id).value];
const submit=(page,name)=>{
  const input=find(page,id);input.value=name;input.attrs.oninput();
  return nodes(page).find(n=>n.tag==="form").attrs.onsubmit({preventDefault(){}});
};
const store=name=>{context.server={...settings,projects:{[D]:{values:name?{[KEY]:name}:{},problem:null}}};};
"""

    def test_a_model_name_survives_a_page_that_the_user_opens_again(self) -> None:
        self.run_frontend(
            self.MODEL_PAGES
            + r"""
const refused=submit(open(),"bad");
const again=open();
assert.deepEqual(view(again),["Checking…",true,"bad"]);
context.writes.shift().reject(new Error("Refused."));
await refused;
assert.deepEqual(view(again),["Save",false,"bad"]);
// The next page drops the name that the user did not save.
assert.deepEqual(view(open()),["Save",false,"old"]);
const accepted=submit(open(),"new");
const last=open();
store("new");
context.writes.shift().resolve(context.server);
await accepted;
assert.deepEqual(view(last),["Save",false,"new"]);
// A live render that does not paint leaves the hook of the shown page.
const hooks=context.pageHooks();
const checked=submit(last,"bad");
context.projectChoices(context.server,D);
context.restorePageHooks(hooks);
context.writes.shift().reject(new Error("Refused."));
await checked;
assert.deepEqual(view(last),["Save",false,"bad"]);
"""
        )

    def test_a_model_field_stays_locked_during_each_save(self) -> None:
        self.run_frontend(
            self.MODEL_PAGES
            + r"""
const page=open();
const saved=submit(page,"default");
await settle();
// No agent checks this name, so the button keeps its text.
assert.deepEqual(view(page),["Save",true,"default"]);
assert.equal(find(page,id+"-save").disabled,true);
store("default");
context.writes.shift().resolve(context.server);
await saved;
assert.deepEqual(view(page),["Save",false,"default"]);
"""
        )

    def test_a_reset_waits_for_the_model_check_of_the_project(self) -> None:
        self.run_frontend(
            self.MODEL_PAGES
            + r"""
const checked=submit(open(),"new");
const all=await context.workspaceSettingsView();
const resets=()=>["reset-"+KEY,`reset-${KEY}-${D}`].map(name=>Boolean(find(all,name).attrs.disabled));
assert.deepEqual(resets(),[true,true]);
store("new");
context.writes.shift().resolve(context.server);
await checked;
assert.deepEqual(resets(),[false,false]);
assert.match(text(all),/Demo\s+Codex model\s+new/);
"""
        )

    def test_a_saved_choice_loads_the_name_of_the_review_agent(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`globalThis.said=[];globalThis.fail=false;
say=(message,bad)=>said.push([message,Boolean(bad)]);api=async()=>({});
projectApi=async path=>{if(fail){throw new Error("Down.");}return {agent:"Claude"};};
state.view="settings";state.digest="d";state.judge="Codex";`,context);
context.globalPage=()=>false;
await context.saveChoice("MEMORY_JUDGE_PROVIDER","claude",["d"]);
assert.equal(vm.runInContext("state.judge",context),"Claude");
const texts=()=>context.catalogChangeRows().map(row=>text(row)).join(" ");
assert.match(texts(),/Claude suggests a domain for each module/);
// A late name of an earlier save does not replace the name of the last save.
context.late=[];
vm.runInContext('globalThis.plainJudge=projectApi;projectApi=()=>new Promise(resolve=>late.push(resolve));',context);
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const one=context.saveChoice("A","x",["d"]),two=context.saveChoice("B","y",["d"]);
await settle();
assert.equal(context.late.length,1);
context.late.shift()({agent:"Codex"});
await one;await settle();
context.late.shift()({agent:"Claude"});
await two;
assert.equal(vm.runInContext("state.judge",context),"Claude");
vm.runInContext('projectApi=plainJudge',context);
// The choice is saved also when the name does not load.
context.fail=true;
await context.saveChoice("MEMORY_JUDGE_EFFORT","low",["d"]);
assert.deepEqual(JSON.parse(JSON.stringify(context.said.at(-1))),["Saved. Down.",true]);
assert.match(texts(),/The review agent suggests a domain for each module/);
assert.doesNotMatch(texts(),/null/);
""")

    def test_choices_save_in_the_order_of_the_clicks(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`globalThis.started=[];
api=(path,options)=>new Promise((resolve,reject)=>started.push({key:options.body.key,resolve,reject}));`,context);
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const first=context.saveChoice("A","on",null),second=context.saveChoice("B","on",null);
await settle();
assert.deepEqual(Array.from(context.started,save=>save.key),["A"]);
context.started[0].reject(new Error("Locked."));
await assert.rejects(first,/Locked/);
await settle();
// A failed save does not stop the next one.
assert.deepEqual(Array.from(context.started,save=>save.key),["A","B"]);
context.started[1].resolve("saved");
assert.equal(await second,"saved");
""")

    def test_settings_show_one_section_at_a_time(self) -> None:
        self.run_frontend(r"""
const D="d".repeat(64);
const settings={choices:[{key:"MEMORY_AUTO_APPROVE",options:["on","off"],value:"on",environment:null}],
 projects:{},problem:null,standard_commands:[],state:"/state",version:null,commit:null};
context.settings=settings;
vm.runInContext(`document.documentElement={dataset:{}};act=(_,work)=>work();history.pushState=(state,title,hash)=>{location.hash=hash;};
state.projects=[{digest:"${D}",name:"Demo",available:true}];api=async()=>settings;location.hash="#/settings";`,context);
const tab=(page,name)=>nodes(page).find(n=>n.attrs?.id==="settings-tab-"+name);
const shown=page=>page.children.filter(n=>n.tag==="section"&&!n.hidden).map(n=>n.attrs["aria-labelledby"].replace("settings-tab-",""));
let page=await context.workspaceSettingsView();
assert.deepEqual(shown(page),["appearance"]);
assert.equal(tab(page,"appearance").attrs["aria-pressed"],"true");
// No project has its own value, so that section has no tab.
assert.equal(tab(page,"projects").hidden,true);
tab(page,"help").attrs.onclick();
assert.deepEqual(shown(page),["help"]);
assert.equal(vm.runInContext("location.hash",context),"#/settings/help");
// The address names the section. An unknown name opens the first one.
vm.runInContext('location.hash="#/settings/nope"',context);
assert.deepEqual(shown(await context.workspaceSettingsView()),["appearance"]);
settings.projects={[D]:{values:{MEMORY_AUTO_APPROVE:"off"},problem:null}};
vm.runInContext('location.hash="#/settings/projects"',context);
page=await context.workspaceSettingsView();
assert.deepEqual(shown(page),["projects"]);
assert.match(text(tab(page,"projects")),/Project values\s+1/);
// The last own value goes: the section and its tab go with it.
settings.projects={};
await nodes(page).find(n=>n.attrs?.id===`reset-MEMORY_AUTO_APPROVE-${D}`).attrs.onclick({currentTarget:{}});
assert.deepEqual(shown(page),["appearance"]);
assert.equal(tab(page,"projects").hidden,true);
""")

    def test_settings_hold_the_theme_and_the_startup_page(self) -> None:
        self.run_frontend(r"""
const settings={choices:[],projects:{},problem:null,standard_commands:[],state:"/state",version:null,commit:null};
context.settings=settings;
vm.runInContext(`globalThis.calls=[];document.documentElement={dataset:{theme:"dark"}};document.querySelector=()=>null;
api=async(path,options)=>{if(options)calls.push([path,options.body]);return settings;};`,context);
const page=await context.workspaceSettingsView();
// No project has its own value, so the page leaves out that part.
assert.equal(nodes(page).find(n=>n.tag==="section"&&/own values/.test(text(n))&&n!==page).hidden,true);
const themes=nodes(page).filter(n=>n.attrs?.name==="theme");
assert.deepEqual(themes.map(n=>[n.attrs.value,n.attrs.checked]),[["auto",false],["light",false],["dark",true]]);
themes[0].attrs.onchange({target:themes[0]});
nodes(page).find(n=>n.attrs?.id==="startup-resume").attrs.onchange({target:{value:"resume"}});
await vm.runInContext("workspaceWrites",context);
assert.equal(vm.runInContext("document.documentElement.dataset.theme",context),undefined);
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),
 [["workspace",{theme:"auto"}],["workspace",{startup:"resume"}]]);
// The search command and the saved workspace change the theme from outside the page.
context.radios=Object.fromEntries(themes.map(n=>["#"+n.attrs.id,n]));
vm.runInContext('document.querySelector=id=>radios[id];applyTheme("light",false)',context);
assert.equal(themes[1].checked,true);
assert.equal(context.calls.length,2);
""")

    def test_project_settings_run_the_diagnostics_in_status(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`globalThis.calls=[];act=(_,work)=>work();
projectApi=async(path,options,digest)=>{calls.push([path,digest]);return {agents:{codex:"Configured"},integrity:[],problems:["Worker offline."]};};`,context);
const status=context.projectStatus({digest:"d",linked_sessions:false},
 {agents:{codex:"Setup required"},budget:2048,threshold:0.35},{catalog:"/repo/domains.json",domains:[{id:"r"}]});
assert.match(text(status),/No agent has a current setup[\s\S]*Codex\s+Missing or out of date\s+memc install --agent codex[\s\S]*1 domain[\s\S]*2048 bytes/);
context.navigator={clipboard:{writeText:async value=>{context.copied=value;}}};
await nodes(status).find(n=>n.tag==="button"&&text(n).trim()==="Copy Codex command").attrs.onclick({});
assert.equal(context.copied,"memc install --agent codex");
await nodes(status).find(n=>n.tag==="button"&&text(n).trim()==="Run diagnostics").attrs.onclick({});
assert.doesNotMatch(text(status),/out of date|No agent/);
assert.match(text(status),/Codex\s+Configured[\s\S]*SQLite quick check\s+Passed[\s\S]*Worker offline/);
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),[["diagnostics","d"]]);
// The report holds the page, so a live repaint does not erase it.
const [held]=vm.runInContext("[...state.touched]",context);
assert.match(text(held),/SQLite quick check/);
""")

    def test_project_settings_show_one_section_at_a_time(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`state.digest="d";state.projects=[{digest:"d",root:"/repo",available:true}];
loadCatalog=async()=>({catalog:"/repo/domains.json",domains:[]});
api=async()=>({choices:[],projects:{},problem:null});
projectApi=async()=>({agents,budget:2048,threshold:0.35});`,context);
const page=async agents=>{context.agents=agents;return context.settingsView();};
// One section shows at a time. Status opens when the setup needs work, Automation otherwise.
const shown=async agents=>(await page(agents)).children.filter(n=>n.tag==="section"&&!n.hidden).map(n=>n.attrs["aria-labelledby"].replace("settings-tab-",""));
assert.deepEqual(await shown({codex:"Setup required"}),["status"]);
assert.deepEqual(await shown({codex:"Configured"}),["automation"]);
// The address names the section. A tab changes it without a new page.
vm.runInContext('location.hash="#/"+"d".repeat(64)+"/settings/view";history.pushState=(state,title,hash)=>{location.hash=hash;};',context);
assert.deepEqual(await shown({codex:"Setup required"}),["view"]);
const open=await page({codex:"Configured"});
nodes(open).find(n=>n.attrs?.id==="settings-tab-status").attrs.onclick();
assert.deepEqual(open.children.filter(n=>n.tag==="section"&&!n.hidden).map(n=>n.attrs["aria-labelledby"].replace("settings-tab-","")),["status"]);
assert.equal(vm.runInContext("location.hash",context),"#/d/settings/status");
""")

    def test_status_is_first_only_when_the_setup_needs_work(self) -> None:
        self.run_frontend(r"""
vm.runInContext(`state.digest="d";state.projects=[{digest:"d",root:"/repo",available:true}];
loadCatalog=async()=>({catalog:"/repo/domains.json",domains:[]});
api=async()=>({choices:[{key:"MEMORY_PLACE_MODULES",options:["on","off"],value:"on",environment:null}],projects:{},problem:null});
projectApi=async()=>({agents,budget:2048,threshold:0.35});`,context);
const page=async agents=>{context.agents=agents;return context.settingsView();};
const headings=async agents=>nodes(await page(agents)).filter(n=>n.attrs?.id?.startsWith("settings-tab-")).map(n=>text(n).trim());
const last=["Automation","View","Status"],first=["Status","Automation","View"];
assert.deepEqual(await headings({claude:"Setup required",codex:"Setup required"}),first);
assert.deepEqual(await headings({claude:"Configured",codex:"Check failed"}),first);
assert.deepEqual(await headings({claude:"Configured",codex:"Setup required"}),last);
assert.match(text(await page({codex:"Check failed"})),/could not check an agent[\s\S]*memc doctor/);
// Tasks opens Current without a saved choice, and also for a value of an earlier version.
for (const [saved,shown] of [[undefined,"all"],["needs","all"],["dismissed","dismissed"]]) {
  vm.runInContext(`state.preferences={taskFilter:${JSON.stringify(saved)}};`,context);
  const views=nodes(await page({codex:"Configured"})).filter(n=>n.attrs?.name==="task-view"&&n.checked);
  assert.deepEqual(views.map(n=>n.value),[shown]);
}
const link=nodes(await page({codex:"Configured"})).find(n=>n.tag==="a"&&text(n).trim()==="Open Modules");
assert.equal(link.attrs.href,"#/d/aliases?tab=modules");
// The page of all projects has no project to link to.
vm.runInContext("document.documentElement={dataset:{}};api=async()=>({choices:[{key:'MEMORY_PLACE_MODULES',options:['on','off'],value:'on',environment:null}],projects:{},problem:null,standard_commands:[],state:'/state'});",context);
const all=await context.workspaceSettingsView();
assert.match(text(all),/under Domains, Modules/);
assert.doesNotMatch(text(all),/Open Modules/);
""")


if __name__ == "__main__":
    unittest.main()
