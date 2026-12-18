"""Regression coverage for split oracle validation."""

import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from skill_harness.subject import validate_oracle


class TestOracleValidation(TestCase):
    def test_no_simulated_discrimination_api(self) -> None:
        self.assertFalse(hasattr(validate_oracle, "validate_discrimination_cases"))

    @skipUnless(shutil.which("bash"), "requires bash")
    def test_commands_run_in_supplied_directory(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for left, right in ((0, 0), (0, 1), (1, 0), (1, 1), (7, 127)):
                with self.subTest(left=left, right=right):
                    inv, comp = validate_oracle.validate_split_oracles(
                        f"printf i >> trace && exit {left}",
                        f"printf c >> trace && exit {right}",
                        root,
                    )
                    self.assertEqual((root / "trace").read_bytes(), b"ic")
                    (root / "trace").unlink()
                    self.assertEqual((inv.actual_exit, comp.actual_exit), (left, right))
                    self.assertEqual((inv.passed, comp.passed), (left == 0, right == 0))
