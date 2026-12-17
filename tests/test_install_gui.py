"""install-gui.sh / uninstall-gui.sh under ROOT=tmp_path, with a stub plugin compiler."""
import os
import shutil
import subprocess

import pytest

SRC = os.path.join(os.path.dirname(__file__), os.pardir, "gui-v2-plugin")
JSON = "EltekVenus.Flatpack2.json"
QML = ("PageFlatpack2Overview.qml", "PageFlatpack2Units.qml", "PageFlatpack2Unit.qml")

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh")

STUB_COMPILER = """\
import sys
args = sys.argv[1:]
opt = lambda n: args[args.index(n) + 1]  # noqa: E731
open(opt("--appid") + "." + opt("--pluginname") + ".json", "w").write("built:" + " ".join(args))
"""


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    plug = tmp_path / "plugin"
    shutil.copytree(os.path.join(SRC, "qml"), plug / "qml")
    for name in ("install-gui.sh", "uninstall-gui.sh", "build-plugin.sh"):
        shutil.copy(os.path.join(SRC, name), plug / name)
    (plug / "gui-v2").mkdir()
    (plug / "gui-v2" / JSON).write_text("prebuilt")
    (plug / "EltekVenus.gxa").write_text("gxa")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    compiler = tmp_path / "compiler.py"
    compiler.write_text(STUB_COMPILER)
    e = {k: v for k, v in os.environ.items() if k not in ("FORCE_BUILD", "COMPILER", "OUT_DIR")}
    e["ROOT"] = str(root)
    e["PATH"] = str(bindir) + os.pathsep + e["PATH"]
    calls = tmp_path / "vam.log"
    vam = bindir / "vam"

    class Env:
        pass
    o = Env()
    o.vam, o.calls = vam, calls
    o.root, o.plug, o.compiler, o.env = root, plug, compiler, e
    o.app = root / "data" / "apps" / "available" / "dbus-eltek-flatpack2"
    o.link = root / "data" / "apps" / "enabled" / "dbus-eltek-flatpack2"

    def run(script, *args, **extra):
        return subprocess.run(["sh", str(plug / script), *args], env=dict(e, **extra),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    o.run = run
    return o


def test_install_places_files_and_symlink(env):
    res = env.run("install-gui.sh", "--legacy-apps-dir")
    assert res.returncode == 0, res.stdout
    assert (env.app / "gui-v2" / JSON).read_text() == "prebuilt"
    for name in QML:
        assert (env.app / "gui-v2-source" / name).is_file()
    assert env.link.is_symlink()
    assert os.path.realpath(env.link) == os.path.realpath(env.app)


def test_install_is_idempotent(env):
    assert env.run("install-gui.sh", "--legacy-apps-dir").returncode == 0
    (env.app / "gui-v2-source" / "stale.qml").write_text("x")
    res = env.run("install-gui.sh", "--legacy-apps-dir")
    assert res.returncode == 0, res.stdout
    assert not (env.app / "gui-v2-source" / "stale.qml").exists()
    assert (env.app / "gui-v2" / JSON).read_text() == "prebuilt"
    assert os.path.realpath(env.link) == os.path.realpath(env.app)


def test_install_builds_with_compiler_when_json_missing(env):
    (env.plug / "gui-v2" / JSON).unlink()
    res = env.run("install-gui.sh", "--legacy-apps-dir", COMPILER=str(env.compiler))
    assert res.returncode == 0, res.stdout
    built = (env.app / "gui-v2" / JSON).read_text()
    assert built.startswith("built:")
    assert "--appid EltekVenus" in built and "--min-required-version v1.4.4" in built
    assert built.count("--devicelist 0xB091") == 2
    assert "PageFlatpack2Overview.qml" in built and "PageFlatpack2Units.qml" in built


def test_force_build_ignores_prebuilt(env):
    res = env.run("install-gui.sh", "--legacy-apps-dir", COMPILER=str(env.compiler), FORCE_BUILD="1")
    assert res.returncode == 0, res.stdout
    assert (env.app / "gui-v2" / JSON).read_text().startswith("built:")


def test_install_fails_without_json_or_compiler(env):
    (env.plug / "gui-v2" / JSON).unlink()
    res = env.run("install-gui.sh", "--legacy-apps-dir")
    assert res.returncode != 0
    assert "compiler" in res.stdout


def test_install_refuses_non_symlink(env):
    env.link.parent.mkdir(parents=True)
    env.link.mkdir()
    res = env.run("install-gui.sh", "--legacy-apps-dir")
    assert res.returncode != 0
    assert "not a symlink" in res.stdout


def test_uninstall_reverses_and_is_idempotent(env):
    assert env.run("install-gui.sh", "--legacy-apps-dir").returncode == 0
    for _ in range(2):
        res = env.run("uninstall-gui.sh")
        assert res.returncode == 0, res.stdout
        assert not env.link.exists() and not env.link.is_symlink()
        assert not env.app.exists()


def _stub_vam(env):
    env.vam.write_text(f'#!/bin/sh\necho "$*" >> "{env.calls}"\n')
    env.vam.chmod(0o755)


def test_vam_route(env):
    _stub_vam(env)
    for _ in range(2):  # idempotent: remove, add, enable each time
        res = env.run("install-gui.sh")
        assert res.returncode == 0, res.stdout
    lines = env.calls.read_text().splitlines()
    assert lines[:3] == ["remove EltekVenus", f"add {env.plug}/EltekVenus.gxa", "enable EltekVenus"]
    assert len(lines) == 6
    assert not env.link.exists() and not env.app.exists()


def test_vam_route_replaces_fallback_layout(env):
    assert env.run("install-gui.sh", "--legacy-apps-dir").returncode == 0
    _stub_vam(env)
    assert env.run("install-gui.sh").returncode == 0
    assert not env.link.is_symlink() and not env.app.exists()


def test_vam_uninstall(env):
    _stub_vam(env)
    assert env.run("install-gui.sh").returncode == 0
    env.calls.unlink()
    assert env.run("uninstall-gui.sh").returncode == 0
    assert env.calls.read_text().splitlines() == ["remove EltekVenus"]


def test_vam_without_gxa_fails(env):
    _stub_vam(env)
    (env.plug / "EltekVenus.gxa").unlink()
    res = env.run("install-gui.sh")
    assert res.returncode != 0
    assert "EltekVenus.gxa" in res.stdout
    assert not env.calls.exists() and not env.link.exists()


def test_no_vam_fails_loudly_and_installs_nothing(env):
    res = env.run("install-gui.sh")
    assert res.returncode != 0
    assert "vam" in res.stdout and "--legacy-apps-dir" in res.stdout
    assert not env.link.exists() and not env.link.is_symlink() and not env.app.exists()


def test_unknown_argument_is_refused(env):
    _stub_vam(env)
    res = env.run("install-gui.sh", "--bogus")
    assert res.returncode == 2
    assert not env.calls.exists()


def test_legacy_flag_does_not_need_vam_and_ignores_it(env):
    _stub_vam(env)
    res = env.run("install-gui.sh", "--legacy-apps-dir")
    assert res.returncode == 0, res.stdout
    assert env.link.is_symlink() and not env.calls.exists()


def test_uninstall_handles_both_routes(env):
    assert env.run("install-gui.sh", "--legacy-apps-dir").returncode == 0
    _stub_vam(env)
    assert env.run("uninstall-gui.sh").returncode == 0
    assert env.calls.read_text().splitlines() == ["remove EltekVenus"]
    assert not env.link.is_symlink() and not env.app.exists()


def test_shipped_gxa_and_json_target_generic_alternator():
    import json
    import zipfile
    with open(os.path.join(SRC, "gui-v2", JSON)) as fh:
        data = json.load(fh)
    pids = {i["productId"] for i in data["integrations"] if "productId" in i}
    assert pids == {"0xB091"}
    with zipfile.ZipFile(os.path.join(SRC, "EltekVenus.gxa")) as z:
        assert json.loads(z.read("gxapp.json"))["Version"] == "0.4.0"


def test_qml_gates_on_process_name():
    over = open(os.path.join(SRC, "qml", "PageFlatpack2Overview.qml")).read()
    units = open(os.path.join(SRC, "qml", "PageFlatpack2Units.qml")).read()
    for text in (over, units):
        assert "/Mgmt/ProcessName" in text and '"dbus-eltek-flatpack2"' in text
    for path in ("/Control/EepromBlocked", "/Control/StoreHealthy", "/Control/FailsafeVoltage"):
        assert path in over
    for gone in ("EepromBudgetExceeded", "FailsafeMode"):
        assert gone not in over
    assert "PluginAccessLevel.User" not in over and "PluginAccessLevel.Installer" in over
    assert "soc_target" not in over


def test_qml_labels_match_the_driver_strings():
    import re

    from flatpack2 import control, window
    over = open(os.path.join(SRC, "qml", "PageFlatpack2Overview.qml")).read()
    names = {v for mod in (control, window) for k, v in vars(mod).items()
             if k.startswith(("SOURCE_", "REASON_"))}
    assert set(re.findall(r'case "(\w+)":', over)) == names
