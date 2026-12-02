"""Offline tests for the timer guard: /usr/bin/python3 -I tests/test_timer_guard.py"""

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "hooks"
os.environ["KIMAI_GUARD_STATE"] = tempfile.mkdtemp()
sys.path.insert(0, str(ROOT))
import timer_guard as g  # noqa: E402


class FakeKimai:
    def __init__(self, projects, active, timesheets=None):
        self.projects, self.active, self.timesheets = projects, active, timesheets or {}

    def get(self, path):
        if path == "/timesheets/active":
            return self.active
        if path.startswith("/projects/"):
            return self.projects[int(path.rsplit("/", 1)[1])]
        if path.startswith("/timesheets/"):
            return self.timesheets[int(path.rsplit("/", 1)[1])]
        raise AssertionError(path)


PROJECTS = {27: {"id": 27, "customer": 2, "parentTitle": "Creative People, Inc."},
            40: {"id": 40, "customer": 33, "parentTitle": "Avondale Entertainment"}}
RUNNING_CP = [{"id": 2150, "begin": "2026-12-02T09:00:00", "end": None, "description": "CP-973",
               "project": {"id": 27, "name": "CP Dev", "customer": {"id": 2, "name": "Creative People, Inc."}}}]


def start(project, tool="mcp__kimai__timer", **extra):
    if tool == "mcp__kimai__timer":
        return {"tool_name": tool, "tool_input": {"action": "start", "data": {"project": project, "activity": 1}}}
    return {"tool_name": tool, "tool_input": {"action": "create", "data": {"project": project, "activity": 1, **extra}}}


def denied(out):
    return bool(out) and out.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def test_same_customer_denied():
    out = g.decide(start(27), FakeKimai(PROJECTS, RUNNING_CP))
    assert denied(out), out
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "#2150" in reason and "kimai-timer-guard allow 2" in reason


def test_other_customer_allowed():
    assert g.decide(start(40), FakeKimai(PROJECTS, RUNNING_CP)) is None


def test_no_running_allowed():
    assert g.decide(start(27), FakeKimai(PROJECTS, [])) is None


def test_bare_id_project_in_active():
    active = [{"id": 2151, "begin": "x", "end": None, "project": 27}]
    assert denied(g.decide(start(27), FakeKimai(PROJECTS, active)))


def test_timesheet_create_running_denied_completed_allowed():
    k = FakeKimai(PROJECTS, RUNNING_CP)
    assert denied(g.decide(start(27, "mcp__kimai__timesheet"), k))
    assert g.decide(start(27, "mcp__kimai__timesheet", end="2026-12-02T10:00:00"), k) is None


def test_restart_uses_timesheet_project():
    k = FakeKimai(PROJECTS, RUNNING_CP, {2100: {"id": 2100, "project": 27}})
    p = {"tool_name": "mcp__kimai__timer", "tool_input": {"action": "restart", "id": 2100}}
    assert denied(g.decide(p, k))


def test_non_start_calls_ignored():
    for ti in ({"action": "stop", "id": 1}, {"action": "active"}):
        assert g.decide({"tool_name": "mcp__kimai__timer", "tool_input": ti}, None) is None
    assert g.decide({"tool_name": "mcp__kimai__timesheet", "tool_input": {"action": "list"}}, None) is None


def test_override_is_one_shot():
    k = FakeKimai(PROJECTS, RUNNING_CP)
    g.grant(2)
    assert g.decide(start(27), k) is None
    assert denied(g.decide(start(27), k))


def test_expired_override_denied():
    k = FakeKimai(PROJECTS, RUNNING_CP)
    g.grant(2)
    p = g._allow_path(2)
    p.write_text('{"customer": 2, "expires": %f}' % (time.time() - 1))
    assert denied(g.decide(start(27), k))


def test_kimai_error_fails_open():
    class Broken:
        def get(self, path):
            raise g.GuardError("down")
    out = g.decide(start(27), Broken())
    assert out and "systemMessage" in out and "hookSpecificOutput" not in out


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except AssertionError as e:
                fails += 1
                print(f"FAIL {name}: {e}")
    sys.exit(1 if fails else 0)
