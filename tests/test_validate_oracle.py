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
        # helper's 10 s limit (#959: 3.7 s to over 10 s cold, about 0.2 s after).
        # Start one outside the limit so the cases below measure the helper.
        subprocess.run(["bash", "-lc", "true"], check=False, capture_output=True)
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
