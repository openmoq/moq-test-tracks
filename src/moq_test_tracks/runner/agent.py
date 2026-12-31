# Copyright (c) OpenMOQ contributors.
# This source code is licensed under the Apache 2.0 license found in the
# LICENSE file in the root directory of this source tree.

# Runner agent: the internal HTTP API the api service drives. It validates
# every job again, joins duplicate requests, enforces the policy caps, runs
# jobs with the supervisor, and streams their events.

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import secrets
import shutil
import signal
import time
from collections import Counter, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from ..config import Config, endpoint_errors, goaway_hosts, job_errors
from ..content import media, recipes
from ..spec.fields import NamespaceError, TrackSpec
from ..spec.namespace import Namespace, decode, from_text, render, to_slash
from .request import build as build_request
from .request import endpoint as request_endpoint
from .supervisor import CheckResult, Job, JobError

ACTIVE = ("requested", "checked", "starting", "running", "reconnecting", "stopping")
EVENT_BACKLOG = 300
FINISHED_KEEP = 100
HEARTBEAT_S = 15
LISTENER_QUEUE = 1000
# Restarts after the tool lost every relay: exponential backoff, a cap on
# consecutive attempts, and a run this long counts as recovered.
RESTART_BACKOFF_S = 1.0
RESTART_BACKOFF_MAX_S = 30.0
RESTART_MAX = 20
RESTART_STABLE_S = 60.0
SHUTDOWN_MARGIN_S = 2.0  # past the longest tool grace; within compose's stop_grace_period

LIVE_UNIT = 1920 * 1080 * 30  # pixel rate of one 1080p30 encode
LIVE_FLOOR = Fraction(1, 4)

# Per-relay stats field -> metric, from the tool's last stats `endpoints`.
ENDPOINT_METRICS = (
    ("objects", "mtt_job_endpoint_objects_total", "counter", "Objects sent per relay."),
    ("bytes", "mtt_job_endpoint_bytes_total", "counter", "Bytes sent per relay."),
    ("dropped", "mtt_job_endpoint_dropped_total", "counter", "Objects dropped per relay."),
    ("queued_bytes", "mtt_job_endpoint_queued_bytes", "gauge", "Bytes queued per relay."),
)


class EndpointIn(BaseModel):
    relay: str
    transport: str = "moqt"
    draft: int | None = None


class JobIn(BaseModel):
    namespace: str
    tool: str
    relay: str | None = None
    transport: str = "moqt"
    draft: int | None = None
    endpoints: list[EndpointIn] | None = None  # several relays, in place of relay/transport/draft
    mode: str = "publish"
    ttl_s: int | None = None
    owner: str | None = None  # token id
    owner_name: str | None = None
    unrestricted: bool = False  # exempt from per-token limits; set by the api service
    goaway_hosts: list[str] = []  # GOAWAY or REDIRECT targets allowed; set by the api service
    quiet: str | None = None  # refusal for new jobs in a quiet-host window; set by the api service


class ExtendIn(BaseModel):
    ttl_s: int
    unrestricted: bool = False  # set by the api service


class Rejected(Exception):
    def __init__(self, status: int, errors: list[str]):
        self.status = status
        self.errors = errors
        super().__init__("; ".join(errors))


