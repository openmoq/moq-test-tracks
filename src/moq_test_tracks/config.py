# Copyright (c) OpenMOQ contributors.
# This source code is licensed under the Apache 2.0 license found in the
# LICENSE file in the root directory of this source tree.

# Loads config/*.yaml, adapters/<id>/manifest.yaml and media/sources.yaml,
# and checks a job against the relay allowlist, tool capabilities and policy
# caps.

from __future__ import annotations

import os
import re
import signal
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import yaml

from .spec.fields import CLIP_ID, CONTENTS, NA, RESERVED, TrackSpec

CONTRACT_VERSION = 3
MODES = ("namespace", "publish")
ATTRIBUTION = re.compile(r"[\w .()&/|©-]{1,80}")  # drawn verbatim by ffmpeg drawtext
# Manifest `goaway`: none never dials a GOAWAY or REDIRECT address; listed only goaway.hosts.
GOAWAY_MODES = ("none", "listed")
GOAWAY_MAX_HOSTS = 16
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOCAL_NAMES = ("localhost", "local", "internal", "invalid", "home.arpa")


@dataclass(frozen=True)
class Relay:
    id: str
    name: str
    endpoints: dict[str, str]  # transport -> URL
    drafts: tuple[int, ...]
    default_draft: int


@dataclass(frozen=True)
class Tool:
    id: str
    name: str
    version: str
    protocols: tuple[str, ...]
    sources: tuple[str, ...]
    stop_signal: signal.Signals
    grace_s: float
    capabilities: dict
    adapter: Path
    max_jobs: int
    goaway: str = "none"


@dataclass(frozen=True)
class Policy:
    namespace_prefix: tuple[str, ...]
    default_ttl_s: int
    max_ttl_s: int
    max_height: int
    max_fps: int
    max_video_kbps: int
    max_jobs: int = 6
    max_live_encodes: float = 4
    global_max_ttl_s: int = 86400
    key_max_jobs: int = 2
    msfts_max_total_kbps: int = 80000  # mux rate of all active msfts jobs together
    msfts_max_ttl_s: int = 86400


@dataclass(frozen=True)
class Clip:
    id: str
    title: str
    url: str | None  # fetched by `mtt media fetch`, never by API callers
    capture_s: int  # seconds recorded from the source into the mezzanine
    license: str
    attribution: str  # shown in the picture
    start_s: int = 0  # where the recording starts in a file source
    # Local sources for `mtt media import`, relative to <var>/media; audio is a
    # separate file when the video file has none.
    video: str | None = None
    audio: str | None = None
    loop_s: int | None = None  # loop length; default about LOOP_TARGET_S
    delogo: tuple[int, int, int, int] | None = None  # x, y, w, h in source pixels


@dataclass(frozen=True)
class Config:
    root: Path
    relays: dict[str, Relay]
    default_relay: str
    tools: dict[str, Tool]
    policy: Policy
    clips: dict[str, Clip] = field(default_factory=dict)

    def prefix(self, tool: str) -> tuple[str, ...]:
        """Namespace prefix for a tool."""
        return (*self.policy.namespace_prefix, tool)


def goaway_hosts(patterns) -> tuple[str, ...]:
    """Normalized hosts a job may follow a GOAWAY or REDIRECT to: `relay.example.net`, or
    `*.example.net` for its subdomains. DNS names of two labels or more; no IP literals."""
    out: list[str] = []
    for raw in patterns:
        host = str(raw).strip().lower().rstrip(".")
        name = host.removeprefix("*.")
        labels = name.split(".")
        if (
            len(name) > 253 or len(labels) < 2 or labels[-1].isdigit()
            or not all(_DNS_LABEL.fullmatch(label) for label in labels)
        ):  # fmt: skip
            raise ValueError(f"goaway host {raw!r}: a DNS name, relay.example.net or *.example.net")
        if any(name == n or name.endswith("." + n) for n in _LOCAL_NAMES):
            raise ValueError(f"goaway host {raw!r}: a local or reserved name")
        if host not in out:
            out.append(host)
    if len(out) > GOAWAY_MAX_HOSTS:
        raise ValueError(f"at most {GOAWAY_MAX_HOSTS} goaway hosts")
    return tuple(out)


