"""checklib.cli_wrap's error contract (#399): an error goes to stdout and to the
script's own --out, so a caller reading only that file never finds nothing, or
the last run's pass, there. No tool runs."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "engine" / "lib"))

import checklib  # noqa: E402


def fail():
    raise checklib.CheckError("openroad timed out after 5 s")


def test_an_error_replaces_what_the_out_file_held(tmp_path, capsys):
    report = tmp_path / "r.json"
    report.write_text('{"status": "pass"}', encoding="utf-8")
    argv = ["--workspace", "w", "--out", str(report), "--skill=vde"]
    assert checklib.cli_wrap("x", fail, argv) == 2
    out = json.loads(report.read_text(encoding="utf-8"))
    assert out["status"] == "error" and "timed out" in out["error"]
    assert json.loads(capsys.readouterr().out) == out


def test_an_error_makes_the_out_files_folder(tmp_path, capsys):
    report = tmp_path / "log" / "r.json"
    assert checklib.cli_wrap("x", fail, [f"--out={report}"]) == 2
    assert json.loads(report.read_text(encoding="utf-8"))["status"] == "error"


def test_an_out_that_cannot_be_written_still_reports_the_error(tmp_path, capsys):
    assert checklib.cli_wrap("x", fail, ["--out", str(tmp_path)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert "timed out" in out["error"] and out["out_not_written"]


def test_refused_arguments_replace_what_the_out_file_held(tmp_path, capsys):
    out = tmp_path / "r.json"
    out.write_text('{"status": "pass"}')

    def refuse():
        raise SystemExit(2)
    with pytest.raises(SystemExit) as exc:
        checklib.cli_wrap("s.py", refuse, ["--n", "abc", "--out", str(out)])
    assert exc.value.code == 2
    assert json.loads(out.read_text())["status"] == "error"


def test_help_leaves_the_out_file_alone(tmp_path):
    out = tmp_path / "r.json"
    out.write_text('{"status": "pass"}')

    def show_help():
        raise SystemExit(0)
    with pytest.raises(SystemExit):
        checklib.cli_wrap("s.py", show_help, ["-h", "--out", str(out)])
    assert json.loads(out.read_text())["status"] == "pass"


def test_the_process_arguments_are_read_only_when_asked(tmp_path, monkeypatch, capsys):
    report = tmp_path / "r.json"
    monkeypatch.setattr(sys, "argv", ["x", "--out", str(report)])
    assert checklib.cli_wrap("x", fail) == 2
    assert not report.exists()
    assert checklib.cli_wrap("x", fail, None) == 2
    assert report.is_file()


def test_every_script_hands_cli_wrap_its_arguments():
    """A call without them would drop an error's --out copy without a word."""
    calls = {}
    for path in sorted((REPO / "engine" / "scripts").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"checklib\.cli_wrap\(", text):
            depth, end = 1, m.end()
            while depth:
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                end += 1
            calls[f"{path.name}:{text.count(chr(10), 0, m.start()) + 1}"] = \
                text[m.end():end - 1]
    assert len(calls) > 50
    assert [c for c, body in calls.items()
            if not re.search(r",\s*(argv|None)$", body)] == []
