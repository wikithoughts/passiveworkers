#!/usr/bin/env python3
"""
passiveworkers/net/coordinator_app.py — the networked coordinator (FastAPI, hardened)
==============================================================================
The open-source, self-hostable hub. Holds the ledger, job queue, node registry, and
telemetry; routes tasks and settles credit. Provider-agnostic (all config via env).

AuthN/Z:
  • X-PW-Token  — shared operator token, required on every write endpoint.
  • X-Node-Secret — per-node secret (minted at register, shown once). Required on
    heartbeat/next/result; the node is identified FROM the secret, and a node may only
    complete its OWN tasks (no task hijacking, no score/ledger forgery).

Endpoints:
  POST /nodes/register     {name,country,owner,answer_model,lens,can_judge,judge_model,profile}
                                                       → {node_id, node_secret}   (secret shown once)
  POST /nodes/claim-user   (X-Node-Secret) one-time owner claim of node-earned credit (PW-2, D56)
  POST /nodes/heartbeat    {load}                      [X-Node-Secret]
  GET  /tasks/next                                     [X-Node-Secret]  → task or 204
  POST /tasks/{task_id}/result   {…result…}            [X-Node-Secret]
  POST /jobs               {asker, question}           → {job_id, status}
  GET  /jobs/{job_id}                                  → full job view
  GET  /status                                         → telemetry (no node_id/IP leak)
  GET  /dashboard                                      → live operator map
  GET  /healthz

Request bodies are capped per route BEFORE any parsing or auth: a larger declared Content-Length,
or a chunked body that streams past the cap, gets a 413 (F11 review). PW_MAX_BODY_BYTES (default
4 MiB) is the ceiling for every route. Routes with a documented smaller bound get that instead:
/jobs ≤ _JOBS_BODY_CAP (one 200×2000-char item list, the same list on each of 8 `then` stages,
plus 64 KiB of JSON framing), node /result ≤ _RESULT_BODY_CAP (200 rows: each item JSON-escaped
the way `requests` posts it, plus 8 KiB of escaped output, plus 64 KiB), /deliver ≤ _DELIVER_BODY_CAP (a 200k-char deliverable, JSON-escaped),
blob uploads ≤ _BLOB_BODY_CAP (one 512 KiB chunk + slack), and the small field-capped bodies
(/users, heartbeat, progress, enroll, …) ≤ 64 KiB. A lower ceiling lowers every cap. The route is
matched on the app-relative path (root_path and trailing slashes stripped), as Starlette routes it.
/jobs and /result also reject over-count bodies that are still under the byte cap (too many items,
stages, requires keys, result rows, scores, or council points).

Run:  PW_TOKEN=… python -m passiveworkers.net.coordinator_app   (unset → generated 0600 token, D56)
"""

from __future__ import annotations

import dataclasses
import ipaddress
import os
import re
import secrets
import sys
import threading

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from passiveworkers.net import admin_token as _admin_token
from passiveworkers.net.admin_token import startup_note as _startup_notice
from passiveworkers.net import geoip
from passiveworkers.net.app import APP_HTML
from passiveworkers.net.baseline import generate_baseline
from passiveworkers.net.config import CONFIG, JOB_TYPES, pool_for, task_behavior
from passiveworkers.net.dashboard import DASHBOARD_HTML
from passiveworkers.net.ratelimit import RateLimiter
from passiveworkers.net.store import Store


def _is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_WEAK_TOKEN_MIN_LEN = 24   # `openssl rand -hex 24` (the SELF_HOST.md recipe) is 48 characters


def _weak_token_reason(token: str) -> str | None:
    """Why `token` is too weak to guard the admin routes, or None if it is acceptable."""
    if not token:
        return "empty"
    if token == "dev-token":
        return "the default 'dev-token'"
    if len(token) < _WEAK_TOKEN_MIN_LEN:
        return f"shorter than {_WEAK_TOKEN_MIN_LEN} characters"
    return None


def _startup_guard() -> None:
    """Refuse to expose the coordinator publicly with a default/empty token, and warn when a weak
    token is used on loopback: the documented topology is loopback behind a tunnel or reverse
    proxy, which makes the loopback bind public in practice (review M1)."""
    weak = _weak_token_reason(CONFIG.token)
    if weak is None:
        return
    if not _is_loopback(CONFIG.host):
        raise RuntimeError(
            f"refusing to bind {CONFIG.host} with a weak PW_TOKEN ({weak}). Set a strong PW_TOKEN, "
            "or bind 127.0.0.1 and front it with a tunnel/reverse proxy.")
    if CONFIG.token == "":
        print("[coordinator] WARNING: PW_TOKEN is empty. Every admin route (/admin/enroll, ...) "
              "is refused until you set one; node and user routes are unaffected.",
              file=sys.stderr, flush=True)
    else:
        print(f"[coordinator] WARNING: PW_TOKEN is {weak}. Loopback is not private when a tunnel "
              "or reverse proxy fronts this coordinator (the documented setup): anyone who can "
              "reach it can guess the admin token and mint enrollment grants. Set a strong "
              "PW_TOKEN, e.g. `openssl rand -hex 24`.", file=sys.stderr, flush=True)


