"""Unit tests for mellea_skills_compiler.compile.smoke_check module."""

import json
import time
import types
import urllib.error
from pathlib import Path

import pytest

from mellea_skills_compiler.compile.smoke_check import (
    _classify_exception,
    _is_declared_dependency,
    _run_one_fixture,
    run_smoke_check,
)
from mellea_skills_compiler.models import Fixture


class TestClassifyException:
    """Test cases for _classify_exception()."""

    def test_connection_error_classified_as_skipped(self):
        reason = _classify_exception(ConnectionError("nope"))
        assert reason is not None
        assert reason.startswith("backend unreachable: ConnectionError")

    def test_timeout_error_classified_as_failed(self):
        assert _classify_exception(TimeoutError("slow")) is None
        assert _classify_exception(TimeoutError()) is None

    def test_named_library_timeouts_classified_as_failed(self):
        for name in ("ConnectTimeout", "ReadTimeout", "PoolTimeout"):
            exc = type(name, (Exception,), {"__module__": "httpx"})("t")
            assert _classify_exception(exc) is None

    def test_http_401_status_classified_as_skipped(self):
        exc = urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)
        reason = _classify_exception(exc)
        assert reason is not None
        assert "authentication failed" in reason

    def test_http_403_via_response_status_code_classified_as_skipped(self):
        exc = Exception("forbidden")
        exc.response = types.SimpleNamespace(status_code=403)
        reason = _classify_exception(exc)
        assert reason is not None
        assert "authentication failed" in reason

    def test_wrapped_401_found_via_cause(self):
        inner = urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)
        try:
            try:
                raise inner
            except Exception as e:
                raise RuntimeError("wrapped") from e
        except RuntimeError as outer:
            assert _classify_exception(outer) is not None

    def test_unrelated_wrapper_code_does_not_hide_nested_401(self):
        inner = urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)
        outer = RuntimeError("wrapped")
        outer.code = 1  # e.g. an exit code, not an HTTP status
        outer.__cause__ = inner
        reason = _classify_exception(outer)
        assert reason is not None
        assert "authentication failed" in reason

    def test_non_http_integers_are_not_auth(self):
        for attr in ("code", "status", "status_code"):
            exc = RuntimeError("x")
            setattr(exc, attr, 403 if attr == "code" else 0)
            assert _classify_exception(exc) is None
        # `.code` is only trusted on urllib.error.HTTPError.
        exc = RuntimeError("x")
        exc.code = 403
        assert _classify_exception(exc) is None

    def test_401_in_message_text_is_not_auth(self):
        assert _classify_exception(Exception("HTTP 401 Unauthorized")) is None
        assert _classify_exception(Exception("port 14030 refused 403 items")) is None
        assert _classify_exception(RuntimeError("authentication failed")) is None

    def test_http_5xx_and_404_classified_as_failed(self):
        for code in (404, 429, 500, 503):
            exc = urllib.error.HTTPError("http://x", code, "err", {}, None)
            assert _classify_exception(exc) is None
        assert _classify_exception(RuntimeError("HTTP Error 500: boom")) is None

    def test_not_implemented_still_skipped(self):
        reason = _classify_exception(NotImplementedError("stub"))
        assert reason is not None
        assert "stub" in reason

    def test_skip_reason_includes_repr_for_empty_message(self):
        reason = _classify_exception(ConnectionError())
        assert "ConnectionError()" in reason

    def test_value_error_classified_as_failed(self):
        reason = _classify_exception(ValueError("schema mismatch"))
        assert reason is None

    def test_assertion_error_classified_as_failed(self):
        reason = _classify_exception(AssertionError("boom"))
        assert reason is None

    def test_named_httpx_connect_error_classified_as_skipped(self):
        connect_error_cls = type("ConnectError", (Exception,), {"__module__": "httpx"})
        exc = connect_error_cls("conn refused")
        reason = _classify_exception(exc)
        assert reason is not None
        assert "backend unreachable: httpx.ConnectError" in reason