def find_root(start: Path | None = None) -> Path:
    """MTT_ROOT, else the nearest directory upward holding config/tools.yaml."""
    if env := os.environ.get("MTT_ROOT"):
        return Path(env)
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        if (d / "config" / "tools.yaml").is_file():
            return d
    raise FileNotFoundError("no config/tools.yaml here or above; set MTT_ROOT")


def _yaml(path: Path) -> dict:
    with path.open() as f:
        return yaml.safe_load(f) or {}


def _clips(path: Path) -> dict[str, Clip]:
    clips = {}
    doc = _yaml(path) if path.is_file() else {}
    for cid, c in (doc.get("clips") or {}).items():
        clip = Clip(
            id=cid,
            title=c.get("title", cid),
            url=c.get("url"),
            capture_s=int(c.get("capture_s", 120)),
            license=c["license"],
            attribution=c["attribution"],
            start_s=int(c.get("start_s", 0)),
            video=c.get("video"),
            audio=c.get("audio"),
            loop_s=int(c["loop_s"]) if "loop_s" in c else None,
            delogo=tuple(c["delogo"]) if isinstance(c.get("delogo"), list) else c.get("delogo"),
        )
        problems = []
        if not CLIP_ID.fullmatch(cid):
            problems.append("id must match [a-z0-9_]+")
        elif cid in (*CONTENTS, *RESERVED, NA):
            problems.append(f"id must not be a defined or reserved content value, or {NA}")
        if (clip.url is None) == (clip.video is None):
            problems.append("give either url or video")
        if clip.url is not None and not clip.url.startswith("https://"):
            problems.append("url must be https")
        for rel in (clip.video, clip.audio):
            if rel is not None and (rel.startswith("/") or ".." in Path(rel).parts):
                problems.append(f"{rel}: media paths are relative to <var>/media")
        d = clip.delogo
        if d is not None and not (
            isinstance(d, tuple) and len(d) == 4 and all(type(v) is int for v in d)
            and min(d) >= 0 and 0 not in d[2:]
        ):  # fmt: skip
            problems.append("delogo is [x, y, w, h]: x and y 0 or more, w and h 1 or more")
        if clip.loop_s is not None and not 10 <= clip.loop_s <= 600:
            problems.append("loop_s must be 10-600")
        if not 10 <= clip.capture_s <= 600:
            problems.append("capture_s must be 10-600")
        if not 0 <= clip.start_s <= 86400:
            problems.append("start_s must be 0-86400")
        if not ATTRIBUTION.fullmatch(clip.attribution):
            problems.append("attribution allows letters, digits, space and .()&/|©- (up to 80)")
        if problems:
            raise ValueError(f"{path} clip {cid}: {'; '.join(problems)}")
        clips[cid] = clip
    return clips


def load(root: Path | None = None) -> Config:
    root = root or find_root()
    relays_doc = _yaml(root / "config" / "relays.yaml")
    relays = {
        rid: Relay(
            id=rid,
            name=r.get("name", rid),
            endpoints=dict(r["endpoints"]),
            drafts=tuple(r["drafts"]),
            default_draft=r.get("default_draft", max(r["drafts"])),
        )
        for rid, r in relays_doc["relays"].items()
    }
    tools = {}
    for tid, t in _yaml(root / "config" / "tools.yaml")["tools"].items():
        adapter_dir = root / "adapters" / tid
        m = _yaml(adapter_dir / "manifest.yaml")
        if m.get("contract_version") != CONTRACT_VERSION:
            continue
        if m.get("goaway") not in GOAWAY_MODES:
            raise ValueError(f"{adapter_dir}/manifest.yaml: goaway must be none or listed")
        tools[tid] = Tool(
            id=tid,
            name=m.get("name", tid),
            version=str(m.get("version", "")),
            protocols=tuple(m.get("protocols", ())),
            sources=tuple(m.get("sources", ())),
            stop_signal=signal.Signals[m.get("stop", {}).get("signal", "SIGTERM")],
            grace_s=float(m.get("stop", {}).get("grace_s", 3)),
            capabilities=dict(m.get("capabilities", {})),
            adapter=adapter_dir / "run",
            max_jobs=int(t.get("max_jobs", 1)),
            goaway=m["goaway"],
        )
    p = _yaml(root / "config" / "policy.yaml")
    per_key = p.get("per_key_defaults", {})
    caps = p.get("global", {})
    msfts = p.get("msfts", {})
    policy = Policy(
        namespace_prefix=tuple(p.get("namespace_prefix", ("openmoq",))),
        default_ttl_s=int(per_key.get("default_ttl_s", 1800)),
        max_ttl_s=int(per_key.get("max_ttl_s", 3600)),
        max_height=int(per_key.get("max_height", 1080)),
        max_fps=int(per_key.get("max_fps", 60)),
        max_video_kbps=int(per_key.get("max_video_kbps", 16000)),
        max_jobs=int(caps.get("max_jobs", 6)),
        max_live_encodes=float(caps.get("max_live_encodes", 4)),
        global_max_ttl_s=int(caps.get("max_ttl_s", 86400)),
        key_max_jobs=int(per_key.get("max_jobs", 2)),
        msfts_max_total_kbps=int(msfts.get("max_total_kbps", 80000)),
        msfts_max_ttl_s=int(msfts.get("max_ttl_s", 86400)),
    )
    clips = _clips(root / "media" / "sources.yaml")
    default = relays_doc.get("default", next(iter(relays)))
    return Config(root, relays, default, tools, policy, clips)