def _resolve_admin_token() -> None:
    """D56 / PW-3: no guessable default. Unset (or legacy `dev-token`) PW_TOKEN -> a generated, persisted
    0600 token; the token itself is never printed, only the file that holds it."""
    global CONFIG
    token = _admin_token.resolve(os.environ.get("PW_TOKEN"))
    if token != CONFIG.token:
        CONFIG = dataclasses.replace(CONFIG, token=token)
    _emit_startup_notice()


def _emit_startup_notice() -> None:
    """Print the operator note for the last resolve. It is built from the token file PATH and the
    event only (see ``admin_token.startup_note``) and has no access to the token value."""
    notice = _startup_notice()
    if notice:
        print(f"[coordinator] {notice}", file=sys.stderr, flush=True)


_resolve_admin_token()
_startup_guard()
if os.environ.get("PW_TRUST_XFF", "0").lower() in ("1", "true", "yes"):
    # D36 review: trusting X-Forwarded-For for rate-limit keys is only safe behind a reverse proxy
    # that SETS and STRIPS client-supplied XFF — otherwise clients rotate it to bypass the limit.
    print("[coordinator] PW_TRUST_XFF enabled — rate-limit keys trust X-Forwarded-For. Ensure your "
          "reverse proxy sets AND sanitizes that header (drops client-supplied values), or attackers "
          "can rotate it to defeat per-client limits.", flush=True)


_MAX_BODY_DEFAULT = 4 * 1024 * 1024   # see the module docstring for why 4 MiB
# /deliver: 200k chars at ≤ 12 bytes each (an astral char JSON-escaped as a \uXXXX\uXXXX surrogate
# pair), plus 16 KiB for signature + signer_pub (≤ 300 chars) and the JSON keys.
_DELIVER_BODY_CAP = 12 * 200_000 + 16 * 1024
_SMALL_BODY_CAP = 64 * 1024           # bodies whose every field is length-capped (or that have none)
_BLOB_CAP = 512 * 1024   # max bytes for one content-addressed chunk
# A blob upload is the raw chunk (application/octet-stream, no JSON/multipart envelope), so the
# route cap only adds slack: put_blob's exact _BLOB_CAP check ("chunk too large") decides at the edge.
_BLOB_BODY_CAP = _BLOB_CAP + 16 * 1024

# /jobs and /result used to share the 4 MiB ceiling (B-341). Their useful payloads are already
# bounded by the store: create_job / _norm_then keep at most 200 items of 2000 characters, and a
# `then` pipeline is at most _MAX_CHAIN_STAGES (8). The /jobs byte cap is those characters plus
# 64 KiB of JSON framing. The /result byte cap is the same rows after requests escapes each
# character as \uXXXX, plus escaped output, plus 64 KiB — the constants below. Both sit under
# the ceiling, so padding is a 413 before auth. They are not the ~256 KiB figure from the
# backlog note: one full item list alone is 400,000 bytes, and a pipeline may repeat that list
# on every stage. A fully JSON-escaped astral payload can still exceed the cap; the store would
# have clipped that text to 2000 characters anyway.
_JOBS_ITEMS_MAX = 200
_JOBS_ITEM_CHARS = 2000
_JOBS_STAGES_MAX = 8                 # passiveworkers.net._store_base._MAX_CHAIN_STAGES
_REQUIRES_KEYS_MAX = 16              # model, min_ram_gb, min_reputation, plus slack
_JOBS_BODY_CAP = (1 + _JOBS_STAGES_MAX) * _JOBS_ITEMS_MAX * _JOBS_ITEM_CHARS + 64 * 1024
# One shard can be the whole item list, and the worker posts it with requests (`json=`), which
# escapes non-ASCII as \uXXXX (6 bytes). A full shard of 200 × 2,000 non-ASCII characters is
# 2.4 MiB before outputs — under the old ceiling, and over a cap that counted one byte per
# character. Astral characters escape to 12 bytes; a full shard of those already exceeded the
# 4 MiB ceiling, so this cap does not try to fit them. Output room is 8 KiB of escaped bytes
# per row (batch generation asks for 220 tokens).
_RESULT_ROWS_MAX = _JOBS_ITEMS_MAX
_RESULT_JSON_ESCAPE = 6
_RESULT_OUTPUT_JSON = 8 * 1024
_RESULT_BODY_CAP = (_RESULT_ROWS_MAX * (_JOBS_ITEM_CHARS * _RESULT_JSON_ESCAPE + _RESULT_OUTPUT_JSON)
                    + 64 * 1024)
_RESULT_MAX_KEYS = 32
_RESULT_MAX_SCORES = 64
_RESULT_MAX_COUNCIL = 128            # deliberate() slices consensus/disagreements to 6; unique is not sliced

# POST routes whose body has a documented bound below the ceiling. Non-POST requests carry no body
# (64 KiB); an unlisted POST gets the ceiling. A new POST route with a small body belongs here.
_ROUTE_CAPS = (
    (re.compile(r"/tasks/[^/]+/deliver"), _DELIVER_BODY_CAP),
    (re.compile(r"/tasks/[^/]+/result"), _RESULT_BODY_CAP),
    (re.compile(r"/jobs/[^/]+/blobs/[^/]+"), _BLOB_BODY_CAP),
    (re.compile(r"/tasks/[^/]+/(?:progress|accept)"), _SMALL_BODY_CAP),
    (re.compile(r"/jobs/[^/]+/(?:feedback|rate)"), _SMALL_BODY_CAP),
    (re.compile(r"/jobs"), _JOBS_BODY_CAP),
    (re.compile(r"/(?:users|nodes/register|nodes/claim-user|nodes/heartbeat|admin/enroll)"), _SMALL_BODY_CAP),
)