class TestRunOneFixture:
    """Test cases for _run_one_fixture()."""

    def test_passes_when_pipeline_returns(self):
        pipeline_fn = lambda **k: "ok"  # noqa: E731
        fixture = Fixture(id="f1", context={"x": 1}, description="Test fixture")
        result = _run_one_fixture(pipeline_fn, fixture)
        assert result.verdict == "passed"
        assert result.failure_message is None
        assert result.fixture_id == "f1"

    def test_failed_on_value_error(self):
        def pipeline_fn(**kwargs):
            raise ValueError("schema bad")

        fixture = Fixture(id="f-fail", context={}, description="Test fixture")
        result = _run_one_fixture(pipeline_fn, fixture)
        assert result.verdict == "failed"
        assert "ValueError" in result.failure_message
        assert result.failure_traceback
        assert len(result.failure_traceback) > 0

    def test_skipped_on_connection_error(self):
        def pipeline_fn(**kwargs):
            raise ConnectionError("ollama down")

        fixture = Fixture(id="f-skip", context={}, description="Test fixture")
        result = _run_one_fixture(pipeline_fn, fixture)
        assert result.verdict == "skipped"
        assert result.skipped_reason
        assert len(result.skipped_reason) > 0

    def test_timeout_error_is_failed_with_repr(self):
        def pipeline_fn(**kwargs):
            raise TimeoutError()

        fixture = Fixture(id="f-to", context={}, description="Test fixture")
        result = _run_one_fixture(pipeline_fn, fixture)
        assert result.verdict == "failed"
        assert result.failure_message == "TimeoutError()"

    def test_wall_clock_timeout_fails_fixture(self):
        def pipeline_fn(**kwargs):
            time.sleep(2)

        fixture = Fixture(id="f-slow", context={}, description="Test fixture")
        result = _run_one_fixture(pipeline_fn, fixture, timeout=0.1)
        assert result.verdict == "failed"
        assert "FixtureTimeoutError" in result.failure_message
        assert result.duration_seconds < 1.5

    def test_timeout_disabled_with_none(self):
        fixture = Fixture(id="f", context={}, description="Test fixture")
        result = _run_one_fixture(lambda **k: "ok", fixture, timeout=None)
        assert result.verdict == "passed"

    def test_exception_propagates_from_timeout_thread(self):
        def pipeline_fn(**kwargs):
            raise ValueError("inside thread")

        fixture = Fixture(id="f", context={}, description="Test fixture")
        result = _run_one_fixture(pipeline_fn, fixture, timeout=5)
        assert result.verdict == "failed"
        assert "inside thread" in result.failure_message

    def test_records_duration(self):
        def pipeline_fn(**kwargs):
            time.sleep(0.05)

        fixture = Fixture(id="f-dur", context={}, description="Test fixture")
        result = _run_one_fixture(pipeline_fn, fixture)
        assert result.duration_seconds > 0

    def test_handles_dict_context_as_kwargs(self):
        captured = []

        def pipeline_fn(name, value):
            captured.append((name, value))

        fixture = Fixture(
            id="f-kwargs",
            context={"name": "x", "value": 42},
            description="Test fixture",
        )
        result = _run_one_fixture(pipeline_fn, fixture)
        assert result.verdict == "passed"
        assert captured == [("x", 42)]

    def test_handles_non_dict_context_as_positional(self):
        captured = []

        def pipeline_fn(query):
            captured.append(query)

        fixture = Fixture(
            id="f1", context={"query": "raw_input_string"}, description="Test fixture"
        )
        result = _run_one_fixture(pipeline_fn, fixture)
        assert result.verdict == "passed"
        assert captured == ["raw_input_string"]


