# API

The service runs at `https://moq-test.ci.openmoq.org`. Everything except
`/healthz` and the namespace codec (presets, namespace, decode) needs a token.
The [user guide](user-guide.md) walks through using one; operators issue them
([admin guide](admin.md)).

## Tokens

Tokens look like `mtt1_…` (about 150–200 characters). The service operators
issue them; open an issue in this repository to ask for one. A token carries
its holder's role, limits tier, the relays it may publish to, and its expiry;
`GET /api/v1/token` shows them.

| Role | Can |
|------|-----|
| `view` | read jobs, tools, relays and clips; follow job events |
| `run` | `view`, plus check, start and stop its own jobs |
| `admin` | `run`, plus stop any job and stop all jobs |

A `standard` token gets the per-token limits in `config/policy.yaml` (today:
height up to 1080, up to 60 fps, video up to 16000 kbps across a job's video
tracks, TTL up to 1 h, 16 jobs). An `unrestricted` or admin token may exceed
them up to the global caps (32 jobs in total, 4 live encodes, TTL up to 24 h).
Live encodes are counted in 1080p30 encodes: a live job counts its video
tracks' pixel rate (720p30 is 0.44, 1080p60 is 2), at least 0.25. Cached loops
count nothing. A job may only use a relay the token grants.

Send the token in a header:

```
Authorization: Bearer mtt1_…
```

The dashboard exchanges a token for a session cookie of at most 12 hours at
`POST /login` (`{"token": "mtt1_…"}`). Query strings never carry a token.

## Endpoints

| Method | Path | Role | Purpose |
|--------|------|------|---------|
| GET | `/healthz` | none | Liveness, and whether the runner answers |
| GET | `/api/v1/token` | view | The calling token: id, holder name, role, tier, relays, expiry (also at `/api/v1/me`) |
| GET | `/api/v1/presets` | none | Presets, fallbacks and parameter names |
| GET | `/api/v1/namespace?…` | none | Build a namespace from parameters, without starting anything |
| GET | `/api/v1/namespace/decode?ns=…` | none | Decode a namespace into its fields |
| GET | `/api/v1/tools` | view | Enabled publisher tools and their capabilities |
| GET | `/api/v1/relays` | view | The relays this token grants, and its default |
| GET | `/api/v1/clips` | view | Clips, with what has been recorded |
| POST | `/api/v1/jobs/check` | run | Validate a job and return the tool's plan, without starting it |
| POST | `/api/v1/jobs` | run | Start a job, or join the running job for the same relays and namespace |
| GET | `/api/v1/jobs?active=true` | view | List jobs |
| GET | `/api/v1/jobs/{id}` | view | One job |
| GET | `/api/v1/jobs/{id}/events` | view | Server-sent events for a job |
| POST | `/api/v1/jobs/{id}/extend` | run | Extend a running job (owner or admin): `{"ttl_s": N}` |
| DELETE | `/api/v1/jobs/{id}` | run | Stop the job (owner or admin); `?force=1` kills it |
| POST | `/api/v1/admin/stop-all` | admin | Stop every job |
| GET | `/api/v1/quiet?horizon_min=60` | view | Quiet windows overlapping the next N minutes (0-1440) |
| POST | `/api/v1/quiet` | run | Record a quiet window: `{"start", "end", "reason", "kind"?, "allow"?}` |
| DELETE | `/api/v1/quiet/{id}` | run | Remove a quiet window (owner or admin) |

## Describing a job

`POST /api/v1/jobs` and `/jobs/check` take a JSON body or the same names as
query parameters. Give either a full namespace or parameters:

```json
{"namespace": "openmoq/aiomoqt/mtt_00/clock/loc/h264/720/30/aac/2",
 "relay": "moqx-main", "draft": 18, "mode": "publish", "ttl_s": 600}
```

```json
{"preset": "720p30", "params": {"pkg": "cmaf"}, "relay": "aiomoqt-relay", "draft": 22}
```

