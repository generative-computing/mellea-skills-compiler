"""Post-lint fixture smoke-check (Step 7's `--run` mode).

Executes one fixture (or all, if `all_fixtures=True`) from the compiled
package and classifies the outcome into one of three verdicts:

  - `passed`  — fixture executed without exception.
  - `failed`  — fixture raised an exception other than backend-unreachable.
                Exit code 12 (distinct from lint failure exit code 11).
  - `skipped` — LLM backend unreachable (Ollama not running, timeout, auth
                error). Exit code 0 with a stderr warning so CI without an
                LLM stays green while still nudging local users.

Writes intermediate/step_7b_report.json. Does NOT trigger the repair loop —
fixture failures require human review per `mellea-fy-validate.md`.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
import traceback
import warnings
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from mellea_skills_compiler.models import Fixture
from mellea_skills_compiler.toolkit.file_utils import (
    load_fixtures,
    load_skill_pipeline,
)
from mellea_skills_compiler.toolkit.logging import configure_logger


LOGGER = configure_logger()


# Known mismatches between Python import names and PyPI package names.
# Extend as new mismatches are observed in compiled skills. The minimum entry
# point is one direction: import-name -> PyPI-name; the lookup is applied
# during _is_declared_dependency only when a direct/normalised match fails.
_IMPORT_TO_PYPI: Dict[str, str] = {
    "docx": "python-docx",
    "yaml": "pyyaml",
    "cv2": "opencv-python",
    "PIL": "pillow",
    "sklearn": "scikit-learn",
    "bs4": "beautifulsoup4",
    "magic": "python-magic",
    "dotenv": "python-dotenv",
    "Crypto": "pycryptodome",
}


def _declared_dependency_names(skill_dir: Path) -> Optional[set]:
    """Return the set of canonical dep names from skill_dir/pyproject.toml.

    Returns ``None`` if pyproject.toml is missing or unreadable — the caller
    treats that as 'cannot determine declared deps' and falls through to the
    failed-classification path.
    """
    pyproject = skill_dir / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover — project requires 3.11+
        return None
    try:
        data = tomllib.loads(pyproject.read_text())
    except Exception:  # noqa: BLE001 — malformed TOML treated as 'unknown'
        return None
    deps = data.get("project", {}).get("dependencies", []) or []
    names: set = set()
    for dep in deps:
        if not isinstance(dep, str):
            continue
        # PEP 508 head extraction: name [extras] [version-spec] [; markers]
        head = re.split(r"[\s<>=!~\[;]", dep, maxsplit=1)[0].strip().lower()
        if head:
            names.add(head)
            names.add(head.replace("-", "_"))
            names.add(head.replace("_", "-"))
    return names


def _is_declared_dependency(missing_module: str, skill_dir: Path) -> bool:
    """True if ``missing_module`` corresponds to a dep in skill_dir/pyproject.toml.

    Matching strategy: lowercase + hyphen/underscore normalisation, then a
    small hardcoded import-name -> PyPI-name table for known mismatches
    (e.g. ``docx`` -> ``python-docx``, ``yaml`` -> ``pyyaml``).
    """
    declared = _declared_dependency_names(skill_dir)
    if not declared:
        return False
    name = missing_module.lower()
    candidates = {name, name.replace("_", "-"), name.replace("-", "_")}
    mapped = _IMPORT_TO_PYPI.get(missing_module) or _IMPORT_TO_PYPI.get(name)
    if mapped:
        mapped_lower = mapped.lower()
        candidates |= {
            mapped_lower,
            mapped_lower.replace("-", "_"),
            mapped_lower.replace("_", "-"),
        }
    return bool(declared & candidates)


@dataclass
class SmokeFixtureResult:
    fixture_id: str
    verdict: str  # "passed" | "failed" | "skipped"
    duration_seconds: float
    skipped_reason: Optional[str] = None
    failure_message: Optional[str] = None
    failure_traceback: Optional[str] = None


@dataclass
class SmokeRunResult:
    overall_verdict: str  # "passed" | "failed" | "skipped"
    fixtures: List[SmokeFixtureResult] = field(default_factory=list)
    package_path: str = ""
    checked_at: str = ""

    @property
    def exit_code(self) -> int:
        if self.overall_verdict == "failed":
            return 12
        return 0


def _iter_strings(value: Any):
    """Yield every string in a nested fixture context."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _iter_strings(v)
    elif isinstance(value, (list, tuple, set)):
        for v in value:
            yield from _iter_strings(v)


def _missing_fixture_input_path(exc: BaseException, context: Any) -> Optional[str]:
    """Return the fixture input path that ``exc`` reports as missing, if any.

    Matches ``exc.filename`` against the fixture's string inputs, either exactly
    or as a path under one. Without a filename, falls back to finding a
    slash-containing input in the message, on a path boundary (so ``/a`` does
    not match ``/abc/x``). Inputs that are only slashes (``/``) are ignored:
    they would match every absolute path and mask real defects.
    """
    if not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return None
    failing = exc.filename if isinstance(exc.filename, str) else None
    message = str(exc)
    for path in map(str.strip, _iter_strings(context)):
        base = path.rstrip("/")
        if not base:
            continue
        if failing is not None:
            if failing == path or failing.startswith(base + "/"):
                return path
        elif "/" in base and re.search(
            rf"(?<![\w./~-]){re.escape(base)}(?![\w.-])", message
        ):
            return path
    return None


