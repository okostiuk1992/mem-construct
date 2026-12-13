import json
import socket

from test_store import ProjectFixture
from mem_construct.ui.interface.agent_sessions import Companion
from mem_construct.workspace.infrastructure.project import store_folder


class CompanionTests(ProjectFixture):
    def setUp(self) -> None:
        super().setUp()
        self.s.record_host_turn("old", "sid", "turn", None, agent="codex")
        folder = store_folder(self.root)
        self.link = Companion(folder.parent)
        self.digest = folder.name
        self.row = {"project": self.digest, "key": "codex:sid"}
        self.request = {"version": 1, "sessions": [self.row]}

    def test_isolation(self) -> None:
        self.link.exchange(
            {
                "version": 1,
                "sessions": [
                    dict(self.row, key="claude:sid"),
                    dict(self.row, project="0" * 64),
                ],
            }
        )
        self.assertFalse(self.link.project(self.digest)["tasks"])
        with self.assertRaises(ValueError):
            self.link.exchange(
                {"version": 1, "sessions": [dict(self.row, project="../")]}
            )

    def test_socket(self) -> None:
        directory = self.base / "links"
        with self.link.running(directory), socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(str(next(directory.glob("*.sock"))))
            client.sendall(json.dumps(self.request).encode() + b"\n")
            with client.makefile("rb") as stream:
                project = json.loads(stream.readline())["projects"][self.digest]
            self.assertEqual(project["tasks"], {"codex:sid": ["old"]})
        self.assertFalse(list(directory.iterdir()))