@dataclass
class Entry:
    job: Job
    namespace: Namespace
    relays: tuple[str, ...]
    owner: str | None
    created: float
    check: CheckResult
    exit_code: int | None = None
    error: str | None = None
    last_stats: dict | None = None
    send_rates: dict = field(default_factory=dict)
    backlog: deque = field(default_factory=lambda: deque(maxlen=EVENT_BACKLOG))
    listeners: set = field(default_factory=set)
    task: asyncio.Task | None = None
    seq: int = 0
    last_state: str = ""
    restarts: int = 0
    owner_name: str | None = None
    expires: float = 0.0  # wall clock; set at start, moved by extend

    @property
    def id(self) -> str:
        return self.job.request["job_id"]

    @property
    def active(self) -> bool:
        return self.job.state in ACTIVE

    @property
    def relay(self) -> str:
        return self.relays[0]

    def publish(self, kind: str, data: object) -> None:
        self.seq += 1
        item = {"seq": self.seq, "kind": kind, "data": data, "time": time.time()}
        self.backlog.append(item)
        for q in list(self.listeners):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(item)

    def sync_state(self) -> None:
        if self.job.state != self.last_state:
            self.last_state = self.job.state
            self.publish("state", {"state": self.job.state, "exit_code": self.exit_code})

    def summary(self) -> dict:
        req = self.job.request
        endpoint = req["endpoints"][0]
        return {
            "id": self.id,
            "state": self.job.state,
            "namespace": to_slash(self.namespace),
            "namespace_safe": render(self.namespace),
            "tracks": req["tracks"],
            "tool": self.job.tool.id,
            "relay": self.relay,
            "url": endpoint["url"],
            "transport": endpoint["transport"],
            "draft": endpoint["draft"],
            "mode": req["mode"],
            "ttl_s": req["ttl_s"],
            "created": self.created,
            "expires": self.expires,
            "owner": self.owner,
            "owner_name": self.owner_name,
            "endpoints": self._endpoints(),
            "plan": self.check.argv,
            "goaway_hosts": req["goaway"]["hosts"],
            "source": self.check.source,
            "exit_code": self.exit_code,
            "error": self.error,
            "last_stats": self.last_stats,
            "restarts": self.restarts,
        }

    def _endpoints(self) -> list[dict]:
        """Each relay's endpoint, whether the tool reports it up, and its last stats."""
        stats = (self.last_stats or {}).get("endpoints")
        stats = stats if isinstance(stats, dict) else {}
        up = self.job.up_endpoints
        out = []
        for relay, e in zip(self.relays, self.job.request["endpoints"], strict=True):
            item = {"relay": relay, **e, "up": e["url"] in up}
            if isinstance(stats.get(e["url"]), dict):
                item["stats"] = stats[e["url"]]
            out.append(item)
        return out


