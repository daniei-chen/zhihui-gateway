"""Offline process test. Runs under an unprivileged user in a disconnected Linux test container."""

import argparse
import asyncio
import hashlib
import http.client
import http.server
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

if __package__:
    from .build_handoff_engines import BASELINE, candidate_pin
else:
    from build_handoff_engines import BASELINE, candidate_pin

HOST = "127.0.0.1"


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


class Upstream(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        trial = self.server.trial
        trial["calls"] += 1
        if self.path != "/v2/chat/completions" or trial["calls"] != 1:
            self.send_error(409)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body["messages"][-1]["content"] != f"synthetic-{trial['seq']}":
            self.send_error(400)
            return
        trial["accepted_ns"] = time.perf_counter_ns()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for i in range(9):
                frame = {
                    "id": "chatcmpl-test",
                    "object": "chat.completion.chunk",
                    "created": 1753600000,
                    "model": "glm-5.2",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": str(i)} if i < 8 else {},
                            "finish_reason": None if i < 8 else "stop",
                        }
                    ],
                }
                if i == 8:
                    frame["usage"] = {
                        "prompt_tokens": 1,
                        "completion_tokens": 8,
                        "total_tokens": 9,
                        "credit": 0.01,
                    }
                self.wfile.write(b"data: " + json.dumps(frame).encode() + b"\n\n")
                self.wfile.flush()
                if i == 0 and not trial["finish"].wait(8):
                    return
                time.sleep(0.02)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass


def get(port, path):
    c = http.client.HTTPConnection(HOST, port, timeout=2)
    try:
        c.request("GET", path)
        r = c.getresponse()
        check(r.status == 200, "unexpected HTTP status " + str(r.status))
        return json.loads(r.read())
    finally:
        c.close()


def terminal_samples(entry):
    # NoteSuccess runs before streaming. Only the final usage frame can add
    # a model-cost sample in this one-model fixture. The status endpoint uses
    # a list, while the on-disk snapshot uses a model-keyed object.
    costs = entry.get("model_costs", [])
    if isinstance(costs, dict):
        costs = list(costs.values())
    check(isinstance(costs, list) and len(costs) <= 1, "unexpected model sample set")
    if not costs:
        return 0
    count = costs[0].get("samples")
    check(type(count) is int and count > 0, "invalid terminal sample count")
    return count


def status(port):
    obj = get(port, "/status")
    entries = [
        v[0]
        for v in obj.values()
        if isinstance(v, list)
        and len(v) == 1
        and isinstance(v[0], dict)
        and "in_flight" in v[0]
    ]
    check(len(entries) == 1, "unexpected synthetic pool size")
    return (
        entries[0].get("success_count", 0),
        entries[0]["in_flight"],
        terminal_samples(entries[0]),
    )


def read_disk(root):
    f = root / "data/state.json"
    if not f.is_file():
        return None, None
    state = json.loads(f.read_bytes())
    rows = [
        v["synthetic-user"]
        for v in state.values()
        if isinstance(v, dict) and "synthetic-user" in v
    ]
    check(len(rows) == 1, "synthetic account missing")
    return rows[0].get("success_count", 0), terminal_samples(rows[0])


def invoke(port, trial, seq):
    c = http.client.HTTPConnection(HOST, port, timeout=10)
    try:
        body = {
            "model": "global:glm-5.2",
            "stream": True,
            "messages": [{"role": "user", "content": f"synthetic-{seq}"}],
        }
        c.request(
            "POST",
            "/v1/chat/completions",
            json.dumps(body),
            {
                "Content-Type": "application/json",
                "X-Manager-Request-ID": f"{seq:032x}",
                "X-Manager-Dispatch-ID": f"{seq + 100:032x}",
            },
        )
        r = c.getresponse()
        trial["http"] = r.status
        if r.status != 200:
            return
        while line := r.readline():
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                trial["done"] += 1
                trial["end"] = time.perf_counter_ns()
                continue
            chunk = json.loads(payload)
            check("error" not in chunk and trial["done"] == 0, "error or late frame")
            for choice in chunk["choices"]:
                if choice.get("finish_reason") == "stop":
                    trial["stop"] += 1
                text = choice["delta"].get("content")
                if text is not None:
                    trial["chunks"].append(text)
                    trial["started"].set()
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
    ) as exc:
        trial["exception"] = type(exc).__name__
    finally:
        c.close()


