"""Tolerant text tool-call parsing for the shared tool loop.

A chat slot whose llama-server runs WITHOUT ``--jinja`` never parses the tool
grammar, so a model emits its tool call as text (leaking into the bubble) rather
than the OpenAI-native ``tool_calls`` field. ``parse_text_tool_calls`` recovers
those — but only when the extracted name is a real surfaced tool, so ordinary
prose is never mistaken for a call.
"""

from __future__ import annotations

import json
from typing import Any

from hal0.toolloop.engine import extract_tool_calls, parse_text_tool_calls, split_thinking

_KNOWN = frozenset({"get_board", "get_task"})


def test_tool_call_xml_block_json_body() -> None:
    text = 'Sure.\n<tool_call>{"name": "get_board", "arguments": {}}</tool_call>'
    calls, cleaned = parse_text_tool_calls(text, _KNOWN)
    assert [c["name"] for c in calls] == ["get_board"]
    assert calls[0]["arguments"] == {}
    assert "<tool_call>" not in cleaned and cleaned.strip() == "Sure."


def test_nested_function_tag_with_args() -> None:
    text = '<tool_call><function=get_task>{"task_id": "7"}</function></tool_call>'
    calls, cleaned = parse_text_tool_calls(text, _KNOWN)
    assert calls[0]["name"] == "get_task"
    assert calls[0]["arguments"] == {"task_id": "7"}
    assert cleaned == ""


def test_fenced_json_block() -> None:
    text = 'Let me look.\n```json\n{"name": "get_board", "arguments": {}}\n```'
    calls, cleaned = parse_text_tool_calls(text, _KNOWN)
    assert calls[0]["name"] == "get_board"
    assert "```" not in cleaned


def test_whole_content_json_object() -> None:
    text = '{"name": "get_board", "arguments": {}}'
    calls, cleaned = parse_text_tool_calls(text, _KNOWN)
    assert calls[0]["name"] == "get_board"
    assert cleaned == ""


def test_unknown_tool_name_is_not_a_call() -> None:
    # Safety: prose that happens to look call-ish but names no real tool must
    # pass through untouched — no false-positive tool execution.
    text = '<tool_call>{"name": "launch_missiles", "arguments": {}}</tool_call>'
    calls, cleaned = parse_text_tool_calls(text, _KNOWN)
    assert calls == []
    assert cleaned == text


def test_plain_prose_passes_through() -> None:
    text = "The board has three columns: todo, doing, done."
    calls, cleaned = parse_text_tool_calls(text, _KNOWN)
    assert calls == []
    assert cleaned == text


def test_call_with_surrounding_prose_keeps_prose() -> None:
    text = 'Checking the board now. <tool_call>{"name":"get_board","arguments":{}}</tool_call> One sec.'
    calls, cleaned = parse_text_tool_calls(text, _KNOWN)
    assert [c["name"] for c in calls] == ["get_board"]
    assert "Checking the board now." in cleaned and "One sec." in cleaned
    assert "get_board" not in cleaned


def test_empty_known_names_disables_parsing() -> None:
    text = '<tool_call>{"name": "get_board", "arguments": {}}</tool_call>'
    calls, cleaned = parse_text_tool_calls(text, frozenset())
    assert calls == [] and cleaned == text


def _tool_call_response(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
            }
        ]
    }


def _final_response(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def test_split_thinking_unterminated_tag() -> None:
    thinking, visible = split_thinking("<think>still going")
    assert thinking == "still going"
    assert visible == ""


def test_split_thinking_closing_tag_only() -> None:
    """R1-style chat templates prefill the opening <think>, so the completion
    can carry only the closing tag — everything before it is reasoning."""
    thinking, visible = split_thinking("chain of thought here</think>the reply")
    assert thinking == "chain of thought here"
    assert visible == "the reply"


def test_split_thinking_passthrough_without_tags() -> None:
    thinking, visible = split_thinking("plain reply")
    assert thinking == ""
    assert visible == "plain reply"


def test_extract_tool_calls_parses_string_args() -> None:
    resp = _tool_call_response("move_task", {"task_id": "t1", "status": "done"}, "c1")
    calls = extract_tool_calls(resp)
    assert calls[0]["name"] == "move_task"
    assert calls[0]["arguments"] == {"task_id": "t1", "status": "done"}


def test_extract_tool_calls_empty_when_none() -> None:
    assert extract_tool_calls(_final_response("hi")) == []