class Registry:
    def __init__(self, cfg: Config, work: Path, cache: Path, nice: int = 0):
        self.cfg = cfg
        self.work = work
        self.cache = cache
        self.nice = nice
        self.jobs: dict[str, Entry] = {}

    def active(self) -> list[Entry]:
        return [e for e in self.jobs.values() if e.active]

    def _find(self, relays: tuple[str, ...], namespace: Namespace) -> Entry | None:
        """The active job publishing `namespace` to these relays. One that publishes it to
        only some of them is a conflict."""
        for e in self.active():
            shared = set(e.relays) & set(relays)
            if e.namespace != namespace or not shared:
                continue
            if set(e.relays) == set(relays):
                return e
            raise Rejected(
                409, [f"job {e.id} already publishes this namespace to {', '.join(sorted(shared))}"]
            )
        return None

    def _validate(self, body: JobIn):
        cfg = self.cfg
        tool = cfg.tools.get(body.tool)
        if tool is None:
            raise Rejected(422, [f"unknown or disabled tool {body.tool}"])
        if body.endpoints and body.relay:
            raise Rejected(422, ["give relay or endpoints, not both"])
        wanted = body.endpoints or (
            [EndpointIn(relay=body.relay, transport=body.transport, draft=body.draft)]
            if body.relay
            else []
        )
        if not wanted:
            raise Rejected(422, ["a job needs a relay"])
        missing = [e.relay for e in wanted if e.relay not in cfg.relays]
        if missing:
            raise Rejected(422, [f"relay {r} is not in the allowlist" for r in missing])
        if len({e.relay for e in wanted}) < len(wanted):
            raise Rejected(422, ["a relay appears more than once"])
        most = int(tool.capabilities.get("max_endpoints", 1))
        if len(wanted) > most:
            raise Rejected(422, [f"{tool.id} publishes to at most {most} relay(s)"])
        try:
            namespace = from_text(body.namespace)
            decoded = decode(namespace)
        except NamespaceError as e:
            raise Rejected(422, [str(err) for err in e.errors]) from None
        except ValueError as e:
            raise Rejected(422, [str(e)]) from None
        if not isinstance(decoded.spec, TrackSpec):
            raise Rejected(422, [f"{decoded.protocol} jobs are not supported yet"])
        try:
            goaway_hosts(body.goaway_hosts)
        except ValueError as e:
            raise Rejected(422, [str(e)]) from None
        clip = self._clip(decoded.spec)
        endpoints = []
        for e in wanted:
            relay = cfg.relays[e.relay]
            endpoints.append((relay, e.transport, e.draft or relay.default_draft))
        ttl = body.ttl_s or cfg.policy.default_ttl_s
        if decoded.spec.is_ts and not body.ttl_s:
            ttl = min(ttl, cfg.policy.msfts_max_ttl_s)
        (relay, transport, draft), rest = endpoints[0], endpoints[1:]
        errors = job_errors(
            tool, relay, decoded.spec, mode=body.mode, transport=transport, draft=draft,
            ttl_s=ttl, policy=cfg.policy, unrestricted=body.unrestricted,
        )  # fmt: skip
        for relay, transport, draft in rest:
            errors += endpoint_errors(tool, relay, decoded.spec, transport=transport, draft=draft)
        if errors:
            raise Rejected(422, errors)
        return tool, endpoints, namespace, decoded.spec, ttl, clip

    def _clip(self, spec: TrackSpec) -> dict | None:
        """The request's clip for clip content."""
        if spec.content != "clip":
            return None
        clip = self.cfg.clips.get(spec.clip or "")
        if clip is None:
            raise Rejected(422, [f"unknown clip {spec.clip}"])
        if spec.is_views:
            raise Rejected(422, [f"clip {clip.id} has one view"])
        mezz = media.mezzanine(self.cache, clip.id)
        if mezz is None:
            raise Rejected(
                422, [f"clip {clip.id} has not been fetched (mtt media fetch {clip.id})"]
            )
        return {
            "id": clip.id,
            "path": str(mezz.path),
            "attribution": clip.attribution,
            "loop_s": clip.loop_s,
            "delogo": list(clip.delogo) if clip.delogo else None,
        }

    def _job(self, body, tool, endpoints, namespace, spec, ttl, clip, work: Path) -> Job:
        (relay, transport, draft), rest = endpoints[0], endpoints[1:]
        req = build_request(
            f"j_{secrets.token_hex(6)}", namespace, spec, relay,
            transport=transport, draft=draft, mode=body.mode, ttl_s=ttl, clip=clip,
            more_endpoints=[request_endpoint(*e) for e in rest],
            goaway_hosts=goaway_hosts(body.goaway_hosts),
        )  # fmt: skip
        return Job(tool, req, spec, work, self.cache, nice=self.nice)

    @staticmethod
    async def _adapter_check(job: Job) -> CheckResult:
        try:
            check = await job.check()
        except JobError as e:
            raise Rejected(500, [str(e)]) from None
        if not check.accept:
            reasons = [f"{r.get('field')}: {r.get('message')}" for r in check.reasons]
            raise Rejected(422, reasons or ["refused by the adapter"])
        return check

    async def check(self, body: JobIn) -> dict:
        """Validate and ask the adapter, without starting anything."""
        tool, endpoints, namespace, spec, ttl, clip = self._validate(body)
        existing = self._find(_relay_ids(endpoints), namespace)
        job = self._job(body, tool, endpoints, namespace, spec, ttl, clip, self.work / ".check")
        try:
            check = await self._adapter_check(job)
        finally:
            shutil.rmtree(job.dir, ignore_errors=True)
        return {
            "accept": True,
            "source": check.source,
            "plan": check.argv,
            "notes": check.notes,
            "namespace": to_slash(namespace),
            "namespace_safe": render(namespace),
            "tracks": job.request["tracks"],
            "joins": existing.id if existing else None,
        }

    async def submit(self, body: JobIn) -> tuple[Entry, bool]:
        """Start a job, or return the active one with the same relays and namespace."""
        cfg = self.cfg
        tool, endpoints, namespace, spec, ttl, clip = self._validate(body)
        relays = _relay_ids(endpoints)
        existing = self._find(relays, namespace)
        if existing is not None:
            return existing, False
        if body.quiet is not None:
            raise Rejected(423, [body.quiet])
        active = self.active()
        if len(active) >= cfg.policy.max_jobs:
            raise Rejected(429, [f"the runner is at its limit of {cfg.policy.max_jobs} jobs"])
        if sum(1 for e in active if e.job.tool.id == tool.id) >= tool.max_jobs:
            raise Rejected(429, [f"{tool.id} is at its limit of {tool.max_jobs} jobs"])
        if body.owner is not None and not body.unrestricted:
            limit = cfg.policy.key_max_jobs
            if sum(1 for e in active if e.owner == body.owner) >= limit:
                raise Rejected(429, [f"this token is at its limit of {limit} jobs"])
        job = self._job(body, tool, endpoints, namespace, spec, ttl, clip, self.work)
        check = await self._adapter_check(job)
        live = sum(_live_encodes(e.check, e.job.spec) for e in active)
        need, limit = _live_encodes(check, spec), cfg.policy.max_live_encodes
        if need > limit:
            raise Rejected(
                422, [f"{float(need):.2f} live encodes exceed the runner's limit of {limit:g}"]
            )
        if need and live + need > limit:
            raise Rejected(
                429,
                [
                    f"the runner is at its limit of {limit:g} live encodes"
                    f" ({float(live):.2f} in use, this job needs {float(need):.2f})"
                ],
            )
        if spec.is_ts:
            used = sum(_msfts_kbps(e.job.spec, e.relays) for e in active)
            need, cap = _msfts_kbps(spec, relays), cfg.policy.msfts_max_total_kbps
            if used + need > cap:
                raise Rejected(
                    429,
                    [
                        f"msfts jobs are at their limit of {cap} kbps"
                        f" ({used} in use, this job needs {need})"
                    ],
                )
        now = time.time()
        entry = Entry(
            job, namespace, relays, body.owner, now, check, owner_name=body.owner_name,
            expires=now + ttl,
        )  # fmt: skip
        self.jobs[entry.id] = entry
        entry.sync_state()
        entry.task = asyncio.create_task(self._run(entry))
        self._prune()
        return entry, True

    async def _run(self, entry: Entry) -> None:
        def on_event(event: dict) -> None:
            if event.get("event") == "stats":
                entry.send_rates = _send_rates(entry.last_stats, event)
                entry.last_stats = event
            entry.publish("event", event)
            entry.sync_state()

        def on_log(line: str) -> None:
            entry.publish("log", line)

        job, attempt = entry.job, 0
        try:
            while True:
                started = time.monotonic()
                entry.exit_code = await job.run(entry.check, on_event, on_log)
                if not job.should_restart(entry.exit_code):
                    break
                attempt = 1 if time.monotonic() - started >= RESTART_STABLE_S else attempt + 1
                if attempt > RESTART_MAX:
                    break
                delay = min(RESTART_BACKOFF_MAX_S, RESTART_BACKOFF_S * 2 ** (attempt - 1))
                entry.restarts += 1
                entry.publish(
                    "event",
                    {
                        "event": "restart",
                        "attempt": attempt,
                        "delay_s": delay,
                        "exit_code": entry.exit_code,
                    },
                )
                entry.sync_state()
                if not await job.wait_restart(delay):
                    break
        except Exception as e:  # any failure ends the job, never the agent
            entry.error = str(e)
            job.state = "failed"
        entry.sync_state()

    def stop(self, job_id: str, force: bool = False) -> Entry:
        entry = self.jobs.get(job_id)
        if entry is None:
            raise Rejected(404, [f"no job {job_id}"])
        if entry.active:
            entry.job.kill() if force else entry.job.stop()
            entry.sync_state()
        return entry

    def extend(self, job_id: str, body: ExtendIn) -> Entry:
        """Renew a running job's lease to ttl_s from now, within the limits of a new job."""
        entry = self.jobs.get(job_id)
        if entry is None:
            raise Rejected(404, [f"no job {job_id}"])
        if not entry.active or entry.job.state == "stopping":
            raise Rejected(409, [f"job {job_id} is {entry.job.state}"])
        policy = self.cfg.policy
        most = policy.global_max_ttl_s if body.unrestricted else policy.max_ttl_s
        if entry.job.spec.is_ts:
            most = min(most, policy.msfts_max_ttl_s)
        if not 1 <= body.ttl_s <= most:
            raise Rejected(422, [f"ttl {body.ttl_s} s is outside 1-{most}"])
        entry.job.extend(body.ttl_s)
        entry.expires = time.time() + body.ttl_s
        entry.publish("event", {"event": "extended", "ttl_s": body.ttl_s, "expires": entry.expires})
        return entry

    def stop_all(self) -> int:
        active = self.active()
        for e in active:
            e.job.stop()
            e.sync_state()
        return len(active)

    async def shutdown(self) -> None:
        """Stop every job and wait for its tool to exit, so it can close its relay sessions."""
        tasks = [e.task for e in self.active() if e.task is not None]
        self.stop_all()
        if tasks:
            grace = max((t.grace_s for t in self.cfg.tools.values()), default=0.0)
            await asyncio.wait(tasks, timeout=grace + SHUTDOWN_MARGIN_S)

    def metrics(self) -> str:
        """Prometheus text exposition: job counts against the caps, and per-job state, restarts,
        bitrate, send rate, forwarding peers and drops, and per-relay send counters."""
        out: list[str] = []

        def metric(name: str, kind: str, doc: str, samples: list[tuple[dict, float]]) -> None:
            out.extend([f"# HELP {name} {doc}", f"# TYPE {name} {kind}"])
            for labels, value in samples:
                tags = ",".join(f'{k}="{_label(v)}"' for k, v in labels.items())
                out.append(f"{name}{{{tags}}} {value}" if tags else f"{name} {value}")

        active, policy = self.active(), self.cfg.policy
        states = Counter(e.job.state for e in active)
        metric("mtt_jobs", "gauge", "Active jobs by state.",
               [({"state": s}, states.get(s, 0)) for s in ACTIVE])  # fmt: skip
        metric("mtt_jobs_limit", "gauge", "Global job cap.", [({}, policy.max_jobs)])
        live = sum(_live_encodes(e.check, e.job.spec) for e in active)
        metric(
            "mtt_live_encodes", "gauge", "Live encode load in 1080p30 encodes.",
            [({}, round(float(live), 3))],
        )  # fmt: skip
        metric(
            "mtt_live_encodes_limit", "gauge", "Live encode cap.", [({}, policy.max_live_encodes)]
        )
        metric("mtt_job_info", "gauge", "Active job: its state and tool.",
               [({**_job_labels(e), "state": e.job.state, "tool": e.job.tool.id}, 1)
                for e in active])  # fmt: skip
        metric("mtt_job_restarts_total", "counter", "Restarts after losing every relay.",
               [(_job_labels(e), e.restarts) for e in active])  # fmt: skip
        kbps, dropped, forwarding, rates = [], [], [], []
        for e in active:
            labels = _job_labels(e)
            for track, stats in ((e.last_stats or {}).get("tracks") or {}).items():
                if not isinstance(stats, dict):
                    continue
                if isinstance(stats.get("kbps"), int | float):
                    kbps.append(({**labels, "track": track}, stats["kbps"]))
                if isinstance(stats.get("dropped"), int | float):
                    dropped.append(({**labels, "track": track}, stats["dropped"]))
                if isinstance(stats.get("forwarding"), int | float):
                    forwarding.append(({**labels, "track": track}, stats["forwarding"]))
            rates += [({**labels, "track": t}, round(r, 2)) for t, r in e.send_rates.items()]
        metric(
            "mtt_job_kbps",
            "gauge",
            "Publisher bitrate per track, from the tool's last stats.",
            kbps,
        )
        metric(
            "mtt_job_objects_per_second",
            "gauge",
            "Objects sent per second per track between the tool's last two stats; 0 while paused.",
            rates,
        )
        metric(
            "mtt_job_forwarding",
            "gauge",
            "Peers taking objects per track (Forward State 1), from the tool's last stats.",
            forwarding,
        )
        metric("mtt_job_dropped_total", "counter", "Objects the tool dropped per track.", dropped)
        per_relay: dict[str, list] = {key: [] for key, *_ in ENDPOINT_METRICS}
        for e in active:
            labels, sent = _job_labels(e), (e.last_stats or {}).get("endpoints")
            if not isinstance(sent, dict):
                continue
            for relay, endpoint in zip(e.relays, e.job.request["endpoints"], strict=True):
                stats = sent.get(endpoint["url"])
                if not isinstance(stats, dict):
                    continue
                for key, samples in per_relay.items():
                    value = stats.get(key)
                    if isinstance(value, int | float) and not isinstance(value, bool):
                        samples.append(({**labels, "endpoint": relay}, value))
        for key, name, kind, doc in ENDPOINT_METRICS:
            metric(name, kind, doc, per_relay[key])
        return "\n".join(out) + "\n"

    def _prune(self) -> None:
        finished = [e for e in self.jobs.values() if not e.active]
        for e in sorted(finished, key=lambda e: e.created)[:-FINISHED_KEEP]:
            del self.jobs[e.id]


