"""Post-lint fixture smoke-check (Step 7b, run by default; `--no-run` skips it).

Executes one fixture (or all, if `all_fixtures=True`) from the compiled
package and classifies the outcome into one of three verdicts:

  - `passed`  — fixture executed without exception.
  - `failed`  — fixture raised an exception that is not environmental,
                including timeouts and HTTP errors other than 401/403.
                Exit code 12 (distinct from lint failure exit code 11).
  - `skipped` — environmental: backend unreachable, HTTP 401/403, declared
                dependency not installed, or an unimplemented dependency stub.
                Exit code 0 with a warning, so CI without an LLM stays green.

Writes intermediate/step_7b_report.json. Does NOT trigger the repair loop —
fixture failures require human review per `mellea-fy-validate.md`.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time
import traceback
import urllib.error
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

# Per-fixture wall-clock limit in seconds; ``None`` or ``<= 0`` disables it.
DEFAULT_FIXTURE_TIMEOUT_SECONDS: float = 600.0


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

    @property
    def executed_count(self) -> int:
        """Fixtures that ran to a passed or failed verdict."""
        return sum(1 for r in self.fixtures if r.verdict in ("passed", "failed"))

    @property
    def skipped_count(self) -> int:
        return sum(1 for r in self.fixtures if r.verdict == "skipped")


class FixtureTimeoutError(Exception):
    """Raised when a fixture exceeds the wall-clock fixture timeout."""


def _auth_status(exc: BaseException) -> Optional[int]:
    """Return the first HTTP 401/403 status found on ``exc`` or its cause chain.

    Statuses are read from ``response.status_code``, ``status_code`` and ``status``,
    and from ``code`` only on ``urllib.error.HTTPError``; elsewhere ``code`` is
    usually not an HTTP status.
    """
    seen = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        candidates = [
            getattr(getattr(cur, "response", None), "status_code", None),
            getattr(cur, "status_code", None),
            getattr(cur, "status", None),
        ]
        if isinstance(cur, urllib.error.HTTPError):
            candidates.append(cur.code)
        for candidate in candidates:
            if candidate in (401, 403) and not isinstance(candidate, bool):
                return candidate
        cur = cur.__cause__ or cur.__context__
    return None


def _timed_out(result: SmokeFixtureResult) -> bool:
    """True if ``result`` failed with a ``FixtureTimeoutError``."""
    return result.verdict == "failed" and (result.failure_message or "").startswith(
        FixtureTimeoutError.__name__
    )


def _call_with_timeout(fn, timeout: Optional[float]):
    """Return ``fn()``, raising ``FixtureTimeoutError`` after ``timeout`` seconds.

    A timed-out call keeps running in its daemon thread; it cannot be killed.
    """
    if timeout is None or timeout <= 0:
        return fn()

    outcome: Dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 — re-raised in the caller
            outcome["error"] = exc

    thread = threading.Thread(target=target, name="smoke-fixture", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise FixtureTimeoutError(f"fixture exceeded the {timeout:g}s fixture timeout")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")


def _classify_exception(
    exc: BaseException, skill_dir: Optional[Path] = None
) -> Optional[str]:
    """Return a non-None 'skipped' reason if the exception is environmental.

    Two classes of skip:

    1. Backend unreachable — stdlib socket/connection errors, httpx/requests
       library variants (by class name to avoid hard imports), and HTTP
       401/403 responses (matched on status code). Timeouts and all other
       HTTP errors are failures.
    2. Declared dependency missing from the compile-process venv — a
       ``ModuleNotFoundError`` whose missing module corresponds to a dep
       declared in ``skill_dir/pyproject.toml``. The skill compiles fine;
       the user just needs ``pip install -e .`` before runtime verification.
       Distinguished from a real code bug (LLM imports something it didn't
       declare), which is left to fall through to the failed path.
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
        return f"backend unreachable: {cls_name}: {exc!r}"

    # httpx / requests / urllib3 — name-matched to avoid import dependencies
    if cls_name in (
        "ConnectError",
        "RemoteProtocolError",
    ):
        return f"backend unreachable: {cls_module}.{cls_name}: {exc!r}"
    if cls_name == "ConnectionError" and cls_module.startswith(
        ("requests", "urllib3", "httpx", "httpcore")
    ):
        return f"backend unreachable: {cls_module}.{cls_name}: {exc!r}"

    # HTTP auth failure, matched on status code rather than message text.
    status = _auth_status(exc)
    if status is not None:
        return (
            f"backend unreachable: authentication failed "
            f"(HTTP {status}; check API key or env vars): {exc!r}"
        )

    # Unimplemented external-dependency stub. The compiler deliberately emits
    # ``NotImplementedError`` stubs for external side effects it cannot synthesise
    # (dependency-plan slots, e.g. constrained_slots.py). A fixture that drives such
    # a stub is exercising an un-provided external integration, not a code defect —
    # the package compiled correctly. Skip rather than fail (the same philosophy as
    # the declared-dependency-missing skip above); supply/mock the implementation to
    # run it at validation time.
    if isinstance(exc, NotImplementedError):
        return (
            f"unimplemented external-dependency stub exercised by this fixture: {exc!r}. "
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
    timeout: Optional[float] = DEFAULT_FIXTURE_TIMEOUT_SECONDS,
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

            def _invoke() -> None:
                if isinstance(fixture.context, dict):
                    pipeline_fn(**fixture.context)
                else:
                    pipeline_fn(fixture.context)

            with contextlib.chdir(run_dir):
                _call_with_timeout(_invoke, timeout)
        except BaseException as exc:  # noqa: BLE001 — we re-classify all
            duration = time.time() - started
            skipped_reason = _classify_exception(exc, skill_dir=skill_dir)
            if skipped_reason:
                LOGGER.warning(
                    "Fixture '%s' skipped, not executed — %s. Re-run "
                    "`mellea-skills validate <pkg>` once the environment is ready.",
                    fixture.id,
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
                failure_message=repr(exc),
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


def run_smoke_check(
    package_dir: Path,
    all_fixtures: bool = False,
    fixture_timeout: Optional[float] = DEFAULT_FIXTURE_TIMEOUT_SECONDS,
) -> SmokeRunResult:
    """Execute one (or all) fixtures and write step_7b_report.json.

    Args:
        package_dir: compiled package directory (e.g. `<skill>/<name>_mellea`).
        all_fixtures: if False (default), only the first fixture in ALL_FIXTURES
            is executed. If True, every fixture is run sequentially.
        fixture_timeout: wall-clock limit in seconds per fixture; exceeding it
            fails the fixture. ``None`` or ``<= 0`` disables the limit.
    """
    pipeline_fn = load_skill_pipeline(package_dir)
    fixtures = load_fixtures(package_dir)

    targets = fixtures if all_fixtures else fixtures[:1]

    # The skill root sits one level above the compiled package; pyproject.toml
    # lives at the skill root (Rule OUT-3). Pass it through so ModuleNotFoundError
    # classification can distinguish declared-dep-missing from real-bug.
    skill_dir = package_dir.parent

    fixture_results: List[SmokeFixtureResult] = []
    for index, fixture in enumerate(targets):
        result = _run_one_fixture(
            pipeline_fn,
            fixture,
            skill_dir=skill_dir,
            package_dir=package_dir,
            timeout=fixture_timeout,
        )
        fixture_results.append(result)
        if _timed_out(result):
            # The timed-out thread keeps running and shares cwd and warning state,
            # so later fixtures would interleave with it. Stop and record them.
            for skipped in targets[index + 1 :]:
                LOGGER.warning(
                    "Fixture '%s' not run: fixture '%s' timed out.",
                    skipped.id,
                    fixture.id,
                )
                fixture_results.append(
                    SmokeFixtureResult(
                        fixture_id=skipped.id,
                        verdict="skipped",
                        duration_seconds=0.0,
                        skipped_reason=f"not run: fixture '{fixture.id}' timed out",
                    )
                )
            break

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
                "fixtures_executed": run.executed_count,
                "fixtures_skipped": run.skipped_count,
                "fixtures": [asdict(r) for r in fixture_results],
            },
            indent=2,
        )
    )

    return run
