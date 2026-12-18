"""install.sh / uninstall.sh / restart.sh under ROOT=tmp_path with stub svc/svstat."""
import os
import shutil
import stat
import subprocess

import pytest

SRC = os.path.join(os.path.dirname(__file__), os.pardir, "dbus-eltek-flatpack2")
SCRIPTS = ("install.sh", "uninstall.sh", "restart.sh")
BEGIN = "# >>> dbus-eltek-flatpack2 (managed by install.sh) >>>"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh")


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    inst = root / "data" / "etc" / "dbus-eltek-flatpack2"
    (inst / "service" / "log").mkdir(parents=True)
    for name in SCRIPTS + ("config.default.ini",):
        shutil.copy(os.path.join(SRC, name), inst / name)
    for name in ("run",):
        shutil.copy(os.path.join(SRC, "service", name), inst / "service" / name)
    shutil.copy(os.path.join(SRC, "service", "log", "run"), inst / "service" / "log" / "run")
    (inst / "config.default.ini").write_text("[can]\ninterface =\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.log"
    for tool in ("svc", "svstat"):
        stub = bindir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{calls}"\n')
        stub.chmod(0o755)
    e = dict(os.environ, ROOT=str(root), PATH=str(bindir) + os.pathsep + os.environ["PATH"])

    class Env:
        pass
    o = Env()
    o.root, o.inst, o.env, o.calls = root, inst, e, calls
    o.link = root / "service" / "dbus-eltek-flatpack2"
    o.rc = root / "data" / "rc.local"
    o.down = inst / "service" / "down"

    def run(script, *args):
        return subprocess.run(["sh", str(inst / script)] + list(args), env=e,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True)
    o.run = run
    return o


def test_install_creates_everything(env):
    res = env.run("install.sh")
    assert res.returncode == 0, res.stdout
    stub = (env.inst / "config.ini").read_text()
    assert stub.startswith("# Local overrides")
    # Section headers are live, keys are commented out.
    assert "\n[can]\n# interface = vecan0\n" in stub
    for header in ("[limits]", "[failsafe]"):
        assert f"\n{header}\n" in stub
    assert not [ln for ln in stub.splitlines()
                if "=" in ln and not ln.lstrip().startswith("#")]
    assert env.down.exists()   # commented keys count as unset
    assert env.link.is_symlink()
    assert os.path.realpath(env.link) == os.path.realpath(env.inst / "service")
    for rel in ("service/run", "service/log/run", "install.sh", "uninstall.sh", "restart.sh"):
        assert os.access(env.inst / rel, os.X_OK), rel
    rc = env.rc.read_text()
    assert rc.startswith("#!/bin/sh\n")
    assert os.access(env.rc, os.X_OK)
    assert rc.count(BEGIN) == 1
    assert "ln -sfn /data/etc/dbus-eltek-flatpack2/service /service/dbus-eltek-flatpack2" in rc
    assert "NOT started" in res.stdout and "/sys/class/net" in res.stdout


def test_install_holds_service_down_without_interface(env):
    assert env.run("install.sh").returncode == 0
    assert env.down.exists()
    assert "Re-run" in env.run("install.sh").stdout
    assert env.down.exists()


def test_down_file_exists_before_the_service_is_linked(env, tmp_path):
    seen = tmp_path / "seen.log"
    ln = tmp_path / "bin" / "ln"
    ln.write_text(f'#!/bin/sh\n[ -e "{env.down}" ] && echo down >> "{seen}"\nexec /bin/ln "$@"\n')
    ln.chmod(0o755)
    assert env.run("install.sh").returncode == 0
    assert seen.read_text() == "down\n"


@pytest.mark.parametrize("ini", [
    "[can]\ninterface =\n",
    "[can]\ninterface =   # none yet\n",
    "[can]\n# interface = can1\n",
])
def test_install_holds_down_for_empty_interface_variants(env, ini):
    (env.inst / "config.ini").write_text(ini)
    env.run("install.sh")
    assert env.down.exists()


@pytest.mark.parametrize("ini", [
    "[can]\ninterface = can2\n[limits]\nmax_current_a = 60\n",
    "[limits]\nmax_voltage_v = 53\nmax_current_a = 60\n[can]\n  interface=driver:gs_usb  # usb\n",
])
def test_install_enables_service_with_interface(env, ini):
    env.run("install.sh")
    assert env.down.exists()
    (env.inst / "config.ini").write_text(ini)
    res = env.run("install.sh")
    assert res.returncode == 0, res.stdout
    assert not env.down.exists()
    assert "enabled" in res.stdout and "Disabled" in res.stdout


def test_install_uses_interface_from_default_ini(env):
    (env.inst / "config.default.ini").write_text("[can]\ninterface = can5\n"
                                                 "[limits]\nmax_current_a = 60\n")
    env.run("install.sh")
    assert not env.down.exists()


def test_install_holds_service_without_max_current(env):
    (env.inst / "config.ini").write_text("[can]\ninterface = can2\n")
    res = env.run("install.sh")
    assert res.returncode == 0, res.stdout
    assert env.down.exists() and "max_current_a" in res.stdout


def test_config_ini_empty_overrides_default_interface(env):
    (env.inst / "config.default.ini").write_text("[can]\ninterface = can5\n")
    (env.inst / "config.ini").write_text("[can]\ninterface =\n")
    env.run("install.sh")
    assert env.down.exists()


def test_install_is_idempotent_and_keeps_config(env):
    assert env.run("install.sh").returncode == 0
    (env.inst / "config.ini").write_text("[can]\ninterface = can0\n")
    before = env.rc.read_text()
    res = env.run("install.sh")
    assert res.returncode == 0, res.stdout
    assert env.rc.read_text() == before
    assert (env.inst / "config.ini").read_text() == "[can]\ninterface = can0\n"
    assert env.link.is_symlink()


def test_install_preserves_existing_rc_local(env):
    env.rc.parent.mkdir(parents=True, exist_ok=True)
    env.rc.write_text("#!/bin/sh\necho mine")   # no trailing newline, not executable
    env.rc.chmod(0o644)
    assert env.run("install.sh").returncode == 0
    rc = env.rc.read_text()
    assert rc.startswith("#!/bin/sh\necho mine\n" + BEGIN)
    assert os.access(env.rc, os.X_OK)


@pytest.mark.parametrize("tail", ["exit 0\n", "exit\n", "exit 0\n\n", "  exit 1"])
def test_install_inserts_block_before_trailing_exit(env, tail):
    env.rc.parent.mkdir(parents=True, exist_ok=True)
    env.rc.write_text("#!/bin/sh\necho mine\n" + tail)
    assert env.run("install.sh").returncode == 0
    lines = env.rc.read_text().splitlines()
    assert lines[:2] == ["#!/bin/sh", "echo mine"]
    begin = lines.index(BEGIN)
    end = lines.index("# <<< dbus-eltek-flatpack2 <<<")
    assert begin == 2 and end == 4
    assert lines[end + 1].strip().startswith("exit")
    assert [x for x in lines[end + 1:] if x.strip()] == [lines[end + 1]]
    before = env.rc.read_text()
    assert env.run("install.sh").returncode == 0     # idempotent
    assert env.rc.read_text() == before


def test_install_appends_when_exit_is_not_last(env):
    env.rc.parent.mkdir(parents=True, exist_ok=True)
    env.rc.write_text("#!/bin/sh\nif true; then\n  exit 0\nfi\necho last\n")
    assert env.run("install.sh").returncode == 0
    lines = env.rc.read_text().splitlines()
    assert lines[:5] == ["#!/bin/sh", "if true; then", "  exit 0", "fi", "echo last"]
    assert lines[5] == BEGIN


def test_uninstall_after_exit_insertion_restores_file(env):
    env.rc.parent.mkdir(parents=True, exist_ok=True)
    env.rc.write_text("#!/bin/sh\necho mine\nexit 0\n")
    env.run("install.sh")
    assert env.run("uninstall.sh").returncode == 0
    assert env.rc.read_text() == "#!/bin/sh\necho mine\nexit 0\n"


def test_install_refuses_outside_data_etc(env, tmp_path):
    other = tmp_path / "elsewhere"
    shutil.copytree(env.inst, other)
    res = subprocess.run(["sh", str(other / "install.sh")], env=env.env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True)
    assert res.returncode == 1
    assert "/data/etc/dbus-eltek-flatpack2" in res.stdout
    assert not env.link.exists() and not env.rc.exists()


def test_install_refuses_real_directory_at_link(env):
    env.link.mkdir(parents=True)
    res = env.run("install.sh")
    assert res.returncode == 1
    assert not env.link.is_symlink()


def test_uninstall_cleans_up_but_keeps_data(env):
    env.run("install.sh")
    env.rc.write_text("#!/bin/sh\necho before\n" + env.rc.read_text() + "echo after\n")
    store = env.root / "data" / "conf" / "dbus-eltek-flatpack2"
    store.mkdir(parents=True)
    (store / "units.json").write_text("{}")
    res = env.run("uninstall.sh")
    assert res.returncode == 0, res.stdout
    assert not env.link.exists() and not env.link.is_symlink()
    rc = env.rc.read_text()
    assert "dbus-eltek-flatpack2" not in rc
    assert "echo before" in rc and "echo after" in rc
    assert os.access(env.rc, os.X_OK)
    assert (env.inst / "config.ini").exists()
    assert (store / "units.json").exists()
    calls = env.calls.read_text()
    assert "svc -dx " + str(env.link) in calls
    assert env.run("uninstall.sh").returncode == 0     # idempotent


def test_uninstall_purge(env):
    env.run("install.sh")
    store = env.root / "data" / "conf" / "dbus-eltek-flatpack2"
    store.mkdir(parents=True)
    (store / "units.json").write_text("{}")
    assert env.run("uninstall.sh", "--purge").returncode == 0
    assert not store.exists()                       # file and (empty) directory
    assert not (env.inst / "config.ini").exists()
    assert (env.inst / "config.default.ini").exists()


def test_uninstall_bad_argument(env):
    assert env.run("uninstall.sh", "--bogus").returncode == 2


def test_restart_sends_term(env):
    assert env.run("restart.sh").returncode == 0
    assert "svc -t " + str(env.link) in env.calls.read_text()


def test_service_scripts_are_posix_sh():
    for rel in ("service/run", "service/log/run") + SCRIPTS:
        path = os.path.join(SRC, rel)
        with open(path) as fh:
            assert fh.readline().strip() == "#!/bin/sh"
        assert os.stat(path).st_mode & stat.S_IXUSR, rel
        assert subprocess.run(["sh", "-n", path]).returncode == 0
    with open(os.path.join(SRC, "service", "log", "run")) as fh:
        assert "multilog t s250000 n10 /var/log/dbus-eltek-flatpack2" in fh.read()


def test_shellcheck_if_available():
    sc = shutil.which("shellcheck")
    if sc is None:
        pytest.skip("shellcheck not installed")
    paths = [os.path.join(SRC, rel) for rel in ("service/run", "service/log/run") + SCRIPTS]
    res = subprocess.run([sc, "-s", "sh"] + paths, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    assert res.returncode == 0, res.stdout
