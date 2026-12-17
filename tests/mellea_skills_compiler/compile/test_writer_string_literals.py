"""Strings rendered by the deterministic writers must evaluate back to the same value."""

from __future__ import annotations

import pytest

from mellea_skills_compiler.compile.writers import config_writer, fixtures_writer


# Multi-line values that a naive triple-quoted literal would break or silently change.
TRICKY_VALUES = [
    'NAME="Ubuntu"\nVERSION="22.04"',  # ends in a double quote
    "ends in a backslash\nsecond line\\",
    "literal backslash-n \\n kept\nsecond line",
    "C:\\path\\file\nnext",  # \f would become a form feed
    'contains """ inside\nsecond line',
    "carriage\r\nreturn",
    "plain\nmulti-line",
    "tab\tinside\nsecond line",
    "form feed\x0c\nsecond line",
    "nul\x00\nsecond line",
    "line separator\u2028\nsecond line",
]


@pytest.mark.parametrize("value", TRICKY_VALUES)
def test_config_writer_string_constant_round_trips(value):
    emission = {
        "constants": [{"name": "VALUE", "value": value, "type": "str", "category": "C1"}]
    }
    namespace: dict = {}
    exec(config_writer.render(emission), namespace)
    assert namespace["VALUE"] == value


@pytest.mark.parametrize("value", TRICKY_VALUES)
def test_config_writer_nested_string_constant_round_trips(value):
    emission = {
        "constants": [
            {"name": "TABLE", "value": {"key": [value]}, "type": "dict", "category": "C1"}
        ]
    }
    namespace: dict = {}
    exec(config_writer.render(emission), namespace)
    assert namespace["TABLE"] == {"key": [value]}


@pytest.mark.parametrize("value", TRICKY_VALUES)
def test_fixtures_writer_input_round_trips(value):
    fixture = {"id": "case", "description": value, "inputs": {"text": value, "all": [value]}}
    namespace: dict = {}
    exec(fixtures_writer.render_fixture(fixture), namespace)
    inputs, fixture_id, description = namespace["make_case"]()
    assert inputs == {"text": value, "all": [value]}
    assert fixture_id == "case"
    assert description == value
