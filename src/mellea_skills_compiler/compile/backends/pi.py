"""Pi backend implementation for mellea-skills compilation.

This module implements the CompilationBackend protocol using the pi coding agent
(@earendil-works/pi-coding-agent) as the compilation engine. It wraps a subprocess-based
approach that invokes the `/mellea-fy` and `/mellea-fy-repair` prompt templates.

The PiBackend is responsible for:
- Validating that the pi CLI is installed and credentials resolve
- Invoking pi with appropriate arguments
- Parsing the --mode json event stream to track compilation progress
- Handling timeouts and errors gracefully
- Cleaning up resources (subprocess) on completion or failure

This backend requires:
- pi CLI installed and accessible in PATH
- Provider credentials configured for pi (checked via `pi auth check`)
"""

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from rich.console import Console

from mellea_skills_compiler.compile.backend import (
    CompilationContext,
    CompilationResult,
)
from mellea_skills_compiler.compile.claude_directives import (
    _WRAPPER_RENDERED_PATHS,
    build_pi_system_prompt,
)
from mellea_skills_compiler.compile.metadata import CompileMetadata
from mellea_skills_compiler.compile.writers.renderer import DEFAULT_WRITER_SPECS
from mellea_skills_compiler.enums import PiMessageType
from mellea_skills_compiler.toolkit.logging import configure_logger


LOGGER = configure_logger()
console = Console(log_time=True)

# Project prompt templates, resolved against the cwd as pi itself does.
_PI_PROMPTS_DIR = Path(".pi/prompts")

# Backticked `intermediate/` references in the templates, bare or behind a
# package-dir placeholder. Tree diagrams and example log lines are unquoted
# and deliberately left alone.
_INTERMEDIATE_REF = re.compile(
    r"`(?:<package_name>/|<package_dir>/|<name>_mellea/)?intermediate/"
)

# Backticked package-dir placeholders used as a path prefix (e.g.
# `<package_name>/` or `<package_dir>/melleafy.json`). Without this, only
# `intermediate/` paths are concrete and models file Step 6 output there.
# `<name>_mellea/` is left alone: the repair template uses it for "any
# compiled package", not this one.
_PACKAGE_DIR_REF = re.compile(r"`(?:<package_name>|<package_dir>)/")

# Intermediate files the compile pipeline writes before pi starts. The step
# templates only ask the model to verify them, so they are locked read-only.
_PIPELINE_WRITTEN_PATHS: tuple[str, ...] = (
    "intermediate/runtime_directive.json",
    "intermediate/mellea_api_ref.json",
    "intermediate/mellea_doc_index.json",
)

# What `pi auth check --json` reasons usually mean (pi 1.2.0).
_AUTH_REASON_CAUSES: Dict[str, str] = {
    "invalid_state": (
        "pi couldn't load {agent_dir}/models.json: it isn't valid JSON, or a "
        "`headers` value refers to an environment variable that isn't set"
    ),
    "credentials_not_configured": (
        "no credentials resolved: the provider's `apiKey` environment variable "
        "isn't set, or no key is stored for it"
    ),
    "provider_not_found": (
        "pi doesn't know this provider: check the name, or add the provider "
        "to {agent_dir}/models.json"
    ),
    "credential_not_available": (
        "a credential is stored for the provider but couldn't be retrieved "
        "or refreshed: log in to the provider again"
    ),
}

_VERIFYING_CREDENTIALS_URL = (
    "https://generative-computing.github.io/mellea-skills-compiler/"
    "PI_SETUP/#verifying-credentials"
)


