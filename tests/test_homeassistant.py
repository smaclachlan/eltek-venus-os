"""docs/homeassistant/*: the Home Assistant package must match the driver.

CI has no PyYAML, so the YAML is read as text: entities are the ``- <platform>:``
blocks under ``mqtt:``, keys sit at a fixed indent, and ``&anchor`` / ``*alias`` are
resolved for the shared templates.
"""
import os
import re
from dataclasses import replace
from pathlib import Path

import pytest
from flatpack2 import config
from flatpack2 import dbusservice as svc
from flatpack2.control import Decision
from flatpack2.dbusservice import SCHEDULE_SETTINGS, SOC_SETTINGS, build_paths, empty_snapshot
from flatpack2.schedule import SOURCE_AUTO, SOURCE_ESS, SOURCE_INTERNAL
from flatpack2.soc import MODE_MAINTAIN, MODE_STOP
from flatpack2.window import (
    DAY_EVERY,
    DAY_SECONDS,
    DAY_WEEKDAYS,
    DAY_WEEKEND,
    OVERRIDE_AUTO,
    OVERRIDE_OFF,
    OVERRIDE_ON,
    WindowState,
)

ROOT = Path(__file__).resolve().parent.parent
HA = ROOT / "docs" / "homeassistant"
PACKAGE = (HA / "eltek_flatpack2.yaml").read_text()
DASHBOARD = (HA / "dashboard.yaml").read_text()
README = (HA / "README.md").read_text()

BASE = os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2")
CFG = replace(
    config.replace_interface(
        config.load(base_dir=BASE, require_interface=False, require_current=False), "can1"),
    soc_enabled=True)

PREFIX = "alternator/40/"


# ---- the driver's paths ------------------------------------------------------

def _writable():
    src = (ROOT / "dbus-eltek-flatpack2" / "flatpack2" / "dbusservice.py").read_text()
    src = src.split("svc.register()")[0]
    parts = re.split(r'\bw\(\s*"(/[A-Za-z/]+)"', src)  # [text, path, text, path, ...]
    paths = {parts[i] for i in range(1, len(parts), 2) if "writeable=True" in parts[i + 1]}
    paths |= {"/Settings/" + n for n in svc.GX_SETTINGS}
    return paths


WRITABLE = _writable()
PUBLISHED = (set(build_paths(empty_snapshot(), Decision(43.7, 0.0, "startup", 0), CFG,
                             svc.MAX_UNITS, WindowState(False, "no_schedule"), False))
             | {"/Control/ScheduleSource", "/History/EnergyOut"} | WRITABLE)


def test_writable_paths_are_found():
    # Guards the regex above: the paths the package writes must be among them.
    assert {"/Mode", "/Settings/ChargeCurrentLimit", "/Control/Override",
            "/Control/OverrideTimeout", "/Link/ChargeVoltage"} <= WRITABLE
    assert "/Settings/Schedule/4/Duration" in WRITABLE
    assert "/Dc/0/Voltage" not in WRITABLE


# ---- reading the package as text ---------------------------------------------

def _entities(text):
    """[(platform, {key: value})] for the entities under ``mqtt:``."""
    body = text.split("\nmqtt:\n", 1)[1]
    anchors = {}
    out = []
    cur = None
    lines = body.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^  - (\w+):\s*$", line)
        if m:
            cur = {}
            out.append((m.group(1), cur))
        elif cur is not None and (m := re.match(r"^      (\w+):(?: (.*))?$", line)):
            key, val = m.group(1), (m.group(2) or "")
            a = re.match(r"^&(\w+)(?: (>-?|\|-?))?\s*(.*)$", val)
            if a:
                val = a.group(3)
                if a.group(2):  # block scalar: the deeper-indented lines
                    block = []
                    while i + 1 < len(lines) and lines[i + 1].startswith("        "):
                        i += 1
                        block.append(lines[i].strip())
                    val = " ".join(block)
                else:
                    block = []
                    while i + 1 < len(lines) and lines[i + 1].startswith("        "):
                        i += 1
                        block.append(lines[i])
                    val = "\n".join([val] + block) if block else val
                anchors[a.group(1)] = val
            elif val.startswith("*"):
                val = anchors[val[1:]]
            elif val in (">-", ">", "|", "|-"):
                block = []
                while i + 1 < len(lines) and lines[i + 1].startswith("        "):
                    i += 1
                    block.append(lines[i].strip())
                val = " ".join(block)
            elif not val:
                block = []
                while i + 1 < len(lines) and lines[i + 1].startswith("        "):
                    i += 1
                    block.append(lines[i])
                val = "\n".join(block)
            cur[key] = val
        i += 1
    return out