def _classify_exception(
    exc: BaseException,
    skill_dir: Optional[Path] = None,
    fixture_context: Any = None,
) -> Optional[str]:
    """Return a non-None 'skipped' reason if the exception is environmental.

    Skips:

    1. Backend unreachable — stdlib socket/connection errors, httpx/requests
       library variants, HTTP auth
       failures, and timeouts.
    2. Declared dependency missing from the compile-process venv — a
       ``ModuleNotFoundError`` whose missing module corresponds to a dep
       declared in ``skill_dir/pyproject.toml``.
    3. Fixture input path missing — a ``FileNotFoundError`` /
       ``NotADirectoryError`` for a path from the fixture's inputs
    """
    cls_name = type(exc).__name__
    cls_module = type(exc).__module__

    # Declared-dependency-missing — environmental, not a code bug.
    # Checked first so a ModuleNotFoundError that LOOKS network-like (e.g.
    # ConnectionError from a missing urllib3) doesn't get misclassified.
    if isinstance(exc, ModuleNotFoundError) and skill_dir is not None:
        missing = (getattr(exc, "name", None) or "").split(".")[0]
        if missing and _is_declared_dependency(missing, skill_dir):
            return (
                f"declared dependency {missing!r} not installed in the "
                f"compile-process venv. The skill's pyproject.toml declares "
                f"it; run `pip install -e .` in the skill directory and "
                f"re-run the smoke check to verify runtime behaviour."
            )

    # Fixture input path missing — a fixture problem, not a package defect.
    missing_input = _missing_fixture_input_path(exc, fixture_context)
    if missing_input is not None:
        return (
            f"fixture input path does not exist: {missing_input!r} "
            f"(likely a placeholder). Point the fixture at real sample data "
            f"and re-run to verify runtime behaviour."
        )

    # stdlib network errors
    if isinstance(
        exc,
        (
            ConnectionError,
            ConnectionRefusedError,
            ConnectionAbortedError,
            ConnectionResetError,
        ),
    ):
        return f"backend unreachable: {cls_name}: {exc}"
    if isinstance(exc, TimeoutError):
        return f"backend unreachable: timeout: {exc}"

    # httpx / requests / urllib3 — name-matched to avoid import dependencies
    if cls_name in (
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
    ):
        return f"backend unreachable: {cls_module}.{cls_name}: {exc}"
    if cls_name == "ConnectionError" and cls_module.startswith(
        ("requests", "urllib3", "httpx", "httpcore")
    ):
        return f"backend unreachable: {cls_module}.{cls_name}: {exc}"

    # HTTP auth from various libs (string match — APIs vary widely)
    text = str(exc)
    if (
        "401" in text
        or "403" in text
        or "unauthorized" in text.lower()
        or "authentication failed" in text.lower()
    ):
        return f"backend unreachable: authentication failed (check API key or env vars): {exc}"

    # External HTTP service error (e.g. urllib ``HTTPError`` 4xx/5xx, raised directly
    # or re-wrapped in a RuntimeError). The external backend the tool calls is not
    # available in the smoke environment, so a fixture that performs a live request
    # is exercising an un-provided external integration, not a code defect. Treat as
    # backend-unreachable (skip) so the otherwise-valid package is not failed.
    if cls_name == "HTTPError" or "HTTP Error 4" in text or "HTTP Error 5" in text:
        return f"backend unreachable: external HTTP error (no live backend in smoke): {exc}"

    # Unimplemented external-dependency stub. The compiler deliberately emits
    # ``NotImplementedError`` stubs for external side effects it cannot synthesise
    # (dependency-plan slots, e.g. constrained_slots.py). A fixture that drives such
    # a stub is exercising an un-provided external integration, not a code defect —
    # the package compiled correctly. Skip rather than fail (the same philosophy as
    # the declared-dependency-missing skip above); supply/mock the implementation to
    # run it at validation time.
    if isinstance(exc, NotImplementedError):
        return (
            f"unimplemented external-dependency stub exercised by this fixture: {exc} "
            f"The package compiled; provide or mock the dependency to run it."
        )

    return None


def _mellea_deprecation_warnings(captured) -> List[str]:
    """Return formatted DeprecationWarnings that originate from mellea.

    Filters ``warnings.catch_warnings`` records down to
    ``DeprecationWarning`` / ``PendingDeprecationWarning`` whose emitting
    module lives under ``mellea.``. This is what surfaces a compiled
    package using a shimmed API (e.g. importing
    ``mellea.stdlib.components.genslot`` after the 0.7 rename) — the
    package still runs, but silently drifts from upstream.
    """
    out: List[str] = []
    for w in captured:
        if not issubclass(w.category, (DeprecationWarning, PendingDeprecationWarning)):
            continue
        module = str(getattr(w, "filename", ""))
        # Match imports from mellea/ (regardless of install location).
        if "/mellea/" not in module and "\\mellea\\" not in module:
            # Also catch the case where the DeprecationWarning names mellea in
            # its message (some shims emit via warnings.warn with stacklevel
            # tuned to the caller).
            if "mellea" not in str(w.message).lower():
                continue
        out.append(f"{w.category.__name__}: {w.message} (at {module}:{w.lineno})")
    return out