def _relay_ids(endpoints) -> tuple[str, ...]:
    return tuple(relay.id for relay, _, _ in endpoints)


def _msfts_kbps(spec: TrackSpec, relays: tuple[str, ...]) -> int:
    """An msfts job's mux rate, once per relay it publishes to."""
    return (spec.mux_kbps or 0) * len(relays) if spec.is_ts else 0


def _live_encodes(check: CheckResult, spec: TrackSpec) -> Fraction:
    """A live job's load in 1080p30 encodes: its video tracks' pixel rate, at least
    LIVE_FLOOR. Cached loops, msfts ones included, count nothing."""
    if check.source != "mpegts" or recipes.ts_loop(spec):
        return Fraction(0)
    pixels = sum(t.width * t.height for t in spec.video_set())
    return max(LIVE_FLOOR, pixels * spec.fps / LIVE_UNIT if pixels else Fraction(0))


def _send_rates(prev: dict | None, cur: dict) -> dict[str, float]:
    """Objects sent per second per track between two stats events; a count that steps back
    or a track with no peer forwarding gives 0, and a clock that does not advance (tool
    restarted) gives no rates."""
    if not prev:
        return {}
    t0, t1 = prev.get("t"), cur.get("t")
    if not (isinstance(t0, int | float) and isinstance(t1, int | float)) or t1 <= t0:
        return {}
    before, rates = prev.get("tracks") or {}, {}
    for track, stats in (cur.get("tracks") or {}).items():
        was = before.get(track)
        if isinstance(stats, dict) and isinstance(was, dict):
            n0, n1 = was.get("objects"), stats.get("objects")
            if stats.get("forwarding") == 0:
                rates[track] = 0.0
            elif isinstance(n0, int | float) and isinstance(n1, int | float):
                rates[track] = max(n1 - n0, 0) / (t1 - t0)
    return rates


