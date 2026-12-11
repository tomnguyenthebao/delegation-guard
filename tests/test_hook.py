"""Run: python tests/test_hook.py  (no dependencies)."""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, "hooks", "delegation_guard.py")
sys.path.insert(0, os.path.join(ROOT, "hooks"))
import delegation_guard as dg  # noqa: E402

STATE = tempfile.mkdtemp()
CWD = tempfile.mkdtemp()
fails = 0


def run(event, **kw):
    data = dict(hook_event_name=event, session_id="t", cwd=CWD, **kw)
    env = dict(os.environ, CLAUDE_PLUGIN_DATA=STATE)
    p = subprocess.run([sys.executable, HOOK], input=json.dumps(data),
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}


def prompt(text):
    return run("UserPromptSubmit", prompt=text)


def tool(name, **tin):
    return run("PreToolUse", tool_name=name, tool_input=tin)


def check(label, cond):
    global fails
    print(("ok   " if cond else "FAIL ") + label)
    fails += not cond


# classification
cfg = dg.load_config(CWD)
for name, want in [
    ("Read", "read"), ("Edit", "edit"), ("AskUserQuestion", None), ("Skill", None),
    ("mcp__Roblox_Studio__script_read", "read"),
    ("mcp__Roblox_Studio__search_game_tree", "read"),
    ("mcp__Roblox_Studio__get_console_output", "read"),
    ("mcp__Roblox_Studio__multi_edit", "action"),   # from delegation-guard.default.json
    ("mcp__Roblox_Studio__screen_capture", "action"),
    ("mcp__studio-context__query", "read"),
    ("mcp__Roblox_Studio__execute_luau", "action"),
    ("mcp__Roblox_Studio__start_stop_play", "action"),
    ("mcp__github__createPullRequest", "edit"),
    ("mcp__github__listIssues", "read"),
    ("mcp__Claude_Browser__navigate", "action"),
    ("mcp__ccd_turn__update_plan", None),
    ("mcp__weird__frobnicate", "action"),
]:
    check(f"classify {name} -> {want}", dg.classify(name, cfg) == want)

# agent model defaulting
check("Explore -> haiku", tool("Agent", subagent_type="Explore").get("updatedInput", {}).get("model") == "haiku")
check("general-purpose -> sonnet", tool("Agent", subagent_type="general-purpose").get("updatedInput", {}).get("model") == "sonnet")
check("explicit model kept", tool("Agent", subagent_type="Explore", model="opus") == {})
check("fork untouched", tool("Agent", subagent_type="fork") == {})

# normal mode: nudge, never deny
check("normal prompt has no BIG mode", "BIG TASK" not in prompt("fix typo").get("additionalContext", ""))
res = [tool("Read") for _ in range(6)]
check("normal: nudge on 4th read", "additionalContext" in res[3])
check("normal: never denies", all(r.get("permissionDecision") != "deny" for r in res))

# BIG mode via handoff path
check("handoff prompt -> BIG", "BIG TASK" in prompt("docs/handoffs/x.md continue").get("additionalContext", ""))
res = [tool("mcp__Roblox_Studio__script_read") for _ in range(5)]
check("BIG: 5th MCP read denied", res[4].get("permissionDecision") == "deny")
check("BIG: AskUserQuestion not counted", tool("AskUserQuestion") == {})
tool("Agent", subagent_type="Explore")
check("BIG: spawn resets budget", tool("Read") == {})
res = [tool("mcp__Roblox_Studio__execute_luau") for _ in range(13)]
check("BIG: 13th MCP action denied, 12th allowed", res[11] == {} and res[12].get("permissionDecision") == "deny")

# BIG mode via length
check("long prompt -> BIG", "BIG TASK" in prompt("a" * 1300).get("additionalContext", ""))

# opt-outs
check("#inline -> silent", prompt("handoff.md continue #inline") == {})
check("#inline: no deny", all(tool("Read") == {} for _ in range(6)))
os.makedirs(os.path.join(CWD, ".claude"))
open(os.path.join(CWD, ".claude", "no-delegate"), "w").close()
check("no-delegate file -> silent", prompt("handoff.md continue") == {})
os.remove(os.path.join(CWD, ".claude", "no-delegate"))

# project config override
with open(os.path.join(CWD, ".claude", "delegation-guard.json"), "w") as f:
    json.dump({"mcp": {"action_tools": ["mcp__Roblox_Studio__multi_edit"]}}, f)
check("project config overrides verb", dg.classify("mcp__Roblox_Studio__multi_edit", dg.load_config(CWD)) == "action")

# bad input never breaks tools
p = subprocess.run([sys.executable, HOOK], input="garbage", capture_output=True, text=True)
check("garbage input -> exit 0", p.returncode == 0 and not p.stdout)

print(f"\n{fails} failed")
sys.exit(1 if fails else 0)
