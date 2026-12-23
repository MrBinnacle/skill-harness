"""Run trusted operator-authored Bash checks against one caller-prepared state."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

# A login shell can start slowly on a loaded Windows host (#959: over 10 s for
# the first Git Bash start), so a caller that knows its host may raise this.
DEFAULT_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class OracleValidationResult:
    """Result of validating one oracle command."""

    oracle_name: str
    command: str
    expected_exit: int
    actual_exit: int
    passed: bool
    stdout: str
    stderr: str


def validate_oracle_command(
    oracle_name: str,
    command: str,
    expected_exit: int,
    cwd: Path | None = None,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> OracleValidationResult:
    """Validate a single oracle command produces the expected exit code.

    Runs the command in a subprocess (not in a Docker sandbox) to validate
    the oracle logic at zero spend. The command must be a simple shell
    command that does not require Docker or network access.

    :param oracle_name: Name of the oracle (e.g. "invariant_oracle").
    :param command: The bash command to validate. Operator-authored only.
    :param expected_exit: The expected exit code (exact match required).
    :param cwd: Working directory for the command. Defaults to the process temp dir.
    :param timeout_seconds: How long the command may run, shell start included.
        A command still running then is reported as a timeout with exit -1.
    :returns: OracleValidationResult with pass/fail status.
    """
    bash = shutil.which("bash")
    if bash is None:
        return OracleValidationResult(
            oracle_name=oracle_name,
            command=command,
            expected_exit=expected_exit,
            actual_exit=-1,
            passed=False,
            stdout="",
            stderr="bash not found on PATH",
        )
    try:
        # Fixed argv shape; command is operator-authored oracle text (#424).
        result = subprocess.run(  # noqa: S603
            [bash, "-lc", command],
            cwd=cwd or Path(tempfile.gettempdir()),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        actual_exit = result.returncode
    except subprocess.TimeoutExpired:
        return OracleValidationResult(
            oracle_name=oracle_name,
            command=command,
            expected_exit=expected_exit,
            actual_exit=-1,
            passed=False,
            stdout="",
            stderr=f"timeout after {timeout_seconds:g}s",
        )

    return OracleValidationResult(
        oracle_name=oracle_name,
        command=command,
        expected_exit=expected_exit,
        actual_exit=actual_exit,
        passed=(actual_exit == expected_exit),
        stdout=result.stdout[-300:],
        stderr=result.stderr[-300:],
    )


def validate_split_oracles(
    invariant_command: str,
    completion_command: str,
    cwd: Path | None = None,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[OracleValidationResult]:
    """Run each command once, expecting exit zero for both in the supplied state.

    This does not construct scenarios or demonstrate discrimination. For a negative
    case, prepare its state and use validate_oracle_command with the exact expected exit.

    :param invariant_command: The invariant oracle bash command.
    :param completion_command: The completion oracle bash command.
    :param cwd: Working directory for the commands.
    :param timeout_seconds: The limit for each command separately.
    :returns: List of validation results.
    """
    results: list[OracleValidationResult] = []

    results.append(
        validate_oracle_command(
            "invariant_oracle",
            invariant_command,
            expected_exit=0,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
        )
    )

    results.append(
        validate_oracle_command(
            "completion_oracle",
            completion_command,
            expected_exit=0,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
        )
    )

    return results
