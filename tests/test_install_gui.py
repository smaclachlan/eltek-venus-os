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
open(opt("--name") + ".json", "w").write("built:" + " ".join(args))
"""


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    plug = tmp_path / "plugin"
    shutil.copytree(os.path.join(SRC, "qml-1.3"), plug / "qml-1.3")
    for name in ("install-gui.sh", "uninstall-gui.sh", "build-plugin.sh"):
        shutil.copy(os.path.join(SRC, name), plug / name)
    (plug / "gui-v2-1.3").mkdir()
    (plug / "gui-v2-1.3" / JSON).write_text("prebuilt")
    (plug / "EltekVenus.gxa").write_text("gxa")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    compiler = tmp_path / "compiler.py"
    compiler.write_text(STUB_COMPILER)
    e = {k: v for k, v in os.environ.items() if k not in ("FORCE_BUILD", "COMPILER", "OUT_DIR")}
    e["ROOT"] = str(root)
    e["OPKG"] = str(bindir / "opkg")
    e["PATH"] = str(bindir) + os.pathsep + e["PATH"]
    calls = tmp_path / "vam.log"
    vam = bindir / "vam"

    class Env:
        pass
    o = Env()
    o.vam, o.calls = vam, calls

    def gui(version):
        """Stub `opkg list-installed gui-v2`; without it (or opkg) the version is unknown."""
        (bindir / "opkg").write_text(f'#!/bin/sh\necho "gui-v2 - {version}-r0"\n')
        (bindir / "opkg").chmod(0o755)
    o.gui = gui
    o.root, o.plug, o.compiler, o.env = root, plug, compiler, e
    o.app = root / "data" / "apps" / "available" / "dbus-eltek-flatpack2"
    o.link = root / "data" / "apps" / "enabled" / "dbus-eltek-flatpack2"

    def run(script, *args, **extra):
        return subprocess.run(["sh", str(plug / script), *args], env=dict(e, **extra),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    o.run = run
    o.gui("1.3.29")  # Venus OS 3.86
    return o


def test_install_places_files_and_symlink(env):
    res = env.run("install-gui.sh")
    assert res.returncode == 0, res.stdout
    assert (env.app / "gui-v2" / JSON).read_text() == "prebuilt"
    for name in QML:
        assert (env.app / "gui-v2-source" / name).is_file()
    assert env.link.is_symlink()
    assert os.path.realpath(env.link) == os.path.realpath(env.app)


def test_install_is_idempotent(env):
    assert env.run("install-gui.sh").returncode == 0
    (env.app / "gui-v2-source" / "stale.qml").write_text("x")
    res = env.run("install-gui.sh")
    assert res.returncode == 0, res.stdout
    assert not (env.app / "gui-v2-source" / "stale.qml").exists()
    assert (env.app / "gui-v2" / JSON).read_text() == "prebuilt"
    assert os.path.realpath(env.link) == os.path.realpath(env.app)


def test_install_builds_with_compiler_when_json_missing(env):
    (env.plug / "gui-v2-1.3" / JSON).unlink()
    res = env.run("install-gui.sh", COMPILER=str(env.compiler))
    assert res.returncode == 0, res.stdout
    built = (env.app / "gui-v2" / JSON).read_text()
    assert built.startswith("built:")
    assert "--name EltekVenus.Flatpack2" in built and "--min-required-version v1.3.0" in built
    assert built.count("--devicelist 0xB091") == 2
    assert "PageFlatpack2Overview.qml" in built and "PageFlatpack2Units.qml" in built


def test_force_build_ignores_prebuilt(env):
    res = env.run("install-gui.sh", COMPILER=str(env.compiler), FORCE_BUILD="1")
    assert res.returncode == 0, res.stdout
    assert (env.app / "gui-v2" / JSON).read_text().startswith("built:")


def test_install_fails_without_json_or_compiler(env):
    (env.plug / "gui-v2-1.3" / JSON).unlink()
    res = env.run("install-gui.sh")
    assert res.returncode != 0
    assert "compiler" in res.stdout


def test_install_refuses_non_symlink(env):
    env.link.parent.mkdir(parents=True)
    env.link.mkdir()
    res = env.run("install-gui.sh")
    assert res.returncode != 0
    assert "not a symlink" in res.stdout


def test_uninstall_reverses_and_is_idempotent(env):
    assert env.run("install-gui.sh").returncode == 0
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
    env.gui("1.4.4")
    for _ in range(2):  # idempotent: remove, add, enable each time
        res = env.run("install-gui.sh")
        assert res.returncode == 0, res.stdout
    lines = env.calls.read_text().splitlines()
    assert lines[:3] == ["remove EltekVenus", f"add {env.plug}/EltekVenus.gxa", "enable EltekVenus"]
    assert len(lines) == 6
    assert not env.link.exists() and not env.app.exists()


def test_vam_route_replaces_fallback_layout(env):
    assert env.run("install-gui.sh").returncode == 0
    _stub_vam(env)
    env.gui("1.4.4")
    assert env.run("install-gui.sh").returncode == 0
    assert not env.link.is_symlink() and not env.app.exists()


def test_vam_uninstall(env):
    _stub_vam(env)
    env.gui("1.4.4")
    assert env.run("install-gui.sh").returncode == 0
    env.calls.unlink()
    assert env.run("uninstall-gui.sh").returncode == 0
    assert env.calls.read_text().splitlines() == ["remove EltekVenus"]


def test_vam_without_gxa_fails(env):
    _stub_vam(env)
    env.gui("1.4.4")
    (env.plug / "EltekVenus.gxa").unlink()
    res = env.run("install-gui.sh")
    assert res.returncode != 0
    assert "EltekVenus.gxa" in res.stdout
    assert not env.calls.exists() and not env.link.exists()


def test_new_gui_without_vam_fails_loudly_and_installs_nothing(env):
    env.gui("1.4.4")
    res = env.run("install-gui.sh")
    assert res.returncode != 0
    assert "vam" in res.stdout
    assert not env.link.exists() and not env.link.is_symlink() and not env.app.exists()


def test_unknown_argument_is_refused(env):
    _stub_vam(env)
    res = env.run("install-gui.sh", "--bogus")
    assert res.returncode == 2
    assert not env.calls.exists()


def test_old_gui_ignores_vam(env):
    _stub_vam(env)
    res = env.run("install-gui.sh")
    assert res.returncode == 0, res.stdout
    assert env.link.is_symlink() and not env.calls.exists()


@pytest.mark.parametrize("version, route", [("1.3.29", "legacy"), ("1.3.0", "legacy"), ("1.2.40", "legacy"),
                                             ("1.4.4", "vam"), ("1.10.0", "vam"), ("2.0.1", "vam")])
def test_route_follows_gui_version(env, version, route):
    _stub_vam(env)
    env.gui(version)
    res = env.run("install-gui.sh")
    assert res.returncode == 0, res.stdout
    assert f"Route: {route}" in res.stdout
    assert env.link.is_symlink() == (route == "legacy")
    assert env.calls.exists() == (route == "vam")


def test_unknown_version_prefers_vam(env):
    (env.root.parent / "bin" / "opkg").unlink()
    _stub_vam(env)
    res = env.run("install-gui.sh")
    assert res.returncode == 0, res.stdout
    assert "Route: vam" in res.stdout and not env.link.exists()


def test_unknown_version_without_vam_uses_apps_dir_if_present(env):
    (env.root.parent / "bin" / "opkg").unlink()
    res = env.run("install-gui.sh")
    assert res.returncode != 0 and not env.app.exists()
    (env.root / "data" / "apps" / "enabled").mkdir(parents=True)
    res = env.run("install-gui.sh")
    assert res.returncode == 0, res.stdout
    assert "Route: legacy" in res.stdout and env.link.is_symlink()


def test_flags_force_a_route(env):
    _stub_vam(env)
    assert env.run("install-gui.sh", "--vam").returncode == 0
    assert env.calls.exists() and not env.link.exists()
    env.gui("1.4.4")
    assert env.run("install-gui.sh", "--legacy-apps-dir").returncode == 0
    assert env.link.is_symlink()


def test_legacy_install_leaves_only_the_one_json(env):
    stale = env.app / "gui-v2"
    stale.mkdir(parents=True)
    (stale / "EltekVenus.Flatpack2.old.json").write_text("stale")
    (stale / "Other.json").write_text("stale")
    assert env.run("install-gui.sh").returncode == 0
    assert [p.name for p in stale.iterdir()] == [JSON]


def test_uninstall_handles_both_routes(env):
    assert env.run("install-gui.sh").returncode == 0
    _stub_vam(env)
    assert env.run("uninstall-gui.sh").returncode == 0
    assert env.calls.read_text().splitlines() == ["remove EltekVenus"]
    assert not env.link.is_symlink() and not env.app.exists()


@pytest.mark.parametrize("variant", ["gui-v2", "gui-v2-1.3"])
def test_shipped_json_targets_generic_alternator(variant):
    import json
    with open(os.path.join(SRC, variant, JSON)) as fh:
        data = json.load(fh)
    pids = {i["productId"] for i in data["integrations"] if "productId" in i}
    assert pids == {"0xB091"}
    assert data["name"] == "EltekVenus.Flatpack2"


def test_shipped_1_3_json_cannot_load_on_gui_1_4():
    import json
    with open(os.path.join(SRC, "gui-v2-1.3", JSON)) as fh:
        data = json.load(fh)
    assert data["minRequiredVersion"] == "v1.3.0" and data["maxRequiredVersion"] == "v1.3.999"


def test_shipped_gxa_version():
    import json
    import zipfile
    with zipfile.ZipFile(os.path.join(SRC, "EltekVenus.gxa")) as z:
        assert json.loads(z.read("gxapp.json"))["Version"] == "0.6.0"


QML_DIRS = ["qml", "qml-1.3"]


def test_qml_variants_have_the_same_pages():
    assert sorted(os.listdir(os.path.join(SRC, "qml"))) == sorted(os.listdir(os.path.join(SRC, "qml-1.3")))
    for name in os.listdir(os.path.join(SRC, "qml-1.3")):
        assert "Victron.GuiPlugins" not in open(os.path.join(SRC, "qml-1.3", name)).read()


@pytest.mark.parametrize("qml", QML_DIRS)
def test_qml_gates_on_process_name(qml):
    over = open(os.path.join(SRC, qml, "PageFlatpack2Overview.qml")).read()
    units = open(os.path.join(SRC, qml, "PageFlatpack2Units.qml")).read()
    for text in (over, units):
        assert "/Mgmt/ProcessName" in text and '"dbus-eltek-flatpack2"' in text
    for path in ("/Control/EepromBlocked", "/Control/StoreHealthy", "/Control/FailsafeVoltage"):
        assert path in over
    for gone in ("EepromBudgetExceeded", "FailsafeMode"):
        assert gone not in over
    assert "AccessLevel.User" not in over and "Installer" in over
    assert "soc_target" not in over


@pytest.mark.parametrize("qml", QML_DIRS)
def test_qml_labels_match_the_driver_strings(qml):
    import re

    from flatpack2 import control, soc, window
    over = open(os.path.join(SRC, qml, "PageFlatpack2Overview.qml")).read()
    names = {v for mod in (control, soc, window) for k, v in vars(mod).items()
             if k.startswith(("SOURCE_", "REASON_"))}
    assert set(re.findall(r'case "(\w+)":', over)) == names


def _read(qml, name):
    with open(os.path.join(SRC, qml, name)) as fh:
        return fh.read()


@pytest.mark.parametrize("qml", QML_DIRS)
def test_qml_schedule_source_on_the_overview(qml):
    over = _read(qml, "PageFlatpack2Overview.qml")
    for path in ("/Settings/Schedule/Source", "/Control/ScheduleSource"):
        assert path in over
    assert "PageFlatpack2Schedule.qml" in over
    # The texts must suit the internal schedule as well as ESS's.
    assert "ESS schedule:" not in over and "No ESS schedule" not in over and "set in the ESS menus" not in over
    assert "Installer" in over


@pytest.mark.parametrize("qml", QML_DIRS)
def test_qml_schedule_pages_use_the_driver_paths(qml):
    sched = _read(qml, "PageFlatpack2Schedule.qml")
    slot = _read(qml, "PageFlatpack2ScheduleSlot.qml")
    assert "/Settings/Schedule/MinSoc" in sched
    for field in ("Day", "Start", "Duration", "Soc"):
        assert "/" + field + '"' in slot and "/" + field + '"' in sched
    assert "PageFlatpack2ScheduleSlot.qml" in sched
    # Installer only, as on the overview; deviceUid is passed down like PageFlatpack2Unit.qml's.
    for text in (sched, slot):
        assert "Installer" in text and "AccessLevel.User" not in text
        assert "deviceUid" in text
    # No ESS paths: the internal schedule takes nothing from ESS.
    assert "CGwacs" not in sched + slot
    assert "Disabled" in slot and "last" in slot


def test_qml_time_controls_per_variant():
    # gui-v2 1.3 has ListTimeSelector; the 1.4 plugin API has none, so 1.4 sets hours and minutes.
    assert "ListTimeSelector" in _read("qml-1.3", "PageFlatpack2ScheduleSlot.qml")
    slot = _read("qml", "PageFlatpack2ScheduleSlot.qml")
    assert "TimeSelector" not in slot and "PluginListRadioButtonGroup" in slot
    # The driver rejects non-integer values: a written time is whole seconds.
    assert "Math.round" in slot


def _resource_files(data):
    """Unpack a binary Qt resource (rcc --binary, format 3): {file name: contents}."""
    import struct
    import zlib
    assert data[:4] == b"qres", "not a binary Qt resource (PySide6's rcc wrapper writes Python source)"
    _, tree, blob, names = struct.unpack(">4I", data[4:20])
    files = {}
    todo = [0]
    while todo:
        node = tree + 22 * todo.pop()
        name_at, flags = struct.unpack(">IH", data[node:node + 6])
        if flags & 2:
            count, first = struct.unpack(">2I", data[node + 6:node + 14])
            todo.extend(range(first, first + count))
            continue
        at = blob + struct.unpack(">I", data[node + 10:node + 14])[0]
        size = struct.unpack(">I", data[at:at + 4])[0]
        raw = data[at + 4:at + 4 + size]
        assert not flags & 4, "zstd-compressed: not every Qt build can read it"
        n = names + name_at
        length = struct.unpack(">H", data[n:n + 2])[0]
        name = data[n + 6:n + 6 + 2 * length].decode("utf-16-be")
        files[name] = zlib.decompress(raw[4:]) if flags & 1 else raw
    return files


@pytest.mark.parametrize("variant, qml", [("gui-v2", "qml"), ("gui-v2-1.3", "qml-1.3")])
def test_shipped_json_holds_the_current_qml(variant, qml):
    import base64
    import io
    import json
    import zipfile
    with open(os.path.join(SRC, variant, JSON)) as fh:
        text = fh.read()
    files = _resource_files(base64.b64decode(json.loads(text)["resource"]))
    for name in os.listdir(os.path.join(SRC, qml)):
        assert files[name].decode() == _read(qml, name), f"{name}: rebuild with build-plugin.sh"
    if variant == "gui-v2":
        with zipfile.ZipFile(os.path.join(SRC, "EltekVenus.gxa")) as z:
            app = zipfile.ZipFile(io.BytesIO(z.read("EltekVenus.zip")))
        packed = [n for n in app.namelist() if n.endswith(JSON)]
        assert len(packed) == 1 and json.loads(app.read(packed[0])) == json.loads(text)