ENTITIES = _entities(PACKAGE)
CONTROLS = [(p, e) for p, e in ENTITIES if "command_topic" in e]
SENSORS = [(p, e) for p, e in ENTITIES if "command_topic" not in e]


def _path(topic, letter):
    m = re.fullmatch(letter + r"/PORTAL_ID/alternator/40/(.+)", topic.strip('"'))
    assert m, topic
    return "/" + m.group(1)


def test_found_entities():
    assert len(ENTITIES) >= 50
    assert {p for p, _ in ENTITIES} == {
        "sensor", "binary_sensor", "select", "number", "time", "switch"}


def test_unique_ids_are_unique_and_names_set():
    ids = [e["unique_id"] for _, e in ENTITIES]
    assert len(ids) == len(set(ids))
    assert all(i.startswith('"eltek_flatpack2_') for i in ids)
    entity_ids = [e["default_entity_id"] for _, e in ENTITIES]
    assert len(entity_ids) == len(set(entity_ids))
    assert all(e.get("name") for _, e in ENTITIES)


def test_one_shared_device():
    for _, e in ENTITIES:
        assert e["device"].startswith("\n") or "identifiers" in e["device"]
    assert PACKAGE.count("identifiers:") == 1  # defined once, then an alias
    assert PACKAGE.count("device: *device") == len(ENTITIES) - 1


# ---- topics ------------------------------------------------------------------

def test_state_topics_exist_in_the_driver():
    for _, e in ENTITIES:
        if e["state_topic"].startswith('"N/PORTAL_ID/heartbeat'):
            continue
        assert _path(e["state_topic"], "N") in PUBLISHED, e["name"]


def test_command_topics_are_writable_paths_only():
    for _, e in CONTROLS:
        assert _path(e["command_topic"], "W") in WRITABLE, e["name"]
        assert _path(e["command_topic"], "W") == _path(e["state_topic"], "N"), e["name"]


def test_only_the_placeholder_portal_id():
    topics = re.findall(r'"([NWR]/[^"]*)"', PACKAGE)
    assert topics
    for t in topics:
        assert t.split("/")[1] == "PORTAL_ID", t
    for text in (PACKAGE, DASHBOARD, README):
        assert not re.search(r"\b[0-9a-f]{12}\b", text)
        assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text)
    for text in (PACKAGE, DASHBOARD):
        assert not re.search(r"(?i)password|passwd|secret|token", text)
    # The README may name the bridge's login options, but never with a value.
    assert not re.search(r"(?im)^\s*(remote_)?(username|password)\s*[:=]?\s+\S", README)
    assert re.search(r"sed -i 's#PORTAL_ID#.*#g; s#alternator/40#.*#g'", README)
    assert not re.search(r"[NWR]/(?!PORTAL_ID|<portal id>)[A-Za-z0-9<]", README)


def test_every_internal_setting_has_an_entity():
    paths = {_path(e["command_topic"], "W") for _, e in CONTROLS}
    for name in list(SCHEDULE_SETTINGS) + list(SOC_SETTINGS):
        assert "/Settings/" + name in paths, name
    for path in ("/Mode", "/Settings/ChargeCurrentLimit", "/Control/Override",
                 "/Control/OverrideTimeout"):
        assert path in paths


def test_sensors_requested_exist():
    paths = {_path(e["state_topic"], "N") for _, e in SENSORS
             if "heartbeat" not in e["state_topic"]}
    for p in ("/State", "/Control/Source", "/Control/ScheduleSource", "/Control/WindowOpen",
              "/Control/WindowReason", "/Control/NextChange", "/Control/OverrideExpires",
              "/Soc/State", "/Soc/Reason", "/Soc/Actual", "/Soc/Target", "/Soc/Minimum",
              "/Soc/NetCurrent", "/Soc/CommandedCurrent", "/Dc/0/Voltage", "/Dc/0/Current",
              "/Dc/0/Power", "/History/EnergyOut", "/ErrorCode"):
        assert p in paths, p


