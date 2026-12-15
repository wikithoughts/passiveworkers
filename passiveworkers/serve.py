#!/usr/bin/env python3
"""
passiveworkers/serve.py — the local research desk (single-user UI for passiveworkers.local)
==============================================================================
    python -m passiveworkers.serve          # → http://127.0.0.1:8770
    pworkers serve

One process, one user, no auth, no accounts, no map, no telemetry: a brief box, live
progress while your models research, the rendered report, and the history of every
report in ./reports/. The network app (passiveworkers/net) is the separate multiplayer mode.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from passiveworkers.local import Cancelled, run as run_research
from passiveworkers import paths

app = FastAPI(title="Passive Workers — local research desk")
REPORTS = paths.reports_dir()   # shared ~/.passiveworkers/reports (see passiveworkers/paths.py)
_jobs: dict = {}          # id → {"log":[..],"done":bool,"file":str|None,"error":str|None,"cancel":bool}
_lock = threading.Lock()
_MAX_JOBS = max(1, int(os.environ.get("PW_SERVE_MAX_JOBS", "2") or 2))   # concurrent research runs
_sem = threading.BoundedSemaphore(_MAX_JOBS)   # cap concurrency so two heavy runs don't thrash Ollama
_JOB_HISTORY = 50         # cap the in-memory job map so a long-running desk doesn't leak
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_warned_hosts: set = set()   # ignored PW_SERVE_ALLOWED_HOSTS entries, each warned about once


def _allowed_hosts() -> frozenset:
    """Loopback names, the configured bind host (a wildcard bind adds nothing: it is not a name a
    browser should be using to reach this unauthenticated desk) and any PW_SERVE_ALLOWED_HOSTS
    entries (comma list of hostnames/IPs, for reaching the desk over a LAN or Tailscale name)."""
    extra = set()
    host = os.environ.get("PW_SERVE_HOST", "127.0.0.1").strip().strip("[]").lower()
    if host and host not in ("0.0.0.0", "::"):
        extra.add(host)
    for entry in os.environ.get("PW_SERVE_ALLOWED_HOSTS", "").split(","):
        entry = entry.strip().lower()
        parsed = _split_host(entry)
        if parsed and parsed[0] not in ("0.0.0.0", "::"):
            extra.add(parsed[0])
        elif entry and entry not in _warned_hosts:
            # fails closed (a 403 "forbidden host"), so say why once instead of leaving a silent typo
            _warned_hosts.add(entry)
            print(f"  warning: PW_SERVE_ALLOWED_HOSTS entry {entry!r} ignored: use a plain hostname or "
                  "IP (IPv6 in [brackets]); wildcards are not allowed", file=sys.stderr, flush=True)
    return _LOOPBACK_HOSTS | extra


# host[:port] exactly, as a browser sends it: no userinfo, path, spaces or other junk.
_HOST_PORT = re.compile(r"(?:\[(?P<v6>[0-9a-f:.]+)\]|(?P<name>[a-z0-9.-]+))(?::(?P<port>[0-9]{1,5}))?")
_DEFAULT_PORT = {"http": 80, "https": 443}


def _split_host(netloc: str):
    """'localhost:8770' → ('localhost', 8770), '[::1]' → ('::1', None); None when it is not a
    plain host[:port] (e.g. 'evil@localhost', '[::1', '')."""
    m = _HOST_PORT.fullmatch(netloc)
    if not m:
        return None
    return m.group("v6") or m.group("name"), int(m.group("port")) if m.group("port") else None


def _origin_of(scheme: str, netloc: str):
    """(scheme, host, port) with the scheme's default port filled in; None when unparseable."""
    parsed = _split_host(netloc)
    if parsed is None or scheme not in _DEFAULT_PORT:
        return None
    return scheme, parsed[0], parsed[1] or _DEFAULT_PORT[scheme]


@app.middleware("http")
async def _host_allowlist(request: Request, call_next):
    # DNS-rebinding defence: the desk has no auth by design, so a page on evil.example that
    # rebinds its name to 127.0.0.1 must not be able to read reports or start runs. A browser
    # always sends the name it resolved in Host, so only loopback names (+ PW_SERVE_HOST and
    # PW_SERVE_ALLOWED_HOSTS) pass. A cross-origin browser request must also carry an Origin equal
    # to the desk's own (scheme, host AND port), so another app on localhost:3000 can't POST here.
    host = request.headers.get("host", "").lower()
    parsed = _split_host(host)
    if parsed is None or parsed[0] not in _allowed_hosts():
        return PlainTextResponse("forbidden host", status_code=403)
    origin = request.headers.get("origin")
    if origin is not None:
        scheme, _, netloc = origin.lower().partition("://")
        served = _origin_of(request.url.scheme, host)
        if served is None or _origin_of(scheme, netloc) != served:
            return PlainTextResponse("forbidden origin", status_code=403)
    return await call_next(request)


