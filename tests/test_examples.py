"""Every script in examples/ runs to the end on its own, and so does the README quickstart."""

import os
import re
import subprocess
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import omp
import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = sorted((ROOT / "examples").glob("*.py"))


def test_there_are_examples():
    assert len(EXAMPLES) >= 3


@pytest.mark.parametrize("script", EXAMPLES, ids=lambda p: p.name)
def test_example_runs(script, tmp_path):
    # The examples import the `omp` of this checkout, installed or not, and are run from
    # an empty folder so that anything they left behind would show up there.
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH")]))
    env.pop("OMP_TOKEN", None)
    done = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip(), "an example prints what it did"
    assert "Traceback" not in done.stderr
    assert list(tmp_path.iterdir()) == [], "an example cleans up after itself"


def test_readme_quickstart_runs(tmp_path):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Quickstart", 1)[1]
    code = re.search(r"```python\n(.*?)```", section, re.S).group(1)
    script = tmp_path / "quickstart.py"
    script.write_text(code, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT), env.get("PYTHONPATH")]))
    done = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[1:3] == ["User prefers concise answers.", "User prefers short answers."]
    assert lines[3].endswith(" accepted")
    assert (tmp_path / "memory").is_dir() and (tmp_path / "backup.omp.json").is_file()


class FakePineconeDocuments:
    """The calls and response shapes of Pinecone's Documents API that the README adapter uses."""

    def __init__(self):
        self.rows = {}

    def upsert(self, namespace, documents):
        for doc in documents:
            self.rows[(namespace, doc["_id"])] = dict(doc)

    def fetch(self, namespace, ids, include_fields=None):
        found = {i: self.rows[(namespace, i)] for i in ids if (namespace, i) in self.rows}
        return {"documents": found, "namespace": namespace}

    def delete(self, namespace, ids):
        for i in ids:
            self.rows.pop((namespace, i), None)

    def list(self, namespace):
        return [SimpleNamespace(_id=i) for (ns, i) in self.rows if ns == namespace]

    def search(self, namespace, top_k, score_by, include_fields=None):
        words = score_by[0]["query"].lower().split()
        hits = [
            SimpleNamespace(_id=i, _score=1.0, omp=doc["omp"])
            for (ns, i), doc in self.rows.items()
            if ns == namespace and any(w in doc["chunk_text"].lower() for w in words)
        ]
        return SimpleNamespace(matches=hits[:top_k])


def test_readme_pinecone_adapter_works(tmp_path):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Adapt an existing memory store", 1)[1]
    code = re.search(r"```python\n(.*?)```", section, re.S).group(1)
    scope = {}
    exec(compile(code, "README adapter", "exec"), scope)

    index = SimpleNamespace(documents=FakePineconeDocuments())
    store = scope["PineconeStore"](index)
    m = store.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
    store.revise(m, "User prefers short answers.", by="agent:notes")
    assert [found.body for found in store.recall("short")] == ["User prefers short answers."]
    assert store.get(m).version != m.version and len(store) == 1
    assert (
        json.loads(index.documents.rows[("memories", m.key)]["omp"])["identifier"] == m.identifier
    )

    folder = omp.open(tmp_path / "memory")
    folder.import_from(store)
    assert folder.recall("short")[0].identifier == m.identifier

    store.delete(m, by="user:jordan")
    assert store.recall("short") == [] and store.recall("") == []