def _max_body_bytes() -> int:
    """The request-body ceiling in bytes (PW_MAX_BODY_BYTES). Invalid or non-positive → the default:
    there is deliberately no 'unbounded' setting."""
    try:
        cap = int(os.environ.get("PW_MAX_BODY_BYTES", _MAX_BODY_DEFAULT))
    except (TypeError, ValueError):
        return _MAX_BODY_DEFAULT
    return cap if cap > 0 else _MAX_BODY_DEFAULT


def _route_path(path: str, root_path: str) -> str:
    """The path the router sees: uvicorn --root-path (and ASGI mounts) put root_path in front of
    scope["path"], and Starlette strips it the same way (a whole segment only) before matching.
    Trailing slashes go too, so /users/ gets /users's cap, not the ceiling."""
    if root_path and (path == root_path or path.startswith(root_path + "/")):
        path = path[len(root_path):]
    return path.rstrip("/")


def _body_cap_for(method: str, path: str, root_path: str = "") -> int:
    """One request's cap: its route's documented bound, never above PW_MAX_BODY_BYTES."""
    ceiling = _max_body_bytes()
    if method != "POST":
        return min(_SMALL_BODY_CAP, ceiling)
    path = _route_path(path, root_path)
    for pattern, cap in _ROUTE_CAPS:
        if pattern.fullmatch(path):
            return min(cap, ceiling)
    return ceiling


class _BodyTooLarge(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=413, detail="request body too large")


