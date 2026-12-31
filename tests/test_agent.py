# Copyright (c) OpenMOQ contributors.
# This source code is licensed under the Apache 2.0 license found in the
# LICENSE file in the root directory of this source tree.

# Runner agent API against the fake adapter.

import dataclasses
import json
import subprocess
import sys
import textwrap
import time
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient
from test_supervisor import FAKE_ADAPTER

from moq_test_tracks import config
from moq_test_tracks.runner import agent
from moq_test_tracks.runner.agent import create_app, sweep_orphans
from moq_test_tracks.runner.supervisor import CheckResult, Job
from moq_test_tracks.spec import decode, from_slash

TOKEN = "t0ken"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NS = "openmoq/fake/mtt_00/clock/loc/h264/180/30/aac/2/msf/catalog/1000"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "tools.yaml").write_text("tools:\n  fake:\n    max_jobs: 3\n")
    (tmp_path / "config" / "relays.yaml").write_text(
        textwrap.dedent(
            """\
            default: local
            relays:
              local:
                endpoints: {moqt: "moqt://127.0.0.1:4433"}
                drafts: [18]
            """
        )
    )
    (tmp_path / "config" / "policy.yaml").write_text(
        "namespace_prefix: [openmoq]\nglobal: {max_jobs: 2, max_live_encodes: 2}\n"
        "per_key_defaults: {max_jobs: 1}\n"
    )
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "sources.yaml").write_text(
        "clips:\n  demo:\n    url: https://example.com/a.m3u8\n    license: test\n"
        "    attribution: Demo credit\n"
    )
    adapter = tmp_path / "adapters" / "fake"
    adapter.mkdir(parents=True)
    (adapter / "manifest.yaml").write_text(
        "contract_version: 3\nid: fake\nsources: [mpegts, mp4]\nstop: {signal: SIGINT, grace_s: 1}\n"
        "goaway: listed\n"
    )
    (adapter / "run").write_text(FAKE_ADAPTER)
    (adapter / "run").chmod(0o755)
    return tmp_path


@pytest.fixture
def client(root):
    cfg = config.load(root)
    app = create_app(cfg, token=TOKEN, work=root / "var" / "jobs", cache=root / "var" / "cache")
    with TestClient(app) as c:
        yield c


def _job(content="clock", **extra):
    return {
        "namespace": NS.replace("/clock/", f"/{content}/"),
        "tool": "fake",
        "relay": "local",
        **extra,
    }


def _wait(client, job_id, states, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/jobs/{job_id}", headers=AUTH).json()
        if job["state"] in states:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} never reached {states}")


def _until(client, job_id, check, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/jobs/{job_id}", headers=AUTH).json()
        if check(job):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id}: condition not met: {job}")


@pytest.fixture
def relay_loss(root, monkeypatch):
    """The fake adapter exits 69 (every relay lost) this many more times."""
    monkeypatch.setattr(agent, "RESTART_BACKOFF_S", 0.05)
    monkeypatch.setattr(agent, "RESTART_BACKOFF_MAX_S", 0.2)
    jobs = root / "var" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    return lambda n: (jobs / "fail-next").write_text(str(n))


def test_restart_after_relay_loss(client, relay_loss):
    relay_loss(2)
    job = client.post("/jobs", json=_job(), headers=AUTH).json()
    back = _until(client, job["id"], lambda j: j["restarts"] == 2 and j["state"] == "running")
    assert back["namespace"] == job["namespace"]
    client.post("/stop-all", headers=AUTH)


def test_stop_while_reconnecting(client, relay_loss, monkeypatch):
    monkeypatch.setattr(agent, "RESTART_BACKOFF_S", 30.0)
    relay_loss(1)
    job = client.post("/jobs", json=_job(), headers=AUTH).json()
    _wait(client, job["id"], ("reconnecting",))
    assert client.get("/jobs?active=true", headers=AUTH).json()[0]["id"] == job["id"]
    client.delete(f"/jobs/{job['id']}", headers=AUTH)
    assert _wait(client, job["id"], ("ended",))["restarts"] == 1


