# Copyright (c) OpenMOQ contributors.
# This source code is licensed under the Apache 2.0 license found in the
# LICENSE file in the root directory of this source tree.

# Job supervision against a fake adapter, the source stage, and config loading.

import asyncio
import dataclasses
import json
import shutil
import signal
import sys
import textwrap
import time
from pathlib import Path

import pytest

from moq_test_tracks import config
from moq_test_tracks.config import Relay, Tool, job_errors
from moq_test_tracks.content import recipes
from moq_test_tracks.runner.request import build
from moq_test_tracks.runner.supervisor import EXIT_OK, START_LEAD_S, Job, mp4_complete, start_us
from moq_test_tracks.spec import decode, from_slash

ROOT = Path(__file__).resolve().parents[1]
NS = "openmoq/fake/mtt_00/clock/loc/h264/180/30/aac/2/msf/catalog/1000"
RELAY = Relay("local", "local", {"moqt": "moqt://127.0.0.1:4433"}, (18,), 18)
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

# Behaviour is chosen by the content field: bars refuses, noise ignores SIGINT,
# and a source path is read when one is given.
FAKE_ADAPTER = textwrap.dedent(
    f"""\
    #!{sys.executable}
    import json, os, signal, sys, time
    req = json.load(open(os.environ["MTT_REQUEST_FILE"]))
    content = req["fields"]["content"]
    if os.environ["MTT_MODE"] == "check":
        if content == "bars":
            print(json.dumps({{"accept": False, "reasons": [{{"field": "content", "message": "no"}}]}}))
            sys.exit(64)
        print(json.dumps({{"accept": True, "source": req.get("test_source"), "argv": ["fake"]}}))
        sys.exit(0)
    open(os.path.join(os.environ["MTT_JOB_DIR"], "env.json"), "w").write(json.dumps(sorted(os.environ)))
    src = req["source"]
    if src and src["fifo"]:
        with open(src["path"], "rb") as fh:
            got = len(fh.read(188 * 100))
        print("read", got, file=sys.stderr)
    fail_next = os.path.join(os.path.dirname(os.environ["MTT_JOB_DIR"]), "fail-next")
    if os.path.exists(fail_next):
        left = int(open(fail_next).read() or 0)
        if left > 0:
            open(fail_next, "w").write(str(left - 1))
            print("@mtt " + json.dumps({{"event": "ready"}}), flush=True)
            sys.exit(69)
    stop = []
    signal.signal(signal.SIGINT, signal.SIG_IGN if content == "noise" else (lambda *_: stop.append(1)))
    print("@mtt " + json.dumps({{"event": "ready"}}), flush=True)
    print("plain log line", flush=True)
    t, n = 0.0, 0
    while not stop:
        video = {{"objects": n, "kbps": 200, "dropped": 1, "forwarding": 1}}
        stats = {{"event": "stats", "t": t, "tracks": {{"video": video}}}}
        if len(req["endpoints"]) > 1:
            per = {{"objects": n, "bytes": 1316 * n, "dropped": 2, "queued_bytes": 1316}}
            stats["endpoints"] = {{e["url"]: per for e in req["endpoints"]}}
        print("@mtt " + json.dumps(stats), flush=True)
        time.sleep(0.05)
        t, n = t + 0.05, n + 1
    print("@mtt " + json.dumps({{"event": "done", "reason": "signal"}}), flush=True)
    """
)


@pytest.fixture
def fake_tool(tmp_path):
    adapter = tmp_path / "fake" / "run"
    adapter.parent.mkdir()
    adapter.write_text(FAKE_ADAPTER)
    adapter.chmod(0o755)
    return Tool(
        "fake", "fake", "0", ("mtt_00",), ("mpegts", "mp4"),
        signal.SIGINT, 0.5, {}, adapter, 1,
    )  # fmt: skip


def _job(tool, tmp_path, ttl=30, source=None, **changes):
    namespace = from_slash(NS)
    spec = dataclasses.replace(decode(namespace).spec, **changes)
    req = build(
        "j_test", namespace, spec, RELAY, transport="moqt", draft=18, mode="publish", ttl_s=ttl
    )
    req["test_source"] = source  # the fake adapter echoes this as its requested source
    return Job(tool, req, spec, tmp_path / "jobs", tmp_path / "cache")


def _collect(job, stop_after=None):
    events, logs = [], []

    async def go():
        check = await job.check()
        assert check.accept

        def on_event(e):
            events.append(e)
            if stop_after and e["event"] == "stats" and e["t"] >= stop_after:
                job.stop()

        rc = await job.run(check, on_event, logs.append)
        return rc

    return asyncio.run(go()), events, logs


