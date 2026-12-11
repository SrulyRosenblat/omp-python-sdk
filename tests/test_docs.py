"""The Python in the docs and in the agent skill runs, and the relative links resolve.

Every ```python block of a page is run, in order, as one script in a fresh empty folder,
so a later block can use what an earlier one made. A block with `<!-- no-run -->` on the
line before its fence is left out.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "omp-python-sdk" / "SKILL.md"
DOCS = sorted((ROOT / "docs").glob("*.md"))
PAGES = [*DOCS, SKILL]
LINKED = [ROOT / "README.md", *PAGES]
NO_RUN = "<!-- no-run -->"
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def _name(path):
    return path.relative_to(ROOT).as_posix()


def _blocks(path):
    """Every fenced block of a page: (language, first line number, code, marked no-run)."""
    out, block, before = [], None, ""
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if block is None:
            if line.startswith("```"):
                block = (line[3:].strip(), number, [], before == NO_RUN)
            elif line.strip():
                before = line.strip()
        elif line.startswith("```"):
            out.append((block[0], block[1], "\n".join(block[2]) + "\n", block[3]))
            block, before = None, ""
        else:
            block[2].append(line)
    assert block is None, f"{_name(path)}: the code fence opened on line {block[1]} never closes"
    return out


def _script(path):
    """The runnable Python of a page as one script, or None when it has none."""
    parts = [
        f"# {_name(path)}, the block on line {line}\n{code}"
        for language, line, code, skip in _blocks(path)
        if language == "python" and not skip
    ]
    return "\n".join(parts) if parts else None


def _prose(path):
    """A page without its code blocks, where a bracket is not a link."""
    out, fenced = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced:
            out.append(re.sub(r"`[^`]*`", "", line))
    return "\n".join(out)


def test_the_pages_exist():
    assert SKILL.is_file()
    assert (ROOT / "docs" / "README.md").is_file()
    assert len(DOCS) >= 9
    assert sum(1 for page in PAGES if _script(page)) >= 6


@pytest.mark.parametrize("page", [p for p in PAGES if _script(p)], ids=_name)
def test_python_blocks_run(page, tmp_path):
    script = tmp_path / "page.py"
    script.write_text(_script(page), encoding="utf-8")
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
    assert "Traceback" not in done.stderr


@pytest.mark.parametrize("page", LINKED, ids=_name)
def test_relative_links_resolve(page):
    missing = []
    for target in LINK.findall(_prose(page)):
        if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            continue  # another site, or a heading of this page
        file = target.split("#", 1)[0]
        if not (page.parent / file).exists():
            missing.append(target)
    assert not missing, f"{_name(page)} links to files that do not exist: {missing}"


def test_no_run_is_rare():
    marked = [
        f"{_name(page)}:{line}"
        for page in PAGES
        for language, line, _, skip in _blocks(page)
        if language == "python" and skip
    ]
    assert len(marked) <= 3, f"too many blocks are marked {NO_RUN}: {marked}"
