"""Guard against importing stdlib modules that Venus OS's trimmed Python lacks.

Venus OS ships a reduced Python (e.g. no ``statistics``). CI runs full Python, so
a missing module only shows up on the GX as a crash loop. Every stdlib module the
driver, CLI and core import must be in this allowlist, which lists modules
confirmed present on a Cerbo GX (Venus OS 3.86, Python 3.12.16; `statistics` is absent). Add to it only after checking
on a GX: ``python3 -c "import <module>"``.
"""
import ast
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "dbus-eltek-flatpack2"

VENUS_STDLIB = {
    "__future__", "abc", "argparse", "collections", "configparser", "dataclasses",
    "datetime", "errno", "functools", "json", "logging", "math", "os", "re", "signal",
    "socket", "struct", "subprocess", "sys", "tempfile", "threading", "time", "typing",
}


def _stdlib_imports():
    found = {}
    for path in ROOT.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                if top in sys.stdlib_module_names:
                    found.setdefault(top, set()).add(str(path.relative_to(ROOT)))
    return found


@pytest.mark.skipif(not hasattr(sys, "stdlib_module_names"),
                    reason="needs Python 3.10+ (sys.stdlib_module_names); CI also runs 3.12")
def test_only_venus_available_stdlib_modules_are_imported():
    unknown = {m: sorted(f) for m, f in _stdlib_imports().items() if m not in VENUS_STDLIB}
    assert not unknown, f"not confirmed on Venus OS's Python: {unknown}"


def test_median_without_statistics():
    from flatpack2.shelf import _median
    assert _median([3.0]) == 3.0
    assert _median([1.0, 9.0, 2.0]) == 2.0
    assert _median([1.0, 2.0, 3.0, 4.0]) == 2.5
