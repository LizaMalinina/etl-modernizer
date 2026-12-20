"""The SQL generated from the real fixture packages must be valid: build it with dbt on empty stand-in tables."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.slow
def test_models_from_real_packages_build_on_stand_in_tables(tmp_path):
    out = tmp_path / "result.json"
    subprocess.run([sys.executable, str(ROOT / "tools" / "build_real_projects.py"), str(ROOT / "tests" / "fixtures" / "real"), "--json", str(out)],
                   check=True, capture_output=True, text=True)
    rows = json.loads(out.read_text(encoding="utf-8"))
    assert len(rows) >= 27 and not [r for r in rows if r["status"] == "CRASH"]
    # a model the generator calls AUTO or REVIEW must at least be valid SQL
    broken = [(r["package"], r["model"], r["message"][:200]) for r in rows if not r["built"] and r["status"] != "MANUAL WORK NEEDED"]
    assert not broken
    # in this fixture set even the models that need manual work compile and run
    assert all(r["built"] for r in rows), [(r["package"], r["model"], r["error"]) for r in rows if not r["built"]]
