"""W6: the control value loop (R16, R17, D20). Pure: every unit of work is injected."""

import threading

import pytest

from app.config import settings
from app.services import control_value_sweep as sweep
from app.services import site_health


class Db:
    def rollback(self): pass
    def close(self): pass


def factory():
    return Db()


@pytest.fixture
def health(monkeypatch):
    calls = []
    monkeypatch.setattr(site_health, "record", lambda kind, key, error, *a, **k: calls.append(("record", kind, key, error)))
    monkeypatch.setattr(site_health, "resolve", lambda kind, key, **k: calls.append(("resolve", kind, key)))
    return calls


class Rig:
    """Records what run_pass did."""

    def __init__(self, ids=(), condense_status=None, due=(), keys=("A", "B"), corpus=None, build_status=None, paused=None):
        self.ids, self.condensed, self.rebuilt, self.selected = list(ids), [], [], []
        self.condense_status = condense_status or {}
        self.build_status = build_status or {}
        self.due, self.keys = set(due), list(keys)
        self.corpus = corpus if corpus is not None else {k: "c1" for k in keys}
        self.paused_after = paused

    def paused(self):
        return self.paused_after is not None and (len(self.condensed) + len(self.rebuilt) + len(self.selected)) >= self.paused_after

    def select(self, db, limit, skip=()):
        self.selected.append((limit, set(skip)))
        return [i for i in self.ids if i not in skip][:limit]

    def condense(self, session_factory, replay_id):
        self.condensed.append(replay_id)
        return self.condense_status.get(replay_id, "ok:1")

    def rebuild(self, session_factory, asset_key):
        self.rebuilt.append(asset_key)
        return self.build_status.get(asset_key, "ok:1")

    def run(self, failed_until=None, tries=None, now=0.0, **kw):
        failed_until = {} if failed_until is None else failed_until
        return sweep.run_pass(
            factory, threading.Event(), failed_until, now, select=self.select, condense=self.condense,
            rebuild=self.rebuild, paused=self.paused, asset_keys=lambda db: self.keys,
            due=lambda db, k: k in self.due, corpus_of=lambda db, k: self.corpus[k],
            build_tries={} if tries is None else tries, **kw)


def test_constants():
    assert (sweep.LOOP_NAME, sweep.CYCLE_S, sweep.FIRST_DELAY_S, sweep.PER_PASS, sweep.RETRY_AFTER_S) == (
        "control-value", 30, 60, 2, 6 * 3600)


def test_paused_deploy_selects_and_condenses_nothing(health):
    rig = Rig(ids=[1, 2], due={"A"})
    rig.paused = lambda: True
    assert rig.run() == {"paused": 1}
    assert rig.selected == [] and rig.condensed == [] and rig.rebuilt == []


def test_paused_after_first_replay_skips_second_and_the_build(health):
    rig = Rig(ids=[1, 2], due={"A"}, paused=2)    # the selection counts as one unit, the first condense as the second
    rig.run()
    assert rig.condensed == [1] and rig.rebuilt == []


def test_per_pass_limit_is_two(health):
    rig = Rig(ids=[1, 2, 3])
    rig.run()
    assert rig.selected[0][0] == 2 and rig.condensed == [1, 2]


def test_failed_condense_cools_down_and_is_skipped_next_pass(health):
    rig = Rig(ids=[1, 2], condense_status={1: "failed:boom"})
    cooling = {}
    rig.run(failed_until=cooling, now=100.0)
    assert cooling == {1: 100.0 + sweep.RETRY_AFTER_S}
    rig.condensed.clear()
    rig.run(failed_until=cooling, now=200.0)
    assert 1 not in rig.condensed and rig.selected[-1][1] == {1}
    rig.condensed.clear()
    rig.run(failed_until=cooling, now=100.0 + sweep.RETRY_AFTER_S + 1)
    later = 100.0 + sweep.RETRY_AFTER_S + 1
    assert 1 in rig.condensed and cooling == {1: later + sweep.RETRY_AFTER_S}   # tried again, failed again


def test_at_most_one_rebuild_per_pass_and_only_a_due_key(health):
    rig = Rig(due={"A", "B"})
    rig.run()
    assert rig.rebuilt == ["A"]
    rig = Rig(due={"B"})
    rig.run()
    assert rig.rebuilt == ["B"]
    rig = Rig(due=())
    rig.run()
    assert rig.rebuilt == []


