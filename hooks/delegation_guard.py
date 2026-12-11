"""delegation-guard: keep the main model on thinking, push grunt work to cheap subagents.

The main model (e.g. Opus) interprets, asks, plans and designs. Searching,
reading, verifying and mechanical edits go to subagents on haiku / sonnet.

Events (one script, dispatched on hook_event_name):
  UserPromptSubmit  Inject the routing policy. Switch on BIG mode for handoffs,
                    plan files, long prompts or #delegate.
  PreToolUse Agent  No model given -> pick one from the subagent type
                    (haiku for read-only types, sonnet otherwise). An explicit
                    model is never overridden. Resets all budgets.
  PreToolUse other  Every tool call on the main thread is classified as
                    read / edit / action / ignore. Built-in tools are known;
                    MCP tools (mcp__<server>__<tool>) are classified from the
                    verbs in their name, overridable in config.
                      normal mode: one reminder per class when its nudge is hit.
                      BIG mode:    calls past a class budget are DENIED until
                                   the model spawns a subagent.

Config (JSON, later files override earlier; all keys optional):
  <plugin>/delegation-guard.default.json
  ~/.claude/delegation-guard.json
  <project>/.claude/delegation-guard.json
Opt out: #inline or #nodelegate in a prompt, or a file <project>/.claude/no-delegate.
Never raises: any error -> exit 0 silently, so tools never break.
"""
import fnmatch
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULTS = {
    "big_chars": 1200,
    "big_patterns": [r"handoff", r"hand-off", r"-plan\.md", r"docs[/\\]handoffs", r"#delegate"],
    "optout_tags": ["#inline", "#nodelegate"],
    "budgets": {"read": 4, "edit": 4, "action": 12},   # BIG mode, per spawn
    "nudges": {"read": 4, "edit": 0, "action": 8},     # normal mode, 0 = off
    "builtin": {
        "read": ["Read", "Grep", "Glob", "Bash", "PowerShell", "WebFetch", "WebSearch", "LSP"],
        "edit": ["Edit", "Write", "NotebookEdit"],
    },
    "mcp": {
        # fnmatch patterns on the full tool name, checked before the verb heuristics
        "read_tools": [],
        "edit_tools": [],
        "action_tools": [],
        "ignore_tools": [],
        # fnmatch patterns on the server name; never counted
        "ignore_servers": ["ccd_*", "visualize", "scheduled-tasks", "mcp-registry"],
        # verb heuristics: name split on _ - . and camelCase
        "edit_verbs": ["edit", "write", "create", "update", "delete", "remove", "insert",
                       "patch", "replace", "rename", "move", "set", "save", "upload",
                       "append", "modify", "apply", "commit", "push"],
        "action_verbs": ["execute", "exec", "run", "start", "stop", "play", "launch",
                         "deploy", "send", "post", "publish", "click", "navigate",
                         "capture", "screenshot", "build", "trigger", "invoke",
                         "batch", "multi"],
        "read_verbs": ["read", "get", "list", "search", "grep", "find", "query", "inspect",
                       "fetch", "describe", "show", "view", "status", "logs", "log",
                       "console", "tree", "lookup", "peek", "count", "info", "explain"],
        "unknown": "action",   # class for MCP tools with no known verb: action | ignore
    },
    "agents": {
        "haiku_types": ["Explore", "web-fetch", "claude-code-guide",
                        "caveman:cavecrew-investigator"],
        "keep_types": ["fork", "Plan"],   # never touch the model
        "default_model": "sonnet",
    },
    "policy_extra": "",
}

POLICY = """\
STANDING REQUEST FROM THE OWNER (counts as the user explicitly asking for subagents):
Route these tasks to a subagent with the named model. Do not do them inline on the main model.

ALWAYS HAIKU (subagent_type Explore, model "haiku"):
- Find where something is defined, used or called; map a folder or project.
- Any search likely to need more than 3 read/search calls, built-in or MCP.
- Read and summarize logs, build/test output, console output, stack traces, large files.
- Verify a finished change: run tests/build/lint or an MCP check and report pass/fail.
- Fetch and summarize web pages or docs (web-fetch).

ALWAYS SONNET (subagent_type general-purpose, model "sonnet"):
- Mechanical edits across several files or MCP objects: renames, find/replace, import fixes.
- Boilerplate or tests written from a clear spec.
- Lint/format/type-error fixes, dependency or config bumps.
- Code review of a diff.
- Git chores, browser chores, posting content.
- Repetitive MCP action loops (run, check, adjust) once the fix is decided.

KEEP ON THE MAIN THREAD:
- Interpreting the owner's words, asking questions, planning, design, architecture,
  visuals, animation, hard debugging, decisions.
- Anything needing 3 or fewer tool calls, a file already in context, or one tiny known edit.

Rules: one subagent per independent chunk, max 3 per turn. Send minimal context; ask for a compressed answer.
Opt out: #inline in the prompt."""

BIG_POLICY = """

BIG TASK MODE IS ON FOR THIS TURN (handoff, plan or long prompt). You are the orchestrator.
1. Interpret the request yourself. Ask the owner if anything is unclear. Plan.
2. Write the task list with a model per step (haiku / sonnet / main).
3. Every haiku or sonnet step goes to an Agent call with that model. You do only
   the main steps (design, judgement, hard debugging) and review subagent results.
ENFORCED: on the main thread, more than {read} reads, {edit} edits or {action} MCP/run
actions without an Agent spawn are denied until you delegate. Questions to the
owner, planning and skills are never counted."""

