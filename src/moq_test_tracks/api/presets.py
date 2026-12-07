# Copyright (c) OpenMOQ contributors.
# This source code is licensed under the Apache 2.0 license found in the
# LICENSE file in the root directory of this source tree.

# API convenience: presets and per-parameter fallbacks that fill in whatever a
# caller leaves out. The API returns the namespace in its shortest form.

from __future__ import annotations

from ..spec.fields import (
    FIELDS,
    NA,
    TS,
    VERSION,
    TrackSpec,
    applies,
    has_channels,
    omitted_value,
)
from ..spec.namespace import decode

# Query parameter -> field name (docs/design.md).
PARAMS = {
    "content": "content",
    "pkg": "packaging",
    "vc": "video_codec",
    "h": "video_height",
    "fps": "frame_rate",
    "ac": "audio_codec",
    "ch": "audio_channels",
    "cat": "catalog",
    "init": "init_data",
    "gop": "group_ms",
    "adel": "audio_delivery",
    "dur": "duration_s",
    "vt": "video_tracks",
    "mux": "mux_kbps",
    "pkts": "ts_packets",
}

# Parameters the API no longer takes, with what replaced them.
REMOVED = {
    "vbr": "video bitrate follows from height and frame rate",
    "abr": "audio bitrate follows from codec and channels",
    "vfwd": "video always goes one stream per group",
    "afwd": "use adel=dgram for datagram audio",
    "afpg": "use adel=N for N audio frames per group",
    "clip": "use content=<clip id>",
}

PRESETS = {
    "180p": {"h": "180", "fps": "15"},
    "360p": {"h": "360", "fps": "30"},
    "720p30": {"h": "720", "fps": "30"},
    "720p60": {"h": "720", "fps": "60"},
    "1080p30": {"h": "1080", "fps": "30"},
    "1080p60": {"h": "1080", "fps": "60"},
    "audio": {"vc": "none"},
    "cmaf": {"pkg": "cmaf"},
}

DEFAULTS = {
    "content": "clock",
    "cat": "msf",
    "pkg": "loc",
    "vc": "h264",
    "h": "720",
    "fps": "30",
    "ac": "aac",
    "ch": "2",
    "adel": "10",  # not the draft's omitted 1: one-frame groups cost relays a stream per frame
}


class PresetError(ValueError):
    pass


def resolve(params: dict[str, str], preset: str | None = None) -> TrackSpec:
    """Preset, then explicit params, then fallbacks, to a validated TrackSpec. Optional
    fields left out take the draft's omitted value, except audio delivery, which defaults
    to 10 and so appears in the name."""
    removed = [f"{p}: {REMOVED[p]}" for p in sorted(set(params) & set(REMOVED))]
    if removed:
        raise PresetError(f"removed parameters ({'; '.join(removed)})")
    unknown = sorted(set(params) - set(PARAMS))
    if unknown:
        raise PresetError(f"unknown parameters: {', '.join(unknown)}")
    if params.get("content") == "clip":
        raise PresetError("content takes the clip id: content=<clip id>")
    if preset is not None and preset not in PRESETS:
        raise PresetError(f"unknown preset {preset}; one of {', '.join(PRESETS)}")
    p = {**DEFAULTS, **(PRESETS.get(preset, {}) if preset else {}), **params}
    has = {
        "catalog": p["cat"] != "none",
        "video": p["vc"] != "none",
        "audio": p["ac"] != "none",
        "ts": p["pkg"] == TS,
        "channels": has_channels(p["ac"]),
    }
    opt = {name: key for key, name in PARAMS.items()}
    tokens: list[str] = []
    values: dict[str, object] = {}
    for field in FIELDS:
        given = p.get(opt[field.name])
        if not applies(field, **has):
            token = NA
        elif given is not None:
            token = given
        elif field.omitted is not None:
            value = omitted_value(field, values)
            token = NA if value is None else str(value)
        else:
            token = NA
        tokens.append(token)
        values[field.name] = token if token != NA else None
    return decode((b"p", VERSION.encode(), *(t.encode() for t in tokens))).spec