class Brief(BaseModel):
    brief: str = Field(..., max_length=4000)
    depth: str = Field(default="standard", pattern="^(quick|standard|deep)$")
    analysts: int = Field(default=3, ge=1, le=4)
    scope: str = Field(default="both", pattern="^(both|web|local)$")   # library-only research (D19)


def _work(job_id: str, b: Brief) -> None:
    j = _jobs[job_id]

    def progress(msg: str) -> None:
        with _lock:
            j["log"].append(msg)

    try:
        path = run_research(b.brief, depth=b.depth, n_analysts=b.analysts, scope=b.scope,
                            on_progress=progress,
                            should_cancel=lambda: _jobs.get(job_id, {}).get("cancel"))
        with _lock:
            j["file"], j["done"] = path.name, True
    except Cancelled:
        with _lock:
            j["error"], j["done"] = "cancelled", True
    except (Exception, SystemExit) as e:
        # run_research raises SystemExit on the common first-run failures (Ollama down, no models).
        # SystemExit is a BaseException, NOT caught by `except Exception` — without it the job would
        # hang at done=False forever. Record the error and mark done so the desk shows it cleanly.
        with _lock:
            j["error"], j["done"] = f"{type(e).__name__}: {e}", True
    finally:
        _sem.release()


def _prune_jobs() -> None:
    """Evict the oldest DONE jobs once the map exceeds its cap (caller holds _lock). At most
    _MAX_JOBS jobs are ever in-flight, so there are always enough finished ones to drop."""
    if len(_jobs) < _JOB_HISTORY:
        return
    done = [k for k, v in _jobs.items() if v.get("done")]
    for k in done[:len(_jobs) - _JOB_HISTORY + 1]:
        _jobs.pop(k, None)


@app.post("/research")
def research(b: Brief):
    # bound concurrency: two heavy multi-model runs would fight for the same Ollama and both crawl
    if not _sem.acquire(blocking=False):
        raise HTTPException(429, f"{_MAX_JOBS} research run(s) already in progress — wait for one to finish")
    try:
        job_id = uuid.uuid4().hex[:12]
        with _lock:
            _prune_jobs()
            _jobs[job_id] = {"log": [], "done": False, "file": None, "error": None, "cancel": False}
        threading.Thread(target=_work, args=(job_id, b), daemon=True).start()
    except Exception:
        _sem.release()   # never leak the permit if setup / thread-start fails before _work can run
        raise
    return {"job_id": job_id}


@app.post("/cancel/{job_id}")
def cancel(job_id: str):
    j = _jobs.get(job_id)
    if not j:
        raise HTTPException(404)
    with _lock:
        j["cancel"] = True   # picked up at the next analyst boundary (run raises Cancelled)
    return {"ok": True}


@app.get("/progress/{job_id}")
def progress(job_id: str):
    j = _jobs.get(job_id)
    if not j:
        raise HTTPException(404)
    with _lock:
        return {"log": list(j["log"]), "done": j["done"], "file": j["file"], "error": j["error"]}


@app.get("/reports")
def reports():
    if not REPORTS.exists():
        return []
    return sorted((p.name for p in REPORTS.glob("*.md")), reverse=True)


@app.get("/report/{name}", response_class=PlainTextResponse)
def report(name: str):
    # Look the name up among the directory's own *.md entries instead of building a path from it:
    # user input is only ever a dict key, never part of a filesystem path (no traversal).
    known = {q.name: q for q in REPORTS.glob("*.md")} if REPORTS.exists() else {}
    p = known.get(name)
    if p is None or p.is_symlink() or not p.is_file():
        raise HTTPException(404)
    # defence in depth: whatever the entry is, it must resolve strictly inside REPORTS
    if not p.resolve().is_relative_to(REPORTS.resolve()):
        raise HTTPException(404)
    return p.read_text()


@app.get("/", response_class=HTMLResponse)
def home():
    from passiveworkers import get_version
    return SERVE_HTML.replace("__PW_VERSION__", get_version())