class PiBackend:
    """Pi backend for mellea-skills compilation.

    This backend implements the CompilationBackend protocol by wrapping the pi CLI
    in one-shot (`-p --mode json`) mode. It invokes the `/mellea-fy` or
    `/mellea-fy-repair` prompt template to decompose skill specifications into
    Mellea pipeline components.

    Example:
        >>> backend = PiBackend()
        >>> is_valid, error = backend.validate_environment()
        >>> if not is_valid:
        ...     raise RuntimeError(f"Pi not available: {error}")
        >>> context = CompilationContext(
        ...     spec_path=Path("weather/spec.md"),
        ...     package_dir=Path("weather_mellea"),
        ...     intermediate_dir=Path("weather_mellea/intermediate"),
        ...     timeout=300,
        ...     repair_mode=False,
        ... )
        >>> result = backend.compile(context)
    """

    @staticmethod
    def identifier() -> str:
        """Return internal identifier for the given compiler.

        Returns:
            str: "pi"
        """
        return "pi"

    def name(self) -> str:
        """Return human-readable backend name for logging and display.

        Returns:
            The string "Pi"
        """
        return "Pi"

    def compile(self, context: CompilationContext) -> CompilationResult:
        """Execute the full compilation workflow using pi.

        If `context.repair_mode` is True but no prior compilation exists
        (`intermediate/classification.json` is absent), this falls back to a
        fresh `/mellea-fy` run instead of `/mellea-fy-repair` — pi's own
        agentic judgment sometimes pauses to ask for confirmation when the
        repair template's Step-0 routing entry names `/mellea-fy-classify`
        as the resume sub-command in one-shot mode, rather than proceeding
        automatically the way the template instructs. Requesting `/mellea-fy`
        directly for this case sidesteps that pause; `ClaudeCodeBackend`
        follows the same template correctly and needs no such workaround.

        Args:
            context: Compilation parameters including paths, model, timeout, etc.

        Returns:
            CompilationResult with success status, package directory, and metadata.
            Also fails if pi exits 0 without producing
            `intermediate/classification.json` — a clean exit with no output
            (e.g. pi stopped to ask a question in one-shot mode) is not success —
            or without the `*_emission.json` files the renderer needs (the
            model ended its turn partway through the pipeline).
        """
        process = None
        process_exited = False
        prompts_dir = Path(tempfile.mkdtemp(prefix="mellea-pi-prompts-"))
        locked: Dict[Path, Optional[int]] = {}
        try:
            classification_path = context.intermediate_dir / "classification.json"
            never_compiled = not classification_path.exists()
            effective_repair_mode = context.repair_mode and not never_compiled

            if context.repair_mode and never_compiled:
                console.print(
                    "\n[yellow]No prior compilation found for this skill "
                    "(intermediate/classification.json missing) — running a "
                    "fresh /mellea-fy compile instead of /mellea-fy-repair.[/]\n"
                )

            pi_default_settings = _get_default_settings()
            # validate_environment already printed any provider-mismatch notice.
            provider, model, provider_label = resolve_provider(
                context.provider, context.model, pi_default_settings, notify=False
            )
            model_label = model or pi_default_settings.get("defaultModel", "default")
            console.print(
                f"\n[green]{'Repairing' if effective_repair_mode else 'Compiling'} using {self.name()}, "
                f"provider:[/] {provider_label}[green], model:[/] {model_label}\n"
            )

            # Record the chosen compilation backend and model in compile metadata
            CompileMetadata.record_backend(
                backend=self.identifier(), backend_model=model_label, provider=provider_label
            )

            # Absolute paths in everything the model sees, so it never has to
            # compose one from the cwd (small models get that wrong and write
            # outside the repo).
            package_dir = context.package_dir.resolve()
            _render_prompt_templates(package_dir, prompts_dir)

            system_prompt = build_pi_system_prompt(
                context.skill_backend or "anthropic",
                context.skill_model or context.model or "",
                context.defaults_source,
                package_dir,
                prompts_dir,
                Path(".claude/schemas").resolve(),
            )

            pi_argv = self._build_pi_argv(
                spec_path=context.spec_path.resolve(),
                repair_mode=effective_repair_mode,
                model=model,
                provider=provider,
                system_prompt=system_prompt,
                prompts_dir=prompts_dir,
            )

            locked = _lock_protected_paths(context.package_dir)

            start_time = time.time()
            processing = console.status(
                "[italic bold yellow]Processing...[/]", spinner_style="status.spinner"
            )

            process = subprocess.Popen(
                pi_argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )

            stderr_lines: List[str] = []
            # Error from the most recent assistant message only. Pi retries
            # transient provider errors (e.g. a truncated Ollama stream), so
            # an error followed by a successful message is not a failure.
            last_api_error: Optional[str] = None
            last_text = ""
            session_id: Optional[str] = None

            def read_stderr():
                if process.stderr:
                    for line in iter(process.stderr.readline, ""):
                        if line:
                            stderr_lines.append(line.strip())

            stderr_thread = threading.Thread(target=read_stderr)
            stderr_thread.daemon = True
            stderr_thread.start()

            processing.start()
            if process.stdout is None:
                raise Exception("Failed to open stdout pipe for pi subprocess")

            while True:
                elapsed = time.time() - start_time
                if context.timeout > 0 and elapsed >= context.timeout:
                    raise Exception(
                        f"Mellea-fy skill compilation failed due to timeout. Process timed out after {elapsed:.1f}s (limit: {context.timeout}s)"
                    )

                output = process.stdout.readline()
                poll_result = process.poll()

                if output == "" and poll_result is not None:
                    process_exited = True
                    processing.stop()
                    break

                if output:
                    try:
                        event = json.loads(output.strip())
                        event_type = event.get("type")
                        if event_type == PiMessageType.SESSION:
                            session_id = event.get("id")
                        elif (
                            event_type == PiMessageType.MESSAGE_END
                            and event.get("message", {}).get("role") == "assistant"
                        ):
                            if event["message"].get("stopReason") == "error":
                                last_api_error = str(
                                    event["message"].get(
                                        "errorMessage", "unknown error"
                                    )
                                )
                            else:
                                last_api_error = None
                            content = event["message"].get("content", [])
                            text = "".join(
                                block.get("text", "")
                                for block in content
                                if block.get("type") == "text"
                            )
                            if text:
                                last_text = text
                                console.print(f"\n[cyan]{text}[/]")
                        elif event_type == PiMessageType.AGENT_SETTLED:
                            console.print("[blue]Summary:[/]\n")
                            elapsed_final = time.time() - start_time
                            mins, secs = divmod(elapsed_final, 60)
                            console.print(
                                f"[cyan]Total Time ⏱️: {int(mins)}m {int(secs)}s.[/]\n"
                            )
                    except json.decoder.JSONDecodeError as e:
                        console.print("Pi message parsing error - " + str(e))

            stderr_thread.join(timeout=1)

            return_code = process.wait(timeout=1)
            if return_code != 0:
                return CompilationResult(
                    success=False,
                    package_dir=context.package_dir,
                    error_message=f"Mellea-fy skill compilation failed with return code {return_code}. Error: {' '.join(stderr_lines)}",
                )

            if last_api_error:
                return CompilationResult(
                    success=False,
                    package_dir=context.package_dir,
                    error_message=(
                        f"Pi reported an error from provider '{provider_label}': "
                        f"{last_api_error}"
                    ),
                )

            if not classification_path.exists():
                return CompilationResult(
                    success=False,
                    package_dir=context.package_dir,
                    error_message=(
                        "Pi exited with return code 0 but produced no "
                        f"{classification_path} — the run likely stopped early "
                        "(e.g. pi asked a clarifying question instead of "
                        "completing) rather than compiling the skill."
                    ),
                )

            missing = [
                spec.emission_relpath
                for spec in DEFAULT_WRITER_SPECS
                if not (context.package_dir / spec.emission_relpath).exists()
            ]
            if missing:
                return CompilationResult(
                    success=False,
                    package_dir=context.package_dir,
                    error_message=_early_stop_message(missing, last_text, session_id),
                )

            return CompilationResult(
                success=True,
                package_dir=context.package_dir,
                intermediate_artifacts={},
                metadata={"elapsed_time": time.time() - start_time},
            )

        except Exception as e:
            return CompilationResult(
                success=False,
                package_dir=context.package_dir,
                error_message=str(e),
            )
        finally:
            if process and not process_exited and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            _unlock_protected_paths(locked)
            prompts_dir.chmod(0o700)
            shutil.rmtree(prompts_dir, ignore_errors=True)

    def validate_environment(
        self, provider: Optional[str] = None, model: Optional[str] = None
    ) -> tuple[bool, Optional[str]]:
        """Check if pi CLI and credentials are available.

        Credentials are checked for the provider the compile will run on,
        resolved by `resolve_provider` exactly as `compile` resolves it. Fails
        when no provider can be resolved.

        Args:
            provider: The ``--provider`` the user passed, if any.
            model: The ``--model`` the user passed, if any. Needed because
                ``--provider`` without ``--model`` can switch the compile to
                pi's default provider.

        Returns:
            A tuple of (is_valid, error_message).
        """
        try:
            _, _, effective_provider = resolve_provider(provider, model)
        except ValueError as e:
            return False, str(e)

        pi_executable = shutil.which("pi")
        if pi_executable is None:
            return False, (
                "pi CLI not found in PATH. "
                "Install it via 'npm install -g @earendil-works/pi-coding-agent'."
            )

        with console.status(
            "[italic bold yellow]Checking pi credentials...[/]",
            spinner_style="status.spinner",
        ):
            try:
                result = subprocess.run(
                    [pi_executable, "auth", "check", "--provider", effective_provider, "--json"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except subprocess.TimeoutExpired:
                return False, "pi auth check timed out after 30 seconds"
            except Exception as e:
                return False, f"Failed to run pi auth check: {e}"

        try:
            status = json.loads(result.stdout)
        except json.decoder.JSONDecodeError:
            return False, (
                f"pi auth check returned unparseable output. "
                f"stdout: {result.stdout!r} stderr: {result.stderr!r}"
            )

        if result.returncode != 0 or status.get("status") != "ready":
            reason = status.get("reason", "unknown reason")
            cause = _AUTH_REASON_CAUSES.get(reason)
            return False, (
                f"pi auth check failed for provider '{effective_provider}' ({reason})"
                + (f": {cause.format(agent_dir=_agent_dir())}" if cause else "")
                + f". Fix it, then check with 'pi auth check --provider {effective_provider}'. "
                f"See {_VERIFYING_CREDENTIALS_URL}"
            )

        return True, None

    def supports_repair_mode(self) -> bool:
        """Indicate whether this backend supports repair mode.

        Returns:
            True, since PiBackend supports the /mellea-fy-repair workflow.
        """
        return True

    def _build_pi_argv(
        self,
        spec_path: Path,
        repair_mode: bool,
        model: Optional[str],
        provider: Optional[str] = None,
        system_prompt: Optional[str] = None,
        prompts_dir: Optional[Path] = None,
    ) -> list[str]:
        """Build the command-line arguments for invoking pi.

        Args:
            spec_path: Path to the skill specification file
            repair_mode: Whether to use /mellea-fy-repair instead of /mellea-fy
            model: Optional model identifier to pass via --model
            provider: Optional provider identifier to pass via --provider.
                When None, --provider is omitted entirely and pi falls back
                to whatever --model's "provider/id" prefix implies, or its
                own CLI default if neither is set.
            system_prompt: Optional text appended via --append-system-prompt,
                mirroring ClaudeCodeBackend's use of the same flag to tell the
                LLM to run all steps without pausing and to emit
                *_emission.json instead of writing wrapper-rendered paths.
            prompts_dir: Optional directory of rewritten prompt templates.
                When set, project templates are disabled and this directory
                is loaded instead, so `/mellea-fy` expands from it.

        Returns:
            List of command-line arguments ready for subprocess.Popen
        """
        command = "/mellea-fy-repair" if repair_mode else "/mellea-fy"
        pi_argv: List[str] = [
            # On Windows npm installs pi as pi.cmd, which CreateProcess only
            # finds by full path.
            shutil.which("pi") or "pi",
            "-p",
            f"{command} {spec_path}",
            "--mode",
            "json",
            "--approve",
            "--tools",
            "read,write,edit,ls,find,grep",
        ]

        if prompts_dir:
            pi_argv.extend(
                ["--no-prompt-templates", "--prompt-template", str(prompts_dir)]
            )

        if system_prompt:
            pi_argv.extend(["--append-system-prompt", system_prompt])

        if provider:
            pi_argv.extend(["--provider", provider])

        if model:
            pi_argv.extend(["--model", model])

        LOGGER.debug(f"Pi command - {' '.join(pi_argv)}")

        return pi_argv


def _render_prompt_templates(package_dir: Path, out_dir: Path) -> None:
    """Copy the mellea-fy prompt templates into ``out_dir`` with concrete paths.

    The templates say ``intermediate/<file>.json`` relative to the compiled
    package, but weaker models resolve that against the spec's directory.
    Substituting the real package path removes the ambiguity rather than
    relying on the system prompt to explain it. Backticked package-dir
    placeholders and ``.claude/`` paths are made concrete too, so the model
    never composes a path from the cwd.

    Args:
        package_dir: The compiled package directory (e.g. ``skills/x/x_mellea``).
        out_dir: Directory to write the rewritten ``mellea-fy*.md`` files into.
    """
    package = package_dir.as_posix()
    claude_dir = f"`{Path('.claude').resolve().as_posix()}/"
    for template in sorted(_PI_PROMPTS_DIR.glob("mellea-fy*.md")):
        text = _INTERMEDIATE_REF.sub(f"`{package}/intermediate/", template.read_text())
        text = _PACKAGE_DIR_REF.sub(f"`{package}/", text)
        text = text.replace("`.claude/", claude_dir)
        rendered = out_dir / template.name
        rendered.write_text(text)
        rendered.chmod(0o444)
    # Read-only so the model cannot overwrite the step specs it is meant to
    # follow (observed with qwen3-coder rewriting them before Step 0).
    out_dir.chmod(0o555)


def _lock_protected_paths(package_dir: Path) -> Dict[Path, Optional[int]]:
    """Make paths the model must not write read-only for the pi run.

    Pi has no path-scoped deny rule like Claude Code's ``--settings``, and
    weaker models ignore system-prompt instructions about these paths, so a
    write to any of them fails with a permission error instead:

    - wrapper-rendered paths (``config.py``, ``fixtures/``), created as empty
      placeholders when missing;
    - intermediate files the pipeline has already written;
    - an empty ``intermediate/`` next to the spec, so a model that resolves
      ``intermediate/`` against the skill directory is refused rather than
      silently writing there. An existing directory there is left alone.

    If locking fails partway, whatever was already locked is undone before
    the error is raised.

    Args:
        package_dir: The compiled package directory.

    Returns:
        Each locked path mapped to its original mode, or ``None`` for a
        placeholder this call created, for `_unlock_protected_paths`.
    """
    locked: Dict[Path, Optional[int]] = {}

    def lock(path: Path, mode: int) -> None:
        locked.setdefault(path, stat.S_IMODE(path.stat().st_mode))
        path.chmod(mode)

    def create(path: Path, is_dir: bool) -> None:
        path.mkdir() if is_dir else path.touch()
        locked[path] = None

    try:
        for rel in _WRAPPER_RENDERED_PATHS:
            is_dir = rel.endswith("/**")
            path = package_dir / rel.removesuffix("/**")
            if not path.exists():
                create(path, is_dir)
            if is_dir:
                for child in path.rglob("*"):
                    lock(child, 0o555 if child.is_dir() else 0o444)
                lock(path, 0o555)
            else:
                lock(path, 0o444)
        for rel in _PIPELINE_WRITTEN_PATHS:
            path = package_dir / rel
            if path.exists():
                lock(path, 0o444)
        skill_root_intermediate = package_dir.parent / "intermediate"
        if not skill_root_intermediate.exists():
            create(skill_root_intermediate, is_dir=True)
            lock(skill_root_intermediate, 0o555)
    except BaseException:
        _unlock_protected_paths(locked)
        raise
    return locked


def _unlock_protected_paths(locked: Dict[Path, Optional[int]]) -> None:
    """Undo `_lock_protected_paths` so the wrapper can render and clean up.

    Restores each existing path's original mode and removes placeholders
    that are still empty.
    """
    for path, mode in locked.items():
        if not path.exists():
            continue
        if mode is not None:
            path.chmod(mode)
        elif path.is_dir():
            path.chmod(0o755)
            if not any(path.iterdir()):
                path.rmdir()
        else:
            path.chmod(0o644)
            if path.stat().st_size == 0:
                path.unlink()


def resolve_provider(
    provider: Optional[str],
    model: Optional[str] = None,
    settings: Optional[dict] = None,
    *,
    notify: bool = True,
) -> tuple[Optional[str], Optional[str], str]:
    """Resolve what pi runs on, the same way for the credentials check, banner and compile.

    Args:
        provider: The ``--provider`` the user passed, if any.
        model: The ``--model`` the user passed, if any.
        settings: pi's settings; read via `_get_default_settings` if omitted.
        notify: Print the notice when ``--provider`` is swapped for the default.

    Returns:
        The provider and model to pass to pi (see `_resolve_provider_and_model`),
        and the provider pi will run on: the provider passed to pi, else pi's
        ``defaultProvider``.

    Raises:
        ValueError: If neither is set. Pi would then pick the first provider
            with credentials, which can't be known up front, so the credentials
            check couldn't be trusted to match the compile.
    """
    if settings is None:
        settings = _get_default_settings()
    provider, model = _resolve_provider_and_model(provider, model, settings, notify=notify)
    effective_provider = provider or settings.get("defaultProvider")
    if not effective_provider:
        raise ValueError(
            "No provider for the pi backend: pass --provider (with --model), or set "
            f"defaultProvider and defaultModel in {_agent_dir() / 'settings.json'}."
        )
    return provider, model, effective_provider


def _resolve_provider_and_model(
    provider: Optional[str], model: Optional[str], settings: dict, notify: bool = True
) -> tuple[Optional[str], Optional[str]]:
    """Fill in ``--model`` when only ``--provider`` was given.

    Pi refuses ``--provider`` without ``--model``. pi's ``defaultModel``
    belongs to its ``defaultProvider``, so it is only used with that provider;
    any other provider falls back to the defaults for both, with a notice.

    Args:
        provider: The ``--provider`` the user passed, if any.
        model: The ``--model`` the user passed, if any.
        settings: pi's settings, from `_get_default_settings`.
        notify: Print a notice when ``provider`` is swapped for the default.

    Returns:
        The provider and model to pass to pi. Unchanged unless ``provider`` is
        set, ``model`` is not, and pi's settings name a default model.
    """
    default_provider = settings.get("defaultProvider")
    default_model = settings.get("defaultModel")
    if not provider or model or not default_provider or not default_model:
        return provider, model
    if notify and provider != default_provider:
        console.print(
            f"\n[yellow]--provider {provider} doesn't match your default provider "
            f"{default_provider}, so using your default. If you need to use what you "
            f"provided, then please provide a --model too.[/]"
        )
    return default_provider, default_model


def _early_stop_message(
    missing: List[str], last_text: str, session_id: Optional[str]
) -> str:
    """Explain a pi run that exited 0 before writing every emission file.

    Args:
        missing: Emission paths, relative to the package, that weren't written.
        last_text: Text of pi's last assistant message, if any.
        session_id: Id from pi's session header, if pi printed one.
    """
    message = (
        "The compile agent stopped before finishing the pipeline: pi exited "
        f"with return code 0 but didn't write {', '.join(missing)}."
    )
    if last_text:
        snippet = last_text.strip()
        if len(snippet) > 300:
            snippet = snippet[:300] + "…"
        message += f" Its last message was: {snippet!r}."
    if session_id:
        message += (
            f" The full transcript is pi session {session_id}, under "
            f"{_agent_dir()}/sessions/."
        )
    message += (
        " Re-run with --repair-mode to resume, or use a stronger model."
    )
    return message


def _agent_dir() -> Path:
    """Return pi's agent folder: ``$PI_CODING_AGENT_DIR`` if set, else ``~/.pi/agent``."""
    agent_dir = os.environ.get("PI_CODING_AGENT_DIR")
    if agent_dir:
        return Path(agent_dir).expanduser()
    return Path.home() / ".pi" / "agent"


def _get_default_settings() -> dict:
    """Read pi's settings from ``settings.json`` in pi's agent folder.

    Returns:
        The parsed settings (e.g. ``defaultProvider``, ``defaultModel``), or an
        empty dict if the file does not exist.

    Raises:
        ValueError: If the file can't be read or isn't a JSON object.
    """
    settings_path = _agent_dir() / "settings.json"
    if not settings_path.is_file():
        return {}
    try:
        with open(settings_path) as f:
            settings = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"Couldn't read pi settings at {settings_path}: {e}") from e
    if not isinstance(settings, dict):
        raise ValueError(
            f"pi settings at {settings_path} must be a JSON object, "
            f"got {type(settings).__name__}"
        )
    return settings
