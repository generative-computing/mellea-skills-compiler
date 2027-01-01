"""Tests for the MCP export target."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

from mellea_skills_compiler.export.exporter import Invocation, run_export
from mellea_skills_compiler.export.targets.mcp import _render_pyproject_toml


def _make_compiled_skill(tmp_path: Path, *, with_scripts: bool = False) -> Path:
    skill_dir = tmp_path / "demo_skill"
    pkg_dir = skill_dir / "demo_skill_mellea"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "pipeline.py").write_text(
        "def run_pipeline(query: str) -> str:\n    return query\n",
        encoding="utf-8",
    )
    (pkg_dir / "melleafy.json").write_text(
        json.dumps(
            {
                "manifest_version": "1.0.0",
                "package_name": "demo_skill_mellea",
                "entry_module": "pipeline",
                "entry_signature": "def run_pipeline(query: str) -> str",
                "modality": "synchronous_oneshot",
            }
        ),
        encoding="utf-8",
    )
    if with_scripts:
        scripts_dir = skill_dir / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    return skill_dir


@pytest.mark.parametrize(
    "description",
    [
        'Answers "how do I" questions, e.g. "reset my password"',
        r"Reads C:\new\xls files",
        'Rewrites """docstrings""" of a module',
    ],
)
def test_server_py_keeps_description(tmp_path: Path, description: str):
    skill_dir = _make_compiled_skill(tmp_path)
    manifest_path = skill_dir / "demo_skill_mellea" / "melleafy.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entry_signature"] = "run_pipeline(query: str) -> str"
    manifest["categories_resolved"] = {
        "c1_identity": {"entries": [{"name": "demo_skill", "description": description}]}
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    out_dir = tmp_path / "out"
    run_export(
        Invocation(package_path=skill_dir, target="mcp", out_path=out_dir, force=True)
    )

    tree = ast.parse((out_dir / "server.py").read_text(encoding="utf-8"))
    (tool,) = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    assert ast.get_docstring(tool) == description


@pytest.mark.parametrize(
    "declared_env_vars",
    [
        ["API_KEY\nINJECTED = 1"],
        ["API_KEY\rINJECTED = 1"],
        ["API_KEY\r\nimport os; os.system('echo pwned')"],
        [{"name": "API_KEY\nINJECTED = 1"}],
        ["API_KEY\x00OTHER"],
        ["API_KEY\u2028INJECTED = 1"],
    ],
)
def test_server_py_declared_env_vars_cannot_inject_code(
    tmp_path: Path, declared_env_vars: list
):
    """Regression test for #167: newlines or control chars in declared_env_vars
    must stay inside the comment line and never inject code into server.py."""
    skill_dir = _make_compiled_skill(tmp_path)
    manifest_path = skill_dir / "demo_skill_mellea" / "melleafy.json"
    base_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_manifest["entry_signature"] = "run_pipeline(query: str) -> str"

    manifest_path.write_text(json.dumps(base_manifest), encoding="utf-8")
    baseline_dir = tmp_path / "baseline"
    run_export(
        Invocation(
            package_path=skill_dir, target="mcp", out_path=baseline_dir, force=True
        )
    )
    baseline_src = (baseline_dir / "server.py").read_text(encoding="utf-8")
    baseline_dump = ast.dump(ast.parse(baseline_src))

    manifest = dict(base_manifest, declared_env_vars=declared_env_vars)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    out_dir = tmp_path / "out"
    run_export(
        Invocation(package_path=skill_dir, target="mcp", out_path=out_dir, force=True)
    )

    server_src = (out_dir / "server.py").read_text(encoding="utf-8")
    assert ast.dump(ast.parse(server_src)) == baseline_dump
    assert len(server_src.splitlines()) == len(baseline_src.splitlines()) + 2
    comment_lines = [
        line
        for line in server_src.splitlines()
        if line.startswith("# Required environment variables:")
    ]
    assert len(comment_lines) == 1


def test_server_py_keeps_normal_declared_env_vars_comment(tmp_path: Path):
    skill_dir = _make_compiled_skill(tmp_path)
    manifest_path = skill_dir / "demo_skill_mellea" / "melleafy.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entry_signature"] = "run_pipeline(query: str) -> str"
    manifest["declared_env_vars"] = ["OPENAI_API_KEY", {"name": "ANTHROPIC_API_KEY"}]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    out_dir = tmp_path / "out"
    run_export(
        Invocation(package_path=skill_dir, target="mcp", out_path=out_dir, force=True)
    )

    server_src = (out_dir / "server.py").read_text(encoding="utf-8")
    assert (
        "\n# Required environment variables: OPENAI_API_KEY, ANTHROPIC_API_KEY\n"
        in server_src
    )


@pytest.mark.parametrize("has_policy_manifest", [False, True])
def test_pyproject_toml_packages_server_module(has_policy_manifest: bool):
    rendered = _render_pyproject_toml(
        tool_name="demo_skill",
        package_name="demo_skill_mellea",
        has_policy_manifest=has_policy_manifest,
    )
    data = tomllib.loads(rendered)
    assert data["tool"]["setuptools"]["py-modules"] == ["server"]
    assert data["tool"]["setuptools"]["packages"]["find"]["include"] == [
        "demo_skill_mellea*"
    ]
    assert data["project"]["scripts"] == {"demo_skill-server": "server:mcp.run"}


def test_pip_install_and_console_script_run(tmp_path: Path):
    """Regression test for #147: non-editable pip install must package server.py
    so the generated <tool>-server console script does not fail with
    ModuleNotFoundError: No module named 'server'."""
    pytest.importorskip("setuptools")
    if importlib.util.find_spec("pip") is None:
        pytest.skip("pip is not installed in this environment")

    skill_dir = _make_compiled_skill(tmp_path, with_scripts=True)
    out_dir = tmp_path / "demo_skill_mellea-mcp"
    run_export(
        Invocation(package_path=skill_dir, target="mcp", out_path=out_dir, force=True)
    )

    install_dir = tmp_path / "site"
    pip_res = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-build-isolation",
            "--no-deps",
            "--target",
            str(install_dir),
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert pip_res.returncode == 0, pip_res.stderr

    assert (install_dir / "server.py").is_file()
    assert (install_dir / "demo_skill_mellea" / "pipeline.py").is_file()
    assert not (install_dir / "scripts").exists()

    script_path = install_dir / "bin" / "demo_skill_mellea-server"
    assert script_path.is_file()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(install_dir)
    script_res = subprocess.run(
        [str(script_path)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert "No module named 'server'" not in script_res.stderr
    if importlib.util.find_spec("mcp") is not None:
        assert script_res.returncode == 0, script_res.stderr


def test_built_wheel_contains_server_and_package(tmp_path: Path, monkeypatch):
    setuptools = pytest.importorskip("setuptools")
    build_meta = pytest.importorskip("setuptools.build_meta")
    assert setuptools is not None

    skill_dir = _make_compiled_skill(tmp_path, with_scripts=True)
    out_dir = tmp_path / "demo_skill_mellea-mcp"
    run_export(
        Invocation(package_path=skill_dir, target="mcp", out_path=out_dir, force=True)
    )

    wheel_dir = tmp_path / "dist"
    wheel_dir.mkdir()
    monkeypatch.chdir(out_dir)
    wheel_name = build_meta.build_wheel(str(wheel_dir))

    with zipfile.ZipFile(wheel_dir / wheel_name) as zf:
        names = set(zf.namelist())
        entry_points = zf.read(
            "demo_skill_mellea_mcp_adapter-0.1.0.dist-info/entry_points.txt"
        ).decode("utf-8")

    assert "server.py" in names
    assert "demo_skill_mellea/pipeline.py" in names
    assert not any(n.startswith("scripts/") for n in names)
    assert "demo_skill_mellea-server = server:mcp.run" in entry_points