def test_restart_gives_up(client, relay_loss, monkeypatch):
    monkeypatch.setattr(agent, "RESTART_MAX", 2)
    relay_loss(10)
    job = client.post("/jobs", json=_job(), headers=AUTH).json()
    failed = _wait(client, job["id"], ("failed",))
    assert failed["restarts"] == 2 and failed["exit_code"] == 69


def test_ttl_ends_reconnecting(client, relay_loss, monkeypatch):
    monkeypatch.setattr(agent, "RESTART_BACKOFF_S", 30.0)
    relay_loss(1)
    job = client.post("/jobs", json=_job(ttl_s=1), headers=AUTH).json()
    assert _wait(client, job["id"], ("expired",), timeout=5)["restarts"] == 1


def test_shutdown_waits_for_the_tools(root):
    app = create_app(config.load(root), token=TOKEN, work=root / "var" / "jobs", cache=root / "c")
    with TestClient(app) as c:
        job = c.post("/jobs", json=_job(), headers=AUTH).json()
        _wait(c, job["id"], ("running",))
    entry = app.state.registry.jobs[job["id"]]
    assert entry.job.state == "ended" and entry.exit_code == 0  # the tool exited on its signal
    done = [i for i in entry.backlog if i["kind"] == "event" and i["data"].get("event") == "done"]
    assert done


def test_metrics(client):
    r = client.get("/metrics")  # no runner token, like /healthz
    assert (
        r.status_code == 200
        and "mtt_jobs_limit 2" in r.text
        and "mtt_live_encodes_limit 2" in r.text
    )
    job = client.post("/jobs", json=_job(), headers=AUTH).json()
    _wait(client, job["id"], ("running",))
    labels = f'job_id="{job["id"]}",relay="local",content="clock",packaging="loc",video="180p30"'
    rate = f'mtt_job_objects_per_second{{{labels},track="video"}} 20.0'
    deadline = time.time() + 5
    while rate not in (text := client.get("/metrics").text) and time.time() < deadline:
        time.sleep(0.05)
    assert rate in text  # the fake sends one object per 0.05 s of its clock
    assert 'mtt_jobs{state="running"} 1' in text
    assert f"mtt_job_restarts_total{{{labels}}} 0" in text
    assert f'mtt_job_info{{{labels},state="running",tool="fake"}} 1' in text
    assert f'mtt_job_dropped_total{{{labels},track="video"}} 1' in text
    assert f'mtt_job_kbps{{{labels},track="video"}} 200' in text
    assert f'mtt_job_forwarding{{{labels},track="video"}} 1' in text
    client.post("/stop-all", headers=AUTH)


@pytest.mark.parametrize(
    "prev, cur, rates",
    [
        (None, {"t": 1, "tracks": {"video": {"objects": 30}}}, {}),
        ({"t": 1, "tracks": {"video": {"objects": 30}}}, {"t": 3, "tracks": {"video": {"objects": 90}}}, {"video": 30.0}),
        ({"t": 1, "tracks": {"video": {"objects": 30}}}, {"t": 3, "tracks": {"video": {"objects": 29}}}, {"video": 0.0}),
        ({"t": 9, "tracks": {"video": {"objects": 30}}}, {"t": 1, "tracks": {"video": {"objects": 5}}}, {}),
        ({"t": 1, "tracks": {}}, {"t": 3, "tracks": {"video": {"objects": 90}}}, {}),
        ({"t": 1, "tracks": {"video": {"objects": 30}}}, {"t": 3, "tracks": {"video": {"objects": 90, "forwarding": 0}}}, {"video": 0.0}),
        ({"t": 1, "tracks": {"video": {"objects": 30}}}, {"t": 3, "tracks": {"video": {"objects": 90, "forwarding": 2}}}, {"video": 30.0}),
    ],
)  # fmt: skip
def test_send_rates(prev, cur, rates):
    assert agent._send_rates(prev, cur) == rates


