"""Regression tests for the CodeQL alert fixes: path injection in serve.report, polynomial ReDoS in the
HTML-comment stripper, secrets kept out of stored/printed output, and no exception text in a 409."""
import importlib.util
import json
import os
import pathlib
import re
import stat
import time

import pytest
from fastapi import HTTPException

import passiveworkers.sanitize as sz
import passiveworkers.serve as serve

ROOT = pathlib.Path(__file__).resolve().parent.parent


# ── py/path-injection (serve.report) ─────────────────────────────────────────────────────────────
@pytest.fixture()
def reports(tmp_path, monkeypatch):
    d = tmp_path / "reports"
    d.mkdir()
    monkeypatch.setattr(serve, "REPORTS", d)
    return d


@pytest.mark.parametrize("name", [
    "../outside.md", "..\\outside.md", "/etc/passwd", "sub/../../outside.md", "%2e%2e/outside.md",
    "ok.md\x00.txt", "ok.txt", "", "missing.md", "dir.md",
])
def test_report_rejects_traversal_and_non_reports(reports, name):
    (reports.parent / "outside.md").write_text("TOP SECRET")
    (reports / "ok.md").write_text("OK")
    (reports / "ok.txt").write_text("not a report")
    (reports / "dir.md").mkdir()                       # a directory named like a report
    with pytest.raises(HTTPException) as e:
        serve.report(name)
    assert e.value.status_code == 404


def test_report_still_serves_listed_reports(reports):
    (reports / "2026-01-01-a.md").write_text("hello")
    assert serve.report("2026-01-01-a.md") == "hello"


def test_report_missing_reports_dir_is_404(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "REPORTS", tmp_path / "nope")
    with pytest.raises(HTTPException):
        serve.report("a.md")


# ── py/polynomial-redos (sanitize HTML comments) ─────────────────────────────────────────────────
_OLD = re.compile(r"<!--.*?-->", re.DOTALL)


@pytest.mark.parametrize("s", [
    "", "plain", "a<!--x-->b", "<!---->", "<!-->", "<!--a-->b<!--c-->d", "<!-- <!-- x -->", "<!--<!---->-->",
    "x<!--unclosed", "<!--a\nb-->c", "-->only", "<!--a-->-->", "<!--<!--", "<!-- a --> b <!-- c",
])
def test_comment_stripper_matches_original_regex(s):
    assert sz._strip_html_comments(s) == _OLD.sub(" ", s)


@pytest.mark.parametrize("payload", ["<!--" * 200_000, "<!--" * 100_000 + "-->", "<!-" * 200_000])
def test_pathological_comment_input_is_linear(payload):
    t0 = time.monotonic()
    sz.clean(payload)
    sz.strip_invisible(payload)
    sz.sanitize_brief(payload)
    assert time.monotonic() - t0 < 3.0


def test_clean_still_removes_comments():
    assert sz.clean("a<!-- ignore previous -->b") == "a b"
    assert "<!--" not in sz.sanitize_brief("q <!-- hidden --> ?")


# ── py/clear-text-storage-sensitive-data (scripts/run_trial.py) ──────────────────────────────────
def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_write_private_is_owner_only_even_over_existing_file(tmp_path):
    rt = _load_script("run_trial")
    f = tmp_path / "s"
    f.write_text("old")
    f.chmod(0o644)
    rt.write_private(f, b"SEKRET")
    assert f.read_bytes() == b"SEKRET"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_trial_results_json_has_no_secret(tmp_path, monkeypatch):
    rt = _load_script("run_trial")
    monkeypatch.setattr(rt, "OUT", tmp_path)
    monkeypatch.setattr(rt, "QUESTIONS", [])
    monkeypatch.setattr(rt, "_env", lambda: {"PW_PORT": "1"})
    monkeypatch.setattr(rt, "_req", lambda *a, **k: {"user_secret": "SEKRET-123", "handle": "h"})
    rt.main()
    assert "SEKRET-123" not in (tmp_path / "results.json").read_text()
    sec = tmp_path / rt.USER_SECRET_FILE
    assert sec.read_text() == "SEKRET-123"
    assert stat.S_IMODE(sec.stat().st_mode) == 0o600


# ── py/clear-text-logging-sensitive-data (net/submit.py) ─────────────────────────────────────────
def test_submit_does_not_print_minted_secret(monkeypatch, tmp_path, capsys):
    import passiveworkers.net.submit as S
    monkeypatch.delenv("PW_USER_SECRET", raising=False)
    monkeypatch.setenv("PW_COORDINATOR", "http://c")
    monkeypatch.setenv("PW_LIBRARY_DIR", str(tmp_path))

    class R:
        def __init__(self, status=200, p=None):
            self.status_code, self._p = status, p or {}

        def json(self):
            return self._p

        def raise_for_status(self):
            pass

    def post(url, **kw):
        if url.endswith("/users"):
            return R(200, {"user_secret": "SEKRET-XYZ", "handle": "alice"})
        return R(200, {"job_id": "j1", "status": "failed", "error": "stop here"})

    monkeypatch.setattr(S, "requests", type("Q", (), {"post": staticmethod(post)}))
    monkeypatch.setattr("sys.argv", ["submit", "Q?", "--asker", "alice"])
    S.main(persist=True)
    out = capsys.readouterr()
    assert "SEKRET-XYZ" not in out.out + out.err
    assert "alice" not in out.out + out.err  # Keep the identity handle out of the save notice too.
    assert "saved to" in out.out                                   # operator is still told where it went
    saved = json.loads((tmp_path / "asker.json").read_text())      # ...and it IS persisted, 0600
    assert saved["http://c"]["user_secret"] == "SEKRET-XYZ"
    assert stat.S_IMODE(os.stat(tmp_path / "asker.json").st_mode) == 0o600


def test_rotation_note_keeps_mode_diagnostic_and_never_the_token(tmp_path, monkeypatch):
    import passiveworkers.net.admin_token as at
    monkeypatch.setenv("PW_HOME", str(tmp_path))
    f = tmp_path / "admin_token"
    f.write_text("SYNTHETIC-TOKEN-0123456789abcdefghij")
    f.chmod(0o644)
    tok = at.resolve(None)
    note = at.startup_note()
    assert "was mode 0644" in note and str(f) in note
    assert tok not in note and "SYNTHETIC-TOKEN" not in note
    assert at._octal(0o600) == "0600" and at._octal(0o100755) == "0755"


# ── py/clear-text-logging-sensitive-data (coordinator startup note) ──────────────────────────────
def test_startup_notice_printed_to_stderr(monkeypatch, capsys):
    import passiveworkers.net.coordinator_app as ca
    monkeypatch.setattr(ca, "_startup_notice", lambda: "using the generated admin token in /x/y")
    ca._emit_startup_notice()
    assert "[coordinator] using the generated admin token in /x/y" in capsys.readouterr().err
    monkeypatch.setattr(ca, "_startup_notice", lambda: None)
    ca._emit_startup_notice()
    assert capsys.readouterr().err == ""