def test_key_failing_three_builds_is_skipped_and_next_key_builds(health):
    rig = Rig(due={"A", "B"}, build_status={"A": "failed:no"})
    tries = {}
    for _ in range(3):
        rig.run(tries=tries)
    assert rig.rebuilt == ["A", "A", "A"]
    rig.rebuilt.clear()
    rig.run(tries=tries)
    assert rig.rebuilt == ["B"]
    rig.corpus["A"] = "c2"         # its inputs moved: eligible again
    rig.rebuilt.clear()
    rig.run(tries=tries)
    assert rig.rebuilt == ["A"]


def test_corpus_key_only_computed_for_layouts_with_a_failure(health):
    rig = Rig(keys=("A", "B", "C"))
    asked = []
    orig = dict(rig.corpus)

    class Spy(dict):
        def __getitem__(self, k):
            asked.append(k)
            return orig[k]
    rig.corpus = Spy()
    rig.run()
    assert asked == []
    rig.run(tries={("B", "c1"): 1})
    assert asked == ["B"]


def test_a_raising_rebuild_counts_as_a_failure(health):
    rig = Rig(due={"A"})

    def boom(session_factory, key):
        rig.rebuilt.append(key)
        raise RuntimeError("kaput")
    rig.rebuild = boom
    tries = {}
    rig.run(tries=tries)
    assert tries == {("A", "c1"): 1}
    assert ("record", "loop_failed", "control-value:build:A", "kaput") in health or any(
        c[:3] == ("record", "loop_failed", "control-value:build:A") for c in health)


def test_build_failure_recorded_and_next_success_resolves(health):
    rig = Rig(due={"A"}, build_status={"A": "failed:bad"})
    rig.run()
    assert ("record", "loop_failed", "control-value:build:A", "bad") in health
    rig.build_status["A"] = "ok:5"
    rig.run()
    assert ("resolve", "loop_failed", "control-value:build:A") in health


def test_condense_failure_key_resolved_only_by_that_replay(health):
    rig = Rig(ids=[7], condense_status={7: "failed:corrupt"})
    cooling = {}
    rig.run(failed_until=cooling)
    assert ("record", "loop_failed", "control-value:condense:7", "corrupt") in health
    health.clear()
    rig8 = Rig(ids=[8])
    rig8.run()
    assert ("resolve", "loop_failed", "control-value:condense:7") not in health
    assert ("resolve", "loop_failed", "control-value:condense:8") in health
    health.clear()
    rig7 = Rig(ids=[7])
    rig7.run()
    assert ("resolve", "loop_failed", "control-value:condense:7") in health


def test_partial_failure_is_recorded_with_its_count_and_not_resolved(health):
    """R1 F12: "ok:N:failed=M:<why>" is a record under the replay's condense key, never a resolve, and no retry."""
    rig = Rig(ids=[7], condense_status={7: "ok:3:failed=2:ValueError: bad blob"})
    cooling = {}
    counts = rig.run(failed_until=cooling)
    assert ("record", "loop_failed", "control-value:condense:7", "2 rounds failed (3 ok): ValueError: bad blob") in health
    assert not any(c[0] == "resolve" and c[2] == "control-value:condense:7" for c in health)
    assert counts["ok"] == 1 and cooling == {}                    # not cooled down: the failed rows are not retried anyway


def test_a_later_condense_with_no_failed_rounds_resolves_the_partial_failure(health):
    rig = Rig(ids=[7], condense_status={7: "ok:3:failed=1:boom"})
    rig.run()
    health.clear()
    rig2 = Rig(ids=[7], condense_status={7: "ok:4"})
    rig2.run()
    assert ("resolve", "loop_failed", "control-value:condense:7") in health
    assert not any(c[0] == "record" for c in health)


def test_a_skipped_condense_neither_records_nor_resolves(health):
    Rig(ids=[7], condense_status={7: "skipped:current"}).run()
    assert health == []


def test_start_is_none_in_demo_and_when_switch_off(monkeypatch):
    monkeypatch.setattr(threading.Thread, "start", lambda *a: pytest.fail("thread started"))
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "control_value_auto", True)
    assert sweep.start(factory) is None
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "control_value_auto", False)
    assert sweep.start(factory) is None


def test_start_runs_a_daemon_when_on(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "control_value_auto", True)
    thread = Mock()
    monkeypatch.setattr(threading, "Thread", thread)
    stop = sweep.start(factory)
    assert isinstance(stop, threading.Event)
    assert thread.call_args.kwargs["name"] == "control-value" and thread.call_args.kwargs["daemon"]
