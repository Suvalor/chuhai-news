"""Regression checks for the calculator's browser-side logic."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest


def test_excel_ratio_converter_javascript():
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI"):
            pytest.fail("Node.js is required for the calculator regression in CI")
        pytest.skip("Node.js is not installed")
    script = Path(__file__).with_name("excel_ratio_converter.test.cjs")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