def new_trial(seq):
    return {
        "seq": seq,
        "calls": 0,
        "started": threading.Event(),
        "finish": threading.Event(),
        "chunks": [],
        "done": 0,
        "stop": 0,
    }


def start_engine(server, root, gen, prior, port=None):
    if port is None:
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            port = sock.getsockname()[1]
    base = "http://127.0.0.1:" + str(server.server_port)
    cfg = {
        "listen": f"{HOST}:{port}",
        "auth_dir": "./auths",
        "state_file": "./data/state.json",
        "global": {"enabled": True, "chat_base": base, "billing_base": base},
        "schedule": {
            k + "_enabled": False
            for k in ("activity", "keepalive", "checkin", "travel", "school", "cat")
        },
    }
    (root / "config.json").write_text(json.dumps(cfg))
    t0 = time.perf_counter_ns()
    proc = subprocess.Popen(
        [str(BIN / gen), "-config", "config.json"],
        cwd=root,
        env={"HOME": str(root), "GOMAXPROCS": "1", "TMPDIR": str(root)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(300):
            check(proc.poll() is None, "engine exited before readiness")
            try:
                ready = get(port, "/healthz")
            except OSError:
                time.sleep(0.01)
                continue
            check(ready["realm_servable"]["global"], "missing synthetic provider")
            break
        else:
            raise RuntimeError("readiness deadline exceeded")
        t_ready = time.perf_counter_ns()
        restored, inflight, samples = status(port)
        check(
            (restored, inflight, samples) == (prior, 0, prior),
            f"state restore mismatch, expected {prior} saw {restored} and {samples} terminal samples",
        )
        return proc, port, restored, round((t_ready - t0) / 1e6, 2)
    except BaseException:
        stop_engine(proc)
        raise


def stop_engine(proc):
    if proc.poll() is None:
        proc.terminate()
        proc.wait(8)


def cycle(server, root, gen, seq, prior, early=False):
    trial = server.trial = new_trial(seq)
    proc, port, restored, startup_ms = start_engine(server, root, gen, prior)
    try:
        request = threading.Thread(target=invoke, args=(port, trial, seq), daemon=True)
        request.start()
        check(
            trial["started"].wait(4),
            f"first frame not observed, HTTP {trial.get('http')} calls {trial['calls']}",
        )
        check(status(port)[1:] == (1, prior), "unexpected state before terminal frame")
        if early:
            sig = time.perf_counter_ns()
            proc.terminate()
            time.sleep(0.35)
        trial["finish"].set()
        request.join(6)
        check(not request.is_alive(), "stream did not terminate")
        if not early:
            for _ in range(200):
                count, active, samples = status(port)
                if active == 0:
                    break
                time.sleep(0.01)
            check(
                (count, active, samples) == (prior + 1, 0, prior + 1),
                "post-stream count mismatch",
            )
            sig = time.perf_counter_ns()
            proc.terminate()
        check(proc.wait(8) == 0, "nonzero exit")
        exited = time.perf_counter_ns()
        saved, saved_samples = read_disk(root)
        intact = (
            trial["http"] == 200
            and trial["done"] == trial["stop"] == 1
            and trial["chunks"] == list("01234567")
            and not trial.get("exception")
        )
        check(trial["calls"] == 1, "unexpected provider call count")
        if not early or gen == "new":
            check(
                intact and saved == saved_samples == prior + 1,
                "incomplete stream or save",
            )
        if gen == "new":
            check_receipts(root, seq)
        row = {
            "generation": gen,
            "signal": "active" if early else "drained",
            "restored": restored,
            "saved": saved,
            "terminal_samples": saved_samples,
            "calls": trial["calls"],
            "chunks": len(trial["chunks"]),
            "done": trial["done"],
            "stop": trial["stop"],
            "complete": intact,
            "start_ms": startup_ms,
            "signal_to_client_terminal_ms": round((trial["end"] - sig) / 1e6, 2)
            if trial.get("end")
            else None,
            "exit_observed_after_signal_ms": round((exited - sig) / 1e6, 2),
        }
        print(json.dumps(row), flush=True)
        return saved
    finally:
        trial["finish"].set()
        stop_engine(proc)


def require_intact(trial):
    check(
        trial.get("http") == 200
        and not trial.get("exception")
        and trial["calls"] == trial["done"] == trial["stop"] == 1
        and trial["chunks"] == list("01234567"),
        "incomplete or duplicated delivery",
    )


async def overlap(server, root, origin, destination):
    """Exercise the real relay and two sequential processes on a private port.

    The drain-only endpoint is a test fixture. No production route is read.
    """
    from urllib.parse import urlsplit

    from deploy.verify_rolling_streams import StreamingRelay, _http_server, atomic_json
    from server import drain

    first, late = new_trial(31), new_trial(32)
    server.trial = first
    rejected = asyncio.Event()
    attempts, refusals, requests = [], [], []
    route = root / "relay.json"
    proc, port, _, _ = start_engine(server, root, origin, 0)
    relay = None

    async def unavailable(scope, receive, send):
        raise RuntimeError("drain endpoint admitted a request")

    middleware = drain.DrainMiddleware(unavailable)

    async def hold(scope, receive, send):
        async def observe(message):
            await send(message)
            if message["type"] == "http.response.start" and message["status"] == 503:
                refusals.append(time.perf_counter_ns())
                rejected.set()

        await middleware(scope, receive, observe)

    async def record(request):
        attempts.append((request.headers["X-Manager-Request-ID"], request.url.port))

    def submit(trial):
        task = asyncio.create_task(
            asyncio.to_thread(invoke, client_port, trial, trial["seq"])
        )
        requests.append(task)
        return task

    def route_to(epoch, target):
        atomic_json(route, {"epoch": epoch, "target": target})

    try:
        async with _http_server(hold) as gate:
            route_to(1, "engine")
            relay = StreamingRelay(
                {"engine": f"http://{HOST}:{port}", "gate": gate}, route, maximum=8
            )
            relay.client.event_hooks["request"].append(record)
            async with _http_server(relay) as url:
                client_port = urlsplit(url).port
                old_request = submit(first)
                check(
                    await asyncio.to_thread(first["started"].wait, 5),
                    "first stream did not start",
                )
                drain.begin(persist=False)
                route_to(2, "gate")
                waiting = submit(late)
                await asyncio.wait_for(rejected.wait(), 4)
                check(
                    not old_request.done()
                    and not waiting.done()
                    and first["calls"] == 1
                    and status(port)[1] == 1,
                    "no overlap with the first stream",
                )
                first["finish"].set()
                await asyncio.wait_for(old_request, 6)
                require_intact(first)
                for _ in range(200):
                    if status(port) == (1, 0, 1) and relay.active["engine"] == 0:
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise RuntimeError("old engine did not drain")
                proc.terminate()
                check(
                    await asyncio.to_thread(proc.wait, 8) == 0, "old engine exit failed"
                )
                retired = time.perf_counter_ns()
                check(read_disk(root) == (1, 1), "old state lost")
                if origin == "new":
                    check_receipts(root, first["seq"])
                server.trial = late
                proc, _, restored, _ = await asyncio.to_thread(
                    start_engine, server, root, destination, 1, port
                )
                ready = time.perf_counter_ns()
                check(
                    not waiting.done() and late["calls"] == 0,
                    "late request left gate before ready",
                )
                late["finish"].set()
                route_to(3, "engine")
                await asyncio.wait_for(waiting, 12)
                require_intact(late)
                check(
                    refusals[0]
                    < first["end"]
                    <= retired
                    <= ready
                    <= late["accepted_ns"]
                    < late["end"],
                    "invalid handoff sequence",
                )
                check(
                    attempts
                    == [(f"{31:032x}", port)]
                    + [(f"{32:032x}", urlsplit(gate).port)] * len(refusals)
                    + [(f"{32:032x}", port)],
                    "unexpected relay attempts",
                )
                check(
                    relay.accepted == 2 and relay.transport_errors == 0,
                    "relay request mismatch",
                )
                for _ in range(200):
                    if status(port) == (2, 0, 2) and not any(relay.active.values()):
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise RuntimeError("successor did not drain")
                proc.terminate()
                check(
                    await asyncio.to_thread(proc.wait, 8) == 0
                    and read_disk(root) == (2, 2),
                    "successor state lost",
                )
                if destination == "new":
                    check_receipts(root, late["seq"])
                print(
                    json.dumps(
                        {
                            "scenario": "overlap",
                            "from": origin,
                            "to": destination,
                            "relay_attempts": len(attempts),
                            "drain_responses": len(refusals),
                            "calls": [first["calls"], late["calls"]],
                            "frames": [len(first["chunks"]), len(late["chunks"])],
                            "terminals": [first["done"], late["done"]],
                            "restored": restored,
                            "saved": read_disk(root)[0],
                            "terminal_samples": read_disk(root)[1],
                            "timeline_ms": [
                                round((ts - refusals[0]) / 1e6, 3)
                                for ts in (
                                    first["end"],
                                    retired,
                                    ready,
                                    late["accepted_ns"],
                                    late["end"],
                                )
                            ],
                        }
                    ),
                    flush=True,
                )
    finally:
        first["finish"].set()
        late["finish"].set()
        stop_engine(proc)
        drain.reset_for_tests()
        await asyncio.gather(*requests, return_exceptions=True)
        if relay is not None:
            await relay.close()


def check_receipts(root, seq):
    folder = root / "data/provider-events-v2"
    dispatch = f"{seq + 100:032x}"
    files = list(folder.glob(dispatch + "-*.json"))
    check(len(files) == 2, "expected exactly one pair of receipts")
    for phase, code in [("sending", 0), ("headers", 200)]:
        path = folder / f"{dispatch}-01-01-{phase}.json"
        e = json.loads(path.read_bytes())
        check(path.stat().st_mode & 0o077 == 0, "receipt is not private")
        check(
            (
                e["request_id"],
                e["dispatch_id"],
                e["phase"],
                e["status"],
                e["account_uid"],
            )
            == (f"{seq:032x}", dispatch, phase, code, "synthetic-user"),
            "mismatched provider receipt",
        )


def prepare(root):
    (root / "auths").mkdir(mode=0o700)
    (root / "data").mkdir(mode=0o700)
    # Both pinned engines discover only workbuddy*.json in the auth directory.
    (root / "auths/workbuddy-handoff.json").write_text(
        json.dumps(
            {
                "uid": "synthetic-user",
                "accessToken": "test-only",
                "expiresAt": 4102444800,
                "realm": "global",
            }
        )
    )


def verify_builds(directory):
    manifest = json.loads((directory / "builds.json").read_bytes())
    check(set(manifest) == {"old", "new"}, "unexpected build set")
    for name, (asset, _, sha) in [("old", BASELINE), ("new", candidate_pin())]:
        entry = manifest[name]
        check(
            (entry["asset"], entry["source_sha256"]) == (asset, sha),
            "unexpected source pin",
        )
        binary = directory / name
        check(not binary.is_symlink() and binary.is_file(), "missing engine file")
        check(
            hashlib.sha256(binary.read_bytes()).hexdigest() == entry["binary_sha256"],
            "unexpected build",
        )
    return manifest


if __name__ == "__main__":
    check(
        os.geteuid() != 0 and {name for _, name in socket.if_nameindex()} == {"lo"},
        "require isolated network and non-root user",
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_dir", type=Path)
    BIN = parser.parse_args().build_dir.resolve(strict=True)
    manifest = verify_builds(BIN)
    print(json.dumps({"builds": manifest}), flush=True)
    with http.server.ThreadingHTTPServer((HOST, 0), Upstream) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for i, name in enumerate(("old", "new")):
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                prepare(root)
                cycle(server, root, name, i + 1, 0, True)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            prepare(root)
            prior = 0
            for i, name in enumerate(("old", "new", "old", "new")):
                prior = cycle(server, root, name, i + 10, prior)
            check(prior == 4, "final counter incorrect")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        with tempfile.TemporaryDirectory() as isolated_data:
            os.environ["WB_DATA_DIR"] = isolated_data
            for origin, destination in [("old", "new"), ("new", "old")]:
                with tempfile.TemporaryDirectory() as folder:
                    prepare(Path(folder))
                    asyncio.run(overlap(server, Path(folder), origin, destination))
        server.shutdown()
    print(
        json.dumps({"result": "pass", "cycles": 6, "overlaps": 2, "last_saved": prior}),
        flush=True,
    )