To publish one stream to several relays, a JSON body gives `endpoints` in place
of `relay`, `transport` and `draft`. Every relay gets the same Objects, with the
same Group and Object IDs:

```json
{"namespace": "openmoq/moq2ts/mtt_00/artemis_launch/msfts/h265/1080/59_94/s302m_aac_ac3/_/msf/catalog/2002/_/0/_/20000/348",
 "tool": "moq2ts", "mode": "namespace",
 "endpoints": [{"relay": "aiomoqt-relay", "draft": 18}, {"relay": "moqx-main", "draft": 18}]}
```

**Track parameters.** Each one sets a tuple field of the draft. Required
fields (1 to 7) you leave out take the preset's or the service's fallback
values, and optional ones (8 to 15) take the value the draft gives them when
omitted, except audio delivery: the service uses 10 frames per group, which
costs relays a tenth of the streams that one frame per group does. The
response always carries the namespace in its shortest form, the one the
service publishes; a namespace you pass in is rewritten to it, and keeps its
own audio delivery (1 when it omits the field).

| Param | Field | Param | Field |
|-------|-------|-------|-------|
| `content` | 1 content: `clock`, `bars`, `noise`, or a clip id | `cat` | 8 catalog: `msf` or `none` (`msf`) |
| `pkg` | 2 packaging | `init` | 9 init data (`catalog`) |
| `vc` | 3 video codec | `gop` | 10 group ms (2000, or 2002 at 29_97; `msfts` 1000, or 1001) |
| `h` | 4 height | `adel` | 11 audio delivery: `1`–`100` frames per group, or `dgram` (10) |
| `fps` | 5 frame rate | `dur` | 12 duration s (0) |
| `ac` | 6 audio codec | `vt` | 13 video tracks: `1`, `alt2`–`alt7`, `view2`–`view16` (1) |
| `ch` | 7 channels | `mux` | 14 `msfts` TS rate: `8000`, `20000` or `40000` kbps (8000 at 720, 20000 at 1080) |
| | | `pkts` | 15 `msfts` TS packets per Object: `1`–`348` (7) |

**MSFTS contribution tracks.** Packaging `msfts` with video `mpeg2` or
`h265`, at height 720 or 1080, is an MPEG-TS stream at a constant rate, null
padded, published unmodified as one track through the `moq2ts` tool with
`mode` `namespace`. Audio is `mp2`, `none`, or with `h265` the set
`s302m_aac_ac3`: three tracks, s302m (24-bit PCM pair), AAC stereo at 256 kb/s
and AC-3 5.1 at 448 kb/s, with channels `_`. The TS rate sets the video rate:
6500, 17000 or 36000 kbps for MPEG-2, and 4000, 15700 or 32000 for H.265.
Fields 11 and 13 do not apply (`_`).
`openmoq/moq2ts/mtt_00/clock/msfts/mpeg2/1080/25/mp2/2` is the 20 Mb/s track;
`…/mp2/2/msf/catalog/1000/_/0/_/40000` the 40 Mb/s one.
`…/artemis_launch/msfts/h265/1080/59_94/s302m_aac_ac3/_/msf/catalog/2002/_/0/_/20000/348`
is laid out as a broadcast contribution feed: HEVC 1080p59.94 with a CRA
every 2.002 s, the three audio tracks, PSI every 480 ms, a CAT, an SCTE-35
component in the PMT, and 348 TS packets per Object. Its video is encoded
once into a cached loop; only the audio is encoded live. These jobs need an
`unrestricted` or admin token, run at most 24 h (`msfts.max_ttl_s`; a job
without `ttl_s` gets the smaller of that and the default), and all active
ones together stay within `msfts.max_total_kbps` (120000) of TS rate; past it
a job is refused with 429.

