# delegation-guard

A Claude Code plugin that keeps your main model (e.g. Opus) on the thinking:
interpreting what you asked, asking questions, planning and design. Grunt work
(searching, reading logs, verifying, mechanical edits, repetitive MCP calls)
goes to cheap subagents on **haiku** or **sonnet**.

It works with **any MCP server**. MCP tools are classified from the verbs in
their names, and you can override that per project.

## Install

```
/plugin marketplace add tomnguyenthebao/delegation-guard
/plugin install delegation-guard@delegation-guard
```

Needs Python 3 on `PATH` (`python3` or `python`). No other dependencies.

## What it does

| Event | Behaviour |
|---|---|
| Every prompt | Injects a routing policy: which tasks always go to haiku, which to sonnet, what stays on the main model. |
| `Agent` call with no model | Sets `model` from the subagent type: `Explore`, `web-fetch`, `claude-code-guide` get haiku; everything else gets sonnet. `fork` and `Plan` are left alone. An explicit model is never overridden. |
| Other tool calls (main thread only) | Each call is counted as **read**, **edit** or **action**. Normal prompts get one reminder per class. |
| **BIG mode** | Switches on when the prompt mentions a handoff or plan file, is longer than 1200 characters, or contains `#delegate`. The main model is told to orchestrate, and calls past a budget are **denied** until it spawns a subagent. Spawning resets every budget. |

Questions to the user (`AskUserQuestion`), skills and planning tools are never
counted, so asking questions and planning are never blocked.

### Classification

- Built-ins: `Read`, `Grep`, `Glob`, `Bash`, `PowerShell`, `WebFetch`, `WebSearch` are reads; `Edit`, `Write`, `NotebookEdit` are edits.
- MCP tools (`mcp__<server>__<tool>`): the tool name is split into words (`_`, `-`, camelCase). Edit verbs win over action verbs, which win over read verbs:
  - edit: `edit write create update delete insert patch replace rename move set save upload ...`
  - action: `execute run start stop play launch deploy send post publish click navigate capture build ...`
  - read: `read get list search grep find query inspect fetch describe view status logs console ...`
  - no known verb: counted as an action (set `"unknown": "ignore"` to skip these).
- Ignored servers by default: `ccd_*`, `visualize`, `scheduled-tasks`, `mcp-registry`.

Default budgets in BIG mode, per spawn: 4 reads, 4 edits, 12 actions.

## Configure

All keys are optional. Files are merged in this order, later files winning:

1. `delegation-guard.default.json` in the plugin folder
2. `~/.claude/delegation-guard.json`
3. `<project>/.claude/delegation-guard.json`

```json
{
  "big_chars": 1200,
  "budgets": { "read": 4, "edit": 4, "action": 12 },
  "nudges":  { "read": 4, "edit": 0, "action": 8 },
  "mcp": {
    "read_tools":   ["mcp__myserver__weird_lookup"],
    "action_tools": ["mcp__Roblox_Studio__multi_edit"],
    "ignore_servers": ["ccd_*", "my-harmless-server"],
    "unknown": "action"
  },
  "agents": { "haiku_types": ["Explore", "my-locator-agent"], "default_model": "sonnet" },
  "policy_extra": "Project note appended to the policy text."
}
```

Patterns use shell-style wildcards (`*`, `?`). See `examples/roblox-studio.json`.

## Opt out

- Add `#inline` (or `#nodelegate`) to a prompt: no policy, no nudges, no denies for that turn.
- Create an empty file `<project>/.claude/no-delegate` to turn it off in that project.

## Limits

- The policy is advice. Only the BIG-mode budgets are enforced, by denying tool calls.
- It never changes the main model. Pick that yourself (`/model`).
- Subagents themselves are never counted or blocked.

## Test

```
python tests/test_hook.py
```

## License

MIT