def _run_after(job, request):
    """Run the job after a stop or kill request that came before the tool started."""

    async def go():
        check = await job.check()
        request(job)
        t0 = time.monotonic()
        rc = await job.run(check, lambda e: None, lambda line: None)
        return rc, time.monotonic() - t0

    return asyncio.run(go())


def test_stop_before_start_is_honoured(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, ttl=30)
    rc, took = _run_after(job, lambda j: j.stop())
    assert rc == EXIT_OK and job.state == "ended" and took < 5


def test_kill_before_start_is_honoured(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, ttl=30, content="noise")  # ignores SIGINT
    rc, took = _run_after(job, lambda j: j.kill())
    assert job.state == "killed" and took < 5


def test_endpoint_events_drive_state(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path)
    job.state = "starting"
    states = []
    for event in (
        {"event": "ready", "endpoints": [
            {"url": "a", "state": "up"}, {"url": "b", "state": "up"}, {"url": "c", "state": "down"},
        ]},
        {"event": "endpoint_lost", "url": "a"},
        {"event": "endpoint_lost", "url": "b"},
        {"event": "endpoint_up", "url": "b"},
    ):  # fmt: skip
        job._track(event)
        states.append(job.state)
    assert states == ["running", "running", "reconnecting", "running"]
    job._track({"event": "ready"})  # no endpoint list: the request's endpoints are up
    job._track({"event": "endpoint_lost", "url": "moqt://127.0.0.1:4433"})
    assert job.state == "reconnecting"
    job.state = "stopping"
    job._track({"event": "endpoint_up", "url": "moqt://127.0.0.1:4433"})
    assert job.state == "stopping"


def test_should_restart(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path)
    assert job.should_restart(69)
    assert not job.should_restart(70) and not job.should_restart(0) and not job.should_restart(1)
    job.stop()
    assert not job.should_restart(69)


def test_check_refuses(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, content="bars")
    result = asyncio.run(job.check())
    assert not result.accept
    assert result.reasons == [{"field": "content", "message": "no"}]


def test_run_events_and_stop(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path)
    rc, events, logs = _collect(job, stop_after=0.2)
    assert rc == EXIT_OK and job.state == "ended"
    kinds = [e["event"] for e in events]
    assert kinds[0] == "ready" and "stats" in kinds and kinds[-1] == "done"
    assert "plain log line" in logs
    assert "plain log line" in (job.dir / "log").read_text()
    request = json.loads(job.request_file.read_text())
    assert request["contract_version"] == 2 and request["mode"] == "publish"


def test_log_file_is_current_while_running(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path)
    seen = []

    async def go():
        check = await job.check()

        def on_event(e):
            if e["event"] == "stats" and not seen:
                seen.append("plain log line" in (job.dir / "log").read_text())
                job.stop()

        return await job.run(check, on_event, lambda line: None)

    assert asyncio.run(go()) == EXIT_OK
    assert seen == [True]


def test_extend_moves_the_ttl(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, ttl=1)

    async def go():
        check = await job.check()
        extended = []

        def on_event(e):
            if e["event"] == "stats" and not extended:
                extended.append(1)
                job.extend(1.6)

        t0 = time.monotonic()
        rc = await job.run(check, on_event, lambda line: None)
        return rc, time.monotonic() - t0

    rc, took = asyncio.run(go())
    assert rc == EXIT_OK and job.state == "expired" and 1.5 < took < 3


def test_ttl_expires(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, ttl=1)
    rc, events, _ = _collect(job)
    assert rc == EXIT_OK and job.state == "expired"
    assert events[-1]["event"] == "done"


def test_kill_after_grace(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, content="noise")
    rc, _, _ = _collect(job, stop_after=0.1)
    assert rc == 128 + signal.SIGKILL and job.state == "killed"


def test_environment_is_reset(fake_tool, tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "x")
    job = _job(fake_tool, tmp_path)
    _collect(job, stop_after=0.05)
    keys = set(json.loads((job.dir / "env.json").read_text()))
    keys -= {"LC_CTYPE", "PWD", "SHLVL", "_"}  # set by the interpreter or shell
    assert keys == {
        "MTT_CONTRACT_VERSION",
        "MTT_MODE",
        "MTT_REQUEST_FILE",
        "MTT_JOB_DIR",
        "PATH",
        "HOME",
        "LANG",
    }


