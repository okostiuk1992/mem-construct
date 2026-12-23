"""Change the settings of all projects and of one project."""

import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_ui_records_history
from test_ui import ServerFixture


from mem_construct.shared.files import atomic
from mem_construct.workspace.infrastructure.settings import (
    CHOICES,
    SETTINGS_FILE,
    apply_settings,
    automatic_approval_setting,
    current_choice,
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

    def test_a_wrong_change_writes_nothing(self):
        for key, value, projects in (
            ("MEMORY_CATALOG", "x", None),
            (AUTO, "maybe", None),
            (AUTO, "off", ["0" * 64]),
            (AUTO, "off", [self.digest, "../x"]),
            (AUTO, "off", self.digest),
            (AUTO, True, None),
        ):
            self.assertEqual(self.save(key, value, projects).status, 400, value)
        self.assertFalse((self.server.state / SETTINGS_FILE).exists())
        self.assertFalse((self.s.folder / SETTINGS_FILE).exists())

    def test_a_default_file_holds_only_choices(self):
        data = {"MEMORY_CATALOG": "x"}
        atomic(self.server.state / SETTINGS_FILE, settings_text("custom", data))
        with self.assertRaisesRegex(ValueError, "MEMORY_CATALOG"):
            self.applied()

    def test_a_project_file_with_an_error_shows_its_problem(self):
        (self.s.folder / SETTINGS_FILE).write_text(json.dumps({"version": 2}))
        reply = self.request("GET", "api/settings").json()
        self.assertIn("version 1", reply["projects"][self.digest]["problem"])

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

    def test_an_unsupported_project_value_shows_as_a_problem(self):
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
        command = [sys.executable, "-m", "mem_construct.cli", "--project"]
        run = subprocess.run(
            [*command, str(self.s.root), "doctor"],
            env=os.environ | {"MEMORY_STATE": str(self.server.state)},
            capture_output=True,
            text=True,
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
projectApi=async(path,options)=>{calls.push([path,options.body]);return {};};`,context);
const tab=placed=>({childNodes:context.modulesTab({...NO_MAINTENANCE,placed},{domains:[{id:"r",name:"Rates"}]},"d")});
assert.equal(tab([]).childNodes.length,1);
const [,section]=tab([{path:"src/ledger.py",name:"ledger",domain:"r",reason:"It holds rates."}]).childNodes;
assert.match(text(section),/src\/ledger\.py[\s\S]*in Rates[\s\S]*It holds rates/);
await nodes(section).find(n=>n.tag==="button").attrs.onclick({});
assert.deepEqual(JSON.parse(JSON.stringify(context.calls)),[["catalog/modules/undo",{module:"src/ledger.py"}]]);
""")

    def test_the_page_changes_a_default_and_resets_a_project(self) -> None:
        self.run_frontend(r"""
const D="d".repeat(64);
const settings={choices:[{key:"MEMORY_AUTO_APPROVE",options:["on","off"],value:"on",environment:null},
 {key:"MEMORY_JUDGE_PROVIDER",options:["codex","claude"],value:"codex",environment:"claude"}],
 projects:{[D]:{values:{MEMORY_AUTO_APPROVE:"off"},problem:null}},problem:"Bad file.",standard_commands:["pytest"],state:"/state"};
context.settings=settings;context.D=D;
vm.runInContext(`globalThis.calls=[];act=(_,work)=>work();
state.projects=[{digest:D,name:"Demo",available:true}];
api=async(path,options)=>{if(options)calls.push(options.body);return settings;};`,context);
const plain=value=>JSON.parse(JSON.stringify(value));
const page=await context.workspaceSettingsView();
assert.match(text(page),/1 project has its own value/);
assert.match(text(page),/Demo/);
assert.match(text(page),/Bad file\.\s+Correct or delete/);
assert.match(text(page),/sets MEMORY_JUDGE_PROVIDER to claude/);
const select=nodes(page).find(n=>n.tag==="select");
select.value="off";
await select.attrs.onchange({target:select});
assert.deepEqual(plain(context.calls.pop()),{key:"MEMORY_AUTO_APPROVE",value:"off",projects:null});
await nodes(page).find(n=>n.tag==="button"&&text(n).trim()==="Use default").attrs.onclick({});
assert.deepEqual(plain(context.calls.pop()),{key:"MEMORY_AUTO_APPROVE",value:null,projects:[D]});

const own=context.projectChoices(settings,D);
const choice=nodes(own).find(n=>n.tag==="select");
assert.equal(choice.value,"off");
choice.value="";
await choice.attrs.onchange({target:choice});
assert.deepEqual(plain(context.calls.pop()),{key:"MEMORY_AUTO_APPROVE",value:null,projects:[D]});
""")


if __name__ == "__main__":
    unittest.main()
