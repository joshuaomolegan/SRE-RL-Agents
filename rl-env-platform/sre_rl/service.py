"""Rollout service: runs many incident instances on one machine, over HTTP.

    uv run python -m sre_rl.service --slots 4        (from rl-env-platform/)

One rollout = one slot = one instance (common/instance.py). The service drives
the incident's own run.py for every lifecycle step, so a packed rollout and a
hand-run incident share all their code. The grader and trigger stay on this
machine; a client can only send commands to the responder's container.

It binds to loopback only and has no authentication. Reach it through an SSH
tunnel. Never bind it to an address that a responder container can reach.

Rollout states:
    queued -> setting_up -> ready -> grading -> done
    any state -> infra_error (never a score) | cancelled
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
ROLLOUTS = REPO / "runs" / "rollouts"
TERMINAL = ("done", "infra_error", "cancelled")
MAX_OUTPUT = 6000  # characters per stream returned to the model
MAX_COMMAND_S = 120


def incident_config(incident: str) -> dict[str, Any]:
    if not re.fullmatch(r"inc-\d{3}", incident):
        raise ValueError(f"bad incident id {incident!r}")
    return yaml.safe_load((REPO / "incidents" / incident / "incident.yaml").read_text())


def incident_ids() -> list[str]:
    return sorted(p.parent.name for p in (REPO / "incidents").glob("inc-*/incident.yaml"))


class Clip:
    """Keep the first and last halves of a stream without holding all of it in memory."""

    def __init__(self, limit: int = MAX_OUTPUT) -> None:
        self.half = limit // 2
        self.head, self.tail, self.total = b"", b"", 0

    def feed(self, data: bytes) -> None:
        self.total += len(data)
        room = self.half - len(self.head)
        self.head += data[:room]
        if rest := data[room:]:
            self.tail = (self.tail + rest)[-self.half:]

    def text(self) -> str:
        dropped = self.total - len(self.head) - len(self.tail)
        mid = f"\n[... {dropped} bytes omitted ...]\n".encode() if dropped else b""
        return (self.head + mid + self.tail).decode(errors="replace")


def run_clipped(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    clips = Clip(), Clip()

    def pump(stream: Any, clip: Clip) -> None:
        while data := stream.read1(65536):
            clip.feed(data)

    threads = [threading.Thread(target=pump, args=a, daemon=True)
               for a in ((p.stdout, clips[0]), (p.stderr, clips[1]))]
    for t in threads:
        t.start()
    try:
        code = p.wait(timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        code = 124
    for t in threads:
        t.join(5)
    return code, clips[0].text(), clips[1].text()


@dataclass
class Rollout:
    id: str
    incident: str
    profile: str
    client_label: str = ""
    status: str = "queued"
    slot: int | None = None
    created: float = field(default_factory=time.time)
    times: dict[str, float] = field(default_factory=dict)  # seconds spent in each step
    deadline: float | None = None
    end_reason: str | None = None
    alert: str | None = None
    reward: dict[str, Any] | None = None
    checks: list[dict[str, Any]] | None = None
    error: str | None = None
    commands: int = 0
    cancel: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)
    finished: threading.Event = field(default_factory=threading.Event)
    running: threading.Lock = field(default_factory=threading.Lock)

    @property
    def dir(self) -> Path:
        return ROLLOUTS / self.id

    def view(self) -> dict[str, Any]:
        with self.lock:
            left = max(0.0, self.deadline - time.time()) if self.deadline else None
            return {"id": self.id, "incident": self.incident, "profile": self.profile,
                    "client_label": self.client_label, "status": self.status, "slot": self.slot,
                    "created": self.created, "times": self.times, "seconds_left": left,
                    "end_reason": self.end_reason, "alert": self.alert, "reward": self.reward,
                    "checks": self.checks, "error": self.error, "commands": self.commands}

    def event(self, kind: str, **data: Any) -> None:
        with self.lock, (self.dir / "trajectory.jsonl").open("a") as fh:
            fh.write(json.dumps({"at": time.time(), "kind": kind, **data}, default=str) + "\n")


class InfraFailure(Exception):
    pass


class Cancelled(Exception):
    pass


class Manager:
    def __init__(self, slots: int, setups: int) -> None:
        self.slots: queue.Queue[int] = queue.Queue()
        for i in range(1, slots + 1):
            self.slots.put(i)
        self.n_slots = slots
        self.setup_gate = threading.BoundedSemaphore(setups)
        self.rollouts: dict[str, Rollout] = {}

    # -- lifecycle
    def create(self, incident: str, profile: str, label: str) -> Rollout:
        if profile not in incident_config(incident)["profiles"]:
            raise ValueError(f"{incident} has no profile {profile!r}")
        r = Rollout(id=uuid.uuid4().hex[:12], incident=incident, profile=profile,
                    client_label=label)
        r.dir.mkdir(parents=True)
        self.rollouts[r.id] = r
        threading.Thread(target=self._run, args=(r,), daemon=True).start()
        return r

    def _env(self, slot: int) -> dict[str, str]:
        return {**os.environ, "SRE_INSTANCE": str(slot)}

    def _step(self, r: Rollout, step: str, *args: str, timeout: float = 3600) -> int:
        t0 = time.time()
        with (r.dir / "lifecycle.log").open("a") as fh:
            fh.write(f"--- {step} {' '.join(args)}\n")
            fh.flush()
            code = subprocess.run(
                [sys.executable, str(REPO / "incidents" / r.incident / "run.py"), step, *args],
                env=self._env(r.slot or 0), stdout=fh, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, timeout=timeout, cwd=REPO).returncode
        r.times[step] = round(time.time() - t0, 1)
        r.event("step", step=step, exit=code, seconds=r.times[step])
        return code

    def state_dir(self, r: Rollout) -> Path:
        return REPO / "runs" / "instances" / str(r.slot) / r.incident / "current"

    def _set(self, r: Rollout, status: str) -> None:
        with r.lock:
            r.status = status
        r.event("status", status=status)

    def _begin(self, r: Rollout) -> None:
        with self.setup_gate:
            if r.cancel:
                raise Cancelled
            self._set(r, "setting_up")
            self._must(r, "setup", "--profile", r.profile)
        # The trigger is scheduled relative to setup, so nothing may queue after it.
        for step in ("check-healthy", "trigger", "check-symptoms"):
            self._must(r, step)
        state = json.loads((self.state_dir(r) / "state.json").read_text())
        limit = incident_config(r.incident)["profiles"][r.profile]["agent_time_limit_min"] * 60
        with r.lock:
            r.alert = (self.state_dir(r) / "alert.md").read_text()
            r.deadline = state["trigger_at"] + limit
        self._set(r, "ready")

    def _must(self, r: Rollout, step: str, *args: str) -> None:
        if r.cancel:
            raise Cancelled
        code = self._step(r, step, *args)
        if code:
            why = {2: "infrastructure error", 3: "fault did not reproduce"}.get(code, "failed")
            raise InfraFailure(f"{step}: {why} (exit {code}); see {r.id}/lifecycle.log")

    def _run(self, r: Rollout) -> None:
        r.slot = self.slots.get()
        r.times["queued"] = round(time.time() - r.created, 1)
        final = "infra_error"
        try:
            self._begin(r)
            r.finished.wait(max(0.0, (r.deadline or 0) - time.time()))
            if r.cancel:
                raise Cancelled
            with r.lock:
                r.end_reason = r.end_reason or "time_limit"
            self._grade(r)
            final = "done"
        except Cancelled:
            final = "cancelled"
        except Exception as e:  # noqa: BLE001 - anything unexpected is infrastructure, not a score
            r.error = f"{type(e).__name__}: {e}"
        finally:
            try:
                self._step(r, "teardown", "--label", f"rollout-{r.id}")
            except Exception as e:  # noqa: BLE001
                r.event("teardown_failed", error=str(e))
            self.slots.put(r.slot)
            # Terminal only now, so a client that sees it knows the slot is free.
            self._set(r, final)
            (r.dir / "summary.json").write_text(json.dumps(r.view(), indent=2, default=str))

    def _grade(self, r: Rollout) -> None:
        self._set(r, "grading")
        with r.running:  # let a command in flight reach its own time limit
            pass
        # Stops anything the responder left running, so its turn really is over.
        subprocess.run(["docker", "pause", self.ops(r)], capture_output=True, timeout=60)
        path = self.state_dir(r) / "state.json"
        state = json.loads(path.read_text())
        state["agent_end"] = min(time.time(), r.deadline or time.time())
        path.write_text(json.dumps(state, indent=2, default=str))
        code = self._step(r, "grade")
        if code not in (0, 1):
            raise InfraFailure(f"grade: infrastructure error (exit {code})")
        results = json.loads((self.state_dir(r) / "results.json").read_text())
        (r.dir / "results.json").write_text(json.dumps(results, indent=2))
        with r.lock:
            r.checks = [{k: c[k] for k in ("name", "passed", "summary")}
                        for c in results["checks"]]
            r.reward = results["reward"]

    # -- responder's side
    def ops(self, r: Rollout) -> str:
        return f"{incident_config(r.incident)['cluster']['name']}-{r.slot}-oncall"

    def exec(self, r: Rollout, command: str, timeout: float, user: str | None,
             env: dict[str, str], cwd: str | None) -> dict[str, Any]:
        with r.running:  # one command at a time, as in one terminal
            if r.status != "ready":
                return {"expired": True, "status": r.status}
            left = (r.deadline or 0) - time.time()
            if left < 1:
                return {"expired": True, "status": r.status}
            limit = max(1, int(min(timeout, left)))
            args = ["docker", "exec"]
            for k, v in {**env, "AGENT_DEADLINE": str(int(r.deadline or 0))}.items():
                args += ["-e", f"{k}={v}"]
            if user:
                args += ["-u", user]
            if cwd:
                args += ["-w", cwd]
            t0 = time.time()
            code, out, err = run_clipped(
                [*args, self.ops(r), "timeout", "-k", "5", str(limit), "bash", "-lc", command],
                limit + 20)
            took = round(time.time() - t0, 2)
            r.commands += 1
            result = {"exit_code": code, "stdout": out, "stderr": err, "seconds": took,
                      "timed_out": code in (124, 137) and took >= limit - 1}
            r.event("exec", command=command, user=user, **result)
            return result

    def copy_in(self, r: Rollout, path: str, tar: bytes) -> None:
        subprocess.run(["docker", "exec", "-u", "0", self.ops(r), "mkdir", "-p", path],
                       check=True, capture_output=True, timeout=60)
        subprocess.run(["docker", "cp", "-", f"{self.ops(r)}:{path}"], input=tar, check=True,
                       capture_output=True, timeout=120)

    def copy_out(self, r: Rollout, path: str) -> bytes:
        p = subprocess.run(["docker", "cp", f"{self.ops(r)}:{path}", "-"], capture_output=True,
                           timeout=120)
        if p.returncode:
            raise FileNotFoundError(path)
        return p.stdout

    def finish(self, r: Rollout, reason: str) -> None:
        with r.lock:
            if r.status == "ready" and not r.finished.is_set():
                r.end_reason = reason
                r.finished.set()

    def cancel(self, r: Rollout) -> None:
        with r.lock:
            if r.status in ("queued", "setting_up", "ready"):
                r.cancel = True
                r.finished.set()

    def clean(self) -> None:
        """Remove instances that a previous service process left behind."""
        clusters = subprocess.run(["kind", "get", "clusters"], capture_output=True,
                                  text=True).stdout.split()
        for inc in incident_ids():
            base = incident_config(inc)["cluster"]["name"]
            for slot in range(1, self.n_slots + 1):
                state = REPO / "runs" / "instances" / str(slot) / inc / "current"
                if f"{base}-{slot}" in clusters or state.exists():
                    print(f"cleaning {inc} in slot {slot}", flush=True)
                    subprocess.run([sys.executable, str(REPO / "incidents" / inc / "run.py"),
                                    "teardown", "--label", "orphan"], env=self._env(slot),
                                   cwd=REPO, check=True)


class Handler(BaseHTTPRequestHandler):
    manager: Manager
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, code: int, body: Any, raw: bool = False) -> None:
        data = body if raw else json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/x-tar" if raw else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _route(self, method: str) -> None:
        body = self._body()
        try:
            path, _, query = self.path.partition("?")
            parts = [p for p in path.split("/") if p]
            if parts == ["healthz"]:
                return self._send(200, {"slots": self.manager.n_slots,
                                        "free": self.manager.slots.qsize()})
            if not parts or parts[0] != "rollouts":
                return self._send(404, {"error": "not found"})
            if len(parts) == 1:
                if method == "GET":
                    return self._send(200, [r.view() for r in self.manager.rollouts.values()])
                req = json.loads(body)
                r = self.manager.create(req["incident"], req.get("profile", "standard"),
                                        str(req.get("label", "")))
                return self._send(201, r.view())
            r = self.manager.rollouts.get(parts[1])
            if r is None:
                return self._send(404, {"error": "no such rollout"})
            action = parts[2] if len(parts) > 2 else ""
            if method == "GET" and not action:
                return self._send(200, r.view())
            if method == "DELETE" and not action:
                self.manager.cancel(r)
                return self._send(202, r.view())
            if method == "POST" and action == "exec":
                req = json.loads(body)
                return self._send(200, self.manager.exec(
                    r, req["command"], min(float(req.get("timeout") or MAX_COMMAND_S), 3600),
                    req.get("user"), req.get("env") or {}, req.get("cwd")))
            if method == "POST" and action == "finish":
                self.manager.finish(r, "submitted")
                return self._send(202, r.view())
            if action == "files":
                from urllib.parse import parse_qs
                target = parse_qs(query)["path"][0]
                if method == "PUT":
                    self.manager.copy_in(r, target, body)
                    return self._send(200, {})
                return self._send(200, self.manager.copy_out(r, target), raw=True)
            return self._send(404, {"error": "not found"})
        except FileNotFoundError as e:
            self._send(404, {"error": str(e)})
        except (KeyError, ValueError) as e:
            self._send(400, {"error": f"{type(e).__name__}: {e}"})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_PUT(self) -> None:
        self._route("PUT")

    def do_DELETE(self) -> None:
        self._route("DELETE")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--slots", type=int, required=True, help="rollouts that may run at once")
    ap.add_argument("--setups", type=int, default=2,
                    help="clusters that may be created at once; creation is the CPU-heavy part")
    ap.add_argument("--port", type=int, default=8700)
    args = ap.parse_args()
    manager = Manager(args.slots, args.setups)
    manager.clean()
    Handler.manager = manager
    print(f"{dt.datetime.now():%H:%M:%S} serving on 127.0.0.1:{args.port}, "
          f"{args.slots} slots, {args.setups} setups at once", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