class TestRunSmokeCheck:
    """Test cases for run_smoke_check()."""

    def _patch_loaders(self, monkeypatch, pipeline_fn, fixtures):
        monkeypatch.setattr(
            "mellea_skills_compiler.compile.smoke_check.load_skill_pipeline",
            lambda d: pipeline_fn,
        )
        monkeypatch.setattr(
            "mellea_skills_compiler.compile.smoke_check.load_fixtures",
            lambda d: fixtures,
        )

    def test_passed_runs_first_fixture_only_by_default(self, monkeypatch, tmp_path):
        fixtures = [
            Fixture(id="f1", context={}, description="Test fixture 1"),
            Fixture(id="f2", context={}, description="Test fixture 2"),
            Fixture(id="f3", context={}, description="Test fixture 3"),
        ]
        self._patch_loaders(monkeypatch, lambda **k: "ok", fixtures)

        result = run_smoke_check(tmp_path, all_fixtures=False)

        assert len(result.fixtures) == 1
        assert result.fixtures[0].fixture_id == "f1"
        assert result.overall_verdict == "passed"
        report_path = tmp_path / "intermediate" / "step_7b_report.json"
        assert report_path.exists()

    def test_runs_all_when_all_fixtures_true(self, monkeypatch, tmp_path):
        fixtures = [
            Fixture(id="f1", context={}, description="Test fixture 1"),
            Fixture(id="f2", context={}, description="Test fixture 2"),
            Fixture(id="f3", context={}, description="Test fixture 3"),
        ]
        self._patch_loaders(monkeypatch, lambda **k: "ok", fixtures)

        result = run_smoke_check(tmp_path, all_fixtures=True)

        assert len(result.fixtures) == 3
        assert result.overall_verdict == "passed"

    def test_overall_failed_when_any_fixture_failed(self, monkeypatch, tmp_path):
        call_count = {"n": 0}

        def pipeline_fn(**kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise ValueError("second failure")
            return "ok"

        fixtures = [
            Fixture(id="f1", context={}, description="Test fixture 1"),
            Fixture(id="f2", context={}, description="Test fixture 2"),
        ]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)

        result = run_smoke_check(tmp_path, all_fixtures=True)

        assert result.overall_verdict == "failed"

    def test_overall_skipped_when_all_skipped(self, monkeypatch, tmp_path):
        def pipeline_fn(**kwargs):
            raise ConnectionError("backend down")

        fixtures = [Fixture(id="f1", context={}, description="Test fixture 1")]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)

        result = run_smoke_check(tmp_path, all_fixtures=False)

        assert result.overall_verdict == "skipped"

    def test_executed_and_skipped_counts(self, monkeypatch, tmp_path):
        calls = {"n": 0}

        def pipeline_fn(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("down")

        fixtures = [
            Fixture(id="f1", context={}, description="a"),
            Fixture(id="f2", context={}, description="b"),
        ]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)
        result = run_smoke_check(tmp_path, all_fixtures=True)
        assert result.overall_verdict == "passed"
        assert result.executed_count == 1
        assert result.skipped_count == 1
        data = json.loads((tmp_path / "intermediate" / "step_7b_report.json").read_text())
        assert data["fixtures_executed"] == 1
        assert data["fixtures_skipped"] == 1

    def test_timeout_makes_overall_failed(self, monkeypatch, tmp_path):
        def pipeline_fn(**kwargs):
            time.sleep(2)

        fixtures = [Fixture(id="f1", context={}, description="a")]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)
        result = run_smoke_check(tmp_path, fixture_timeout=0.1)
        assert result.overall_verdict == "failed"
        assert result.exit_code == 12

    def test_timeout_stops_remaining_fixtures(self, monkeypatch, tmp_path):
        calls = []

        def pipeline_fn(**kwargs):
            calls.append(kwargs["n"])
            time.sleep(2)

        fixtures = [
            Fixture(id=f"f{i}", context={"n": i}, description="x") for i in range(3)
        ]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)
        result = run_smoke_check(tmp_path, all_fixtures=True, fixture_timeout=0.1)
        assert calls == [0]
        assert [r.verdict for r in result.fixtures] == ["failed", "skipped", "skipped"]
        assert "timed out" in result.fixtures[1].skipped_reason
        assert result.overall_verdict == "failed"
        assert result.executed_count == 1

    def test_non_timeout_failure_does_not_stop_remaining_fixtures(
        self, monkeypatch, tmp_path
    ):
        def pipeline_fn(**kwargs):
            if kwargs["n"] == 0:
                raise ValueError("boom")

        fixtures = [
            Fixture(id=f"f{i}", context={"n": i}, description="x") for i in range(2)
        ]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)
        result = run_smoke_check(tmp_path, all_fixtures=True)
        assert [r.verdict for r in result.fixtures] == ["failed", "passed"]

    def test_step_7b_report_shape(self, monkeypatch, tmp_path):
        fixtures = [Fixture(id="f1", context={}, description="Test fixture 1")]
        self._patch_loaders(monkeypatch, lambda **k: "ok", fixtures)

        run_smoke_check(tmp_path, all_fixtures=False)

        report_path = tmp_path / "intermediate" / "step_7b_report.json"
        assert report_path.exists()
        data = json.loads(report_path.read_text())
        assert "format_version" in data
        assert "checked_at" in data
        assert "package_path" in data
        assert "overall_verdict" in data
        assert "fixtures" in data
        assert isinstance(data["fixtures"], list)
        assert len(data["fixtures"]) == 1
        fx = data["fixtures"][0]
        assert "fixture_id" in fx
        assert "verdict" in fx
        assert "duration_seconds" in fx

    def test_exit_code_passed_is_zero(self, monkeypatch, tmp_path):
        fixtures = [Fixture(id="f1", context={}, description="Test fixture 1")]
        self._patch_loaders(monkeypatch, lambda **k: "ok", fixtures)

        result = run_smoke_check(tmp_path, all_fixtures=False)
        assert result.exit_code == 0

    def test_exit_code_failed_is_twelve(self, monkeypatch, tmp_path):
        def pipeline_fn(**kwargs):
            raise ValueError("bad")

        fixtures = [Fixture(id="f1", context={}, description="Test fixture 1")]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)

        result = run_smoke_check(tmp_path, all_fixtures=False)
        assert result.exit_code == 12

    def test_exit_code_skipped_is_zero(self, monkeypatch, tmp_path):
        def pipeline_fn(**kwargs):
            raise ConnectionError("down")

        fixtures = [Fixture(id="f1", context={}, description="Test fixture 1")]
        self._patch_loaders(monkeypatch, pipeline_fn, fixtures)

        result = run_smoke_check(tmp_path, all_fixtures=False)
        assert result.exit_code == 0