Bitrates are not parameters: the draft derives the video bitrate from height
and frame rate, and the audio bitrate from codec and channels.
`/api/v1/namespace/decode` reports them. The parameters `vbr`, `abr`, `vfwd`,
`afwd`, `afpg` and `clip` are refused with what replaced them.

- `content`: `clock`, `bars`, `noise`, or a clip id from `/api/v1/clips`
  (`content=bbb_4k30`). `content=clip` is refused: the content is the clip id.
- `preset`: a name from `/api/v1/presets` (`720p30`, `1080p60`, `audio`,
  `cmaf`, …).

**Run parameters.** These are not part of the namespace.

| Param | Values | Default |
|-------|--------|---------|
| `tool` | `/api/v1/tools` | `aiomoqt` |
| `relay` | a relay the token grants, `/api/v1/relays` | `moqx-main` if granted, else the token's first relay |
| `draft` | a draft the relay speaks | the relay's default |
| `transport` | `moqt` (raw QUIC) or `webtransport` | `moqt` |
| `endpoints` | JSON body only: a list of `{"relay", "transport", "draft"}`, one per relay, each granted; the tool's `max_endpoints` bounds it (moq2ts 4) | one relay |
| `mode` | `publish` or `namespace`, see below | `publish` |
| `ttl_s` (or `ttl`) | seconds | 1800 |

**Mode.** `publish` sends PUBLISH_NAMESPACE, then PUBLISH for each track
(FORWARD 1); the relay starts forwarding when someone subscribes. `namespace`
sends only PUBLISH_NAMESPACE for the job's one namespace, and the relay
forwards each SUBSCRIBE to the publisher. Neither is the draft's on-demand
serving of a whole prefix, which the service does not offer yet: a job always
publishes one fixed set of tracks.

**Prefix.** The service publishes under `openmoq/<tool>`, for clips too:
`openmoq/aiomoqt/mtt_00/bbb_4k30/cmaf/h264/1080/30/aac/2`. The draft's
examples use the prefix `example`; the fields from `mtt_00` on are the same.
A namespace with the earlier version field `moq_test_tracks_00` is refused
with the `mtt_00` layout.

## Jobs

A job response carries `id`, `state`, `namespace`, `namespace_safe`, `tracks`,
`tool`, `relay`, `url`, `transport`, `draft`, `mode`, `ttl_s`, `created`,
`expires`, `owner`, `owner_name`, `plan` (the tool's command line),
`goaway_hosts` (from the starting token), `source`, `exit_code`, `error`,
`last_stats`, `restarts` and `endpoints`. `relay`, `url`,
`transport` and `draft` name the first relay; `endpoints` lists every relay
with its `url`, `transport`, `draft`, `up` (whether the tool reports it
connected) and, when the tool reports them, its `stats`. `POST /api/v1/jobs`
adds `joined`: true when the same relays and namespace were already running,
and you share that job. A namespace that a job already publishes to some of
the requested relays is refused with 409.

States: `checked`, `starting`, `running`, `stopping`, then `ended`, `expired`
(TTL reached), `killed` or `failed`. A job is publishing from `running`.

`POST /api/v1/jobs/{id}/extend` with `{"ttl_s": N}` moves a running job's expiry to
N seconds from now. The publisher keeps running, with no gap and the same
Group numbering. N is bounded like a new job's TTL: the token's limit, the
global cap for unrestricted and admin tokens, and `msfts.max_ttl_s` for msfts
jobs. A job that is stopping or has ended can't be extended (409).

If the tool loses every relay (for example when a relay restarts), the job
is `reconnecting` until one is back. aiomoqt redials the relay itself, 1, 2,
4… s apart (at most 30 s), and its media timeline runs on meanwhile. A tool
that exits instead is started again on the same namespace after the same
backoff, until the TTL ends; `restarts` counts these, and after 20 failed
attempts in a row the job ends `failed`. The
first job of a clip shape renders a loop first, which can take up to a minute
at 2160p.

`/api/v1/jobs/{id}/events` is a server-sent event stream:

| Event | Data |
|-------|------|
| `state` | `{"state": …, "exit_code": …}` |
| `event` | the tool's status: `ready`, `anchor` (`start_us`, the capture time of the first group, and each track's timescale and multipliers), `stats` (per-track objects, groups, kbps), `endpoint_lost`, `endpoint_up`, `done`; and the service's `restart` (`attempt`, `delay_s`, `exit_code`) and `extended` (`ttl_s`, `expires`) |
| `log` | one line of the tool's log |