def test_token_required(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/jobs").status_code == 401
    assert client.get("/jobs", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post("/jobs", json=_job()).status_code == 401


def test_no_token_no_app(root):
    with pytest.raises(ValueError):
        create_app(config.load(root), token="", work=root, cache=root)


def test_job_lifecycle_and_events(client):
    r = client.post("/jobs", json=_job(owner="k1"), headers=AUTH)
    assert r.status_code == 201
    job = r.json()
    assert job["joined"] is False and job["owner"] == "k1" and job["plan"] == ["fake"]
    assert job["namespace"] == NS and job["relay"] == "local" and job["draft"] == 18
    running = _wait(client, job["id"], ("running",))
    assert running["expires"] > running["created"]
    _wait_stats(client, job["id"])
    assert client.delete(f"/jobs/{job['id']}", headers=AUTH).status_code == 200
    ended = _wait(client, job["id"], ("ended",))
    assert ended["exit_code"] == 0
    with client.stream("GET", f"/jobs/{job['id']}/events", headers=AUTH) as r:
        body = "".join(r.iter_text())
    assert "event: state" in body and '"ready"' in body and "event: log" in body
    assert '"state": "ended"' in body
    with client.stream("GET", f"/jobs/{job['id']}/events?since=1000", headers=AUTH) as r:
        assert "".join(r.iter_text()) == ""


def _wait_stats(client, job_id):
    deadline = time.time() + 5
    while time.time() < deadline:
        if client.get(f"/jobs/{job_id}", headers=AUTH).json()["last_stats"]:
            return
        time.sleep(0.05)
    raise AssertionError("no stats")


def test_same_namespace_joins(client):
    first = client.post("/jobs", json=_job(), headers=AUTH).json()
    second = client.post("/jobs", json=_job(owner="other"), headers=AUTH)
    assert second.status_code == 201 and second.json()["joined"] is True
    assert second.json()["id"] == first["id"]
    assert len(client.get("/jobs?active=true", headers=AUTH).json()) == 1
    client.post("/stop-all", headers=AUTH)


def test_quiet_refuses_new_jobs_but_not_joins(client):
    quiet = "quiet window q_1 (fan-out A/B) until 2026-12-06T21:05:00Z"
    r = client.post("/jobs", json=_job(quiet=quiet), headers=AUTH)
    assert r.status_code == 423 and r.json()["detail"]["errors"] == [quiet]
    assert client.get("/jobs?active=true", headers=AUTH).json() == []
    first = client.post("/jobs", json=_job(), headers=AUTH).json()
    joined = client.post("/jobs", json=_job(quiet=quiet), headers=AUTH)
    assert joined.status_code == 201 and joined.json()["joined"] is True
    assert joined.json()["id"] == first["id"]
    client.post("/stop-all", headers=AUTH)


def test_job_cap(client):
    assert client.post("/jobs", json=_job("clock"), headers=AUTH).status_code == 201
    assert client.post("/jobs", json=_job("noise"), headers=AUTH).status_code == 201
    third = client.post("/jobs", json=_job("clock", ttl_s=99), headers=AUTH)
    assert third.json().get("joined") is True  # same namespace joins even at the cap
    other = _job("clock")
    other["namespace"] = NS.replace("/180/", "/360/").replace("/200/", "/600/")
    r = client.post("/jobs", json=other, headers=AUTH)
    assert r.status_code == 429 and "limit of 2 jobs" in r.json()["detail"]["errors"][0]
    assert client.post("/stop-all", headers=AUTH).json()["stopped"] == 2


@pytest.mark.parametrize(
    "body, text",
    [
        (_job("bars"), "content: no"),  # the adapter refuses
        ({**_job(), "namespace": NS.replace("/180/", "/700/")}, "tuple field 4"),
        ({**_job(), "relay": "elsewhere"}, "not in the allowlist"),
        ({**_job(), "tool": "nope"}, "unknown or disabled tool"),
        ({**_job(), "ttl_s": 999999}, "ttl"),
        ({**_job(), "mode": "both"}, "mode both"),
        ({**_job(), "goaway_hosts": ["*.example.net"]}, "goaway host"),
    ],
)
def test_rejections(client, body, text):
    r = client.post("/jobs", json=body, headers=AUTH)
    assert r.status_code == 422
    assert any(text in e for e in r.json()["detail"]["errors"])


CLIP_NS = NS.replace("/clock/", "/demo/")


def test_clip_jobs(client, root):
    clip_job = {**_job(), "namespace": CLIP_NS}
    r = client.post("/check", json=clip_job, headers=AUTH)
    assert r.status_code == 422 and "clip demo has not been fetched" in r.text
    other = {**_job(), "namespace": CLIP_NS.replace("/demo/", "/other/")}
    assert "unknown clip other" in client.post("/check", json=other, headers=AUTH).text
    clips = root / "var" / "cache" / "clips"
    clips.mkdir(parents=True)
    (clips / "demo-abc.mkv").write_bytes(b"x")
    meta = {"clip": "demo", "file": "demo-abc.mkv", "sha256": "abc", "duration_s": 120.0}
    meta |= {"captured_at": "2026-10-25T00:00:00Z", "video": {}, "audio": {}}
    (clips / "demo.json").write_text(json.dumps(meta))
    assert client.post("/check", json=clip_job, headers=AUTH).status_code == 200
    job = client.post("/jobs", json=clip_job, headers=AUTH).json()
    req = json.loads((root / "var" / "jobs" / job["id"] / "request.json").read_text())
    path = str(clips / "demo-abc.mkv")
    assert req["clip"] == {
        "id": "demo", "path": path, "attribution": "Demo credit", "loop_s": None, "delogo": None,
    }  # fmt: skip
    listed = client.get("/clips", headers=AUTH).json()
    assert listed[0]["id"] == "demo" and listed[0]["fetched"]["sha256"] == "abc"
    client.post("/stop-all", headers=AUTH)


def test_goaway_hosts_reach_the_request(client, root):
    job = client.post("/jobs", json=_job(goaway_hosts=["Relay.Example.net"]), headers=AUTH).json()
    req = json.loads((root / "var" / "jobs" / job["id"] / "request.json").read_text())
    assert req["goaway"] == {"hosts": ["relay.example.net"]}
    assert job["goaway_hosts"] == ["relay.example.net"]
    other = client.post("/jobs", json=_job("noise"), headers=AUTH).json()
    assert other["goaway_hosts"] == []
    client.post("/stop-all", headers=AUTH)


def test_manifest_needs_goaway(root):
    manifest = root / "adapters" / "fake" / "manifest.yaml"
    manifest.write_text(manifest.read_text().replace("goaway: listed\n", ""))
    with pytest.raises(ValueError, match="goaway must be none or listed"):
        config.load(root)


def test_key_job_limit(client):
    assert client.post("/jobs", json=_job(owner="k1"), headers=AUTH).status_code == 201
    other = {
        **_job(owner="k1"),
        "namespace": NS.replace("/180/", "/360/").replace("/200/", "/600/"),
    }
    r = client.post("/jobs", json=other, headers=AUTH)
    assert (
        r.status_code == 429
        and "this token is at its limit of 1 jobs" in r.json()["detail"]["errors"][0]
    )
    assert (
        client.post("/jobs", json={**other, "unrestricted": True}, headers=AUTH).status_code == 201
    )
    client.post("/stop-all", headers=AUTH)


def test_admin_ttl(client):
    long = {**_job(), "ttl_s": 7200}
    assert client.post("/check", json=long, headers=AUTH).status_code == 422
    assert (
        client.post("/check", json={**long, "unrestricted": True}, headers=AUTH).status_code == 200
    )
    beyond = {**_job(), "ttl_s": 86401, "unrestricted": True}
    assert client.post("/check", json=beyond, headers=AUTH).status_code == 422


def test_extend(client):
    job = client.post("/jobs", json=_job(owner="k1"), headers=AUTH).json()
    _wait(client, job["id"], ("running",))
    r = client.post(f"/jobs/{job['id']}/extend", json={"ttl_s": 99}, headers=AUTH)
    assert r.status_code == 200 and r.json()["id"] == job["id"]
    assert abs(r.json()["expires"] - (time.time() + 99)) < 2
    for body, text in (
        ({"ttl_s": 999999}, "outside 1-3600"),
        ({"ttl_s": 999999, "unrestricted": True}, "outside 1-86400"),
        ({"ttl_s": 0}, "outside 1-3600"),
    ):
        r = client.post(f"/jobs/{job['id']}/extend", json=body, headers=AUTH)
        assert r.status_code == 422 and text in r.text
    assert client.post("/jobs/j_nope/extend", json={"ttl_s": 9}, headers=AUTH).status_code == 404
    client.delete(f"/jobs/{job['id']}", headers=AUTH)
    _wait(client, job["id"], ("ended",))
    gone = client.post(f"/jobs/{job['id']}/extend", json={"ttl_s": 9}, headers=AUTH)
    assert gone.status_code == 409 and "is ended" in gone.text
    with client.stream("GET", f"/jobs/{job['id']}/events", headers=AUTH) as r:
        assert '"extended"' in "".join(r.iter_text())


def test_force_kill(client):
    job = client.post("/jobs", json=_job("noise"), headers=AUTH).json()  # ignores SIGINT
    _wait(client, job["id"], ("running",))
    client.delete(f"/jobs/{job['id']}?force=true", headers=AUTH)
    killed = _wait(client, job["id"], ("killed",))
    assert killed["exit_code"] == 137


def test_check_only(client):
    r = client.post("/check", json=_job(), headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["accept"] and body["plan"] == ["fake"] and body["joins"] is None
    assert body["namespace"] == NS and body["tracks"] == ["catalog", "video", "audio"]
    assert client.get("/jobs", headers=AUTH).json() == []
    started = client.post("/jobs", json=_job(), headers=AUTH).json()
    assert client.post("/check", json=_job(), headers=AUTH).json()["joins"] == started["id"]
    refused = client.post("/check", json=_job("bars"), headers=AUTH)
    assert refused.status_code == 422
    client.post("/stop-all", headers=AUTH)


def test_unknown_job(client):
    assert client.get("/jobs/j_nope", headers=AUTH).status_code == 404
    assert client.delete("/jobs/j_nope", headers=AUTH).status_code == 404


def test_sweep_kills_only_owned_groups(tmp_path):
    job_dir = tmp_path / "jobs" / "j_old"
    job_dir.mkdir(parents=True)
    owned = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", str(job_dir)],
        start_new_session=True,
    )
    stranger = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    (job_dir / "pgids").write_text(f"{owned.pid}\n{stranger.pid}\n999999\n")
    try:
        assert sweep_orphans(tmp_path / "jobs") == 1
        assert owned.wait(timeout=5) < 0
        assert stranger.poll() is None
        assert not (job_dir / "pgids").exists()
    finally:
        stranger.kill()
        owned.kill()


def test_live_load_is_the_video_pixel_rate():
    spec = decode(from_slash(NS)).spec
    live, loop = CheckResult(True, "mpegts"), CheckResult(True, "mp4")

    def load(check=live, **changes):
        return agent._live_encodes(check, dataclasses.replace(spec, **changes))

    assert load(video_height=1080) == 1 and load(video_height=1080, frame_rate="60") == 2
    assert load(video_height=720, group_ms=2000, video_tracks="view4") == Fraction(16, 9)
    assert load(video_height=1080, group_ms=2000, video_tracks="alt3") == 1 + Fraction(
        4, 9
    ) + Fraction(1, 4)
    assert load(loop, video_height=1080, group_ms=2000, video_tracks="alt3") == 0
    assert load() == Fraction(1, 4)  # 180p30 is under the floor
    no_video = dict(video_codec="none", video_height=None, frame_rate=None, group_ms=None)
    assert load(**no_video, video_tracks=None) == Fraction(1, 4)


SETS = "openmoq/fake/mtt_00/clock/loc/h264/{}/30/aac/2/msf/catalog/2000/1/0/{}"


def test_live_load_cap(root, monkeypatch):
    async def live_check(self, job):
        return CheckResult(True, "mpegts", ["fake"])

    async def no_source(self, fmt):
        self.request["source"] = None

    monkeypatch.setattr(agent.Registry, "_adapter_check", live_check)
    monkeypatch.setattr(Job, "_prepare_source", no_source)
    (root / "config" / "policy.yaml").write_text(
        "namespace_prefix: [openmoq]\nglobal: {max_jobs: 8, max_live_encodes: 4}\n"
    )
    app = create_app(config.load(root), token=TOKEN, work=root / "var" / "jobs", cache=root / "c")
    with TestClient(app) as c:

        def post(namespace, **extra):
            return c.post("/jobs", json={**_job(), "namespace": namespace, **extra}, headers=AUTH)

        assert post(SETS.format(1080, "alt3")).status_code == 201  # 1.69
        assert post(SETS.format(720, "view4")).status_code == 201  # 1.78
        full = post(NS.replace("/180/", "/1080/"))  # 1.0 more
        assert full.status_code == 429 and "3.47 in use, this job needs 1.00" in full.text
        big = post(SETS.format(2160, "alt7"), unrestricted=True)
        assert big.status_code == 422 and "7.61 live encodes exceed" in big.text
        c.post("/stop-all", headers=AUTH)


TS_NS = "openmoq/fake/mtt_00/{}/msfts/mpeg2/{}/25/mp2/2"


def test_msfts_caps(root, monkeypatch):
    async def ts_check(self, job):
        return CheckResult(True, None, ["fake"])

    monkeypatch.setattr(agent.Registry, "_adapter_check", ts_check)
    (root / "config" / "policy.yaml").write_text(
        "namespace_prefix: [openmoq]\nglobal: {max_jobs: 8}\n"
        "msfts: {max_total_kbps: 30000, max_ttl_s: 600}\n"
    )
    app = create_app(config.load(root), token=TOKEN, work=root / "var" / "jobs", cache=root / "c")
    with TestClient(app) as c:

        def post(content, height, **extra):
            body = {**_job(), "namespace": TS_NS.format(content, height), "unrestricted": True}
            return c.post("/jobs", json={**body, **extra}, headers=AUTH)

        assert post("clock", 1080).status_code == 201  # 20000 kbps
        assert post("bars", 720).status_code == 201  # 8000
        full = post("noise", 720)
        assert full.status_code == 429 and "28000 in use, this job needs 8000" in full.text
        standard = post("noise", 720, unrestricted=False, owner="k1")
        assert standard.status_code == 422 and "unrestricted or admin token" in standard.text
        long = post("noise", 720, ttl_s=601)
        assert long.status_code == 422 and "outside 1-600" in long.text
        big = c.post(
            "/jobs",
            json={
                **_job(),
                "namespace": TS_NS.format("noise", 1080) + "/msf/catalog/1000/_/0/_/40000",
                "unrestricted": True,
            },
            headers=AUTH,
        )
        assert big.status_code == 422 and "exceeds the msfts cap 30000" in big.text
        c.post("/stop-all", headers=AUTH)


def _add_other_relay(root, max_endpoints=2):
    """Relay other beside local; the fake tool publishes to up to max_endpoints relays."""
    relays = (root / "config" / "relays.yaml").read_text()
    relays += '  other:\n    endpoints: {moqt: "moqt://127.0.0.2:4433"}\n    drafts: [18, 22]\n'
    (root / "config" / "relays.yaml").write_text(relays)
    manifest = root / "adapters" / "fake" / "manifest.yaml"
    manifest.write_text(
        manifest.read_text() + f"capabilities: {{max_endpoints: {max_endpoints}}}\n"
    )


@pytest.fixture
def two_relays(root):
    _add_other_relay(root)
    app = create_app(config.load(root), token=TOKEN, work=root / "var" / "jobs", cache=root / "c")
    with TestClient(app) as c:
        yield c


def _both(content="clock", relays=("local", "other"), **extra):
    body = {k: v for k, v in _job(content, **extra).items() if k != "relay"}
    return {**body, "endpoints": [{"relay": r} for r in relays]}


def test_one_job_publishes_to_several_relays(two_relays):
    c = two_relays
    body = _both()
    body["endpoints"][1]["draft"] = 22
    r = c.post("/jobs", json=body, headers=AUTH)
    assert r.status_code == 201
    job = r.json()
    assert job["relay"] == "local" and job["url"] == "moqt://127.0.0.1:4433"
    assert [(e["relay"], e["url"], e["draft"]) for e in job["endpoints"]] == [
        ("local", "moqt://127.0.0.1:4433", 18),
        ("other", "moqt://127.0.0.2:4433", 22),
    ]
    _wait(c, job["id"], ("running",))
    _wait_stats(c, job["id"])
    now = c.get(f"/jobs/{job['id']}", headers=AUTH).json()
    assert all(e["up"] and e["stats"]["objects"] >= 0 for e in now["endpoints"])
    again = c.post("/jobs", json=_both(relays=("other", "local")), headers=AUTH)
    assert again.json()["joined"] is True and again.json()["id"] == job["id"]
    part = c.post("/jobs", json=_job(), headers=AUTH)
    assert part.status_code == 409 and f"job {job['id']} already publishes" in part.text
    assert "to local" in part.text
    metrics = c.get("/metrics").text
    assert f'job_id="{job["id"]}",relay="local+other"' in metrics
    for relay in ("local", "other"):
        labels = f'job_id="{job["id"]}",relay="local+other",content="clock",packaging="loc",'
        labels += f'video="180p30",endpoint="{relay}"'
        assert f"mtt_job_endpoint_objects_total{{{labels}}} " in metrics
        assert f"mtt_job_endpoint_bytes_total{{{labels}}} " in metrics
        assert f"mtt_job_endpoint_dropped_total{{{labels}}} 2" in metrics
        assert f"mtt_job_endpoint_queued_bytes{{{labels}}} 1316" in metrics
    c.post("/stop-all", headers=AUTH)


@pytest.mark.parametrize(
    "body, text",
    [
        (_both(relays=("local", "local")), "more than once"),
        (_both(relays=("local", "nowhere")), "relay nowhere is not in the allowlist"),
        ({**_both(), "relay": "local"}, "not both"),
        ({k: v for k, v in _job().items() if k != "relay"}, "needs a relay"),
    ],
)
def test_endpoint_rejections(two_relays, body, text):
    r = two_relays.post("/jobs", json=body, headers=AUTH)
    assert r.status_code == 422 and text in r.text


def test_max_endpoints(root):
    _add_other_relay(root, max_endpoints=1)
    app = create_app(config.load(root), token=TOKEN, work=root / "var" / "jobs", cache=root / "c")
    with TestClient(app) as c:
        r = c.post("/jobs", json=_both(), headers=AUTH)
        assert r.status_code == 422 and "fake publishes to at most 1 relay(s)" in r.text


def test_msfts_cap_counts_each_relay(root, monkeypatch):
    async def ts_check(self, job):
        return CheckResult(True, None, ["fake"])

    monkeypatch.setattr(agent.Registry, "_adapter_check", ts_check)
    _add_other_relay(root)
    body = {**_both(), "namespace": TS_NS.format("bars", 720), "unrestricted": True}  # 8000
    (root / "config" / "policy.yaml").write_text(
        "namespace_prefix: [openmoq]\nglobal: {max_jobs: 8}\nmsfts: {max_total_kbps: 20000}\n"
    )
    app = create_app(config.load(root), token=TOKEN, work=root / "var" / "jobs", cache=root / "d")
    with TestClient(app) as c:
        assert c.post("/jobs", json=body, headers=AUTH).status_code == 201
        body["namespace"] = TS_NS.format("noise", 720)
        full = c.post("/jobs", json=body, headers=AUTH)
        assert full.status_code == 429 and "16000 in use, this job needs 16000" in full.text
        c.post("/stop-all", headers=AUTH)


def test_clip_views_are_refused(client):
    views = {**_job(), "namespace": f"{CLIP_NS}/1/0/view2"}
    r = client.post("/check", json=views, headers=AUTH)
    assert r.status_code == 422 and "clip demo has one view" in r.text
