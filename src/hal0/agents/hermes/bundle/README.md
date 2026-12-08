# hal0 plugin bundle for Hermes

One plugin, five pieces (`provider`, `memory`, `map`, `runs`, `events`). Each loads
on its own (`health.load_piece`); a piece that raises is reported as
`degraded:<name>` to `POST /api/agents/{name}/plugin-health` and the rest keep
working. The bundle talks to hal0 only through `_http.py`.

The key is read from the file named by `HAL0_AGENT_KEY_FILE` (opened without
following a symlink; a regular file owned by the calling account with no group
or other permission bits, else nothing is sent and the call fails naming the check), and sent
only to `HAL0_API_BASE`, only in the `Authorization` header. A redirect is an
error. Other variables read: `HAL0_AGENT_NAME`, `HAL0_PROJECT`, `HAL0_RUN_ID`.

## Hermes contract (task F0)

Read at `NousResearch/hermes-agent` v0.23.3, commit `caafe538` (the pin in
`pyproject.toml`, `[tool.hal0.upstream-hermes]`). All confirmed in source.

| Hook | Fired at | Keyword arguments |
| --- | --- | --- |
| `on_session_start` | `agent/conversation_loop.py:963` | `session_id, model, platform` |
| `pre_tool_call` | `hermes_cli/plugins.py:1149` (called from `model_tools.py:807`) | `tool_name, args, middleware_trace`, ids `task_id, session_id, tool_call_id, turn_id, api_request_id, conversation_id` (`model_tools.py:665-679`) |
| `post_tool_call` | `model_tools.py:717` | `tool_name, args, result`, the same ids, `duration_ms, status, error_type, error_message, middleware_trace` |
| `post_llm_call` | `agent/turn_finalizer.py:506` | `session_id, task_id, turn_id, user_message, assistant_response, conversation_history, model, platform, ...` |
| `on_session_end` | `agent/turn_finalizer.py:915` | `session_id, task_id, turn_id, completed, failed, interrupted, turn_exit_reason, model, platform` (no transcript) |
| `subagent_start` | `tools/delegate_tool.py:398` | `parent_session_id, parent_turn_id, parent_subagent_id, child_session_id, child_subagent_id, child_role, child_goal` |
| `subagent_stop` | `tools/delegate_tool_results.py:381` | `parent_session_id, parent_turn_id, child_session_id, child_role, child_summary, child_status, tool_call_history, duration_ms` |
| `pre_approval_request` | `tools/approval.py:1151` (CLI prompt path only) | `command, description, pattern_key, pattern_keys, session_key, surface` |

Differences from the plan:

- There is no `on_tool_start` hook. `pre_tool_call` is the start event and
  `post_tool_call` carries `duration_ms`. `events.py` uses those.
- `on_session_end` has no transcript. `memory.py` keeps the last
  `conversation_history` from `post_llm_call` per session and sends it at the end.
- `pre_approval_request` fires only on the interactive CLI path. Approvals for
  runs go through hal0's run routes, so the bundle does not hook it.
- Hermes has no plugin API version number; compatibility is a behaviour contract
  (`plugins/AGENTS.md:151`). `hermes_plugin_api` in `plugin.yaml` is the pinned
  release, `0.23.3`.
- `/v1/runs/{id}/events` does emit `tool.started` and `tool.completed`
  (`gateway/platforms/api_server_runs.py:142-143`, `:1124`), so the session API
  fallback is not needed for tool activity.
