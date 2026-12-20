# Copyright (c) OpenMOQ contributors.
# This source code is licensed under the Apache 2.0 license found in the
# LICENSE file in the root directory of this source tree.

# Public API and dashboard. Authenticates callers, applies roles, relay grants
# and the namespace prefix rule, and relays job calls to the runner agent.

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ..config import Config, relay_hosts
from ..spec.fields import NamespaceError, TrackSpec
from ..spec.namespace import decode, encode, from_text, render, to_slash
from . import auth, presets
from .auth import LoginLimiter, Principal, Sessions, Signer
from .db import QUIET_KINDS, Db

STATIC = Path(__file__).parent / "static"
COOKIE = "mtt_session"
QUIET_HORIZON_MAX_MIN = 1440
QUIET_ALLOW_MAX = 16
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


@dataclass(frozen=True)
class Settings:
    runner_url: str
    runner_token: str
    token_secret: str
    session_secret: str
    db_path: Path
    public_origins: tuple[str, ...]
    trust_proxy: bool = True
    secure_cookies: bool = True


def _errors(e: Exception) -> list[str]:
    if isinstance(e, NamespaceError):
        return [str(err) for err in e.errors]
    return [str(e)]


def _instant(value: object) -> float:
    """An ISO 8601 time with a UTC offset, as epoch seconds."""
    try:
        t = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        t = None
    if t is None or t.tzinfo is None:
        raise ValueError(f"expected an ISO 8601 time with a UTC offset, not {value!r}")
    return t.timestamp()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _quiet_out(row) -> dict:
    end = None if row["ends"] is None else _iso(row["ends"])
    return {
        "id": row["id"],
        "start": _iso(row["starts"]),
        "end": end,
        "reason": row["reason"],
        "kind": row["kind"],
        "allow": json.loads(row["allow"]),
    }


def _quiet_allow(value: object) -> tuple[str, ...]:
    """Token holder names exempt from a quiet-host window."""
    if value is None:
        return ()
    if (
        not isinstance(value, list)
        or len(value) > QUIET_ALLOW_MAX
        or not all(isinstance(n, str) and 0 < len(n) <= 64 for n in value)
    ):
        raise ValueError(
            f"allow must be a list of at most {QUIET_ALLOW_MAX} names of 1-64 characters"
        )
    return tuple(value)