def _label(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _job_labels(e: Entry) -> dict:
    spec, clip = e.job.spec, e.job.request.get("clip")
    video = f"{spec.video_height}p{spec.frame_rate}" if spec.has_video else "none"
    content = clip["id"] if clip else spec.content
    return {
        "job_id": e.id,  # Prometheus reserves "job" for the scrape job
        "relay": "+".join(e.relays),
        "content": content,
        "packaging": spec.packaging,
        "video": video,
    }


def sweep_orphans(work: Path) -> int:
    """Kill process groups left by an earlier agent, but only those whose
    command line or environment still names their job directory."""
    killed = 0
    for pgids in work.glob("*/pgids"):
        marker = str(pgids.parent).encode()
        for token in pgids.read_text().split():
            pid = int(token)
            try:
                proc = Path(f"/proc/{pid}")
                owned = (
                    marker in (proc / "cmdline").read_bytes()
                    or marker in (proc / "environ").read_bytes()
                )
            except OSError:
                continue
            if owned:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, signal.SIGKILL)
                    killed += 1
        pgids.unlink()
    return killed


def _sse(item: dict) -> str:
    return f"id: {item['seq']}\nevent: {item['kind']}\ndata: {json.dumps(item['data'])}\n\n"


def create_app(cfg: Config, *, token: str, work: Path, cache: Path, nice: int = 0) -> FastAPI:
    if not token:
        raise ValueError("the runner needs a token (MTT_RUNNER_TOKEN)")
    registry = Registry(cfg, work, cache, nice)
    expected = f"Bearer {token}".encode()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        work.mkdir(parents=True, exist_ok=True)
        sweep_orphans(work)
        yield
        await registry.shutdown()

    app = FastAPI(title="mtt runner", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.registry = registry

    def auth(request: Request) -> None:
        given = request.headers.get("authorization", "").encode()
        if not hmac.compare_digest(given, expected):
            raise HTTPException(401, "bad runner token")

    def reject(e: Rejected) -> HTTPException:
        return HTTPException(e.status, {"errors": e.errors})

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "active": len(registry.active())}

    # Unauthenticated like /healthz: only containers on the internal network reach the runner.
    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> str:
        return registry.metrics()

    @app.post("/jobs", status_code=201, dependencies=[Depends(auth)])
    async def submit(body: JobIn) -> dict:
        try:
            entry, created = await registry.submit(body)
        except Rejected as e:
            raise reject(e) from None
        return {**entry.summary(), "joined": not created}

    @app.post("/check", dependencies=[Depends(auth)])
    async def check(body: JobIn) -> dict:
        try:
            return await registry.check(body)
        except Rejected as e:
            raise reject(e) from None

    @app.get("/clips", dependencies=[Depends(auth)])
    async def clips() -> list[dict]:
        out = []
        for c in registry.cfg.clips.values():
            mezz = media.mezzanine(registry.cache, c.id)
            out.append(
                {
                    "id": c.id,
                    "title": c.title,
                    "license": c.license,
                    "attribution": c.attribution,
                    "fetched": mezz.summary() if mezz else None,
                }
            )
        return out

    @app.get("/jobs", dependencies=[Depends(auth)])
    async def list_jobs(active: bool = False) -> list[dict]:
        entries = registry.active() if active else list(registry.jobs.values())
        return [e.summary() for e in sorted(entries, key=lambda e: e.created, reverse=True)]

    @app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
    async def get_job(job_id: str) -> dict:
        entry = registry.jobs.get(job_id)
        if entry is None:
            raise HTTPException(404, {"errors": [f"no job {job_id}"]})
        return entry.summary()

    @app.delete("/jobs/{job_id}", dependencies=[Depends(auth)])
    async def stop_job(job_id: str, force: bool = False) -> dict:
        try:
            return registry.stop(job_id, force).summary()
        except Rejected as e:
            raise reject(e) from None

    @app.post("/jobs/{job_id}/extend", dependencies=[Depends(auth)])
    async def extend_job(job_id: str, body: ExtendIn) -> dict:
        try:
            return registry.extend(job_id, body).summary()
        except Rejected as e:
            raise reject(e) from None

    @app.post("/stop-all", dependencies=[Depends(auth)])
    async def stop_all() -> dict:
        return {"stopped": registry.stop_all()}

    @app.get("/jobs/{job_id}/events", dependencies=[Depends(auth)])
    async def events(job_id: str, request: Request, since: int = 0) -> StreamingResponse:
        entry = registry.jobs.get(job_id)
        if entry is None:
            raise HTTPException(404, {"errors": [f"no job {job_id}"]})
        queue: asyncio.Queue = asyncio.Queue(LISTENER_QUEUE)
        entry.listeners.add(queue)

        async def stream():
            sent = since
            try:
                for item in list(entry.backlog):
                    if item["seq"] > sent:
                        sent = item["seq"]
                        yield _sse(item)
                while entry.active or not queue.empty():
                    try:
                        item = await asyncio.wait_for(queue.get(), HEARTBEAT_S)
                    except TimeoutError:
                        yield ": ping\n\n"
                        if await request.is_disconnected():
                            return
                        continue
                    if item["seq"] > sent:
                        sent = item["seq"]
                        yield _sse(item)
            finally:
                entry.listeners.discard(queue)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    return app
