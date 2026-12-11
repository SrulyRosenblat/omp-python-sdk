"""The `omp` command line (omp/__main__.py)."""

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest

import omp
from omp.__main__ import main

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def no_token_in_env(monkeypatch):
    monkeypatch.delenv("OMP_TOKEN", raising=False)


def run(capsys, *argv):
    """Run the command line in this process: (exit code, stdout, stderr)."""
    try:
        code = main([str(a) for a in argv])
    except SystemExit as e:  # argparse: --help, --version and bad arguments
        code = e.code
    out = capsys.readouterr()
    return code, out.out, out.err


def test_version_matches_the_package_metadata(capsys):
    code, out, _ = run(capsys, "--version")
    assert code == 0 and out.strip() == f"omp {omp.__version__}"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^version = "(.+)"$', pyproject, re.M).group(1) == omp.__version__


def test_python_dash_m_omp():
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    done = subprocess.run(
        [sys.executable, "-m", "omp", "--version"], env=env, capture_output=True, text=True
    )
    assert done.returncode == 0 and done.stdout.strip() == f"omp {omp.__version__}"


def test_help_lists_every_command(capsys):
    code, out, _ = run(capsys, "--help")
    assert code == 0
    for command in ("check", "remember", "recall", "list", "export", "import", "serve", "sync"):
        assert re.search(rf"^\s+{command}\s+\S", out, re.M), command
        sub_code, sub_out, _ = run(capsys, command, "--help")
        assert sub_code == 0 and f"usage: omp {command}" in sub_out
    assert "mcp" in out and "examples:" in out


def test_no_command_prints_help_and_exits_2(capsys):
    code, out, err = run(capsys)
    assert code == 2 and out == "" and "usage: omp" in err and "recall" in err


def test_bad_arguments_exit_2(capsys):
    code, _, err = run(capsys, "frobnicate")
    assert code == 2 and "invalid choice" in err
    code, _, err = run(capsys, "recall")
    assert code == 2 and "folder" in err
    code, _, err = run(capsys, "recall", "x", "--limit", "0")
    assert code == 2 and "above 0" in err
    code, _, err = run(capsys, "serve", "x", "--port", "70000")
    assert code == 2 and "0 to 65535" in err
    code, _, err = run(capsys, "mcp", "x", "--port", "http")
    assert code == 2 and "0 to 65535" in err


def test_remember_recall_and_list(capsys, tmp_path):
    folder = tmp_path / "memory"
    code, out, _ = run(
        capsys, "remember", folder, "User prefers concise answers.",
        "--tag", "preference", "--tag", "style", "--by", "user:jordan",
    )  # fmt: skip
    assert code == 0
    identifier = out.strip()
    m = omp.open(folder).get(identifier)
    assert m.body == "User prefers concise answers." and m.tags == ["preference", "style"]
    assert m.provenance[0]["id"] == "user:jordan"
    run(capsys, "remember", folder, "Status updates are due on Fridays.", "--title", "Status")

    code, out, _ = run(capsys, "recall", folder, "concise", "answers")
    assert code == 0 and out.splitlines() == [f"{identifier}  User prefers concise answers."]
    code, out, err = run(capsys, "recall", folder, "nothing-matches-this")
    assert code == 0 and out == "" and "no memories found" in err
    code, out, _ = run(capsys, "recall", folder, "--limit", "1")
    assert code == 0 and len(out.splitlines()) == 1

    code, out, _ = run(capsys, "list", folder)
    assert code == 0 and len(out.splitlines()) == 2 and "  Status" in out
    code, out, _ = run(capsys, "list", folder, "--json")
    listed = json.loads(out)
    assert sorted(x["body"] for x in listed) == [
        "Status updates are due on Fridays.",
        "User prefers concise answers.",
    ]
    assert "checksum" not in listed[0]  # the runtime form
    code, out, _ = run(capsys, "recall", folder, "status", "--json")
    assert [x["title"] for x in json.loads(out)] == ["Status"]


def test_remember_reads_stdin(capsys, tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO("From a pipe.\n"))
    code, out, _ = run(capsys, "remember", tmp_path, "-")
    assert code == 0 and omp.open(tmp_path).get(out.strip()).body == "From a pipe.\n"
    code, _, err = run(capsys, "remember", tmp_path, "   ")
    assert code == 1 and "empty" in err


def test_a_missing_folder_is_an_error_not_a_new_folder(capsys, tmp_path):
    for command in (["recall", tmp_path / "typo"], ["list", tmp_path / "typo"],
                    ["export", tmp_path / "typo", tmp_path / "out.json"]):  # fmt: skip
        code, out, err = run(capsys, *command)
        assert code == 1 and out == "" and "omp: error: no such memory folder" in err
    assert not (tmp_path / "typo").exists() and not (tmp_path / "out.json").exists()
    a_file = tmp_path / "file.md"
    a_file.write_text("x")
    code, _, err = run(capsys, "remember", a_file, "y")
    assert code == 1 and "is a file, not a memory folder" in err


def test_export_and_import(capsys, tmp_path):
    a, b, file = tmp_path / "a", tmp_path / "b", tmp_path / "backup.omp.json"
    store = omp.open(a)
    one = store.remember("one")
    store.remember("two")
    code, out, err = run(capsys, "export", a, file)
    assert code == 0 and "wrote 2 memories" in err
    assert len(json.loads(file.read_text())["memories"]) == 2

    code, out, err = run(capsys, "import", b, file, "--dry-run")
    assert code == 0 and out.count("accepted") == 2 and "dry run" in err
    assert omp.open(b).recall() == []
    code, out, err = run(capsys, "import", b, file)
    assert code == 0 and f"accepted  {one.identifier}" in out and "2 accepted" in err
    assert sorted(m.body for m in omp.open(b).recall()) == ["one", "two"]
    code, out, err = run(capsys, "import", b, file)
    assert code == 0 and "2 unchanged" in err


