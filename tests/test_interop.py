"""The SDK against the Files store prototype of the sync binding (sync-store-files/server.py).

The prototype lives in another repository. Point `OMP_SYNC_STORE_FILES` at its folder;
otherwise it is looked for beside this repository, and the module is skipped when absent.
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import omp


def _locate():
    given = os.environ.get("OMP_SYNC_STORE_FILES")
    sdk = Path(__file__).resolve().parent.parent
    path = Path(given) if given else sdk / "../../../omp-sync-binding/sync-store-files"
    return path.resolve() if (path / "server.py").is_file() else None


PROTOTYPE = _locate()
pytestmark = pytest.mark.skipif(
    PROTOTYPE is None, reason="the sync-store-files prototype was not found (OMP_SYNC_STORE_FILES)"
)

_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Prototype:
    """One running Files store: its URL, its data folder and its local JSON API."""

    def __init__(self, tmp_path):
        self.data = tmp_path / "prototype-data"
        self.log = tmp_path / "prototype.log"
        env = {k: v for k, v in os.environ.items() if not k.startswith("OMP_")}
        env["PYTHONDONTWRITEBYTECODE"] = "1"  # leave the prototype's folder untouched
        for _ in range(5):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                self.port = s.getsockname()[1]
            self.url = f"http://127.0.0.1:{self.port}"
            command = [sys.executable, str(PROTOTYPE / "server.py"), "--port", str(self.port)]
            command += ["--data", str(self.data), "--no-seed"]
            with open(self.log, "ab") as log:
                self.proc = subprocess.Popen(
                    command, cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT
                )
            if self._ready():
                return
            self.stop()
        raise RuntimeError("the prototype did not start:\n" + self.log.read_text())

    def _ready(self):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return False
            try:
                with _direct.open(self.url + "/omp/info", timeout=2):
                    return True
            except OSError:
                time.sleep(0.1)
        return False

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()

    def api(self, method, path, body=None, **query):
        url = self.url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        with _direct.open(request, timeout=30) as response:
            return json.loads(response.read())

    def memory(self, origin, identifier):
        return self.api("GET", "/api/memory", origin=origin, identifier=identifier)

    def create(self, **fields):
        return self.api("POST", "/api/memories", fields)["revision"]

    def act(self, action, rec, **fields):
        body = {"origin": rec["origin"], "identifier": rec["identifier"], **fields}
        return self.api("POST", f"/api/memory/{action}", body)

    def files_text(self):
        return "".join(p.read_text("utf-8") for p in self.data.rglob("*.md"))


@pytest.fixture
def proto(tmp_path):
    p = Prototype(tmp_path)
    try:
        yield p
    finally:
        p.stop()


@pytest.fixture
def remote(proto):
    scopes = ["omp:read", "omp:write", "omp:forget"]
    token = proto.api("POST", "/api/tokens", {"name": "sdk", "scopes": scopes, "trust": "direct"})
    return omp.connect(proto.url, token=token["token"]["token"])


def _served_body(detail):
    for rev in detail["revisions"]:
        if rev["version"] == detail["served"]:
            return rev["record"].get("body")
    return None


def test_sdk_memories_appear_in_the_prototype(proto, remote, tmp_path):
    local = omp.open(tmp_path / "local")
    one = local.remember("Deploy on Tuesdays.", title="Deploys", tags=["process"])
    two = local.remember("Maren prefers short summaries.", path="people/maren.md")
    result = local.sync(remote)
    assert result.pushed.outcomes() == ["accepted", "accepted"]

    for m in (one, two):
        detail = proto.memory(m.origin, m.identifier)
        assert detail["state"] == "live" and detail["served"] == m.version
        assert _served_body(detail) == m.body
    assert (proto.data / "people/maren.md").read_text("utf-8").rstrip().endswith(two.body)

    # its own changes come back from the feed unchanged, and nothing is sent twice
    again = local.sync(remote)
    assert set(again.pulled.outcomes()) <= {"unchanged"} and len(again.pushed) == 0

    edited = local.revise(one.identifier, "Deploy on Wednesdays.")
    deleted = local.delete(two.identifier)
    assert local.sync(remote).pushed.outcomes() == ["accepted", "accepted"]
    assert proto.memory(one.origin, one.identifier)["served"] == edited.version
    detail = proto.memory(two.origin, two.identifier)
    assert detail["state"] == "deleted" and detail["served"] == deleted
    assert not (proto.data / "people/maren.md").exists()


def test_prototype_memories_and_edits_arrive(proto, remote, tmp_path):
    created = proto.create(title="Sensor quirks", body="The tide sensor reads 0 after a cut.\n")
    local = omp.open(tmp_path / "local")
    assert local.sync(remote).pulled.outcomes() == ["accepted"]
    assert local.get(created["identifier"]).body == created["body"]

    edited = proto.act("edit", created, body="Ignore tide readings for a minute after a cut.\n")
    result = local.sync(remote)
    assert result.pulled.outcomes() == ["accepted"] and len(result.pushed) == 0
    m = local.get(created["identifier"])
    assert m.body == "Ignore tide readings for a minute after a cut.\n"
    assert m.origin == created["origin"]
    assert m.version == edited["revision"]["version"]["value"]
    assert local.branches(m.identifier) == []

    # the SDK revises what the prototype wrote, and the prototype takes it as later
    mine = local.revise(m.identifier, "Ignore tide readings for two minutes after a cut.\n")
    assert local.sync(remote).pushed.outcomes() == ["accepted"]
    detail = proto.memory(m.origin, m.identifier)
    assert detail["state"] == "live" and detail["served"] == mine.version


def test_forget_from_the_sdk_erases_content_in_the_prototype(proto, remote, tmp_path):
    local = omp.MemoryStore()
    m = local.remember("The alarm code is 7731.", title="alarm")
    local.sync(remote)
    assert "7731" in proto.files_text()

    local.forget(m.identifier, reason="user_request")
    assert local.sync(remote).pushed.outcomes() == ["accepted"]
    detail = proto.memory(m.origin, m.identifier)
    assert detail["state"] == "forgotten"
    assert "7731" not in json.dumps(detail) and "7731" not in proto.files_text()
    assert "7731" not in json.dumps(remote.pull())

    # an old copy cannot come back
    old = omp.MemoryStore()
    old.import_from({"memories": [m.to_dict()]})
    copy = old.changes()
    answer = remote.push({k: copy[k] for k in ("manifest", "memories", "tombstones")})
    assert [(r["outcome"], r.get("reason")) for r in answer["receipts"]] == [
        ("rejected", "forgotten")
    ]
    # and a sync learns of the forget first, so it never sends the copy at all
    assert old.sync(remote).pushed.outcomes() == []
    assert old.get(m.identifier) is None


def test_forget_in_the_prototype_is_applied_and_acknowledged(proto, remote):
    created = proto.create(title="Old address", body="We lived at 12 Harbour Lane.\n")
    local = omp.MemoryStore()
    local.sync(remote)
    proto.act("forget", created, reason="user_request")
    assert local.sync(remote).pulled.outcomes() == ["accepted"]
    assert local.get(created["identifier"]) is None
    assert "Harbour" not in json.dumps(local.export())
    acks = proto.memory(created["origin"], created["identifier"])["acks"]
    assert [a["by"] for a in acks] == [local.origin]


def test_concurrent_edit_is_a_branch_on_both_sides(proto, remote, tmp_path):
    created = proto.create(title="Deploy day", body="- Deploy on Tuesdays.\n")
    local = omp.open(tmp_path / "local")
    local.sync(remote)
    theirs = proto.act("edit", created, body="- Deploy on Fridays.\n")
    theirs = theirs["revision"]["version"]["value"]
    mine = local.revise(created["identifier"], "- Deploy on Mondays.\n").version

    result = local.sync(remote)
    assert result.pulled.outcomes() == ["branched"]
    assert result.pushed.outcomes() == ["branched"]
    assert [b.version for b in local.branches(created["identifier"])] == [theirs]
    assert local.get(created["identifier"]).body == "- Deploy on Mondays.\n"
    detail = proto.memory(created["origin"], created["identifier"])
    assert detail["state"] == "branched"
    assert {c["version"] for c in detail["current"]} == {mine, theirs}

    # one revise resolves it on both sides
    resolved = local.revise(created["identifier"], "- Deploy on Mondays and Fridays.\n").version
    assert local.sync(remote).pushed.outcomes() == ["accepted"]
    detail = proto.memory(created["origin"], created["identifier"])
    assert detail["state"] == "live" and [c["version"] for c in detail["current"]] == [resolved]
    assert local.branches(created["identifier"]) == []
