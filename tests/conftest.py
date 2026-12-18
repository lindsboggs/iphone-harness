import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from mock_wda import MockWDA
from usb_fakes import fake_usb

# Linux caps AF_UNIX paths at 108 bytes. A long inherited TMPDIR pushes pytest's basetemp,
# xdist workers, Unix socket fixtures and Chromium's SingletonSocket past it. Shorten it at
# import time, before pytest builds basetemp and workers or subprocesses inherit os.environ.
# An explicit --basetemp is left alone.
if len(tempfile.gettempdir()) > 32:
    os.environ["TMPDIR"] = tempfile.tempdir = "/tmp"


@pytest.fixture
def wda():
    with MockWDA() as server:
        yield server


@pytest.fixture
def usb(tmp_path):
    with fake_usb(tmp_path) as env:
        yield env


@pytest.fixture
def cli(tmp_path):
    def run(*args, env=None, input=None, expected=0):
        executable = Path(sys.executable).with_name("iphone-harness")
        result = subprocess.run(
            [str(executable), *map(str, args)], input=input, capture_output=True, text=True, timeout=10,
            env={**os.environ, "IPHONE_HARNESS_WORK_DIR": str(tmp_path / "work"), **(env or {})},
        )
        assert result.returncode == expected, (result.args, result.stdout, result.stderr)
        return result
    return run
