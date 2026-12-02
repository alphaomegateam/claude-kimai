"""Kimai timer guard: block a second running Kimai timer for the same customer.

A native (command) PreToolUse hook shipped with the kimai mod, for the Kimai MCP server
(registered as `kimai`). It checks every call that starts a running timer:
  - mcp__kimai__timer      action=start    (data.project)
  - mcp__kimai__timer      action=restart  (id -> that timesheet's project)
  - mcp__kimai__timesheet  action=create   with no data.end (a running entry)
If a timer is already running for the same customer, it denies the call and names the
running timesheet ID(s), so the agent appends to that timer instead of double-billing.

Override (only when the user asked for overlapping timers on purpose):
  kimai-timer-guard allow <customer_id>
writes a one-shot pass that the next matching start for that customer uses up (10 min TTL).

Config: the mod's own options (url, apiToken or headersHelper, oneTimerPerCustomer),
read from CLAUDE_PLUGIN_OPTION_* env vars when Claude Code passes them, else from
~/.claude/settings.json pluginConfigs["kimai@inline" | "kimai"].options.

Stdlib only; run with /usr/bin/python3 -I. Fails open: if Kimai or the helper cannot be
reached, the call is allowed and a warning is shown.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PLUGIN_KEYS = ("kimai@inline", "kimai")
SETTINGS_FILE = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "settings.json"
STATE_DIR = Path(os.environ.get("KIMAI_GUARD_STATE", Path.home() / ".local/state/kimai-timer-guard"))
ALLOW_TTL_SECS = 600
HTTP_TIMEOUT = 8

TIMER_TOOL = "mcp__kimai__timer"
TIMESHEET_TOOL = "mcp__kimai__timesheet"


class GuardError(Exception):
    pass


# ---------- Kimai access ----------

def options() -> dict:
    """The mod's options: env (CLAUDE_PLUGIN_OPTION_*) over settings.json pluginConfigs."""
    opts: dict = {}
    try:
        configs = json.loads(SETTINGS_FILE.read_text()).get("pluginConfigs") or {}
        for key in reversed(PLUGIN_KEYS):  # "kimai@inline" wins over "kimai"
            opts.update((configs.get(key) or {}).get("options") or {})
    except (OSError, ValueError):
        pass
    for name in ("url", "apiToken", "headersHelper", "oneTimerPerCustomer"):
        env = os.environ.get(f"CLAUDE_PLUGIN_OPTION_{name.upper()}")
        if env not in (None, ""):
            opts[name] = env
    return opts


def enabled(opts: dict) -> bool:
    v = opts.get("oneTimerPerCustomer", True)
    return str(v).strip().lower() not in ("false", "0", "no", "off")


def _headers_from_helper(out: str) -> dict:
    """A helper prints a bare token or a JSON object of headers (same as the mod)."""
    out = out.strip()
    if out.startswith("{"):
        try:
            parsed = json.loads(out)
        except ValueError as e:
            raise GuardError("headers helper printed invalid JSON") from e
        if not isinstance(parsed, dict):
            raise GuardError("headers helper must print a token or a JSON object")
        return {str(k): str(v) for k, v in parsed.items()}
    if not out:
        raise GuardError("headers helper printed nothing")
    return {"Authorization": f"Bearer {out}"}