SERVE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Research desk — Passive Workers</title>
<style>
/*__THEME__*/
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 -apple-system,Segoe UI,Inter,sans-serif}
.wrap{max-width:860px;margin:0 auto;padding:28px 18px}
h1{font-size:20px;margin:0 0 2px} .sub{color:var(--muted);font-size:13px;margin-bottom:18px}
textarea{width:100%;box-sizing:border-box;min-height:84px;background:var(--cardin);color:var(--ink);
  border:1px solid var(--edge);border-radius:12px;padding:11px;font:inherit;resize:vertical}
select,button{background:var(--cardin);color:var(--ink);border:1px solid var(--edge);border-radius:10px;
  padding:8px 12px;font:inherit;cursor:pointer;transition:filter .12s ease,transform .02s ease}
button:hover,select:hover{filter:brightness(1.12)} button:active{transform:translateY(1px)}
button:focus-visible,select:focus-visible,textarea:focus-visible,a:focus-visible{
  outline:2px solid var(--acc);outline-offset:2px;border-radius:8px}
button.go{background:var(--btn);border-color:var(--btn-edge);font-weight:600;margin-left:auto}
.row{display:flex;gap:10px;align-items:center;margin-top:10px;flex-wrap:wrap}
.card{background:var(--card);border:1px solid var(--edge);border-radius:14px;padding:14px 16px;margin-top:16px}
.muted{color:var(--muted)} .log div{font-size:12.5px;color:var(--muted);padding:1px 0}
.err{color:var(--bad)}
.spin{display:none;width:12px;height:12px;margin-right:7px;vertical-align:-1px;border:2px solid var(--edge);
  border-top-color:var(--acc);border-radius:50%;animation:spin .7s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){.spin{animation:none}}
