import os
import subprocess
import sys
from pathlib import Path

PROBE = '''
import socket
import subprocess
import sys


def test_probe(tmp_path):
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(tmp_path / "mux.sock"))
    child = subprocess.run([sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],
                           capture_output=True, text=True, check=True)
    assert child.stdout.strip() == "/tmp"
'''


def test_conftest_shortens_oversized_tmpdir_for_sockets_and_subprocesses(tmp_path):
    long_tmp = tmp_path / ("deliberately-long-nested-tmpdir-" + "x" * 80)
    long_tmp.mkdir()
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / "test_probe.py").write_text(PROBE)
    tests = Path(__file__).parent
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "conftest", str(probe)],
        cwd=probe, capture_output=True, text=True, timeout=60,
        env={**os.environ, "TMPDIR": str(long_tmp), "PYTHONPATH": str(tests)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