A restart of the service itself still ends running jobs, and their records
are lost.

## Quiet windows

A quiet window marks a time when the host should carry no load but its
booking, such as a CPU A/B with the standing jobs paused. Scheduled test
runs check `GET /api/v1/quiet?horizon_min=N` and skip while `quiet` is true:

```json
{"quiet": true, "windows": [{"id": "q_…", "start": "2026-12-05T08:30:00Z",
  "end": "2026-12-05T11:35:00Z", "reason": "fan-out A/B", "kind": "quiet_host",
  "allow": []}]}
```

`windows` lists every window that overlaps the next N minutes (default 60),
earliest first. `POST /api/v1/quiet` records one; `start` and `end` are
ISO 8601 times with a UTC offset, and `end` may be null for a window that
lasts until it is removed. The end must be after the start and in the
future. Windows are kept across restarts and dropped a week after they end.

`kind` is `shared` (the default) or `quiet_host`. A shared window only asks
scheduled runs to skip; jobs still start in it. While a quiet-host window
is active, `POST /api/v1/jobs` refuses to start a new job with 423 and a
`Retry-After` of the seconds left, and its body adds the `window`. Joining
a running job, extending one and stopping one are still allowed, and so
are admin tokens and tokens whose holder name is in the window's `allow`
list (at most 16 names). Removing the window lifts the refusal at once.

## Errors

Errors return `{"detail": {"errors": ["…"]}}`. A namespace error names the
tuple field.

| Status | Meaning |
|--------|---------|
| 401 | no token, or an invalid, expired or revoked one |
| 403 | the role is too low, a relay the token does not grant, a stop by someone other than the owner, or a cross-origin cookie request |
| 409 | another job publishes the namespace to some of the requested relays, or the job to extend is stopping or has ended |
| 422 | invalid parameters or namespace, a relay or draft not allowed, the tool cannot produce it, or the job alone exceeds the live encode cap |
| 423 | a quiet-host window is active; retry after `Retry-After` seconds |
| 429 | a cap is reached (jobs, live encodes, per-token jobs); retry later |
| 503 | the runner is unreachable |

## Subscribing

Subscribe with any MoQT client to the job's namespace on the job's relay. Track
names are `catalog`, `video` and `audio`; ladders and views add `video_1`,
`video_2` and so on. The catalog labels each video track (`720p`, `view 2`)
and puts a ladder's tracks in one altGroup and each view in its own. Clips
have one view, so `viewN` is refused for a clip.

- **moqx-main:** subscribe with draft 18. moqx negotiates draft 16 with a
  client that offers both 16 and 18, and the draft-18 timestamp properties
  then reach that client mis-encoded.
- **Example:**
  `python -m aiomoqt.tools.sub_media moqt://moqx-main.ci.openmoq.org:4433 -N <namespace> --draft 18 --analyze`

## Example

```sh
read -rs MTT_TOKEN
U=https://moq-test.ci.openmoq.org
H="Authorization: Bearer $MTT_TOKEN"
curl -s -H "$H" "$U/api/v1/namespace?preset=720p30&pkg=cmaf"
job=$(curl -s -X POST -H "$H" "$U/api/v1/jobs?preset=720p30&ttl=600")
id=$(echo "$job" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
curl -s -N -H "$H" "$U/api/v1/jobs/$id/events"
curl -s -X DELETE -H "$H" "$U/api/v1/jobs/$id"
```