# ─── TestDeclaredDependencyClassification ───


def _make_skill_dir(tmp_path, deps: list) -> Path:
    """Materialise a minimal skill dir with a pyproject.toml declaring `deps`."""
    skill = tmp_path / "test_skill"
    skill.mkdir()
    deps_block = ",\n    ".join(f'"{d}"' for d in deps)
    pyproject = f"""[build-system]
requires = ["setuptools>=68.0"]

[project]
name = "test-skill"
version = "0.1.0"
dependencies = [
    {deps_block}
]
"""
    (skill / "pyproject.toml").write_text(pyproject)
    return skill


class TestIsDeclaredDependency:
    """Test cases for _is_declared_dependency()."""

    def test_direct_name_match(self, tmp_path):
        skill = _make_skill_dir(tmp_path, ["pydantic>=2.0"])
        assert _is_declared_dependency("pydantic", skill) is True

    def test_known_import_to_pypi_mapping_docx(self, tmp_path):
        """`docx` (import) maps to `python-docx` (PyPI) — the matter-intake case."""
        skill = _make_skill_dir(tmp_path, ["python-docx>=1.1"])
        assert _is_declared_dependency("docx", skill) is True

    def test_known_import_to_pypi_mapping_yaml(self, tmp_path):
        skill = _make_skill_dir(tmp_path, ["pyyaml>=6"])
        assert _is_declared_dependency("yaml", skill) is True

    def test_known_import_to_pypi_mapping_sklearn(self, tmp_path):
        skill = _make_skill_dir(tmp_path, ["scikit-learn>=1.0"])
        assert _is_declared_dependency("sklearn", skill) is True

    def test_underscore_hyphen_normalisation(self, tmp_path):
        skill = _make_skill_dir(tmp_path, ["python_dotenv>=1.0"])
        assert _is_declared_dependency("dotenv", skill) is True

    def test_undeclared_returns_false(self, tmp_path):
        skill = _make_skill_dir(tmp_path, ["pydantic>=2.0"])
        assert _is_declared_dependency("nonexistent_package", skill) is False

    def test_missing_pyproject_returns_false(self, tmp_path):
        skill = tmp_path / "no_pyproject"
        skill.mkdir()
        assert _is_declared_dependency("docx", skill) is False

    def test_malformed_pyproject_returns_false(self, tmp_path):
        skill = tmp_path / "bad_pyproject"
        skill.mkdir()
        (skill / "pyproject.toml").write_text("not valid [[[ toml")
        assert _is_declared_dependency("docx", skill) is False

    def test_empty_dependencies_returns_false(self, tmp_path):
        skill = tmp_path / "empty_deps"
        skill.mkdir()
        (skill / "pyproject.toml").write_text(
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
        )
        assert _is_declared_dependency("docx", skill) is False