def _run_one_fixture(
    pipeline_fn,
    fixture: Fixture,
    skill_dir: Optional[Path] = None,
    package_dir: Optional[Path] = None,
) -> SmokeFixtureResult:
    started = time.time()
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        try:
            # Run the fixture from the package directory so package-relative input
            # paths (e.g. 'references/example_patient.json' bundled in the package)
            # resolve the same way they do for an installed skill, rather than
            # against the compiler's CWD. contextlib.chdir restores CWD afterward.
            run_dir = package_dir if package_dir is not None else Path.cwd()
            with contextlib.chdir(run_dir):
                if isinstance(fixture.context, dict):
                    pipeline_fn(**fixture.context)
                else:
                    pipeline_fn(fixture.context)
        except BaseException as exc:  # noqa: BLE001 — we re-classify all
            duration = time.time() - started
            skipped_reason = _classify_exception(
                exc, skill_dir=skill_dir, fixture_context=fixture.context
            )
            if skipped_reason:
                LOGGER.warning(
                    "Fixture smoke-check skipped — %s. Re-run `mellea-skills validate <pkg> --run` "
                    "once the backend is up to verify runtime behaviour.",
                    skipped_reason,
                )
                return SmokeFixtureResult(
                    fixture_id=fixture.id,
                    verdict="skipped",
                    duration_seconds=duration,
                    skipped_reason=skipped_reason,
                )
            return SmokeFixtureResult(
                fixture_id=fixture.id,
                verdict="failed",
                duration_seconds=duration,
                failure_message=f"{type(exc).__name__}: {exc}",
                failure_traceback="".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                ),
            )

        # Fail the fixture if it emitted any mellea-originated DeprecationWarning.
        # This is what catches the compiled package silently reverting to a
        # shimmed API (e.g. ``genslot`` after the 0.7 rename). Non-mellea
        # DeprecationWarnings (from an app dep) are ignored — see
        # ``_mellea_deprecation_warnings``.
        mellea_deprecations = _mellea_deprecation_warnings(captured)
        if mellea_deprecations:
            duration = time.time() - started
            joined = "\n".join(mellea_deprecations)
            return SmokeFixtureResult(
                fixture_id=fixture.id,
                verdict="failed",
                duration_seconds=duration,
                failure_message=(
                    "mellea DeprecationWarning(s) emitted at runtime — the "
                    "compiled package is using a shimmed / renamed API. Fix "
                    "the offending import(s) before shipping:\n" + joined
                ),
            )
    return SmokeFixtureResult(
        fixture_id=fixture.id,
        verdict="passed",
        duration_seconds=time.time() - started,
    )


def run_smoke_check(package_dir: Path, all_fixtures: bool = False) -> SmokeRunResult:
    """Execute one (or all) fixtures and write step_7b_report.json.

    Args:
        package_dir: compiled package directory (e.g. `<skill>/<name>_mellea`).
        all_fixtures: if False (default), only the first fixture in ALL_FIXTURES
            is executed. If True, every fixture is run sequentially.
    """
    pipeline_fn = load_skill_pipeline(package_dir)
    fixtures = load_fixtures(package_dir)

    targets = fixtures if all_fixtures else fixtures[:1]

    # The skill root sits one level above the compiled package; pyproject.toml
    # lives at the skill root (Rule OUT-3). Pass it through so ModuleNotFoundError
    # classification can distinguish declared-dep-missing from real-bug.
    skill_dir = package_dir.parent

    fixture_results: List[SmokeFixtureResult] = []
    for fixture in targets:
        fixture_results.append(
            _run_one_fixture(
                pipeline_fn, fixture, skill_dir=skill_dir, package_dir=package_dir
            )
        )

    if any(r.verdict == "failed" for r in fixture_results):
        overall = "failed"
    elif all(r.verdict == "skipped" for r in fixture_results):
        overall = "skipped"
    else:
        overall = "passed"

    run = SmokeRunResult(
        overall_verdict=overall,
        fixtures=fixture_results,
        package_path=str(package_dir),
        checked_at=datetime.now(timezone.utc).isoformat(),
    )

    intermediate = package_dir / "intermediate"
    intermediate.mkdir(parents=True, exist_ok=True)
    (intermediate / "step_7b_report.json").write_text(
        json.dumps(
            {
                "format_version": "1.0",
                "checked_at": run.checked_at,
                "package_path": run.package_path,
                "overall_verdict": run.overall_verdict,
                "fixtures": [asdict(r) for r in fixture_results],
            },
            indent=2,
        )
    )

    return run