def job_errors(
    tool: Tool,
    relay: Relay,
    spec: TrackSpec,
    *,
    mode: str,
    transport: str,
    draft: int,
    ttl_s: int,
    policy: Policy,
    unrestricted: bool = False,
) -> list[str]:
    """Reasons a job is out of bounds before the adapter is asked. Unrestricted
    jobs (admin or unrestricted tokens) may exceed the per-token limits, never the
    global caps."""
    errors = []
    if mode not in MODES:
        errors.append(f"mode {mode} is not one of {', '.join(MODES)}")
    caps = tool.capabilities
    for key, allowed in caps.items():
        if not isinstance(allowed, list) or not hasattr(spec, key):
            continue
        value = getattr(spec, key)
        if value is not None and value not in allowed:
            errors.append(f"{tool.id} does not support {key} {value}")
    if "mode" in caps and mode not in caps["mode"]:
        errors.append(f"{tool.id} does not support mode {mode}")
    errors += endpoint_errors(tool, relay, spec, transport=transport, draft=draft)
    if not unrestricted:
        if spec.video_height is not None and spec.video_height > policy.max_height:
            errors.append(f"height {spec.video_height} exceeds the cap {policy.max_height}")
        if spec.fps is not None and spec.fps > Fraction(policy.max_fps):
            errors.append(f"frame rate {spec.frame_rate} exceeds the cap {policy.max_fps}")
        kbps = spec.total_video_kbps
        if kbps is not None and kbps > policy.max_video_kbps:
            errors.append(f"video bitrate {kbps} exceeds the cap {policy.max_video_kbps}")
    max_ttl = policy.global_max_ttl_s if unrestricted else policy.max_ttl_s
    if spec.is_ts:
        if not unrestricted:
            errors.append("msfts tracks need an unrestricted or admin token")
        max_ttl = min(max_ttl, policy.msfts_max_ttl_s)
        if spec.mux_kbps and spec.mux_kbps > policy.msfts_max_total_kbps:
            errors.append(
                f"mux rate {spec.mux_kbps} exceeds the msfts cap {policy.msfts_max_total_kbps}"
            )
    if not 1 <= ttl_s <= max_ttl:
        errors.append(f"ttl {ttl_s} s is outside 1-{max_ttl}")
    return errors


def endpoint_errors(tool: Tool, relay: Relay, spec: TrackSpec, *, transport: str, draft: int):
    """Reasons one relay endpoint of a job is out of bounds."""
    errors = []
    if transport not in relay.endpoints:
        errors.append(f"relay {relay.id} has no {transport} endpoint")
    if draft not in relay.drafts:
        errors.append(f"relay {relay.id} does not speak draft {draft}")
    caps = tool.capabilities
    for key, value in (("transport", transport), ("draft", draft)):
        if key in caps and value not in caps[key]:
            errors.append(f"{tool.id} does not support {key} {value}")
    if spec.audio_datagram and transport not in caps.get(
        "datagram_transport", caps.get("transport", [transport])
    ):
        errors.append(f"{tool.id} does not send datagrams over {transport}")
    return errors
