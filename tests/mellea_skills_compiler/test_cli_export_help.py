"""Test that the export command's --help lists the pi target."""

import re

from typer.testing import CliRunner

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

from mellea_skills_compiler.cli import app

runner = CliRunner()


def test_export_help_lists_pi_target():
    result = runner.invoke(app, ["export", "--help"])
    assert result.exit_code == 0
    plain = _ANSI_RE.sub("", result.stdout)
    normalized = " ".join(plain.replace("│", " ").split())
    assert "claude-code | mcp | pi" in normalized