def create_app(
    cfg: Config, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    db = Db(settings.db_path)
    signer = Signer(settings.token_secret)
    sessions = Sessions(settings.session_secret, db)
    limiter = LoginLimiter()
    runner = httpx.AsyncClient(
        base_url=settings.runner_url,
        headers={"Authorization": f"Bearer {settings.runner_token}"},
        transport=transport,
        timeout=httpx.Timeout(30, read=None),
    )
    app = FastAPI(title="moq-test-tracks", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db = db

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    def client_ip(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for")
        if settings.trust_proxy and forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "?"

    def authenticate(request: Request) -> tuple[Principal | None, str | None]:
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer "):
            return auth.verify(signer, db, header[len("Bearer ") :].strip()), "token"
        cookie = request.cookies.get(COOKIE)
        if cookie:
            return sessions.verify(cookie), "cookie"
        return None, None

    def require(role: str):
        def dependency(request: Request) -> Principal:
            ip = client_ip(request)
            if limiter.blocked(ip):
                raise HTTPException(429, {"errors": ["too many failed authentications"]})
            principal, via = authenticate(request)
            if principal is None:
                if via is not None:
                    limiter.fail(ip)
                raise HTTPException(401, {"errors": ["authentication required"]})
            if via == "cookie" and request.method not in SAFE_METHODS:
                if request.headers.get("origin") not in settings.public_origins:
                    raise HTTPException(403, {"errors": ["cross-origin request refused"]})
            if not principal.can(role):
                raise HTTPException(403, {"errors": [f"needs the {role} role"]})
            return principal

        return dependency

    as_view = Depends(require("view"))
    as_run = Depends(require("run"))
    as_admin = Depends(require("admin"))

    async def call_runner(method: str, path: str, **kw) -> dict | list:
        try:
            r = await runner.request(method, path, **kw)
        except httpx.HTTPError:
            raise HTTPException(503, {"errors": ["the runner is unreachable"]}) from None
        body = r.json() if r.content else {}
        if r.status_code >= 400:
            detail = body.get("detail", body) if isinstance(body, dict) else body
            raise HTTPException(r.status_code, detail)
        return body

    def default_relay(p: Principal) -> str | None:
        """The service default if the token grants it, else its first relay."""
        if cfg.default_relay in p.relays:
            return cfg.default_relay
        return p.relays[0] if p.relays else None

    def granted_relay(p: Principal, requested: str | None) -> str:
        relay = requested or default_relay(p)
        if relay is None:
            raise HTTPException(403, {"errors": ["this token grants no relays"]})
        if relay not in p.relays:
            grants = ", ".join(p.relays)
            raise HTTPException(
                403, {"errors": [f"this token may not publish to {relay}; it grants {grants}"]}
            )
        return relay

    def check_clip(spec) -> None:
        if getattr(spec, "content", None) == "clip" and spec.clip not in cfg.clips:
            raise ValueError(f"unknown clip {spec.clip}")

    def resolve_namespace(params: dict, preset: str | None, tool: str):
        """Namespace from a preset and parameters; content=<clip id> selects a clip."""
        spec = presets.resolve(params, preset)
        check_clip(spec)
        return encode(spec, cfg.prefix(tool)), spec

    def check_prefix(decoded, tool: str) -> None:
        """The policy prefix for the tool, and a configured clip id for clip content."""
        prefix = tuple(f.decode(errors="replace") for f in decoded.prefix)
        base = cfg.prefix(tool)
        if prefix != base:
            raise ValueError(f"the namespace prefix must be {'/'.join(base)}")
        check_clip(decoded.spec)

    async def job_body(request: Request, p: Principal) -> dict:
        """Runner request from a JSON body or query parameters: a namespace, or
        a preset and parameters resolved under the policy prefix for the tool,
        on a relay the token grants."""
        data: dict = {}
        if request.headers.get("content-type", "").startswith("application/json"):
            data = await request.json()
            if not isinstance(data, dict):
                raise HTTPException(422, {"errors": ["expected a JSON object"]})
        query = dict(request.query_params)
        params = {
            **{k: v for k, v in query.items() if k in presets.PARAMS or k in presets.REMOVED},
            **data.get("params", {}),
            **({"clip": data["clip"]} if "clip" in data else {}),
        }
        tool = data.get("tool") or query.get("tool") or "aiomoqt"
        ns_text = data.get("namespace") or query.get("ns")
        try:
            if ns_text:
                decoded = decode(from_text(ns_text))
                check_prefix(decoded, tool)
                namespace = encode(decoded.spec, decoded.prefix)  # the shortest form
            else:
                preset = data.get("preset") or query.get("preset")
                namespace, _ = resolve_namespace(params, preset, tool)
        except (ValueError, NamespaceError) as e:
            raise HTTPException(422, {"errors": _errors(e)}) from None

        def pick(name: str, cast=str):
            value = data.get(name, query.get(name))
            return cast(value) if value not in (None, "") else None

        try:
            body = {
                "namespace": to_slash(namespace),
                "tool": tool,
                "mode": pick("mode") or "publish",
                "ttl_s": pick("ttl_s", int) or pick("ttl", int),
                "goaway_hosts": list(
                    relay_hosts(cfg.relays[r] for r in p.relays if r in cfg.relays)
                ),
            }
            if "endpoints" in data:
                body["endpoints"] = granted_endpoints(p, data)
            else:
                body |= {
                    "relay": granted_relay(p, pick("relay")),
                    "transport": pick("transport") or "moqt",
                    "draft": pick("draft", int),
                }
        except ValueError as e:
            raise HTTPException(422, {"errors": [str(e)]}) from None
        return body

    def granted_endpoints(p: Principal, data: dict) -> list[dict]:
        """A JSON body's endpoints list: one relay each, every one granted by the token."""
        given = data["endpoints"]
        if any(k in data for k in ("relay", "transport", "draft")):
            raise ValueError("give relay, transport and draft, or endpoints, not both")
        if not isinstance(given, list) or not given or not all(isinstance(e, dict) for e in given):
            raise ValueError("endpoints must be a non-empty list of objects")
        out = []
        for e in given:
            if not isinstance(e.get("relay"), str):
                raise ValueError("each endpoint needs a relay")
            draft = e.get("draft")
            out.append(
                {
                    "relay": granted_relay(p, e["relay"]),
                    "transport": str(e.get("transport") or "moqt"),
                    "draft": int(draft) if draft not in (None, "") else None,
                }
            )
        return out

    @app.get("/auth/grafana", include_in_schema=False)
    async def grafana_auth(request: Request) -> Response:
        """Caddy's forward_auth for /grafana: the Grafana user and role, or a refusal."""
        ip = client_ip(request)
        if limiter.blocked(ip):
            return JSONResponse({"detail": {"errors": ["too many failed authentications"]}}, 429)
        principal, via = authenticate(request)
        if principal is None:
            if via == "token":  # a stale session cookie is not a guess; don't lock the IP out
                limiter.fail(ip)
            if "text/html" in request.headers.get("accept", ""):
                return RedirectResponse("/", status_code=302)
            return JSONResponse({"detail": {"errors": ["authentication required"]}}, 401)
        # forward_auth always asks with GET; X-Forwarded-Method is the method Grafana will see.
        method = request.headers.get("x-forwarded-method", "GET").upper()
        if via == "cookie" and method not in SAFE_METHODS:
            if request.headers.get("origin") not in settings.public_origins:
                return JSONResponse({"detail": {"errors": ["cross-origin request refused"]}}, 403)
        name = re.sub(r"[^A-Za-z0-9_. -]", "_", principal.name)[:64]
        role = "Admin" if principal.can("admin") else "Viewer"
        headers = {"X-WEBAUTH-USER": f"mtt-{principal.token_id}", "X-WEBAUTH-ROLE": role}
        return Response(headers={**headers, "X-WEBAUTH-NAME": name})

    @app.get("/healthz")
    async def healthz() -> dict:
        try:
            ok = (await runner.get("/healthz")).status_code == 200
        except httpx.HTTPError:
            ok = False
        return {"ok": True, "runner": ok}

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.post("/login")
    async def login(request: Request) -> Response:
        ip = client_ip(request)
        if limiter.blocked(ip):
            raise HTTPException(429, {"errors": ["too many failed authentications"]})
        if request.headers.get("origin") not in settings.public_origins:
            raise HTTPException(403, {"errors": ["cross-origin request refused"]})
        try:
            token = (await request.json()).get("token", "")
        except (json.JSONDecodeError, AttributeError):
            token = ""
        principal = auth.verify(signer, db, token) if isinstance(token, str) else None
        if principal is None:
            limiter.fail(ip)
            db.audit("login_failed", None, ip)
            raise HTTPException(401, {"errors": ["invalid, expired or revoked token"]})
        db.audit("login", principal.token_id, ip)
        cookie, max_age = sessions.issue(principal)
        response = JSONResponse(principal.info())
        response.set_cookie(
            COOKIE,
            cookie,
            max_age=max_age,
            httponly=True,
            secure=settings.secure_cookies,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/logout")
    async def logout() -> Response:
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/")
        return response

    @app.get("/api/v1/token")
    @app.get("/api/v1/me")
    async def me(p: Principal = as_view) -> dict:
        return p.info()

    @app.get("/api/v1/presets")
    async def list_presets() -> dict:
        return {"presets": presets.PRESETS, "defaults": presets.DEFAULTS, "params": presets.PARAMS}

    @app.get("/api/v1/namespace")
    async def namespace(request: Request) -> dict:
        query = dict(request.query_params)
        params = {k: v for k, v in query.items() if k in presets.PARAMS or k in presets.REMOVED}
        tool = query.get("tool", "aiomoqt")
        try:
            ns, spec = resolve_namespace(params, query.get("preset"), tool)
        except (ValueError, NamespaceError) as e:
            raise HTTPException(422, {"errors": _errors(e)}) from None
        return {
            "namespace": to_slash(ns),
            "namespace_safe": render(ns),
            "tracks": list(spec.tracks),
        }

    @app.get("/api/v1/namespace/decode")
    async def namespace_decode(ns: str) -> dict:
        try:
            decoded = decode(from_text(ns))
        except (ValueError, NamespaceError) as e:
            raise HTTPException(422, {"errors": _errors(e)}) from None
        fields = {k: getattr(decoded.spec, k) for k in decoded.spec.__dataclass_fields__}
        out = {"protocol": decoded.protocol, "fields": fields}
        if isinstance(decoded.spec, TrackSpec):
            out["namespace"] = to_slash(encode(decoded.spec, decoded.prefix))  # the shortest form
            out["tracks"] = list(decoded.spec.tracks)
            out["video_kbps"] = decoded.spec.video_kbps
            out["audio_kbps"] = decoded.spec.audio_kbps
        return out

    @app.get("/api/v1/tools")
    async def tools(p: Principal = as_view) -> list[dict]:
        return [
            {"id": t.id, "name": t.name, "version": t.version, "capabilities": t.capabilities}
            for t in cfg.tools.values()
        ]

    @app.get("/api/v1/clips")
    async def clips(p: Principal = as_view) -> list[dict]:
        return await call_runner("GET", "/clips")

    @app.get("/api/v1/relays")
    async def relays(p: Principal = as_view) -> dict:
        """The relays this token grants."""
        return {
            "default": default_relay(p),
            "relays": [
                {"id": r.id, "name": r.name, "endpoints": r.endpoints, "drafts": list(r.drafts)}
                for r in cfg.relays.values()
                if r.id in p.relays
            ],
        }

    @app.post("/api/v1/jobs/check")
    async def check(request: Request, p: Principal = as_run) -> dict:
        body = {**await job_body(request, p), "unrestricted": p.exempt}
        return await call_runner("POST", "/check", json=body)

    def quiet_block(p: Principal, now: float):
        """The active quiet-host window that refuses this caller's new jobs, if any."""
        if p.can("admin"):
            return None
        for row in db.quiet_host_at(now):
            if p.name not in json.loads(row["allow"]):
                return row
        return None

    @app.post("/api/v1/jobs", status_code=201)
    async def start(request: Request, p: Principal = as_run) -> dict:
        body = {
            **await job_body(request, p),
            "owner": p.token_id,
            "owner_name": p.name,
            "unrestricted": p.exempt,
        }
        now = time.time()
        block = quiet_block(p, now)
        if block is not None:
            until = "open-ended" if block["ends"] is None else f"until {_iso(block['ends'])}"
            body["quiet"] = f"quiet window {block['id']} ({block['reason']}) {until}"
        try:
            job = await call_runner("POST", "/jobs", json=body)
        except HTTPException as e:
            if e.status_code != 423 or block is None:
                raise
            db.audit("job_refused_quiet", p.token_id, client_ip(request), block["id"])
            headers = None
            if block["ends"] is not None:
                headers = {"Retry-After": str(max(1, math.ceil(block["ends"] - now)))}
            raise HTTPException(423, {**e.detail, "window": _quiet_out(block)}, headers) from None
        action = "job_joined" if job.get("joined") else "job_started"
        db.audit(action, p.token_id, client_ip(request), f"{job['id']} {job['namespace']}")
        return job

    @app.get("/api/v1/jobs")
    async def jobs(active: bool = False, p: Principal = as_view) -> list[dict]:
        return await call_runner("GET", "/jobs", params={"active": str(active).lower()})

    @app.get("/api/v1/jobs/{job_id}")
    async def job(job_id: str, p: Principal = as_view) -> dict:
        return await call_runner("GET", f"/jobs/{job_id}")

    @app.delete("/api/v1/jobs/{job_id}")
    async def stop(
        job_id: str, request: Request, force: bool = False, p: Principal = as_run
    ) -> dict:
        current = await call_runner("GET", f"/jobs/{job_id}")
        if current.get("owner") != p.token_id and not p.can("admin"):
            raise HTTPException(403, {"errors": ["only the job's owner or an admin can stop it"]})
        result = await call_runner(
            "DELETE", f"/jobs/{job_id}", params={"force": str(force).lower()}
        )
        db.audit("job_killed" if force else "job_stopped", p.token_id, client_ip(request), job_id)
        return result

    @app.post("/api/v1/jobs/{job_id}/extend")
    async def extend(job_id: str, request: Request, p: Principal = as_run) -> dict:
        try:
            data = await request.json()
        except ValueError:
            data = None
        ttl = data.get("ttl_s") if isinstance(data, dict) else None
        if not isinstance(ttl, int) or isinstance(ttl, bool):
            raise HTTPException(422, {"errors": ["expected a JSON body with ttl_s in seconds"]})
        current = await call_runner("GET", f"/jobs/{job_id}")
        if current.get("owner") != p.token_id and not p.can("admin"):
            raise HTTPException(403, {"errors": ["only the job's owner or an admin can extend it"]})
        result = await call_runner(
            "POST", f"/jobs/{job_id}/extend", json={"ttl_s": ttl, "unrestricted": p.exempt}
        )
        db.audit("job_extended", p.token_id, client_ip(request), f"{job_id} {ttl}")
        return result

    @app.post("/api/v1/admin/stop-all")
    async def stop_all(request: Request, p: Principal = as_admin) -> dict:
        result = await call_runner("POST", "/stop-all")
        db.audit("stop_all", p.token_id, client_ip(request), str(result.get("stopped")))
        return result

    @app.get("/api/v1/quiet")
    async def quiet(horizon_min: int = 60, p: Principal = as_view) -> dict:
        if not 0 <= horizon_min <= QUIET_HORIZON_MAX_MIN:
            raise HTTPException(
                422, {"errors": [f"horizon_min is outside 0-{QUIET_HORIZON_MAX_MIN}"]}
            )
        now = time.time()
        windows = [_quiet_out(r) for r in db.quiet(now, now + horizon_min * 60)]
        return {"quiet": bool(windows), "windows": windows}

    @app.post("/api/v1/quiet", status_code=201)
    async def add_quiet(request: Request, p: Principal = as_run) -> dict:
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise HTTPException(
                422, {"errors": ["expected a JSON body with start, end and reason"]}
            )
        try:
            starts = _instant(data.get("start"))
            ends = None if data.get("end") is None else _instant(data["end"])
        except ValueError as e:
            raise HTTPException(422, {"errors": [str(e)]}) from None
        reason = data.get("reason")
        if not isinstance(reason, str) or not 0 < len(reason.strip()) <= 200:
            raise HTTPException(422, {"errors": ["reason must be 1-200 characters"]})
        if ends is not None and (ends <= starts or ends <= time.time()):
            raise HTTPException(422, {"errors": ["end must be after start and in the future"]})
        kind = data.get("kind", "shared")
        if kind not in QUIET_KINDS:
            raise HTTPException(422, {"errors": [f"kind must be one of {', '.join(QUIET_KINDS)}"]})
        try:
            allow = _quiet_allow(data.get("allow"))
        except ValueError as e:
            raise HTTPException(422, {"errors": [str(e)]}) from None
        quiet_id = db.add_quiet(starts, ends, reason.strip(), p.token_id, kind, allow)
        db.audit("quiet_added", p.token_id, client_ip(request), quiet_id)
        return _quiet_out(db.query("SELECT * FROM quiet WHERE id = ?", (quiet_id,))[0])

    @app.delete("/api/v1/quiet/{quiet_id}")
    async def remove_quiet(quiet_id: str, request: Request, p: Principal = as_run) -> dict:
        rows = db.query("SELECT * FROM quiet WHERE id = ?", (quiet_id,))
        if not rows:
            raise HTTPException(404, {"errors": [f"no quiet window {quiet_id}"]})
        if rows[0]["owner"] != p.token_id and not p.can("admin"):
            raise HTTPException(
                403, {"errors": ["only the window's owner or an admin can remove it"]}
            )
        db.execute("DELETE FROM quiet WHERE id = ?", (quiet_id,))
        db.audit("quiet_removed", p.token_id, client_ip(request), quiet_id)
        return {"removed": quiet_id}

    @app.get("/api/v1/jobs/{job_id}/events")
    async def events(job_id: str, since: int = 0, p: Principal = as_view) -> StreamingResponse:
        req = runner.build_request("GET", f"/jobs/{job_id}/events", params={"since": since})
        try:
            upstream = await runner.send(req, stream=True)
        except httpx.HTTPError:
            raise HTTPException(503, {"errors": ["the runner is unreachable"]}) from None
        if upstream.status_code != 200:
            await upstream.aclose()
            raise HTTPException(upstream.status_code, {"errors": [f"no job {job_id}"]})

        async def relay_stream():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(
            relay_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app