@needs_ffmpeg
def test_live_source_fifo(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, source="mpegts")
    before = time.time_ns() // 1000
    _, _, logs = _collect(job, stop_after=0.2)
    src = job.request["source"]
    assert src["fifo"] is True
    assert src["start_us"] % 1_000_000 == 0  # 1 s groups
    assert before + START_LEAD_S * 10**6 <= src["start_us"] <= before + (START_LEAD_S + 2) * 10**6
    assert any(line.startswith("read ") and line != "read 0" for line in logs)


TS_CHANGES = dict(
    packaging="msfts", video_codec="mpeg2", video_height=720, frame_rate="25", audio_codec="mp2",
    audio_delivery=None, video_tracks=None, mux_kbps=8000, ts_packets=7,
)  # fmt: skip


def test_msfts_source_is_encoder_then_pacer(fake_tool, tmp_path, monkeypatch):
    """ffmpeg writes a second FIFO, which tsp plays out to the tool's; each is its own group."""
    encoder = "import sys; open(sys.argv[1], 'wb').write(b'\\x47' * 188 * 200)"
    pacer = (
        "import os, shutil, sys; open(sys.argv[3], 'w').write(os.environ['TSDUCK_NO_VERSION_CHECK']);"
        " shutil.copyfileobj(open(sys.argv[1], 'rb'), open(sys.argv[2], 'wb'))"
    )
    env = tmp_path / "pacer-env"
    monkeypatch.setattr(
        recipes,
        "source_command",
        lambda spec, fmt, out, clip=None, start_us=None: [sys.executable, "-c", encoder, str(out)],
    )
    monkeypatch.setattr(
        recipes,
        "pacer_command",
        lambda src, out, spec=None: [sys.executable, "-c", pacer, str(src), str(out), str(env)],
    )
    job = _job(fake_tool, tmp_path, source="mpegts", **TS_CHANGES)
    _, _, logs = _collect(job, stop_after=0.2)
    assert "read 18800" in logs
    assert env.read_text() == "1"
    assert job.request["source"]["path"] == str(job.dir / "source.ts")
    assert len((job.dir / "pgids").read_text().split()) == 3  # encoder, pacer, adapter
    assert job._source.returncode is not None and not job._feeders


@needs_ffmpeg
@pytest.mark.skipif(shutil.which("tsp") is None, reason="needs TSDuck")
def test_msfts_live_source(fake_tool, tmp_path):
    job = _job(fake_tool, tmp_path, source="mpegts", **TS_CHANGES)
    _, _, logs = _collect(job, stop_after=0.5)
    assert "read 18800" in logs


@pytest.mark.parametrize(
    "group_ms, now_us, start",
    [
        (2000, 1_000_000_000_000, 1_000_006_000_000),  # boundary + lead: the next one
        (2000, 999_998_999_999, 1_000_004_000_000),
        (2002, 1_000_000_000_000, 1_000_005_006_000),  # 29.97 groups: multiples of 2.002 s
        (1000, 1_000_000_000_000, 1_000_005_000_000),
    ],
)
def test_start_us_is_a_group_boundary_past_the_lead(group_ms, now_us, start):
    assert start_us(group_ms, now_us) == start
    assert start % (group_ms * 1000) == 0 and start - now_us >= START_LEAD_S * 10**6


@needs_ffmpeg
def test_mp4_loop_is_cached(fake_tool, tmp_path, monkeypatch):
    monkeypatch.setattr(recipes, "LOOP_TARGET_S", 2)
    job = _job(fake_tool, tmp_path, source="mp4")
    _collect(job, stop_after=0.05)
    path = Path(job.request["source"]["path"])
    assert path.exists() and path.parent == tmp_path / "cache"
    mtime = path.stat().st_mtime
    again = _job(fake_tool, tmp_path, source="mp4")
    _collect(again, stop_after=0.05)
    assert again.request["source"]["path"] == str(path) and path.stat().st_mtime == mtime


def _box(kind, payload=b""):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


@pytest.mark.parametrize(
    "data, complete",
    [
        (_box(b"ftyp", b"isom") + _box(b"moov") + _box(b"mdat", b"x"), True),
        (_box(b"ftyp") + (1).to_bytes(4, "big") + b"moov" + (16).to_bytes(8, "big"), True),
        (_box(b"ftyp") + (0).to_bytes(4, "big") + b"moov" + b"rest", True),
        (_box(b"ftyp") + _box(b"mdat", b"x"), False),  # no moov
        ((_box(b"ftyp") + _box(b"moov") + _box(b"mdat", b"xyz"))[:-1], False),  # truncated
        (b"\x00\x00\x00\x04moov", False),
        (b"", False),
    ],
)
def test_mp4_complete(tmp_path, data, complete):
    path = tmp_path / "a.mp4"
    path.write_bytes(data)
    assert mp4_complete(path) is complete