def auth(opts: dict) -> tuple[str, dict]:
    if os.environ.get("KIMAI_GUARD_URL") and os.environ.get("KIMAI_GUARD_TOKEN"):
        return os.environ["KIMAI_GUARD_URL"], {"Authorization": f"Bearer {os.environ['KIMAI_GUARD_TOKEN']}"}
    url = str(opts.get("url") or "").strip().rstrip("/")
    if url.endswith("/api"):
        url = url[:-4]
    if not url.startswith(("http://", "https://")):
        raise GuardError("the kimai mod has no Kimai url set")
    if opts.get("apiToken"):
        return url, {"Authorization": f"Bearer {str(opts['apiToken']).strip()}"}
    helper = str(opts.get("headersHelper") or "").strip()
    if not helper:
        raise GuardError("the kimai mod has no apiToken or headersHelper set")
    try:
        run = subprocess.run(["/bin/sh", "-c", helper], capture_output=True, text=True,
                             timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GuardError(f"headers helper failed ({type(e).__name__})") from e
    if run.returncode != 0:
        raise GuardError(f"headers helper exited {run.returncode}")
    return url, _headers_from_helper(run.stdout)


class Kimai:
    def __init__(self, url: str, headers: dict):
        self._url, self._headers = url, headers

    def get(self, path: str):
        req = urllib.request.Request(
            f"{self._url}/api{path}",
            # Some proxies (Cloudflare) block urllib's default User-Agent.
            headers={**self._headers, "Accept": "application/json",
                     "User-Agent": "claude-kimai-timer-guard/0.1"},
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            raise GuardError(f"Kimai GET {path} failed: {e}") from e


def _id(v):
    """Kimai returns related entities as a bare id or as an expanded object."""
    if isinstance(v, dict):
        return v.get("id")
    return v


def project_customer(k: Kimai, project, cache: dict) -> tuple[int | None, str]:
    """Return (customer_id, customer_name) for a project id or expanded project object."""
    if isinstance(project, dict) and project.get("customer") is not None:
        cust = project["customer"]
        if isinstance(cust, dict):
            return cust.get("id"), cust.get("name", "")
        pid = project.get("id")
    else:
        pid = _id(project)
    if pid is None:
        return None, ""
    if pid not in cache:
        cache[pid] = k.get(f"/projects/{pid}")
    p = cache[pid]
    cust = p.get("customer")
    if isinstance(cust, dict):
        return cust.get("id"), cust.get("name", "")
    name = p.get("parentTitle") or ""
    return cust, name


# ---------- override passes ----------

def _allow_path(customer_id: int) -> Path:
    return STATE_DIR / f"allow-{customer_id}.json"


def grant(customer_id: int) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = _allow_path(customer_id)
    p.write_text(json.dumps({"customer": customer_id, "expires": time.time() + ALLOW_TTL_SECS}))
    return p


def consume(customer_id: int) -> bool:
    p = _allow_path(customer_id)
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return False
    try:
        p.unlink()
    except OSError:
        pass
    return float(data.get("expires", 0)) > time.time()


def _log(event: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **event}
        with open(STATE_DIR / "decisions.jsonl", "a") as f:
            f.write(json.dumps(event) + "\n")
    except OSError:
        pass


# ---------- hook ----------

def target_project(k: Kimai, tool: str, ti: dict):
    """Return the project the call would start a running timer on, or None if not a start."""
    action = ti.get("action")
    data = ti.get("data") or {}
    if tool == TIMER_TOOL and action == "start":
        return data.get("project")
    if tool == TIMER_TOOL and action == "restart" and ti.get("id") is not None:
        return _id(k.get(f"/timesheets/{int(ti['id'])}").get("project"))
    if tool == TIMESHEET_TOOL and action == "create" and not data.get("end"):
        return data.get("project")
    return None


def is_start_call(tool: str, ti: dict) -> bool:
    action = ti.get("action")
    data = ti.get("data") or {}
    if tool == TIMER_TOOL:
        return action in ("start", "restart")
    if tool == TIMESHEET_TOOL:
        return action == "create" and not data.get("end")
    return False


def decide(payload: dict, k: Kimai | None = None) -> dict | None:
    """Return hook output JSON, or None to allow silently."""
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    if not is_start_call(tool, ti):
        _log({"decision": "skip", "tool": tool, "action": ti.get("action")})
        return None
    try:
        if k is None:
            opts = options()
            if not enabled(opts):
                return None
            k = Kimai(*auth(opts))
        project = target_project(k, tool, ti)
        if project is None:
            return None  # let the MCP report the missing project itself
        cache: dict = {}
        cust_id, cust_name = project_customer(k, project, cache)
        if cust_id is None:
            return None
        running = []
        for ts in k.get("/timesheets/active") or []:
            if ts.get("end"):
                continue
            c_id, _ = project_customer(k, ts.get("project"), cache)
            if c_id == cust_id:
                running.append(ts)
    except GuardError as e:
        _log({"decision": "error", "tool": tool, "error": str(e)})
        return {"systemMessage": f"kimai timer guard: could not check running timers ({e}); call allowed."}

    if not running:
        _log({"decision": "allow", "tool": tool, "customer": cust_id})
        return None
    if consume(cust_id):
        _log({"decision": "override", "tool": tool, "customer": cust_id,
              "running": [t.get("id") for t in running]})
        return None

    lines = []
    for t in running:
        desc = (t.get("description") or "").strip().replace("\n", " ")
        lines.append(f"  - timesheet #{t.get('id')} (started {t.get('begin')})"
                     + (f": {desc[:120]}" if desc else ""))
    who = f"{cust_name} (customer #{cust_id})" if cust_name else f"customer #{cust_id}"
    reason = (
        f"Blocked: a Kimai timer is already running for {who}:\n" + "\n".join(lines) + "\n"
        "Rule: one running timer per customer. Append this task to that timer's description "
        "instead (mcp__kimai__timesheet action=update, id=<timesheet id>, data.description = old + '; ' + new).\n"
        "Override ONLY if the user explicitly asked for overlapping timers for this customer: run "
        f"`kimai-timer-guard allow {cust_id}` (one-shot, 10 min), then retry this call."
    )
    _log({"decision": "deny", "tool": tool, "customer": cust_id,
          "running": [t.get("id") for t in running]})
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def hook_main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    out = decide(payload)
    if out:
        print(json.dumps(out))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "hook":
        return hook_main()
    if len(argv) == 3 and argv[1] == "allow" and argv[2].isdigit():
        p = grant(int(argv[2]))
        _log({"decision": "grant", "customer": int(argv[2])})
        print(f"One-shot overlap pass for customer #{argv[2]} (expires in {ALLOW_TTL_SECS // 60} min): {p}")
        return 0
    print("usage: kimai-timer-guard hook < payload.json\n       kimai-timer-guard allow <customer_id>",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
