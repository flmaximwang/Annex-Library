"""The shared tool table must drive MCP and the CLI identically.

Each MCP input schema is compared with the argparse flags generated for the
same tool, so a parameter that is added, renamed, retyped or made optional on
one surface fails the test until both agree.
"""

from __future__ import annotations

import argparse
import asyncio
import json

import pytest

from annex_library.server import build_server
from annex_library.tool_table import TOOLS, build_cli_parser, make_tool_callable, parse_cli_args


def _mcp_tools() -> dict:
    return {tool.name: tool for tool in asyncio.run(build_server(None).list_tools())}


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return action.choices


def _schema_arm(prop: dict) -> dict:
    """Return the non-null arm of a schema property (``anyOf`` for optional params)."""
    if "anyOf" in prop:
        arms = [arm for arm in prop["anyOf"] if arm.get("type") != "null"]
        assert len(arms) == 1, prop
        return arms[0]
    return prop


def _schema_type(prop: dict) -> str:
    """Return the non-null JSON type of a schema property."""
    return _schema_arm(prop)["type"]


_PYTHON_TO_JSON = {str: "string", int: "integer", float: "number", json.loads: "object"}


def _flag_type(action: argparse.Action) -> str:
    if isinstance(action, argparse.BooleanOptionalAction):
        return "boolean"
    if type(action).__name__ == "_AppendAction":
        return "array"
    return _PYTHON_TO_JSON[action.type]


def test_table_is_the_source_of_the_registered_mcp_tools():
    tools = _mcp_tools()
    assert [spec.name for spec in TOOLS] == list(tools)
    for spec in TOOLS:
        assert tools[spec.name].title == spec.title
        assert tools[spec.name].description == spec.description


@pytest.mark.parametrize("spec", TOOLS, ids=lambda spec: spec.name)
def test_cli_flags_match_mcp_input_schema(spec):
    tool = _mcp_tools()[spec.name]
    schema = tool.input_schema
    parser = _subcommands(build_cli_parser())[spec.command]
    actions = {action.dest: action for action in parser._actions if action.dest != "help"}

    properties = schema["properties"]
    required = set(schema.get("required", ()))
    assert set(actions) == set(properties)

    for name, prop in properties.items():
        action = actions[name]
        flag = "--" + name.replace("_", "-")
        expected_type = _schema_type(prop)

        assert _flag_type(action) == expected_type, name
        if expected_type == "boolean":
            assert set(action.option_strings) == {flag, "--no-" + flag[2:]}, name
        else:
            assert action.option_strings == [flag], name

        if name in required:
            assert action.required is True, name
            assert prop.get("default", ...) is ..., name
        else:
            assert action.required is False, name
            assert action.default == prop["default"], name

        if expected_type == "array":
            assert _PYTHON_TO_JSON[action.type] == _schema_arm(prop)["items"]["type"], name
        if expected_type == "object":
            assert action.type is json.loads, name


def test_cli_parser_parses_flags_into_handler_arguments():
    spec, kwargs = parse_cli_args(
        [
            "save",
            "--metadata",
            '{"collection": "Misc", "body": "note"}',
            "--staged-files",
            "/tmp/a.pdf",
            "--staged-files",
            "/tmp/b.md",
        ]
    )
    assert spec.name == "annex-lib-save"
    assert kwargs == {
        "metadata": {"collection": "Misc", "body": "note"},
        "staged_files": ["/tmp/a.pdf", "/tmp/b.md"],
        "request_id": None,
        "local": False,
    }

    spec, kwargs = parse_cli_args(["search", "--title", "annex", "--no-include-attachments"])
    assert spec.name == "annex-lib-search"
    assert kwargs["title"] == "annex"
    assert kwargs["include_attachments"] is False
    assert kwargs["limit"] == 20


def test_mcp_callable_keeps_the_tool_error_payload():
    spec = next(spec for spec in TOOLS if spec.name == "annex-lib-check")
    assert make_tool_callable(spec, None)(path="../outside") == {
        "error": {
            "code": "invalid_argument",
            "message": "path must be relative to the Library checkout",
        }
    }