class BodySizeLimit:
    """Pure-ASGI request-body cap (F11 review). A declared Content-Length over the cap is refused
    before the app runs at all; otherwise the body is counted as it streams (chunked or lying
    clients), and the first message that crosses the cap raises 413 — the app never buffers more
    than cap + one server-sized chunk. Raised as an HTTPException so FastAPI's body parser re-raises
    it unchanged (a generic error there would become a 400)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cap = _body_cap_for(scope.get("method", ""), scope.get("path", ""), scope.get("root_path", ""))
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    break          # the server rejects malformed lengths; the stream count still applies
                if declared > cap:
                    await JSONResponse({"detail": "request body too large"}, status_code=413)(
                        scope, receive, send)
                    return
                break
        seen = 0
        started = False

        async def capped_receive():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > cap:
                    raise _BodyTooLarge()
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, tracking_send)
        except _BodyTooLarge:
            if started:
                raise
            await JSONResponse({"detail": "request body too large"}, status_code=413)(
                scope, receive, send)


app = FastAPI(title="Passive Workers — Council Coordinator")
app.add_middleware(BodySizeLimit)
store = Store()
_rl = RateLimiter()   # per-process sliding-window rate limiter (D36)


def _client_key(request: Request) -> str:
    """A per-client key for pre-auth endpoints. By DEFAULT keys on the socket peer (behind a tunnel
    that's usually loopback → effectively a conservative GLOBAL cap, which is spoof-proof). Only when
    PW_TRUST_XFF is set — i.e. the operator runs a trusted reverse proxy that sets AND sanitizes
    X-Forwarded-For — do we key on the first XFF hop for per-client granularity. Trusting XFF blindly
    would let an attacker rotate the header to mint unlimited keys and bypass the limit entirely.

    Safer per-client keying behind a tunnel/proxy on a KNOWN address: set PW_TRUSTED_PROXIES to a
    comma-separated list of proxy IPs/CIDRs (e.g. ``127.0.0.1,::1``). XFF is then honoured only when
    the socket peer is one of those, and the client is the right-most hop that is NOT a trusted proxy
    (a client-forged leftmost entry is ignored)."""
    fwd = _trusted_proxy_client(request)
    if fwd:
        return fwd[:64]
    if os.environ.get("PW_TRUST_XFF", "0").lower() in ("1", "true", "yes"):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "?")[:64]


def _trusted_proxy_client(request: Request) -> str:
    """The client address per PW_TRUSTED_PROXIES (see _client_key), or "" when unset / the peer is not
    a trusted proxy / there is no usable XFF — callers then fall back to the socket peer."""
    raw = os.environ.get("PW_TRUSTED_PROXIES", "").strip()
    peer = request.client.host if request.client else ""
    if not raw or not peer:
        return ""
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue

    def trusted(addr: str) -> bool:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:   # dual-stack ::ffff:a.b.c.d peer
            ip = ip.ipv4_mapped
        return any(ip in n for n in nets)

    if not trusted(peer):
        return ""
    # A proxy that adds its own X-Forwarded-For as a separate header line (instead of appending) must
    # not let the client's forged first line win: join every line in order, then walk from the right.
    headers = request.headers
    lines = headers.getlist("x-forwarded-for") if hasattr(headers, "getlist") else [headers.get("x-forwarded-for", "")]
    hops = [h.strip() for line in lines for h in line.split(",") if h.strip()]
    for hop in reversed(hops):
        if not trusted(hop):
            return hop
    return ""


def _client_ip(request: Request) -> str:
    """The client IP for geo-verification (D43) — same PW_TRUST_XFF spoof-resistance as _client_key
    (socket peer by default; first XFF hop only behind a trusted proxy), but a clean, untruncated IP.
    Trusting XFF blindly would let a client spoof their geo, so it stays behind the same gate."""
    fwd = _trusted_proxy_client(request)
    if fwd:
        return fwd
    if os.environ.get("PW_TRUST_XFF", "0").lower() in ("1", "true", "yes"):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


def _ratelimit(key: str, env: str, default: str) -> None:
    """Raise 429 if `key` exceeds its per-60s limit. Limit is env-tunable; `<=0` disables it."""
    try:
        limit = int(os.environ.get(env, default))
    except (TypeError, ValueError):
        limit = int(default)
    if not _rl.allow(key, limit, 60.0):
        raise HTTPException(status_code=429, detail="rate limit exceeded — slow down")


def _enroll_enabled() -> bool:
    """D37: when on, the starter grant (and node registration) requires an enrollment token, so
    Sybil identities can't mint free credits. Off by default → current open behavior is unchanged."""
    return os.environ.get("PW_ENROLL", "0").lower() in ("1", "true", "yes")


def _auth(token: str | None) -> None:
    # constant-time compare on BYTES: compare_digest raises TypeError on a non-ASCII str, which would
    # turn a bad token into a 500 instead of a clean 401 (D48 review). Fails closed on any mismatch.
    # An EMPTY configured token must never authenticate: a missing header is read as "" and would
    # match it, so `PW_TOKEN=` (an unset shell variable, a blank .env line) opened every admin
    # route to anonymous callers (review M1).
    if not CONFIG.token:
        raise HTTPException(status_code=401, detail="admin token is not configured on this coordinator")
    if not secrets.compare_digest((token or "").encode("utf-8", "replace"),
                                  (CONFIG.token or "").encode("utf-8", "replace")):
        raise HTTPException(status_code=401, detail="bad or missing X-PW-Token")


def _node_auth(secret: str | None) -> str:
    node_id = store.node_for_secret(secret or "")
    if not node_id:
        raise HTTPException(status_code=401, detail="bad or missing X-Node-Secret")
    return node_id


def _user_auth(secret: str | None) -> str:
    handle = store.user_for_secret(secret or "")
    if not handle:
        raise HTTPException(status_code=401, detail="sign in first (bad or missing X-User-Secret)")
    return handle


class RegisterBody(BaseModel):
    name: str = Field("node", max_length=80)
    country: str = Field("?", max_length=80)
    owner: str = Field(..., max_length=80)
    answer_model: str = Field("", max_length=80)
    lens: str = Field("neutral", max_length=80)
    can_judge: bool = False
    judge_model: str = Field("", max_length=80)
    machine_id: str = Field("?", max_length=120)
    profile: dict = {}


class HeartbeatBody(BaseModel):
    load: float = 0.0
    tasks_ok: int = Field(default=0, ge=0)
    tasks_failed: int = Field(default=0, ge=0)


class UserBody(BaseModel):
    handle: str = Field(..., max_length=40)


class JobBody(BaseModel):
    question: str = Field(..., max_length=4000)
    minds: int | None = Field(default=None, ge=1, le=16)   # responder dial (clamped to online)
    type: str | None = Field(default=None, max_length=32)  # job type (see GET /job-types)
    items: list[str] | None = Field(default=None, max_length=_JOBS_ITEMS_MAX)  # shard_map: the work items
    requires: dict | None = None    # capability gate, e.g. {"model": "qwen3:14b", "min_ram_gb": 16}
    fetch: bool = False             # shard_map: items are PUBLIC URLs to fetch+process (D15 rules)
    context: str = Field(default="", max_length=4000)   # assisted: bounded context for the operator
    encrypt_to: str = Field(default="", max_length=100)  # assisted: asker box pubkey for E2E file encryption (D23)
    split: list[float] | None = Field(default=None, max_length=16)  # shard_map: explicit per-worker weights (else capacity-weighted, D32)
    then: dict | list | None = None  # stage chaining (D35/D39): a stage dict, or a LIST of stages, run as a pipeline on completion
    as_file: bool = False           # D38: deliver the assembled sharded output as one downloadable file


def _check_job_counts(body: JobBody) -> None:
    """Byte cap is not enough: 9 empty `then` stages are tiny and used to be sliced in the store.
    Runs after the user secret is checked. The 200-item limit stays on the field, so pydantic
    still answers that one with 422."""
    if isinstance(body.requires, dict) and len(body.requires) > _REQUIRES_KEYS_MAX:
        raise HTTPException(status_code=400,
                            detail=f"requires has more than {_REQUIRES_KEYS_MAX} keys")
    stages = body.then
    if isinstance(stages, dict):
        stages = [stages]
    if not isinstance(stages, list):
        return
    if isinstance(body.then, list) and len(stages) > _JOBS_STAGES_MAX:
        raise HTTPException(status_code=400,
                            detail=f"then has more than {_JOBS_STAGES_MAX} stages")
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        items = stage.get("items")
        if isinstance(items, list) and len(items) > _JOBS_ITEMS_MAX:
            raise HTTPException(status_code=400,
                                detail=f"a then stage has more than {_JOBS_ITEMS_MAX} items")
        requires = stage.get("requires")
        if isinstance(requires, dict) and len(requires) > _REQUIRES_KEYS_MAX:
            raise HTTPException(status_code=400,
                                detail=f"a then stage requires has more than {_REQUIRES_KEYS_MAX} keys")


class FeedbackBody(BaseModel):
    verdict: str = Field(..., max_length=12)


class ProgressBody(BaseModel):
    done: int = Field(..., ge=0)
    total: int = Field(..., ge=1)


class EnrollBody(BaseModel):
    owner: str = Field(default="", max_length=80)
    kind: str = Field(default="any", pattern="^(any|node|user)$")     # reject typo'd kinds (review)
    # finite + non-negative: a non-finite/negative grant would corrupt ledger conservation (review)
    grant: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_uses: int = Field(default=1, ge=1, le=10000)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.post("/nodes/register")
def register(body: RegisterBody, request: Request, x_pw_token: str | None = Header(default=None),
             x_enroll_token: str | None = Header(default=None)):
    _ratelimit(f"reg:{_client_key(request)}", "PW_RL_REGISTER", "60")   # D36 (per client/global-behind-tunnel)
    ip = _client_ip(request)                       # D43: spoof-resistant (PW_TRUST_XFF-gated) client IP
    geo = geoip.country_for_ip(ip)                  # offline lookup; "" when unavailable (default off)
    if _enroll_enabled():
        # D37: registration requires a per-operator enrollment token (the shared PW_TOKEN is now the
        # ADMIN token, used only to mint these) — so one leaked token can't enroll for everyone, and
        # the owner's starter grant comes from (and is bounded by) the redeemed token. D48: the token
        # is redeemed IN THE SAME transaction as the node INSERT, so a failed insert can't burn it.
        res = store.register_node(body.model_dump(), ip=ip, geo_country=geo,
                                  enroll_token=x_enroll_token or "", enroll_kind="node")
        if res.get("error"):
            raise HTTPException(status_code=403, detail=res["error"])
        return res
    _auth(x_pw_token)
    res = store.register_node(body.model_dump(), ip=ip, geo_country=geo)   # {node_id, node_secret}
    if res.get("error"):   # e.g. a reserved `__*__` owner: same 403 as the enrolled path, never a 200
        raise HTTPException(status_code=403, detail=res["error"])
    return res


@app.post("/nodes/claim-user")
def claim_user(request: Request, x_node_secret: str | None = Header(default=None)):
    """PW-2 (D56): one-time claim of a node owner's earned credit — mints the owner handle's user
    secret (shown once). Node-secret authenticated; allowed only for an unclaimed handle with no users
    row, or one the node's enrollment bound; refused (409) once claimed."""
    node_id = _node_auth(x_node_secret)
    _ratelimit(f"claim:{_client_key(request)}", "PW_RL_CLAIM", "10")
    res = store.claim_owner(node_id, enroll_required=_enroll_enabled())
    if res.get("error"):
        print(f"[coordinator] owner-claim refused node={node_id}: {res['error']}", flush=True)
        raise HTTPException(status_code=res.get("status", 403), detail=res["error"])
    if res.get("mode") == "rotate":   # no secrets in the log line (D56 PW-2)
        print(f"[coordinator] WARN owner-claim mode='rotate': replaced the existing user secret of "
              f"handle={res['handle']!r} via enrollment-bound node={node_id}", flush=True)
    print(f"[coordinator] owner-claim OK node={node_id} handle={res['handle']!r} "
          f"balance={res['balance']}", flush=True)
    return res


@app.post("/nodes/heartbeat")
def heartbeat(body: HeartbeatBody, x_pw_token: str | None = Header(default=None),
              x_node_secret: str | None = Header(default=None)):
    node_id = _node_auth(x_node_secret)   # node_secret alone authenticates the node (D42 fix)
    store.heartbeat(node_id, body.load, tasks_ok=body.tasks_ok, tasks_failed=body.tasks_failed)
    return {"ok": True}


@app.get("/nodes/me")
def node_me(x_node_secret: str | None = Header(default=None)):
    """A worker's OWN balance/reputation/jobs-helped (R33 review) — previously visible only via
    the public, all-operators GET /leaderboard."""
    node_id = _node_auth(x_node_secret)
    node = store.get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail="unknown node")
    return store.user_balance(node["owner"])


