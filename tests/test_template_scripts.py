"""Every inline script in the templates must parse as JavaScript.

One unescaped apostrophe ("Our portfolio's day") closed a single-quoted string early in _tour.html, so the script
that defines window.alTour never ran and the Guide button did nothing on every dashboard page. Nothing in Python
could see it, and the page looked fine. node --check is the cheapest way to catch the whole class; the test skips
when node is not installed.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parents[1] / "anchorline" / "templates"
SCRIPT = re.compile(r"<script[^>]*>(.*?)</script>", re.S)


def _scripts(path: Path) -> list[str]:
    return SCRIPT.findall(path.read_text())


def _plain(path: Path) -> bool:
    """Templates whose scripts carry no Jinja placeholders: their script text is the script the browser gets."""
    return not any("{{" in s or "{%" in s for s in _scripts(path))


PLAIN = sorted(p for p in TEMPLATES.glob("*.html") if _scripts(p) and _plain(p))


@pytest.mark.parametrize("path", PLAIN, ids=lambda p: p.name)
def test_inline_scripts_parse(path: Path, tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    for i, body in enumerate(_scripts(path)):
        f = tmp_path / f"{path.stem}-{i}.js"
        f.write_text(body)
        r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, f"{path.name} script {i} does not parse:\n{r.stderr}"


def test_the_tour_is_covered():
    """The guide button's script is the one that broke: it must be among the checked templates."""
    assert any(p.name == "_tour.html" for p in PLAIN)