# ---- retain, keepalive, availability -----------------------------------------

def test_nothing_is_retained():
    assert not re.search(r"retain:\s*true", PACKAGE, re.I)
    assert not re.search(r"retain:\s*true", README, re.I)
    for _, e in CONTROLS:
        assert e["retain"] == "false", e["name"]
    assert len(re.findall(r"^\s+retain: false$", PACKAGE, re.M)) == len(CONTROLS) + 1  # + keepalive


def test_keepalive_automation():
    auto = PACKAGE.split("automation:", 1)[1].split("\nmqtt:", 1)[0]
    assert 'topic: "R/PORTAL_ID/keepalive"' in auto
    assert 'payload: ""' in auto            # empty: a full republish
    assert 'seconds: "/30"' in auto         # the keepalive lasts 60 s
    assert "action: mqtt.publish" in auto and "retain: false" in auto


def test_availability():
    for _, e in SENSORS:
        assert "availability" not in e
        if "heartbeat" not in e["state_topic"]:
            assert int(e["expire_after"]) >= 90, e["name"]    # > 3 keepalives of 30 s
    heartbeat = [e for _, e in SENSORS if "heartbeat" in e["state_topic"]]
    assert len(heartbeat) == 1 and int(heartbeat[0]["expire_after"]) <= 30
    for _, e in CONTROLS:
        assert "Mgmt/ProcessName" in e["availability"], e["name"]
        assert "expire_after" not in e


def test_templates_cope_with_null():
    for _, e in ENTITIES:
        vt = e["value_template"]
        # A null or missing value must give None (unknown), never an error.
        assert "None" in vt and "is defined" in vt, e["name"]
        assert "|float" not in vt.replace(" ", "") or "is number" in vt


# ---- the driver's codes and ranges -------------------------------------------

def _by_path(path):
    return [e for _, e in CONTROLS if _path(e["command_topic"], "W") == path]


def _codes(e):
    return {m.group(1): int(m.group(2))
            for m in re.finditer(r"'([^']+)': (-?\d+)", e["command_template"])}


def test_select_codes():
    assert _codes(_by_path("/Settings/Schedule/Source")[0]) == {
        "ESS": SOURCE_ESS, "Internal": SOURCE_INTERNAL, "Automatic": SOURCE_AUTO}
    for p in ("/Settings/Soc/ScheduledMode", "/Settings/Soc/MinSocMode"):
        assert _codes(_by_path(p)[0]) == {"Stop": MODE_STOP, "Maintain": MODE_MAINTAIN}
    assert _codes(_by_path("/Control/Override")[0]) == {
        "Auto": OVERRIDE_AUTO, "Force on": OVERRIDE_ON, "Force off": OVERRIDE_OFF}
    # the value templates map the same codes back
    for p in ("/Settings/Schedule/Source", "/Control/Override"):
        e = _by_path(p)[0]
        back = {m.group(2): int(m.group(1))
                for m in re.finditer(r"(\d+): '([^']+)'", e["value_template"])}
        assert back == _codes(e)


def test_day_codes():
    name = "Settings/Schedule/{}/Day"
    for n in range(svc.INTERNAL_SLOTS):
        e = _by_path("/" + name.format(n))[0]
        codes = _codes(e)
        assert set(codes.values()) == {svc.DAY_DISABLED, 0, 1, 2, 3, 4, 5, 6, DAY_EVERY,
                                       DAY_WEEKDAYS, DAY_WEEKEND, svc.DAY_MAX}
        _, lo, hi = SCHEDULE_SETTINGS[name.format(n)[len("Settings/"):]]
        assert all(lo <= c <= hi for c in codes.values())
        assert codes["Disabled"] == -1 and codes["Sunday"] == 0 and codes["Saturday"] == 6
        assert codes["Every day"] == 7 and codes["Weekdays"] == 8
        assert codes["Weekend"] == 9 and codes["Monthly (1st)"] == 11
    assert len(re.findall(r"Settings/Schedule/\d/Day", PACKAGE)) >= 5 * 2