@app.get("/tasks/next")
def next_task(x_pw_token: str | None = Header(default=None),
              x_node_secret: str | None = Header(default=None)):
    node_id = _node_auth(x_node_secret)   # node_secret alone authenticates the node (D42 fix)
    task = store.next_task(node_id)
    if task is None:
        return Response(status_code=204)
    return task


def _check_result_counts(result: dict) -> None:
    """The byte cap bounds memory. These bound cardinality: a shard is at most _RESULT_ROWS_MAX
    rows, a score map is one entry per worker, and the council read is a short list of points.
    A body of empty rows stays small and would otherwise be stored whole."""
    if len(result) > _RESULT_MAX_KEYS:
        raise HTTPException(status_code=400, detail="too many result fields")
    rows = result.get("results")
    if isinstance(rows, list) and len(rows) > _RESULT_ROWS_MAX:
        raise HTTPException(status_code=400, detail="too many result rows")
    scores = result.get("scores")
    if isinstance(scores, (dict, list)) and len(scores) > _RESULT_MAX_SCORES:
        raise HTTPException(status_code=400, detail="too many scores")
    council = result.get("council")
    if isinstance(council, dict):
        for key in ("consensus", "disagreements", "unique"):
            points = council.get(key)
            if isinstance(points, list) and len(points) > _RESULT_MAX_COUNCIL:
                raise HTTPException(status_code=400, detail="too many council points")