.report h1,.report h3{margin:14px 0 6px}.report h4{margin:10px 0 4px}
.report a{color:var(--acc);word-break:break-all}
.hist div{cursor:pointer;padding:6px 2px;border-top:1px dashed #1b2750}
.hist div:hover{color:#fff}
@media(max-width:820px){.wrap{padding:20px 12px}}
@media(max-width:480px){.row{gap:8px}.go{margin-left:0;width:100%}select{flex:1 1 auto}}
@media print{body *{visibility:hidden}#out,#out *{visibility:visible}#out{position:absolute;left:0;top:0;width:100%;border:0}.noprint{display:none!important}}
</style></head><body><div class="wrap">
<h1><span aria-hidden="true">🌍</span> Passive Workers</h1>
<div class="sub">Research desk · your models, your connection, your disk — nothing leaves this machine but the web searches.</div>
<textarea id="brief" aria-label="Research brief" placeholder="What should be researched?"></textarea>
<div class="row">
  <select id="depth" aria-label="Research depth"><option value="quick">quick (~2–5 min)</option>
    <option value="standard" selected>standard (~5–15 min)</option>
    <option value="deep">deep (~15–30 min)</option></select>
  <select id="analysts" aria-label="Number of analysts"><option>1</option><option>2</option><option selected>3</option><option>4</option></select>
  <select id="scope" aria-label="Sources"><option value="both" selected>web + library</option><option value="web">web only</option><option value="local">my library only</option></select>
  <span class="muted">local models as independent analysts</span>
  <button class="go" id="go" aria-label="Start research">Research →</button>
</div>
<div class="card" id="live" style="display:none" aria-live="polite"><span class="spin" id="spin" aria-hidden="true"></span><b id="status">working…</b><button id="cancel" style="display:none;float:right;padding:4px 10px" aria-label="Cancel research">Cancel</button><div class="log" id="log" role="log" aria-label="Research progress"></div></div>
<div class="card report" id="out" style="display:none"></div>
<div class="card hist"><b><span aria-hidden="true">📄</span> Past reports</b><div id="hist" class="muted">none yet</div></div>
<!--__FOOTER__-->
<script>
/*__ESC__*/
function md(t){
  let h=esc(t||'');
  h=h.replace(/^### (.*)$/gm,'<h4>$1</h4>').replace(/^## (.*)$/gm,'<h3>$1</h3>').replace(/^# (.*)$/gm,'<h1>$1</h1>');
  h=h.replace(/\\*\\*([^*]+)\\*\\*/g,'<b>$1</b>');
  h=h.replace(/(^|[\\s(])_([^_\\n]+)_(?=[\\s.,;:)]|$)/gm,'$1<i>$2</i>');
  h=h.replace(/^- (.*)$/gm,'• $1');
  h=h.replace(/(https?:\\/\\/[^\\s<)\\]]+)/g,'<a href="$1" target="_blank" rel="noopener">$1</a>');
  h=h.replace(/\\n{2,}/g,'</p><p>').replace(/\\n/g,'<br>');
  return '<p>'+h+'</p>';
}
async function refreshHist(){
  try{const l=await (await fetch('/reports')).json();
    const el=document.getElementById('hist');
    if(!l.length){el.textContent='none yet';return}
    el.innerHTML=l.map(n=>'<div data-name="'+esc(n)+'">'+esc(n)+'</div>').join('');
  }catch(e){}
}
async function openReport(name){
  const t=await (await fetch('/report/'+encodeURIComponent(name))).text();
  const o=document.getElementById('out');o.style.display='';
  o.innerHTML='<button class="noprint" onclick="window.print()" style="float:right;padding:4px 10px" aria-label="Save as PDF">🖨 Save as PDF</button>'+md(t);
  o.scrollIntoView({behavior:'smooth'});
}
let timer=null,jobId=null;
document.getElementById('go').onclick=async()=>{
  const brief=document.getElementById('brief').value.trim();if(!brief)return;
  const body={brief:brief,depth:document.getElementById('depth').value,
              analysts:+document.getElementById('analysts').value,
              scope:document.getElementById('scope').value};
  const r=await fetch('/research',{method:'POST',headers:{'Content-Type':'application/json'},
                                   body:JSON.stringify(body)});
  const live=document.getElementById('live');live.style.display='';
  document.getElementById('out').style.display='none';document.getElementById('log').innerHTML='';
  const st=document.getElementById('status'),sp=document.getElementById('spin'),cb=document.getElementById('cancel');
  if(!r.ok){const e=await r.json().catch(()=>({}));sp.style.display='none';cb.style.display='none';
    st.className='err';st.textContent='✗ '+(e.detail||'busy — a run is already in progress');return}
  const j=await r.json();jobId=j.job_id;
  cb.style.display='';cb.disabled=false;cb.textContent='Cancel';
  st.className='';st.textContent='working…';sp.style.display='inline-block';
  if(timer)clearInterval(timer);
  timer=setInterval(async()=>{
    const rp=await fetch('/progress/'+j.job_id);
    if(!rp.ok){clearInterval(timer);timer=null;sp.style.display='none';cb.style.display='none';
      st.className='err';st.textContent='✗ lost track of this job (server restarted?) — see Past reports';
      refreshHist();return}
    const p=await rp.json();
    document.getElementById('log').innerHTML=p.log.map(l=>'<div>'+esc(l)+'</div>').join('');
    if(p.done){clearInterval(timer);timer=null;sp.style.display='none';cb.style.display='none';
      st.className=p.error?'err':'';st.textContent=p.error?('✗ '+p.error):'done ✓';
      if(p.file){openReport(p.file)}
      refreshHist();
    }
  },1500);
};
document.getElementById('cancel').onclick=async()=>{
  if(!jobId)return;const cb=document.getElementById('cancel');cb.disabled=true;cb.textContent='cancelling…';
  try{await fetch('/cancel/'+jobId,{method:'POST'})}catch(e){}
};
document.getElementById('hist').addEventListener('click',e=>{
  const d=e.target.closest('[data-name]');if(d)openReport(d.dataset.name);
});
refreshHist();
</script></div></body></html>
"""

# Shared UI fragments (theme palette, footer, esc()), substituted in at import (passiveworkers.net.ui_common).
from passiveworkers.net import ui_common as _ui  # noqa: E402
SERVE_HTML = (SERVE_HTML
              .replace("/*__THEME__*/", _ui.THEME_CSS)
              .replace("<!--__FOOTER__-->", _ui.FOOTER_HTML)
              .replace("/*__ESC__*/", _ui.ESC_JS))


def main() -> None:
    import uvicorn
    host = os.environ.get("PW_SERVE_HOST", "127.0.0.1")  # 0.0.0.0 only inside containers
    port = int(os.environ.get("PW_SERVE_PORT", "8770") or 8770)
    _allowed_hosts()   # warn about bad PW_SERVE_ALLOWED_HOSTS entries at startup, not on the first request
    print(f"🔬 Research desk → http://{host}:{port}  (Ctrl-C to stop)", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