class TestClassifyExceptionWithSkillDir:
    """ModuleNotFoundError classification with the new skill_dir signature."""

    def test_modulenotfound_declared_classified_as_skipped(self, tmp_path):
        """The matter-intake case: docx missing but declared as python-docx."""
        skill = _make_skill_dir(tmp_path, ["python-docx>=1.1", "pydantic>=2.0"])
        exc = ModuleNotFoundError("No module named 'docx'")
        exc.name = "docx"  # ModuleNotFoundError carries the missing name
        reason = _classify_exception(exc, skill_dir=skill)
        assert reason is not None
        assert "docx" in reason
        assert "pip install -e ." in reason

    def test_modulenotfound_undeclared_falls_through(self, tmp_path):
        """If the LLM imports something it didn't declare, that's a real bug."""
        skill = _make_skill_dir(tmp_path, ["pydantic>=2.0"])
        exc = ModuleNotFoundError("No module named 'sneaky_undeclared'")
        exc.name = "sneaky_undeclared"
        reason = _classify_exception(exc, skill_dir=skill)
        assert reason is None  # falls through to failed-classification path

    def test_modulenotfound_without_skill_dir_falls_through(self):
        """When the classifier has no skill_dir context, fall through to failed."""
        exc = ModuleNotFoundError("No module named 'docx'")
        exc.name = "docx"
        reason = _classify_exception(exc, skill_dir=None)
        assert reason is None

    def test_modulenotfound_with_submodule(self, tmp_path):
        """`No module named 'docx.shared'` should match the top-level `docx`."""
        skill = _make_skill_dir(tmp_path, ["python-docx>=1.1"])
        exc = ModuleNotFoundError("No module named 'docx.shared'")
        exc.name = "docx.shared"
        reason = _classify_exception(exc, skill_dir=skill)
        assert reason is not None
        assert "docx" in reason

    def test_existing_connection_error_classification_preserved(self, tmp_path):
        """The new code path must not regress backend-unreachable detection."""
        skill = _make_skill_dir(tmp_path, ["pydantic>=2.0"])
        reason = _classify_exception(ConnectionError("nope"), skill_dir=skill)
        assert reason is not None
        assert reason.startswith("backend unreachable: ConnectionError")

    def test_existing_signature_still_works(self):
        """_classify_exception(exc) without skill_dir kwarg still works (legacy)."""
        reason = _classify_exception(ConnectionError("nope"))
        assert reason is not None
        assert reason.startswith("backend unreachable: ConnectionError")