@pytest.fixture
def fake_render(tmp_path, monkeypatch):
    """Replaces the mp4 recipe with a slow script that writes a minimal mp4 and counts runs."""
    counter = tmp_path / "renders"
    script = (
        "import sys, time; time.sleep(0.2); open(sys.argv[2], 'a').write('r\\n'); "
        "b = lambda t, p=b'': (8 + len(p)).to_bytes(4, 'big') + t + p; "
        "open(sys.argv[1], 'wb').write(b(b'ftyp', b'isom') + b(b'moov') + b(b'mdat', b'x'))"
    )
    monkeypatch.setattr(
        recipes,
        "source_command",
        lambda spec, fmt, out, clip=None, track=None: [
            sys.executable,
            "-c",
            script,
            str(out),
            str(counter),
            str(track and track.track),
        ],
    )
    return counter


def test_concurrent_jobs_share_one_render(fake_tool, tmp_path, fake_render):
    jobs = [_job(fake_tool, tmp_path) for _ in range(3)]

    async def prepare():
        await asyncio.gather(*(j._prepare_source("mp4") for j in jobs))

    asyncio.run(prepare())
    assert fake_render.read_text() == "r\n"
    paths = {j.request["source"]["path"] for j in jobs}
    assert len(paths) == 1 and mp4_complete(Path(paths.pop()))
    assert not list((tmp_path / "cache").glob("*.part.mp4"))


def test_corrupt_cache_is_rendered_again(fake_tool, tmp_path, fake_render):
    job = _job(fake_tool, tmp_path)
    asyncio.run(job._prepare_source("mp4"))
    path = Path(job.request["source"]["path"])
    path.write_bytes(b"\x00\x00\x01\x00moov")
    asyncio.run(_job(fake_tool, tmp_path)._prepare_source("mp4"))
    assert fake_render.read_text() == "r\nr\n" and mp4_complete(path)


def test_config_loads_repo():
    cfg = config.load(ROOT)
    assert cfg.default_relay in cfg.relays
    tool = cfg.tools["aiomoqt"]
    assert tool.adapter == ROOT / "adapters" / "aiomoqt" / "run"
    assert tool.stop_signal == signal.SIGINT


def test_job_errors(fake_tool):
    spec = decode(from_slash(NS)).spec
    policy = config.Policy(("openmoq",), 1800, 3600, 720, 30, 4000)
    caps = dataclasses.replace(
        fake_tool, capabilities={"video_codec": ["av1"], "mode": ["namespace"], "draft": [16]}
    )
    errors = job_errors(
        caps, RELAY, dataclasses.replace(spec, video_height=1080),
        mode="publish", transport="webtransport", draft=16, ttl_s=7200, policy=policy,
    )  # fmt: skip
    text = " | ".join(errors)
    for expected in (
        "no webtransport endpoint",
        "does not speak draft 16",
        "does not support video_codec h264",
        "does not support mode publish",
        "height 1080 exceeds",
        "video bitrate 4500 exceeds",
        "ttl 7200",
    ):
        assert expected in text
    admin = " | ".join(
        job_errors(
            caps,
            RELAY,
            dataclasses.replace(spec, video_height=1080),
            mode="namespace",
            transport="moqt",
            draft=18,
            ttl_s=7200,
            policy=policy,
            unrestricted=True,
        )  # fmt: skip
    )
    assert "exceeds" not in admin and "ttl" not in admin


def test_set_renders_one_mp4_per_track(fake_tool, tmp_path, fake_render):
    job = _job(fake_tool, tmp_path, video_tracks="alt2", video_height=360)
    asyncio.run(job._prepare_source("mp4"))
    src = job.request["source"]
    assert len(src["paths"]) == 2 and src["paths"][0] == src["path"]
    assert len(set(src["paths"])) == 2 and fake_render.read_text() == "r\nr\n"
    single = _job(fake_tool, tmp_path)
    asyncio.run(single._prepare_source("mp4"))
    assert single.request["source"]["paths"] == [single.request["source"]["path"]]


def test_bitrate_cap_counts_every_video_track(fake_tool):
    spec = decode(from_slash(NS)).spec
    policy = config.Policy(("openmoq",), 1800, 3600, 720, 30, 4000)
    ladder = dataclasses.replace(spec, video_height=720, video_tracks="alt3")
    errors = job_errors(
        fake_tool, RELAY, ladder, mode="namespace", transport="moqt", draft=18, ttl_s=60,
        policy=policy,
    )  # fmt: skip
    assert errors == ["video bitrate 4600 exceeds the cap 4000"]