def test_mode_switch():
    e = _by_path("/Mode")[0]
    assert "1 if value == 'ON' else 4" in e["command_template"]
    assert re.search(r"'ON' if .*== 1 .*'OFF' if .*== 4", e["value_template"])


def _num(e, key):
    return float(e[key])


def test_number_ranges_match_the_driver():
    for name, (default, lo, hi) in {**SCHEDULE_SETTINGS, **SOC_SETTINGS}.items():
        path = "/Settings/" + name
        (e,) = _by_path(path)
        kind = [p for p, x in CONTROLS if x is e][0]
        cmd = e["command_template"]
        if isinstance(default, int):  # the driver rejects floats: JSON integers only
            assert kind in ("select", "time") or "| int" in cmd, path
            assert "float" not in cmd or "round(0) | int" in cmd, path
        else:
            assert "| float" in cmd and "| int" not in cmd, path
        if name.endswith("/Day"):
            assert kind == "select"
        elif name.endswith("/Start"):
            assert kind == "time"
            assert "value.hour * 3600 + value.minute * 60 + value.second" in cmd
            assert hi == DAY_SECONDS - 1 and lo == 0
        elif name.endswith("/Duration"):
            assert kind == "number" and "* 3600" in cmd
            assert _num(e, "min") * 3600 == lo and _num(e, "max") * 3600 == hi
            assert (_num(e, "step") * 3600) % 1 == 0 and _num(e, "step") > 0
        elif kind == "number":
            assert _num(e, "min") == lo and _num(e, "max") == hi, path
            assert _num(e, "step") > 0
    assert DAY_SECONDS == 86400


def test_other_numbers():
    (e,) = _by_path("/Control/OverrideTimeout")
    assert "* 60" in e["command_template"] and "| int" in e["command_template"]
    assert _num(e, "min") == 0 and "/ 60" in e["value_template"]
    (e,) = _by_path("/Settings/ChargeCurrentLimit")
    assert e["mode"] == "box" and _num(e, "min") == 0
    assert _num(e, "max") >= CFG.limits.max_current_a


def test_config_category():
    for name in list(SCHEDULE_SETTINGS) + list(SOC_SETTINGS):
        (e,) = _by_path("/Settings/" + name)
        assert e["entity_category"] == "config", name
    for _, e in SENSORS:
        assert e.get("entity_category") in (None, "diagnostic")


def test_units_and_classes():
    want = {"/Dc/0/Voltage": ("voltage", '"V"', "measurement"),
            "/Dc/0/Current": ("current", '"A"', "measurement"),
            "/Dc/0/Power": ("power", '"W"', "measurement"),
            "/History/EnergyOut": ("energy", '"kWh"', "total_increasing"),
            "/Control/NextChange": ("timestamp", None, None),
            "/Control/OverrideExpires": ("timestamp", None, None)}
    for _, e in SENSORS:
        p = _path(e["state_topic"], "N") if "heartbeat" not in e["state_topic"] else None
        if p in want:
            dc, unit, sc = want[p]
            assert e["device_class"] == dc
            assert e.get("unit_of_measurement") == unit
            assert e.get("state_class") == sc
            if dc == "timestamp":
                assert "timestamp_custom" in e["value_template"]


# ---- the dashboard -----------------------------------------------------------

def test_dashboard_uses_only_package_entities():
    ids = {e["default_entity_id"] for _, e in ENTITIES}
    used = set(re.findall(r"entity: ([a-z_]+\.[a-z0-9_]+)", DASHBOARD))
    assert used <= ids, used - ids
    assert ids <= used, ids - used
    types = set(re.findall(r"type: (\w+)", DASHBOARD))
    assert types <= {"entities", "gauge"}
    assert not re.search(r"custom:|type: custom", DASHBOARD)


@pytest.mark.parametrize("text", [PACKAGE, DASHBOARD])
def test_yaml_basics(text):
    assert "\t" not in text
    assert text.endswith("\n") and not text.endswith("\n\n")
    assert not any(line != line.rstrip() for line in text.split("\n"))