@app.post("/tasks/{task_id}/result")
def task_result(task_id: str, result: dict, x_pw_token: str | None = Header(default=None),
                x_node_secret: str | None = Header(default=None)):
    node_id = _node_auth(x_node_secret)   # node_secret alone authenticates the node (D42 fix)
    _check_result_counts(result)
    accepted = store.complete_task(task_id, result, node_id=node_id)
    if not accepted:
        raise HTTPException(status_code=409, detail="task not yours, unknown, or already done")
    return {"accepted": True}


@app.post("/tasks/{task_id}/progress")
def task_progress(task_id: str, body: ProgressBody, x_pw_token: str | None = Header(default=None),
                  x_node_secret: str | None = Header(default=None)):
    """A worker reports mid-flight progress on its claimed task (D32). Best-effort: a rejected
    report (not yours / already done / bad numbers) just isn't recorded — it never errors the run."""
    node_id = _node_auth(x_node_secret)   # node_secret alone authenticates the node (D42 fix)
    _ratelimit(f"prog:{node_id}", "PW_RL_PROGRESS", "600")   # generous; legit progress is throttled client-side (D36)
    store.update_task_progress(node_id, task_id, body.done, body.total)
    return {"ok": True}


@app.get("/tasks/offers")
def assisted_offers(x_pw_token: str | None = Header(default=None),
                    x_node_secret: str | None = Header(default=None)):
    """Open assisted offers this operator may consent to (D21). Returns brief + bounded context."""
    node_id = _node_auth(x_node_secret)   # node_secret alone authenticates the node (D42 fix)
    node = store.get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail="unknown node")
    return {"offers": store.assisted_offers(dict(node))}


@app.post("/tasks/{task_id}/accept")
def accept_assisted(task_id: str, x_pw_token: str | None = Header(default=None),
                    x_node_secret: str | None = Header(default=None)):
    """Operator gives informed consent to + claims an assisted offer (D21)."""
    node_id = _node_auth(x_node_secret)   # node_secret alone authenticates the node (D42 fix)
    node = store.get_node(node_id)
    if not node:
        raise HTTPException(status_code=404, detail="unknown node")
    out = store.accept_assisted(task_id, node_id, node["owner"])
    if not out.get("ok"):
        raise HTTPException(status_code=409, detail=out.get("error", "cannot accept"))
    return out


class DeliverBody(BaseModel):
    deliverable: str = Field(..., max_length=200_000)
    signature: str = Field(default="", max_length=200)    # operator's Ed25519 sig (D23)
    signer_pub: str = Field(default="", max_length=100)    # operator's verify key (b64)


@app.post("/tasks/{task_id}/deliver")
def deliver_assisted(task_id: str, body: DeliverBody,
                     x_pw_token: str | None = Header(default=None),
                     x_node_secret: str | None = Header(default=None)):
    """Operator returns the owned deliverable; the ledger settles (D21)."""
    node_id = _node_auth(x_node_secret)   # node_secret alone authenticates the node (D42 fix)
    out = store.deliver_assisted(task_id, node_id, body.deliverable,
                                 signature=body.signature, signer_pub=body.signer_pub)
    if not out.get("ok"):
        raise HTTPException(status_code=409, detail=out.get("error", "cannot deliver"))
    return out


@app.post("/jobs/{job_id}/blobs/{blob_hash}")
async def put_blob(job_id: str, blob_hash: str, request: Request,
                   x_pw_token: str | None = Header(default=None),
                   x_node_secret: str | None = Header(default=None)):
    """Operator uploads a content-addressed chunk for a job it has claimed (D22)."""
    node_id = await run_in_threadpool(_node_auth, x_node_secret)   # DB lookup off the event loop
    if await run_in_threadpool(store.assisted_claimant, job_id) != node_id:
        raise HTTPException(status_code=403, detail="not the claiming operator for this job")
    # Stream the body with a HARD cap and abort early, so a chunked / no-Content-Length upload can't
    # buffer unbounded memory before the size check (the old Content-Length guard was advisory —
    # a client can omit/lie about it; review D32 finding). Check BEFORE extending so the accumulator
    # never grows past the cap (review D34) — peak ≈ _BLOB_CAP + one server-sized stream chunk.
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > _BLOB_CAP:
            raise HTTPException(status_code=413, detail="chunk too large")
        buf.extend(chunk)
    # store.put_blob does a blocking SQLite write: run it on a worker thread, not the event loop.
    out = await run_in_threadpool(store.put_blob, job_id, blob_hash, bytes(buf))
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=out.get("error", "rejected"))
    return out


