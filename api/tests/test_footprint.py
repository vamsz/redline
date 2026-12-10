"""A 16 GB laptop runs the whole stack: every API process must stay small. scipy (34 MB) and the anthropic SDK (55 MB)
load only when a health scan or a cloud AI call needs them, not in each of the API_WORKERS processes."""
import subprocess
import sys
from pathlib import Path


def test_api_process_does_not_load_heavy_libraries():
    out = subprocess.run([sys.executable, "-c", "import sys, app.main; "
                          "print(sorted(m for m in ('scipy', 'anthropic') if m in sys.modules))"],
                         capture_output=True, text=True, check=True, cwd=Path(__file__).resolve().parents[1]).stdout
    assert out.strip().splitlines()[-1] == "[]"
