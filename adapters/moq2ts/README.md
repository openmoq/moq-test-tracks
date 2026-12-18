# moq2ts adapter

Drives `moq2ts-cli` from [openmoq/moq2ts](https://github.com/openmoq/moq2ts),
which publishes an MPEG-TS stream as one MSFTS track
(draft-gregoire-moq-msfts) with unmodified carriage. It packages and
publishes but does not encode: the service supplies a paced, null-padded CBR
TS (packaging `msfts`).

## Mapping

| Request | moq2ts-cli |
|---------|------------|
| `endpoints[].url` | `--endpoint`, once per relay (up to 4): every relay gets the same Objects, each over its own connection and queue |
| `endpoints[].draft` | `--draft N`, one for all relays; mixed drafts are refused |
| `tls.verify: false` | `--insecure` |
| `namespace` | `--namespace`, joined with `/` |
| packaging `msfts` | `--transparent`: every source packet, nulls included, on track `program-1`, with PAT and PMT in the catalog's `initDataList`, and the timeline track `program-1.timeline` |
| `ts_packets` | `--segment-bytes` = 188 × `ts_packets` |
| `mode` | `namespace` only: moq2ts-cli sends Objects once the relay forwards a SUBSCRIBE, and no PUBLISH |
| source `mpegts` | the adapter copies the FIFO to `--video /dev/stdin` |

Status: moq2ts-cli prints `[ready] namespace accepted` once the relay accepts
the namespace, a `[stats]` line about once a second and a `[final]` line at
exit. The adapter reports `ready` on the `[ready]` line, and every 2 s a
`stats` event for `program-1` from the `[stats]` sent counters (`sent_objects`,
`sent_bytes`), plus the input rate (`input_kbps`). Other output goes to the
job log.

With several relays, moq2ts-cli prints `[ready] path=N namespace accepted` once
per relay and a `[stats] path=N …` line per relay after the totals. The adapter
reports `ready` for the first relay and `endpoint_up` for each later one, and
adds `endpoints` to `stats`: each relay's `objects` and `dropped` (Objects sent
and dropped) and `queued_bytes`, by URL. Its reconnect lines don't name the
relay, so reconnects aren't counted per relay.

GOAWAY: on drafts 22 and later moqxr follows any New Session URI, so the
manifest leaves out draft 22 (`goaway: none`). On earlier drafts moq2ts-cli
treats a GOAWAY as a relay loss and redials its endpoint.

Relay loss: moq2ts-cli reconnects in-process (after 2 s, then 2 s longer per
failed attempt, up to 60 s) and resumes at the next Group. It exits 1 when 10
attempts fail before any connection has worked; the adapter exits 69 for it,
so the runner restarts the run with backoff. 2 (invalid arguments) becomes 70.

## Gaps

| Gap | Ask for moq2ts |
|-----|----------------|
| reconnects within moq2ts-cli are not reported, so the job stays `running` while it reconnects | a line per connection state on stdout |
| on draft 22 and later a GOAWAY's New Session URI is followed to any host | a host list for GOAWAY and REDIRECT addresses |
| the release AppImage targets Ubuntu 24.04 and leaves out fontconfig, harfbuzz, ALSA, GL and others | a build for older glibc, or a CLI-only bundle |
