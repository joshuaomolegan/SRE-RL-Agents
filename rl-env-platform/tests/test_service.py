"""Service rules that decide whether a reward can be trusted. No Docker needed."""

import json
import time

import pytest

from sre_rl import service
from sre_rl.export_tasks import TASKS, export
from sre_rl.service import Clip, Manager


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "ROLLOUTS", tmp_path)
    monkeypatch.setattr(service.subprocess, "run", lambda *a, **k: None)
    state = tmp_path / "state"
    state.mkdir()
    m = Manager(slots=1, setups=1)
    m.steps, m.exits = [], {}
    monkeypatch.setattr(m, "state_dir", lambda r: state)

    def step(r, name, *args, timeout=0):
        m.steps.append(name)
        r.times[name] = 0
        if name == "trigger":
            (state / "state.json").write_text(json.dumps({"trigger_at": time.time() - m.used}))
            (state / "alert.md").write_text("page")
        if name == "grade":
            (state / "results.json").write_text(json.dumps({
                "checks": [{"name": "recovery", "passed": False, "summary": ""}],
                "reward": {"reward": 0}}))
        return m.exits.get(name, 0)

    m.used = 0  # seconds of the time limit already gone when the responder starts
    monkeypatch.setattr(m, "_step", step)
    return m


def wait(r, *states):
    for _ in range(300):
        if r.status in states:
            return
        time.sleep(0.01)
    raise AssertionError(f"stuck in {r.status}: {r.error}")


def test_submit_is_graded_and_frees_the_slot(manager):
    r = manager.create("inc-001", "fast", "")
    wait(r, "ready")
    assert manager.slots.empty()
    manager.exits["grade"] = 1
    manager.finish(r, "submitted")
    wait(r, "done")
    assert r.reward == {"reward": 0} and r.end_reason == "submitted"
    assert manager.steps[-1] == "teardown" and manager.slots.qsize() == 1


@pytest.mark.parametrize("step,code", [("setup", 2), ("check-healthy", 2),
                                       ("check-symptoms", 3), ("grade", 2)])
def test_infrastructure_failure_never_becomes_a_score(manager, step, code):
    manager.exits[step] = code
    r = manager.create("inc-001", "fast", "")
    if step == "grade":
        wait(r, "ready")
        manager.finish(r, "submitted")
    wait(r, "infra_error")
    assert r.reward is None and step in r.error
    assert manager.slots.qsize() == 1


def test_time_limit_ends_the_turn_and_grades(manager):
    manager.used = 10_000
    r = manager.create("inc-001", "fast", "")
    wait(r, "done")
    assert r.end_reason == "time_limit"


def test_no_command_runs_after_the_turn_ends(manager):
    r = manager.create("inc-001", "fast", "")
    wait(r, "ready")
    manager.finish(r, "submitted")
    wait(r, "done")
    assert manager.exec(r, "true", 5, None, {}, None)["expired"]


def test_cancel_skips_grading(manager):
    r = manager.create("inc-001", "fast", "")
    wait(r, "ready")
    manager.cancel(r)
    wait(r, "cancelled")
    assert "grade" not in manager.steps and "teardown" in manager.steps


def test_second_rollout_waits_for_the_slot(manager):
    a = manager.create("inc-001", "fast", "")
    wait(a, "ready")
    b = manager.create("inc-001", "fast", "")
    time.sleep(0.05)
    assert b.status == "queued"
    manager.finish(a, "submitted")
    wait(b, "ready")


@pytest.mark.parametrize("sizes", [[5], [50, 50], [10, 30, 500, 7]])
def test_clip_keeps_both_ends(sizes):
    data = bytes(i % 26 + 97 for i in range(sum(sizes)))
    c, at = Clip(100), 0
    for n in sizes:
        c.feed(data[at:at + n])
        at += n
    text = c.text()
    if len(data) <= 100:
        assert text == data.decode()
    else:
        assert text.startswith(data[:50].decode()) and text.endswith(data[-50:].decode())
        assert f"{len(data) - 100} bytes omitted" in text


@pytest.mark.parametrize("incident", service.incident_ids())
def test_committed_harbor_task_is_current_and_valid(incident, tmp_path):
    from harbor.models.task.task import Task
    export(incident, tmp_path)
    want = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    have = {p.relative_to(TASKS): p.read_bytes()
            for p in (TASKS / incident).rglob("*") if p.is_file()}
    assert have == want
    Task(TASKS / incident)