def test_import_errors(capsys, tmp_path):
    code, _, err = run(capsys, "import", tmp_path / "m", tmp_path / "missing.json")
    assert code == 1 and "no such export file" in err
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    code, _, err = run(capsys, "import", tmp_path / "m", bad)
    assert code == 1 and "bad.json is not an export file" in err
    bad.write_text('{"a": 1}')
    code, _, err = run(capsys, "import", tmp_path / "m", bad)
    assert code == 1 and "no list of memories" in err
    assert not (tmp_path / "m").exists()


def test_check(capsys, tmp_path):
    good = tmp_path / "good.md"
    good.write_text(omp.Memory("Fine.", title="Fine").to_markdown())
    bare = tmp_path / "bare.md"
    bare.write_text("Just a note.\n")
    as_json = tmp_path / "good.json"
    as_json.write_text(json.dumps(omp.Memory("Fine.").to_dict()))
    store = omp.MemoryStore()
    store.remember("kept")
    store.forget(store.remember("gone").identifier)
    export = tmp_path / "export.json"
    store.export_to(export)
    code, out, _ = run(capsys, "check", good, bare, as_json, export)
    assert code == 0 and out.count(": ok") == 4

    wrong = tmp_path / "wrong.md"
    wrong.write_text("---\nidentifier: a\nmedia_type: nope\ncreated_at: yesterday\n---\nx\n")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    bad_export = tmp_path / "bad-export.json"
    bad_export.write_text(json.dumps({"memories": [{"identifier": "x", "body": 3}]}))
    code, out, _ = run(capsys, "check", good, wrong, broken, tmp_path / "missing.md", bad_export)
    assert code == 1
    assert f"{good}: ok" in out
    assert f"{wrong}: 'media_type' is not a MIME type" in out
    assert f"{wrong}: 'created_at' is not an ISO 8601 timestamp" in out
    assert f"{broken}: cannot be read" in out
    assert f"{tmp_path / 'missing.md'}: No such file" in out
    assert f"{bad_export}: memories[0]: 'body' must be a string" in out


def test_sync_with_a_served_store(capsys, tmp_path):
    served = omp.MemoryStore()
    served.remember("from the server")
    local = tmp_path / "local"
    omp.open(local).remember("from the laptop")
    with omp.serve(served, auth={"secret": ["omp:read", "omp:write"]}) as server:
        code, _, err = run(capsys, "sync", local, server.url)
        assert code == 1 and "omp: error:" in err and "401" in err

        code, out, err = run(capsys, "sync", local, server.url, "--token", "secret", "--dry-run")
        assert code == 0 and "dry run" in err
        assert len(served.recall()) == 1 and len(omp.open(local).recall()) == 1

        code, out, err = run(capsys, "sync", local, server.url, "--token", "secret")
        assert code == 0
        assert re.search(r"^pulled  accepted  \S+$", out, re.M)
        assert re.search(r"^pushed  accepted  \S+$", out, re.M)
        assert "pulled: 1 accepted; pushed: 1 accepted" in err
        assert len(served.recall()) == 2 and len(omp.open(local).recall()) == 2


def test_sync_reads_the_token_from_the_environment(capsys, tmp_path, monkeypatch):
    served = omp.MemoryStore()
    served.remember("from the server")
    with omp.serve(served, auth={"secret": ["omp:read", "omp:write"]}) as server:
        monkeypatch.setenv("OMP_TOKEN", "secret")
        code, _, _ = run(capsys, "sync", tmp_path / "local", server.url)
    assert code == 0 and len(omp.open(tmp_path / "local").recall()) == 1


def test_sync_errors(capsys, tmp_path):
    code, _, err = run(capsys, "sync", tmp_path, "ftp://example.com")
    assert code == 1 and "not an http(s) URL" in err
    code, _, err = run(capsys, "sync", tmp_path, "http://example.com", "--token", "t")
    assert code == 1 and "refusing to send a token" in err


def test_serve_refuses_a_public_address_without_a_token(capsys, tmp_path):
    code, _, err = run(capsys, "serve", tmp_path / "m", "--host", "0.0.0.0")
    assert code == 1 and "needs a token" in err and "OMP_TOKEN" in err
    assert not (tmp_path / "m").exists()


def test_serve_reports_a_port_in_use(capsys, tmp_path):
    with omp.serve(omp.MemoryStore()) as taken:
        code, _, err = run(capsys, "serve", tmp_path, "--port", taken.port)
        assert code == 1 and "cannot listen on" in err
        code, _, err = run(capsys, "mcp", tmp_path, "--port", taken.port)
        assert code == 1 and "cannot listen on" in err


@pytest.mark.skipif(sys.platform == "win32", reason="stops the server with SIGINT")
def test_serve_until_interrupted(tmp_path):
    folder = tmp_path / "memory"
    omp.open(folder).remember("served from a folder")
    env = dict(os.environ, PYTHONPATH=str(ROOT), OMP_TOKEN="secret")
    child = subprocess.Popen(
        [sys.executable, "-m", "omp", "serve", str(folder), "--port", "0"],
        env=env,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = child.stderr.readline()
        url = re.search(r"at (http://\S+)", line).group(1)
        assert "token required" in line
        remote = omp.connect(url, token="secret")
        assert [m.body for m in remote.recall()] == ["served from a folder"]
        with pytest.raises(omp.RemoteError):
            omp.connect(url).recall()
        child.send_signal(signal.SIGINT)
        assert child.wait(timeout=10) == 0
    finally:
        if child.poll() is None:
            child.kill()
        child.stderr.close()
