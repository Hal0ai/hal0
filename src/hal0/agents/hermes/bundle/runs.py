"""Run tools: start, wait on, steer and answer delegated runs.

hal0's own refusal reason comes back to the model verbatim, so a 403 says why.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from . import _http


def _tool(fn: Callable[[dict[str, Any]], Any]) -> Callable[..., str]:
    def handler(args: dict[str, Any], **_: Any) -> str:
        try:
            return json.dumps(fn(args))
        except _http.Hal0Error as exc:
            return json.dumps({"error": exc.message, "status": exc.status})
        except _http.KeyFileError as exc:
            return json.dumps({"error": str(exc)})
        except KeyError as exc:
            # A call without a required argument: tell the model which one, so it can retry.
            return json.dumps({"error": f"missing argument: {exc.args[0]}"})

    return handler


def _run(args: dict[str, Any]) -> Any:
    body = {"agent": args["agent"], "task": args["task"], "writes": bool(args.get("writes", False))}
    if args.get("project"):
        body["project"] = args["project"]
    return _http.call("POST", "/api/runs", body)


def _wait(args: dict[str, Any]) -> Any:
    timeout = float(args.get("timeout_s") or 30.0)
    return _http.call(
        "GET",
        f"/api/runs/{_http.quote(args['run_id'])}/wait?timeout_s={timeout}",
        timeout=timeout + 5.0,
    )


def _steer(args: dict[str, Any]) -> Any:
    return _http.call(
        "POST", f"/api/runs/{_http.quote(args['run_id'])}/steer", {"text": args["text"]}
    )


def _schema(
    name: str, description: str, props: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": props, "required": required},
    }


_S = {"type": "string"}
TOOLS = (
    (
        _schema(
            "hal0_run",
            "Start a run on another agent.",
            {"agent": _S, "task": _S, "project": _S, "writes": {"type": "boolean"}},
            ["agent", "task"],
        ),
        _run,
    ),
    (
        _schema(
            "hal0_wait",
            "Wait for a run to finish or ask.",
            {"run_id": _S, "timeout_s": {"type": "number"}},
            ["run_id"],
        ),
        _wait,
    ),
    (
        _schema(
            "hal0_steer",
            "Send a run more instructions.",
            {"run_id": _S, "text": _S},
            ["run_id", "text"],
        ),
        _steer,
    ),
    # A run's question is answered through the same steer route; hal0 has no
    # separate answer route in this tree.
    (
        _schema(
            "hal0_answer",
            "Answer a run's question.",
            {"run_id": _S, "text": _S},
            ["run_id", "text"],
        ),
        _steer,
    ),
)


def register(ctx: Any) -> None:
    for schema, fn in TOOLS:
        ctx.register_tool(schema["name"], "hal0", schema, _tool(fn))
