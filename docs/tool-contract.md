# Tool contract (v3)

How a publisher tool plugs into moq-test-tracks. The namespace encoding and
media shape are defined by
[draft-marzot-moq-test-tracks](https://gmarzot.github.io/draft-marzot-moq-test-tracks/draft-marzot-moq-test-tracks.html);
this document defines how the service asks a tool to produce them, and what
the tool must do. Nothing here is specific to one tool.

## Roles

| Role | Owns |
|------|------|
| **Service** (mtt runner) | Validates the request and builds the namespace. Chooses the relay. Produces the source media. Starts, watches and stops the job. |
| **Adapter** | One executable per tool. Translates `request.json` into the tool's own command line and starts the tool. It refuses anything the tool can't do. |
| **Tool** | Connects to the relay and publishes the track set. |

An adapter is usually a short script. It may also be the tool itself, if the
tool reads `request.json` natively.

## Adding a tool

1. **Install the tool** into the runner image: add a stage to
   [docker/Dockerfile](../docker/Dockerfile).
2. **Create `adapters/<tool_id>/`** with:
   - `manifest.yaml` — identity, capabilities, source formats, stop
     behavior ([below](#manifest)).
   - `run` — the adapter executable ([below](#launch)).
   - `README.md` — the mapping from fields to tool options, and known gaps.
3. **Enable it** in [config/tools.yaml](../config/tools.yaml).
4. **Run `mtt tools verify <tool_id>`.** This runs the smoke matrix against a
   local relay and checks every result with the probe subscriber
   ([Verification](#verification)).
5. **Open a PR.**

`tool_id` matches `[a-z0-9_]+`. It becomes a namespace field
(`openmoq/<tool_id>/…`), so it must render verbatim in MoQT names.

## Manifest

`adapters/<tool_id>/manifest.yaml`:

```yaml
contract_version: 3
id: aiomoqt
name: aiomoqt pub_media
repository: https://github.com/gmarzot/aiomoqt
version: 0.12.0                    # tool version installed in the image
protocols: [mtt_00]                # version fields this tool can produce
sources: [mpegts, mp4]             # formats check mode may request
stop:
  signal: SIGINT                   # first signal sent on stop
  grace_s: 3                       # then SIGKILL
goaway: listed                     # none or listed (below)
capabilities:                      # coarse; used to grey out UI options
  catalog: [msf]
  init_data: [catalog]
  packaging: [loc, cmaf, locmaf]
  video_codec: [h264, h264cb, av1, none]
  audio_codec: [aac, none]
  audio_delivery_mode: [stream, dgram]  # dgram: audio in datagrams
  video_tracks: ["1"]              # 1, altN ladders, viewN views
  content: [clock, bars, noise, clip]
  transport: [moqt, webtransport]
  datagram_transport: [moqt]
  draft: [14, 16, 18, 20, 22]
  mode: [namespace, publish]
  max_endpoints: 8                 # >1 = one process publishes to several relays
```

- **Capability keys** are draft field names, plus `audio_delivery_mode`
  (`stream` or `dgram`) for field 11. A key the manifest omits means the tool
  can do any value of that field.
- **Combination rules** (for example, "datagram audio only with LOC") belong
  in the adapter's check mode, not in the manifest.
- **`protocols`** lists the version fields the tool can produce. A tool that
  serves moq-test lists `moq-test-00`.
- **`sources`** lists the formats ([Source media](#source-media)) that check
  mode may ask for. `[]` means the tool encodes for itself.
- **`goaway`** (required) says where the tool goes when a relay sends GOAWAY
  or REDIRECT ([Connection](#what-the-tool-must-publish)): `none`, it never
  dials an address the relay names; `listed`, only a host in `goaway.hosts`.
  A tool that would follow other addresses can't be registered; leave out the
  drafts on which it does.

## Launch

The service writes `request.json` to the job directory. It then runs
`adapters/<tool_id>/run`:

- in a new process group;
- as an unprivileged user;
- with the job directory as the working directory;
- with stdin set to `/dev/null`.

The environment is reset to only these variables:

| Variable | Value |
|----------|-------|
| `MTT_CONTRACT_VERSION` | `3` |
| `MTT_MODE` | `check` or `run` |
| `MTT_REQUEST_FILE` | absolute path of `request.json` |
| `MTT_JOB_DIR` | writable job directory; logs and scratch files go here |
| `PATH`, `HOME`, `LANG` | sanitized |

No secrets are ever passed to a tool.

### request.json

```json
{
  "contract_version": 3,
  "job_id": "j_7f3a9c",
  "protocol": "mtt_00",
  "namespace": ["openmoq", "aiomoqt", "mtt_00",
                "clock", "loc", "h264", "720", "30", "aac", "2"],
  "namespace_safe": "openmoq-aiomoqt-mtt_00-clock-loc-h264-720-30-aac-2",
  "tracks": ["catalog", "video", "audio"],
  "video": [{"track": "video", "width": 1280, "height": 720, "kbps": 2500, "label": null}],
  "fields": {
    "content": "clock", "catalog": "msf", "packaging": "loc",
    "video_codec": "h264", "video_height": 720, "video_width": 1280,
    "frame_rate": "30", "video_kbps": 2500,
    "audio_codec": "aac", "audio_channels": 2, "audio_kbps": 128,
    "init_data": "catalog", "group_ms": 2000,
    "audio_delivery": 1, "audio_frames_per_group": 1,
    "duration_s": 0, "video_tracks": "1"
  },
  "endpoints": [
    {"url": "moqt://moqx-main.ci.openmoq.org:4433", "transport": "moqt", "draft": 18}
  ],
  "mode": "namespace",
  "ttl_s": 1800,
  "source": {"format": "mpegts", "path": "/work/j_7f3a9c/source.ts", "fifo": true, "loop": false,
             "start_us": 1793623206000000},
  "clip": null,
  "tls": {"verify": true, "ca_file": null},
  "goaway": {"hosts": ["relay-a.example.net", "relay-b.example.net"]}
}
```

- **`namespace`** holds the exact tuple to publish, as UTF-8 strings.
  `namespace_safe` is its MoQT §8.8 rendering, for log and file names.
- **`fields`** are the decoded characteristic fields. Fields that don't apply
  are `null`. `frame_rate` stays a string, so that `29_97` is unambiguous.
  `mux_kbps` and `ts_packets` apply to packaging `msfts` only
  ([MSFTS tracks](#msfts-tracks)).
- **`video`** lists the video tracks in Track Name order: size, target
  bitrate and catalog label. A ladder's labels are `720p` and so on, views'
  `view 1` and so on; one video track has label `null`. It is empty without
  video.
- **`endpoints`** has one entry unless the manifest's `max_endpoints` is
  more than 1.
- **`clip`** is set when `content` is `clip`:
  `{"id": "bbb", "path": "/cache/clips/bbb.mp4", "attribution": "…"}`. The
  id is tuple field 1 of the namespace. A
  tool that encodes for itself reads the clip from `path` and shows
  `attribution` in the picture, as the shared recipes do.
- **`source`** is the media the service prepared, in the format check mode
  asked for ([Source media](#source-media)). It is `null` when check mode
  asked for none. In check mode itself, `source` is always `null`. A live
  source with video has `start_us`: the capture time of its first frame, in
  µs since the Unix epoch, on a video group boundary. An `mp4` source has
  `paths`, one file per video track in Track Name order; the first is `path`.
- **`goaway.hosts`** are the hosts a GOAWAY or REDIRECT may move the job to:
  those of the relays its token grants. Lowercase DNS names or IP addresses;
  empty means none.

## What the tool must publish

These rules hold for every tool. They restate the draft operationally.

**Connection**
- Connect to every entry in `endpoints`, using exactly the given transport
  and MoQT draft. Never fall back to another draft or transport.
- Verify TLS unless `tls.verify` is false. Use `tls.ca_file` when it is set.
- Dial a GOAWAY New Session URI or a REDIRECT Connect URI only if its host
  is in `goaway.hosts` and the job does not already publish to it. Connect
  there before leaving the old session, and close the old one once the new
  relay has answered every track.
- A move fails when nothing usable is left: no answer, SETUP or the
  namespace refused, every track refused, a GOAWAY from the new relay, or
  the new session lost within 30 s. Then go back to the relay the job moved
  from. After a move succeeds, the new relay replaces the old one: a later
  loss redials it.
- Decline any other address politely: start no new requests on that
  session, close it with NO_ERROR once its subscriptions end or shortly
  before the GOAWAY's timeout, then redial the relay it was on, 1, 2, 4 …
  30 s apart. A GOAWAY that names no address is a redial of the same relay.
  A redial that gets a GOAWAY at setup counts as failed; only a session that
  lasts 30 s resets the backoff.
- Never follow a REDIRECT that changes the Track Namespace or track name.

**Namespace and tracks**
- Publish exactly `namespace`, byte for byte. Never add, drop or rewrite a
  field.
- Publish exactly the track names in `tracks` (`catalog`, `video`, `audio`),
  and no others.

**Mode**

| `mode` | Messages |
|--------|----------|
| `namespace` | PUBLISH_NAMESPACE for `namespace`, then serve SUBSCRIBE and FETCH for its tracks |
| `publish` | PUBLISH_NAMESPACE for `namespace`, then PUBLISH for each track, `catalog` first; also serve SUBSCRIBE and FETCH |

- PUBLISH carries FORWARD 1, or omits it (the default is 1). After that,
  follow the relay's REQUEST_UPDATE: stop sending while paused, resume
  when told.

**Catalog** (when `catalog` is `msf`)
- Publish the catalog before any media Object.
- The catalog lists exactly the published media tracks, with codec strings
  and parameters that match `fields`. With `cmaf` or `locmaf` packaging it
  uses the CMSF extensions.
- Every track is live (`isLive` true) with `targetLatency` 250.
- With several video tracks, each has its `label` from `video`; a ladder's
  tracks share one `altGroup`, and each view has its own.
- Carry decoder initialization data only where `init_data` says:
  - `catalog`: inline in the catalog's initialization data list;
  - `track`: in the VIDEO_CONFIG or AUDIO_CONFIG Track Property;
  - `object`: in the VIDEO_CONFIG or AUDIO_CONFIG Object Property on the
    first Object of each Group.
- The tool may republish the catalog as a new Group, unchanged or updated.

**Objects and Groups**
- Video:
  - One Object per frame. With `cmaf`, an Object is one CMAF chunk holding
    one frame.
  - One Group per key-frame interval, starting with the key frame. A Group
    is a whole number of frames.
- Audio: one Object per codec frame, and `audio_frames_per_group` Objects
  per Group.
- Each Group goes on one stream, as Subgroup 0, except with audio delivery
  `dgram`: then every audio Object is its own Group, sent as a datagram. If
  an Object doesn't fit, the tool exits with 64 rather than falling back to a
  stream.
- `fields` holds every tuple field, with omitted ones filled in, plus the
  values the draft derives: `video_width`, `video_kbps`, `audio_kbps` and
  `audio_frames_per_group`. `namespace` is always the shortest form, and is
  the name to publish.

**Timing** (draft §Timing)
- Capture time is the scheduled wall-clock time of each frame: the start
  time of the track plus the frame's position on the frame (or audio frame)
  cadence. It is not the time the tool happens to read or send the frame.
- Every media track carries the TIMESCALE and TIMESTAMP_MAPPING Track
  Properties (draft-frindell-moq-timestamp), without CLOCK_ID:
  - video: timescale 1000 × fps (24000, 30000 or 60000 for `23_976`,
    `29_97` and `59_94`), Object Multiplier 1000 (1001 for those rates);
  - audio: timescale 48000, Object Multiplier = samples per frame (1024 for
    AAC, 960 for Opus);
  - Group Multiplier = Objects per Group × Object Multiplier; Base Group and
    Base Timestamp 0, so a Group ID is the capture time in timescale ticks
    since the Unix epoch ÷ Group Multiplier. A track starts on a group
    boundary: `source.start_us` for a live source.
- An Object whose capture time differs from its mapped timestamp carries
  OBJECT_TIMESTAMP with the correction. On schedule, no per-Object timing
  is sent.
- `loc`: the LOC Timestamp property (0x10) is the capture time in µs since
  the Unix epoch. Never send the LOC Timescale property (0x08).
- `cmaf`, `locmaf`: the first Object of each Group contains a `prft` box
  with the capture time.

**Media**
- Publish the source media as given: package it, don't transcode it. The
  source already matches `fields`.
- A tool that asks for no source encodes for itself, and is then
  responsible for matching `fields`.

**Duration**
- When `duration_s` is greater than 0, end each track after that many seconds
  using the MoQT end-of-track signaling, then exit 0.
- Exit at `ttl_s` regardless. The service also enforces the TTL with signals.

**Fan-out**
- With several endpoints, publish the same media to each: the same Objects
  with the same Group and Object IDs, so a subscriber can merge copies or
  fail over between relays and FETCH by ID. One slow or lost relay must not
  stall or renumber the others, and a reconnection goes on with the same
  numbering.
- If one relay is lost, carry on with the rest and report it. Exit 69 only
  when none remain.

### MSFTS tracks

Packaging `msfts` is an MPEG-TS stream carried unmodified
(draft-gregoire-moq-msfts, `mpeg2tsMode` `unmodified-program`). The rules
above for video and audio Objects, Timing and init data give way to these:

- One media track holds every TS packet of the source, null packets included;
  `tracks` lists the catalog, that track and its media timeline track
  (`catalog`, `program-1`, `program-1.timeline` with moq2ts).
- An Object is `ts_packets` whole 188-byte packets; a Group starts at a
  random access point, so it is one GOP (`group_ms`): closed with MPEG-2,
  open (CRA) with H.265.
- The catalog's root `initDataList` carries the PAT and the PMT.
- `mux_kbps` is the TS rate, `video_kbps` the video rate within it.
- Audio `s302m_aac_ac3` is three audio components: s302m, AAC and AC-3
  (`audio_kbps` is their sum, `audio_channels` is null).

## Source media

The service renders source media with ffmpeg, using only validated field
values. Every source format guarantees:

- codec, resolution, frame rate, bitrate target and channels exactly as in
  `fields`, with audio at 48 kHz;
- a key frame exactly at each group boundary, no B-frames, and in-band
  parameter sets on every key frame;
- content as specified by the draft's `content` field; for `clip`, the
  clip's mezzanine with its credit line in the picture.

| `format` | Delivery | Notes |
|----------|----------|-------|
| `mpegts` | FIFO, live | H.264/H.265 with AUDs, AAC in ADTS, or Opus. Several video tracks are one video stream each, in Track Name order, before the audio. With packaging `msfts`: one program null-padded to a constant `mux_kbps`, PCR every 20 ms, played out at the rate of its PCR without pauses of 50 ms or more (TSDuck `regulate`). MPEG-2 video and MP2 audio come with PAT and PMT every 100 ms. H.265 video has the PIDs of a contribution feed (PMT 0x65, video 0x64, audio from 0xC8), PSI every 480 ms, a CAT, and an SCTE-35 component (0x1F7) declared without packets. |
| `annexb` | two FIFOs, live: `video_path` (Annex B) and `audio_path` (ADTS AAC or Ogg Opus) | For tools that take elementary streams. A path is `null` when the namespace has no video or no audio. |
| `fmp4` | FIFO, live | An init segment, then one moof+mdat per frame (CMAF chunks) |
| `flv` | FIFO, live | H.264 + AAC only |
| `mp4` | file, `loop: true` | Non-fragmented and not interleaved. Its length is a whole number of video groups and of audio frames, so the tool can loop it seamlessly. Cached and shared between jobs. Several video tracks are one file each (`paths`), all the same length; the first also carries the audio. |

For a live source, the service starts ffmpeg writing to the FIFO before
starting the adapter. The FIFO only produces data while the tool reads it.
`start_us` is at least 5 s ahead, for the tool's start-up and relay setup;
the `clock` content shows that capture time, not the time it was rendered.

## Check mode

The service runs `MTT_MODE=check` before every job. The adapter must not
connect to anything or start the tool. It exits 0 or 64 and prints one JSON
object on stdout.

To accept:

```json
{"accept": true, "source": "mpegts", "argv": ["python", "-u", "-m", "aiomoqt.tools.pub_media", "…"], "notes": []}
```

`source` names the format the service must prepare. It is one of the
manifest's `sources`, or `null` for none.

To refuse:

```json
{"accept": false, "reasons": [{"field": "audio_codec", "message": "opus is not supported with loc packaging"}]}
```

`argv` is shown in the dashboard as the planned command. The API passes
`reasons` through to the client.

## Run mode

- **Status.** A stdout line starting with `@mtt ` followed by JSON is a
  status report. Every other line on stdout or stderr is log output, which
  the service keeps in a ring buffer and in `$MTT_JOB_DIR/log`.
  ```
  @mtt {"event":"ready","endpoints":[{"url":"moqt://…","draft":18,"state":"up"}]}
  @mtt {"event":"stats","t":12.0,"tracks":{"video":{"objects":360,"groups":6,"kbps":2480,"dropped":0},"audio":{"objects":562,"groups":562,"kbps":128,"dropped":0}},"subscribers":1}
  @mtt {"event":"endpoint_lost","url":"moqt://…","reason":"…"}
  @mtt {"event":"endpoint_up","url":"moqt://…","draft":18}
  @mtt {"event":"goaway","url":"moqt://…","to":"moqt://relay-c.example.net:4433","action":"declined","reason":"host not allowed","timeout_ms":30000}
  @mtt {"event":"done","reason":"duration"}
  ```
  - The job is `running` from the `ready` event, and `reconnecting` from the
    `endpoint_lost` of its last endpoint up until the next `endpoint_up`.
  - Send `stats` every 1–5 s.
  - `goaway` reports each GOAWAY: `url` is the session it came on, `to` its
    address (scheme, host and port only, null when it names none), and
    `action` one of `followed` (with `refused`, tracks the new relay
    refused), `declined` (with `reason`), `came_back` (with `reason`; `url`
    and `to` repeat the failed move, and the job goes back to `url`) or
    `redial` (no address).
  - With several endpoints, `tracks` counts all relays together, and
    `stats` may add `endpoints`: each relay's counters by URL, for example
    `"endpoints":{"moqt://…":{"objects":360,"dropped":0}}`. The service shows
    them per relay in the job.
  - An adapter whose tool can't produce these lines translates the tool's
    own output.
- **Stop.** The service sends the manifest's `stop.signal` to the process
  group, then SIGKILL after `stop.grace_s`. It does the same on TTL expiry.
- **Exit codes:**

  | Code | Meaning |
  |------|---------|
  | 0 | ended normally (duration, TTL or stop signal) |
  | 64 | request refused |
  | 69 | no endpoint reachable, or all endpoints lost |
  | 70 | internal error |

  Any other code is a failure.

## Verification

`mtt tools verify <tool_id>`:

- runs every manifest capability value at least once, combined with the
  others at their most common values;
- runs each check for 20 s against a local relay;
- has the probe subscriber check every run against the draft's
  *Subscriber Checks*.

A tool is listed in the dashboard only for combinations it has passed.

## Versioning

`contract_version` increments on any change an existing adapter would
notice. The service runs adapters of the versions it supports and reports
the rest as disabled.
