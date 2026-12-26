"""Regression coverage for cross-suite test collection order."""
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
LT_TEST = "lt_stress/lt_loop_test/core/test_lt_his_map.py"
ENV_TEST = "tests/test_switch_env_collect.py"


class CoreImportIsolationTest(unittest.TestCase):
    def _check_order(self, *paths):
        # Fresh interpreters expose collisions hidden by earlier module imports.
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTEST_ADDOPTS", None)
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *paths],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_lt_then_environment(self):
        self._check_order(LT_TEST, ENV_TEST)

    def test_environment_then_lt(self):
        self._check_order(ENV_TEST, LT_TEST)


if __name__ == "__main__":
    unittest.main()
