"""Regression coverage for split oracle validation."""

import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from skill_harness.subject import validate_oracle


class TestOracleValidation(TestCase):
    def test_no_simulated_discrimination_api(self) -> None:
        self.assertFalse(hasattr(validate_oracle, "validate_discrimination_cases"))

    @skipUnless(shutil.which("bash"), "requires bash")
    def test_commands_run_in_supplied_directory(self) -> None:
        # The first login shell on a Windows host can take longer than the
        # helper's default limit (#959: 3.7 s to over 10 s cold, and over 10 s
        # warm when the host is loaded). Start the same bash the helper resolves
        # once outside any limit that matters, then give each case a limit that
        # is about the host, not about the commands, which finish in
        # milliseconds. The limit itself is covered by the timeout test below.
        bash = shutil.which("bash")
        assert bash is not None
        subprocess.run([bash, "-lc", "true"], check=True, capture_output=True, timeout=300)
        for left, right in ((0, 0), (0, 1), (1, 0), (1, 1), (7, 127)):
            # One directory per case, so a failed case leaves nothing for the next.
            # Git Bash on Windows holds the directory for about 10 ms after it
            # exits (#959: a handle race, no process left behind), so removal
            # errors at cleanup are ignored.
            with (
                self.subTest(left=left, right=right),
                TemporaryDirectory(ignore_cleanup_errors=True) as directory,
            ):
                root = Path(directory)
                inv, comp = validate_oracle.validate_split_oracles(
                    f"printf i >> trace && exit {left}",
                    f"printf c >> trace && exit {right}",
                    root,
                    timeout_seconds=120,
                )
                # Exit codes first: a timed-out command reports -1 here, not
                # as a short trace.
                self.assertEqual(
                    (inv.actual_exit, comp.actual_exit),
                    (left, right),
                    f"invariant stderr: {inv.stderr!r}; completion stderr: {comp.stderr!r}",
                )
                self.assertEqual((root / "trace").read_bytes(), b"ic")
                self.assertEqual((inv.passed, comp.passed), (left == 0, right == 0))

    def test_default_limit_is_ten_seconds(self) -> None:
        self.assertEqual(validate_oracle.DEFAULT_TIMEOUT_SECONDS, 10.0)

    @skipUnless(shutil.which("bash"), "requires bash")
    def test_command_past_its_limit_is_a_timeout_not_a_pass(self) -> None:
        with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            result = validate_oracle.validate_oracle_command(
                "invariant_oracle", "sleep 5", 0, Path(directory), timeout_seconds=0.5
            )
        self.assertEqual((result.actual_exit, result.passed), (-1, False))
        self.assertEqual(result.stderr, "timeout after 0.5s")

    @skipUnless(shutil.which("bash"), "requires bash")
    def test_split_limit_reaches_each_command(self) -> None:
        with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            results = validate_oracle.validate_split_oracles(
                "sleep 5", "sleep 5", Path(directory), timeout_seconds=0.5
            )
        self.assertEqual([r.stderr for r in results], ["timeout after 0.5s"] * 2)
