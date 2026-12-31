# aiomoqt adapter

Drives `python -u -m aiomoqt.tools.pub_media`. pub_media packages and
publishes but does not encode, so the service supplies the source media.

## Mapping

| Request | pub_media |
|---------|-----------|
| `endpoints[].url` | positional URLs (one process fans out) |
| `endpoints[].draft` | `--draft N` |
| `tls.verify: false` | `-k` |
| `namespace` | `-N` joined with `/` (fields contain no `/`) |
| `mode` | `namespace`: `--pub-ns` · `publish`: `--pub-both` |
| FORWARD | `--forward 1` (pub_media defaults to 0) |
| `duration_s` | `-t duration_s`; 0 runs until the service stops it at `ttl_s` |
| Timing (draft §Timing) | `--timestamp-mapping` |
| packaging `loc`, video `h264` / `h264cb` | source `mpegts` → `--ts <fifo> --ts-cadence fps=N[/D],gop=M --start-at <source start_us>` |
| other `loc` video; `cmaf`, `locmaf`; content `clip` | source `mp4` → `--mp4 <file> --loop --packaging loc\|cmaf\|locmaf` |
| packaging `msfts` | source `mpegts` (the paced TS the moq2ts tool also reads) → `--ts <fifo> --msfts --msfts-packets <ts_packets> --catalog-interval 0 --target-latency 250`: every TS packet on track `program-1` with its timeline `program-1.timeline`, the same Objects and numbering to each relay; `--fetch-history` two groups at the mux rate. Video `mpeg2` and audio `mp2`, `s302m_aac_ac3` are msfts only |
| video tracks `altN`, `viewN` | `--video-alt one` (ladder) or `each` (views); per track, in order: `--video-label`, `--catalog-bitrate`, and with `mp4` a `--mp4 <file>` |
| audio delivery `N` | `--audio-frames-per-group N` |
| audio delivery `dgram` | `--audio-frames-per-group 1 -D` (LOC only) |
| audio codec `none` | `--no-audio` |
| catalog `none` | `--no-catalog` |
| catalog `msf` | `--target-latency 250 --catalog-bitrate <video bps> --catalog-audio-bitrate <audio bps>` |
| init data, `loc` | `--init-data catalog\|track\|object` |
| relay lost mid-run, or a GOAWAY | `--reconnect` |
| `goaway.hosts` | `--goaway-follow h1,h2,…`, or `none` when empty: a GOAWAY to another host is declined and the relay redialed with backoff; pub_media's `goaway` events pass through |
| FETCH (draft §Publisher Behavior) | `--fetch-history <bytes>`: two groups of the larger track at its bitrate, at least 64 KiB; a paused track keeps its open group |

Status: pub_media writes `@mtt` events itself (`--stats-json`); the adapter
passes them through and sends the rest of its output to the job log. With
several relays it adds `endpoints` to each `stats` event: per relay URL, the
`objects` and `bytes` sent, summed over the tracks' per-relay `sent` and
`sent_bytes` lists.

## Gaps

Refused in check mode, not yet conformant, or limiting the service, until
aiomoqt supports them:

| Gap | Ask for aiomoqt |
|-----|-----------------|
| catalog `none`: decoder config rides VIDEO_CONFIG / AUDIO_CONFIG on each group's first object | parameter sets in the media with `--no-catalog` |
| `av1` via `--ts` | AV1 in the TS source |
| `request.json` | optional native contract support (no adapter needed) |
| on-demand prefix serving | `--serve-prefix` (draft §Publisher Behavior, on demand) |
| on a GOAWAY to the same address the old session stays open until the redial succeeds, so the relay drains for its full timeout | close the old session on a same-address GOAWAY |
| datagram audio with `cmaf` packaging | `-D` with CMAF |