class RateBody(BaseModel):
    score: float = Field(..., ge=0, le=10)


@app.post("/jobs/{job_id}/rate")
def rate_assisted(job_id: str, body: RateBody, x_user_secret: str | None = Header(default=None)):
    """The asker rates a completed assisted deliverable (0-10) → operator reputation (D24)."""
    handle = _user_auth(x_user_secret)
    out = store.rate_assisted(job_id, handle, body.score)
    if not out.get("ok"):
        raise HTTPException(status_code=409, detail=out.get("error", "cannot rate"))
    return out


@app.get("/jobs/{job_id}/blob/{blob_hash}")
def get_blob(job_id: str, blob_hash: str, x_user_secret: str | None = Header(default=None)):
    """The job's asker downloads a chunk to reassemble the deliverable (D22)."""
    handle = _user_auth(x_user_secret)
    if store.job_asker(job_id) != handle:
        raise HTTPException(status_code=403, detail="not your job")
    data = store.get_blob(job_id, blob_hash)
    if data is None:
        raise HTTPException(status_code=404, detail="no such blob")
    return Response(content=data, media_type="application/octet-stream")


@app.post("/users")
def make_user(body: UserBody, request: Request, x_enroll_token: str | None = Header(default=None)):
    # unauthenticated mint → the prime flood/ledger-inflation target; bound it per client (D36)
    _ratelimit(f"usr:{_client_key(request)}", "PW_RL_USERS", "20")
    if _enroll_enabled():
        # D37: signup stays open, but the STARTER GRANT requires a valid enrollment token — without
        # one the account is created with ZERO credit (it can still earn), so minting many handles
        # yields no free credits. D48: the token is redeemed INSIDE register_user's transaction, AFTER
        # its handle-availability check, so a 'handle taken' collision can't burn a single-use token.
        res = store.register_user(body.handle, enroll_token=x_enroll_token or "", enroll_kind="user")
    else:
        res = store.register_user(body.handle)
    if res.get("error"):
        raise HTTPException(status_code=409, detail=res["error"])
    return res


@app.post("/admin/enroll")
def admin_enroll(body: EnrollBody, x_pw_token: str | None = Header(default=None)):
    """Admin mints a per-operator enrollment token (D37). The shared PW_TOKEN is the ADMIN token.
    Returns the plaintext token ONCE — hand it to the operator to register / claim their grant."""
    _auth(x_pw_token)
    return store.mint_enrollment(owner=body.owner, kind=body.kind,
                                 grant=body.grant, max_uses=body.max_uses)


@app.get("/me")
def me(x_user_secret: str | None = Header(default=None)):
    return store.user_balance(_user_auth(x_user_secret))


def _baseline_async(job_id: str, question: str) -> None:
    """Generate the independent single-model baseline.

    API baseline → immediately (no local resources used). Local Ollama baseline → AFTER
    the council job settles: on a CPU-only host the council's own inference and a 14B
    baseline would fight for the same cores and both time out (measured: 99s idle vs
    >300s contended). The app keeps polling a few minutes past 'done' to pick it up.
    """
    if not CONFIG.baseline_api_key:
        import time
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            st = store.job_status(job_id)
            if st not in ("pending_answers", "judging"):
                break
            time.sleep(5)
    data = generate_baseline(question)
    if not data:
        print(f"[baseline] none stored for job {job_id[:8]} (generation returned nothing)", flush=True)
        return
    try:
        store.set_baseline(job_id, data)
        print(f"[baseline] stored for job {job_id[:8]}: {data['model']} in {data['elapsed_s']}s", flush=True)
    except Exception as e:  # baseline is best-effort; never disturb the job — but say so
        print(f"[baseline] store failed for job {job_id[:8]}: {type(e).__name__}: {e}", flush=True)


def _baseline_workers() -> int:
    try:
        return max(1, int(os.environ.get("PW_BASELINE_WORKERS", "4")))
    except (TypeError, ValueError):
        return 4


# F12 review: at most `_BASELINE_MAX` baseline threads at once instead of one per job. Each can live
# up to 900 s (waiting for a local job to settle), so a job submitted while every slot is busy simply
# gets no baseline — never a queued backlog. Daemon threads, not a ThreadPoolExecutor: executor
# workers are joined at interpreter exit, which would stall a coordinator shutdown for 15 minutes.
_BASELINE_MAX = _baseline_workers()
_baseline_slots = threading.BoundedSemaphore(_BASELINE_MAX)
# Jobs that got no baseline because every slot was busy, since process start — on GET /metrics as
# `baseline_skipped_busy`, so a degraded single-model compare under load is visible, not silent.
_baseline_skipped = 0
_baseline_skipped_lock = threading.Lock()
# One log line for the first skip and then every Nth, not one per job: open signup means a busy or
# hostile coordinator could otherwise write thousands a minute. The counter itself stays exact.
_BASELINE_SKIP_LOG_EVERY = 100


