import json
from pathlib import Path

from pdf_to_md.gui import main as gui_main
from pdf_to_md.self_test import run_self_test


def test_self_test_verifies_imports_resources_conversion_and_doctor(tmp_path: Path):
    report_file = tmp_path / "self_test.json"
    result = run_self_test(report_out=report_file)
    assert result["ok"] is True
    assert result["checks"]["imports"] == "ok"
    assert result["checks"]["resources"] == "ok"
    assert result["checks"]["conversion"] == "ok"
    assert report_file.exists()
    parsed = json.loads(report_file.read_text(encoding="utf-8"))
    assert parsed["ok"] is True


def test_gui_main_dispatches_self_test_flag_headlessly(tmp_path: Path):
    report_file = tmp_path / "gui_self_test.json"
    rc = gui_main(["--self-test", "--self-test-out", str(report_file)])
    assert rc == 0
    assert json.loads(report_file.read_text(encoding="utf-8"))["ok"] is True
