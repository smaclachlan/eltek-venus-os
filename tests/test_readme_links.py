"""Every relative link in README.md must point at a file that exists."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_readme_relative_links_exist():
    text = (ROOT / "README.md").read_text()
    targets = re.findall(r"\]\(([^)\s]+)\)", text)
    missing = []
    for t in targets:
        if re.match(r"^[a-z]+:", t) or t.startswith("#"):
            continue
        if not (ROOT / t.split("#")[0]).exists():
            missing.append(t)
    assert not missing, missing