def _start_baseline(job_id: str, question: str) -> bool:
    """Start the baseline if a slot is free. False (the skip counter + a throttled log line) when all
    are busy."""
    global _baseline_skipped
    slots = _baseline_slots   # release the semaphore we acquired, even if the global is rebound
    if not slots.acquire(blocking=False):
        with _baseline_skipped_lock:
            _baseline_skipped += 1
            skipped = _baseline_skipped
        if skipped == 1 or skipped % _BASELINE_SKIP_LOG_EVERY == 0:
            print(f"[baseline] skipped for job {job_id[:8]}: all {_BASELINE_MAX} slots busy "
                  f"(PW_BASELINE_WORKERS); {skipped} skipped since start (logged for the first and "
                  f"every {_BASELINE_SKIP_LOG_EVERY}th; exact count on /metrics)", flush=True)
        return False

    def run() -> None:
        try:
            _baseline_async(job_id, question)
        except Exception as e:  # best-effort, like _baseline_async's own store failure
            print(f"[baseline] failed for job {job_id[:8]}: {type(e).__name__}: {e}", flush=True)
        finally:
            slots.release()

    try:
        threading.Thread(target=run, daemon=True, name="pw-baseline").start()
    except RuntimeError:   # can't start a thread (resource limit / interpreter shutdown)
        slots.release()
        return False
    return True


@app.get("/job-types")
def job_types():
    """The marketplace catalog — what kinds of work computers can request here."""
    return {k: {"label": v["label"], "eta": v["eta"],
                "price_per_mind": pool_for(k, 1),   # one source of truth (full precision, no drift)
                "judge_fee": CONFIG.judge_fee,
                "deadline_s": v["deadline_s"]}
            for k, v in JOB_TYPES.items()}


@app.post("/jobs")
def submit_job(body: JobBody, x_user_secret: str | None = Header(default=None)):
    handle = _user_auth(x_user_secret)
    _check_job_counts(body)
    _ratelimit(f"job:{handle}", "PW_RL_JOBS", "120")   # per-asker job-creation cap (D36)
    out = store.create_job(handle, body.question, minds=body.minds,
                           job_type=body.type or "chat", items=body.items,
                           requires=body.requires, fetch=body.fetch, context=body.context,
                           encrypt_to=body.encrypt_to, split=body.split, then=body.then,
                           as_file=body.as_file)
    out["balance"] = store.user_balance(handle)
    if out.get("status") == "pending_answers" and not task_behavior(body.type).sharded:
        # the honest single-model compare only makes sense for answer/report jobs —
        # a one-shot model can't process a sharded item batch (shard_map/download_extract/code_generation)
        _start_baseline(out["job_id"], body.question)
    return out


@app.get("/jobs/mine")
def my_jobs(x_user_secret: str | None = Header(default=None)):
    handle = _user_auth(x_user_secret)
    return store.jobs_for_asker(handle)


@app.get("/jobs/{job_id}")
def get_job(job_id: str, x_user_secret: str | None = Header(default=None)):
    view = store.job_view(job_id)
    if view is None:
        raise HTTPException(status_code=404, detail="unknown job_id")
    # Capability-URL model: the job_id is an unguessable UUID, so the RESULT (question, answers,
    # merged deliverable) is readable by anyone the asker shares the link with — that's the intended
    # "shareable result". But the asker's IDENTITY and the financial RECEIPT (asker_id, payouts,
    # balances) are private; they are only returned to the authenticated asker. Job ids are no longer
    # exposed on the public /status feed, so they aren't enumerable.
    requester = store.user_for_secret(x_user_secret or "")
    if requester != view.get("asker"):
        # Redact everything private, keep the shareable result visible (D48 + review): the asker's
        # identity, the financial receipt, the settlement `error` (which can embed the asker's handle
        # and exact balance), and the parent/child chain ids (working capability URLs to the asker's
        # OTHER pipeline stages — leaking them would defeat the non-enumerability this model relies on).
        view = dict(view)
        for k in ("asker", "receipt", "error", "parent", "child"):
            view[k] = None
    return view


@app.post("/jobs/{job_id}/feedback")
def feedback(job_id: str, body: FeedbackBody, x_user_secret: str | None = Header(default=None)):
    who = _user_auth(x_user_secret)
    if not store.record_feedback(job_id, body.verdict, who):
        raise HTTPException(status_code=400,
                            detail="bad verdict, unknown job, or not the job's asker")
    return {"ok": True}


@app.get("/metrics")
def metrics():
    return {**store.metrics(), "baseline_skipped_busy": _baseline_skipped}


@app.get("/status")
def status():
    return store.status()


@app.get("/leaderboard")
def leaderboard(sort: str = "reputation", limit: int = 20):
    """Pseudonymous top-operators board (D44). Public read like /status & /metrics; inputs clamped."""
    if sort not in ("reputation", "helped", "credits"):
        sort = "reputation"
    return store.leaderboard(limit=max(1, min(100, limit)), sort=sort)


@app.get("/", response_class=HTMLResponse)
def home():
    from passiveworkers import get_version
    return APP_HTML.replace("__PW_VERSION__", get_version())


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    from passiveworkers import get_version
    return DASHBOARD_HTML.replace("__PW_VERSION__", get_version())


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=CONFIG.host, port=CONFIG.port)