DENY_HINT = {
    "read": "Delegate the rest of the search/read/verify work: Agent subagent_type "
            "Explore (haiku).",
    "edit": "Hand the remaining mechanical edits to Agent subagent_type "
            "general-purpose (sonnet) with an exact spec.",
    "action": "Hand repetitive MCP actions or run/verify loops to Agent subagent_type "
              "general-purpose (sonnet) with an exact spec, or lookups to Explore (haiku).",
}
LABEL = {"read": "reads/commands", "edit": "edits", "action": "MCP/run actions"}


# ---------- config ----------

def merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            merge(base[k], v)
        else:
            base[k] = v
    return base


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def load_config(cwd):
    cfg = json.loads(json.dumps(DEFAULTS))
    paths = [os.path.join(os.path.dirname(HERE), "delegation-guard.default.json"),
             os.path.join(os.path.expanduser("~"), ".claude", "delegation-guard.json")]
    if cwd:
        paths.append(os.path.join(cwd, ".claude", "delegation-guard.json"))
    for p in paths:
        merge(cfg, load_json(p))
    return cfg


# ---------- state ----------

def state_path(session_id):
    base = os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.join(
        os.path.expanduser("~"), ".claude", "delegation-guard-state")
    os.makedirs(base, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id or "default")
    return os.path.join(base, f"{safe}.json")


def save(path, st):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(st, f)
    except Exception:
        pass


# ---------- classification ----------

def words(name):
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [w for w in re.split(r"[_\-.\s]+", name.lower()) if w]


def any_match(name, patterns):
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def classify(tool, cfg):
    """Return 'read' | 'edit' | 'action' | None (not counted)."""
    b = cfg["builtin"]
    if tool in b["read"]:
        return "read"
    if tool in b["edit"]:
        return "edit"
    if not tool.startswith("mcp__"):
        return None   # AskUserQuestion, Skill, plan tools, etc.
    m = cfg["mcp"]
    parts = tool.split("__", 2)
    server = parts[1] if len(parts) > 1 else ""
    short = parts[2] if len(parts) > 2 else ""
    if any_match(tool, m["ignore_tools"]) or any_match(server, m["ignore_servers"]):
        return None
    for cls in ("read", "edit", "action"):
        if any_match(tool, m[f"{cls}_tools"]):
            return cls
    ws = set(words(short))
    if ws & set(m["edit_verbs"]):
        return "edit"
    if ws & set(m["action_verbs"]):
        return "action"
    if ws & set(m["read_verbs"]):
        return "read"
    return None if m.get("unknown") == "ignore" else "action"


# ---------- output ----------

def out(obj):
    sys.stdout.write(json.dumps(obj))
    sys.exit(0)


def pre(**kw):
    out({"hookSpecificOutput": dict(hookEventName="PreToolUse", **kw)})


# ---------- main ----------

def main():
    data = json.load(sys.stdin)
    event = data.get("hook_event_name", "")
    cwd = data.get("cwd") or ""
    cfg = load_config(cwd)
    path = state_path(data.get("session_id"))

    if event == "UserPromptSubmit":
        raw = data.get("prompt") or ""
        low = raw.lower()
        optout = any(t in low for t in cfg["optout_tags"]) or (
            bool(cwd) and os.path.exists(os.path.join(cwd, ".claude", "no-delegate")))
        big = (not optout) and (
            len(raw) > cfg["big_chars"]
            or any(re.search(p, raw, re.I) for p in cfg["big_patterns"]))
        save(path, {"read": 0, "edit": 0, "action": 0, "optout": optout, "big": big})
        if optout:
            sys.exit(0)
        text = POLICY + (BIG_POLICY.format(**cfg["budgets"]) if big else "")
        if cfg.get("policy_extra"):
            text += "\n\n" + cfg["policy_extra"]
        out({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                    "additionalContext": text}})

    if event != "PreToolUse":
        sys.exit(0)
    if data.get("agent_id") or data.get("agent_type"):
        sys.exit(0)   # inside a subagent: leave it alone

    tool = data.get("tool_name", "")
    tin = data.get("tool_input") or {}
    st = load_json(path)

    if tool in ("Agent", "Task"):
        st.update(read=0, edit=0, action=0)
        save(path, st)
        a = cfg["agents"]
        atype = tin.get("subagent_type") or "general-purpose"
        if tin.get("model") or atype in a["keep_types"]:
            sys.exit(0)
        model = "haiku" if atype in a["haiku_types"] else a["default_model"]
        pre(permissionDecision="allow",
            permissionDecisionReason=f"delegation-guard: {atype} -> {model}",
            updatedInput=dict(tin, model=model))

    if st.get("optout"):
        sys.exit(0)
    cls = classify(tool, cfg)
    if not cls:
        sys.exit(0)

    st[cls] = st.get(cls, 0) + 1
    save(path, st)
    n = st[cls]

    if st.get("big"):
        limit = cfg["budgets"].get(cls, 0)
        if limit and n > limit:
            pre(permissionDecision="deny",
                permissionDecisionReason=(
                    f"delegation-guard BIG mode: {limit} {LABEL[cls]} on the main thread "
                    f"since the last subagent. {DENY_HINT[cls]} Budget resets after the spawn."))
        sys.exit(0)

    nudge = cfg["nudges"].get(cls, 0)
    if nudge and n == nudge:
        pre(additionalContext=(
            f"delegation-guard: {n} {LABEL[cls]} inline this turn. If more remain, "
            f"{DENY_HINT[cls][0].lower() + DENY_HINT[cls][1:]} If 1-2 calls from done, carry on."))
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)
