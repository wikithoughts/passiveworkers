"""Review-hardening regressions for the CodeQL fixes: atomic private credential writes, trial
finalize on split and legacy layouts, symlink containment in /report, and the 409 escrow refusal."""
import importlib
import importlib.util
import json
import pathlib
import stat

import pytest

import passiveworkers.serve as serve

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_script(name):
    spec = importlib.util.spec_from_file_location(f"_s_{name}", ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── run_trial: atomic, symlink-safe private write ────────────────────────────────────────────────
def test_write_private_failure_keeps_previous_credential(tmp_path, monkeypatch):
    rt = _load_script("run_trial")
    f = tmp_path / "user_secret"
    f.write_bytes(b"OLD-VALID")
    f.chmod(0o600)

    def boom(fd, data):
        raise OSError("disk full")
    monkeypatch.setattr(rt.os, "write", boom)
    with pytest.raises(OSError):
        rt.write_private(f, b"NEW")
    assert f.read_bytes() == b"OLD-VALID"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["user_secret"]     # no temp litter


def test_write_private_replaces_symlink_without_following_it(tmp_path):
    rt = _load_script("run_trial")
    victim = tmp_path / "victim"
    victim.write_text("keep")
    f = tmp_path / "user_secret"
    f.symlink_to(victim)
    rt.write_private(f, b"SEKRET")
    assert victim.read_text() == "keep"                  # the link target was never written through
    assert not f.is_symlink() and f.read_bytes() == b"SEKRET"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_private_out_dir_refuses_symlink_and_tightens_own_dir(tmp_path):
    rt = _load_script("run_trial")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(SystemExit):
        rt.ensure_private_dir(link)
    loose = tmp_path / "loose"
    loose.mkdir()
    loose.chmod(0o777)
    assert stat.S_IMODE(rt.ensure_private_dir(loose).stat().st_mode) == 0o700
    assert stat.S_IMODE(rt.ensure_private_dir(tmp_path / "fresh").stat().st_mode) == 0o700


def test_private_out_dir_refuses_regular_file(tmp_path):
    rt = _load_script("run_trial")
    f = tmp_path / "notadir"
    f.write_text("x")
    with pytest.raises(SystemExit):
        rt.ensure_private_dir(f)


# ── judge_trial --finalize: split layout and legacy results.json layout ──────────────────────────
def _finalize_fixture(jt, tmp_path, monkeypatch, results):
    monkeypatch.setattr(jt, "OUT", tmp_path)
    monkeypatch.setattr(jt, "ROOT", tmp_path)
    (tmp_path / (".vps" + ".env")).write_text("PW_PORT=1\n")
    (tmp_path / "results.json").write_text(json.dumps(results))
    (tmp_path / "mapping.json").write_text(json.dumps({"1": {"A": "council", "B": "single", "job_id": "j1"}}))
    (tmp_path / "judge_a.json").write_text(json.dumps({"1": {"verdict": "A"}}))
    (tmp_path / "judge_b.json").write_text(json.dumps({"1": "A"}))
    (tmp_path / "blind_pairs.json").write_text(json.dumps([{"n": 1, "category": "geo"}]))
    sent = []

    class _R:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=0):
        sent.append(dict(getattr(req, "headers", {})))
        return _R()
    monkeypatch.setattr(jt.urllib.request, "urlopen", fake_open)
    return sent


def test_finalize_reads_split_secret_file(tmp_path, monkeypatch):
    jt = _load_script("judge_trial")
    sent = _finalize_fixture(jt, tmp_path, monkeypatch, {"results": []})
    (tmp_path / "user_secret").write_text("SPLIT-SEC\n")
    jt.finalize()
    assert (tmp_path / "final.json").exists()
    assert any(h.get("X-user-secret") == "SPLIT-SEC" for h in sent)


def test_finalize_falls_back_to_legacy_results_json(tmp_path, monkeypatch):
    jt = _load_script("judge_trial")
    sent = _finalize_fixture(jt, tmp_path, monkeypatch, {"user_secret": "LEGACY-SEC", "results": []})
    jt.finalize()                                         # no user_secret file: must not FileNotFoundError
    assert (tmp_path / "final.json").exists()
    assert any(h.get("X-user-secret") == "LEGACY-SEC" for h in sent)
    assert "LEGACY-SEC" not in (tmp_path / "final.json").read_text()
    assert not (tmp_path / "user_secret").exists()        # never migrated/written back


# ── serve.report: symlink escape inside REPORTS ──────────────────────────────────────────────────
def test_report_symlink_to_outside_file_is_404_over_http(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(serve, "REPORTS", reports)
    outside = tmp_path / "outside.md"
    outside.write_text("TOP SECRET")
    (reports / "link.md").symlink_to(outside)
    (reports / "ok.md").write_text("OK")
    c = TestClient(serve.app, base_url="http://127.0.0.1:8770")   # Host must pass the allow-list
    r = c.get("/report/link.md")
    assert r.status_code == 404 and "TOP SECRET" not in r.text
    assert c.get("/report/ok.md").text == "OK"


# ── 409 escrow refusal over HTTP: fixed text, no internals ───────────────────────────────────────
def test_deliver_escrow_refusal_http_409_leaks_nothing(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("PW_DB", str(tmp_path / "e.db"))
    monkeypatch.setenv("PW_TOKEN", "tok")
    for m in ("passiveworkers.ledger", "passiveworkers.net.config", "passiveworkers.net.store",
              "passiveworkers.net.coordinator_app"):
        importlib.reload(importlib.import_module(m))
    import passiveworkers.ledger as led
    import passiveworkers.net._store_assisted as sa
    import passiveworkers.net.coordinator_app as capp
    monkeypatch.setattr(sa, "InsufficientCredit", led.InsufficientCredit)
    store = capp.store
    j = store.register_user("alice")
    assert "user_secret" in j
    store.ledger.accounts  # ledger is live
    monkeypatch.setattr(store, "node_for_secret", lambda s: "n1")
    # real refusal branch: accepted task whose escrow cannot cover the payout
    monkeypatch.setattr(store, "deliver_assisted",
                        lambda *a, **k: {"ok": False, "error": "settlement refused: escrow cannot cover the payout"})
    r = TestClient(capp.app).post("/tasks/t1/deliver", json={"deliverable": "x"},
                                  headers={"X-Node-Secret": "s"})
    assert r.status_code == 409
    assert r.json() == {"detail": "settlement refused: escrow cannot cover the payout"}
    assert "Traceback" not in r.text and "InsufficientCredit" not in r.text
