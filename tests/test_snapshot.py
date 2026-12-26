"""Tests for snapshot serialization / deserialization (0.6.0).

Covers:
  - serialize_snapshot produces a JSON-compatible dict
  - deserialize_snapshot restores value, context, history_value
  - Round-trip: serialize → deserialize → actor continues execution
  - create_actor(machine, snapshot=...) convenience form
  - Error-status snapshots round-trip
"""

import json
from dataclasses import asdict, dataclass

import pytest

from xstate import (
    Machine,
    create_actor,
    dataclass_context,
    deserialize_snapshot,
    serialize_snapshot,
)


def _toggle_machine():
    return Machine(
        {
            "id": "toggle",
            "initial": "inactive",
            "states": {
                "inactive": {"on": {"TOGGLE": "active"}},
                "active": {"on": {"TOGGLE": "inactive"}},
            },
        }
    )


def _counter_machine():
    from xstate import assign

    return Machine(
        {
            "id": "counter",
            "initial": "running",
            "context": {"count": 0},
            "states": {
                "running": {
                    "on": {
                        "INC": {
                            "actions": [assign(lambda c, e: {"count": c["count"] + 1})],
                        }
                    }
                },
            },
        }
    )


# ---------------------------------------------------------------------------
# serialize_snapshot
# ---------------------------------------------------------------------------


def test_serialize_active_snapshot_has_required_keys():
    actor = create_actor(_toggle_machine()).start()
    data = serialize_snapshot(actor.get_snapshot())
    assert set(data.keys()) == {
        "value",
        "context",
        "status",
        "history_value",
        "output",
        "error",
    }


def test_serialize_value():
    actor = create_actor(_toggle_machine()).start()
    assert serialize_snapshot(actor.get_snapshot())["value"] == "inactive"


def test_serialize_after_transition():
    actor = create_actor(_toggle_machine()).start()
    actor.send("TOGGLE")
    data = serialize_snapshot(actor.get_snapshot())
    assert data["value"] == "active"
    assert data["status"] == "active"


def test_serialize_context():
    actor = create_actor(_counter_machine()).start()
    actor.send("INC")
    actor.send("INC")
    data = serialize_snapshot(actor.get_snapshot())
    assert data["context"] == {"count": 2}


def test_serialize_error_is_none_for_active():
    actor = create_actor(_toggle_machine()).start()
    data = serialize_snapshot(actor.get_snapshot())
    assert data["error"] is None


def test_serialize_produces_json_compatible_types():
    actor = create_actor(_counter_machine()).start()
    actor.send("INC")
    data = serialize_snapshot(actor.get_snapshot())
    # Should not raise
    json.dumps(data)


def test_serialized_payload_is_independent_from_live_snapshot():
    machine = Machine(
        {
            "id": "independent",
            "context": {"nested": {"count": 1}},
            "initial": "outer",
            "states": {
                "outer": {
                    "initial": "a",
                    "states": {"a": {}, "b": {}},
                }
            },
        }
    )
    snapshot = machine.initial_state

    data = serialize_snapshot(snapshot)
    data["context"]["nested"]["count"] = 99
    data["value"]["outer"] = "b"

    assert snapshot.context == {"nested": {"count": 1}}
    assert snapshot.value == {"outer": "a"}


def test_serialized_output_is_independent_from_live_snapshot():
    machine = Machine(
        {
            "id": "independent-output",
            "initial": "done",
            "states": {
                "done": {
                    "type": "final",
                    "output": {"nested": {"count": 1}},
                }
            },
        }
    )
    snapshot = machine.initial_state

    data = serialize_snapshot(snapshot)
    data["output"]["nested"]["count"] = 99

    assert snapshot.output == {"nested": {"count": 1}}


def test_restored_context_is_independent_from_serialized_payload():
    machine = Machine(
        {
            "id": "independent-restore",
            "context": {"nested": {"count": 1}},
            "initial": "active",
            "states": {"active": {}},
        }
    )
    data = serialize_snapshot(machine.initial_state)

    restored = deserialize_snapshot(machine, data)
    data["context"]["nested"]["count"] = 99

    assert restored.context == {"nested": {"count": 1}}


def test_mutating_state_value_does_not_change_transition_configuration():
    machine = Machine(
        {
            "id": "configuration-authority",
            "initial": "outer",
            "states": {
                "outer": {
                    "initial": "a",
                    "states": {"a": {}, "b": {}},
                }
            },
        }
    )
    snapshot = machine.initial_state
    snapshot.value["outer"] = "b"

    next_snapshot = machine.transition(snapshot, "MISSING")

    assert next_snapshot.value == {"outer": "a"}


@dataclass(frozen=True, slots=True)
class DataclassContext:
    count: int


def test_dataclass_context_round_trip_uses_explicit_codec():
    machine = Machine(
        {
            "id": "dataclass-persistence",
            "context": DataclassContext(count=3),
            "initial": "active",
            "states": {"active": {}},
        },
        context_adapter=dataclass_context(),
    )

    data = serialize_snapshot(machine.initial_state, context_serializer=asdict)
    encoded = json.loads(json.dumps(data))
    restored = deserialize_snapshot(
        machine,
        encoded,
        context_deserializer=lambda value: DataclassContext(**value),
    )

    assert restored.context == DataclassContext(count=3)


# ---------------------------------------------------------------------------
# deserialize_snapshot
# ---------------------------------------------------------------------------


def test_deserialize_restores_value():
    machine = _toggle_machine()
    actor = create_actor(machine).start()
    actor.send("TOGGLE")

    data = serialize_snapshot(actor.get_snapshot())
    state = deserialize_snapshot(machine, data)
    assert state.value == "active"


def test_deserialize_restores_context():
    machine = _counter_machine()
    actor = create_actor(machine).start()
    actor.send("INC")
    actor.send("INC")
    actor.send("INC")

    data = serialize_snapshot(actor.get_snapshot())
    state = deserialize_snapshot(machine, data)
    assert state.context == {"count": 3}


def test_completed_computed_output_round_trip_does_not_repeat_callback():
    calls = []

    def output(context, event):
        calls.append(event.name)
        return {"answer": context["answer"], "nested": {"count": 1}}

    machine = Machine(
        {
            "id": "computed-output",
            "context": {"answer": 42},
            "initial": "working",
            "states": {
                "working": {"on": {"FINISH": "done"}},
                "done": {"type": "final", "output": output},
            },
        }
    )
    snapshot = machine.transition(machine.initial_state, "FINISH")
    data = json.loads(json.dumps(serialize_snapshot(snapshot)))

    restored = deserialize_snapshot(machine, data)
    resumed = create_actor(machine, snapshot=restored).start()

    assert restored.status == "done"
    assert restored.output == {"answer": 42, "nested": {"count": 1}}
    assert resumed.get_snapshot().output == restored.output
    assert calls == ["FINISH"]
    data["output"]["nested"]["count"] = 99
    assert restored.output["nested"]["count"] == 1
    restored.output["nested"]["count"] = 2
    assert snapshot.output["nested"]["count"] == 1
    assert data["output"]["nested"]["count"] == 99
    resumed.stop()


@pytest.mark.parametrize("stored_output", [None, False, 0, {"answer": 7}])
def test_completed_snapshot_restores_explicit_output(stored_output):
    machine = Machine(
        {
            "id": "stored-output",
            "initial": "done",
            "states": {"done": {"type": "final", "output": {"answer": 42}}},
        }
    )
    data = json.loads(json.dumps(serialize_snapshot(machine.initial_state)))
    data["output"] = stored_output

    restored = deserialize_snapshot(machine, data)

    assert restored.status == "done"
    assert restored.output == stored_output
    assert type(restored.output) is type(stored_output)


def test_legacy_completed_snapshot_without_output_uses_literal_definition():
    machine = Machine(
        {
            "id": "legacy-literal",
            "initial": "done",
            "states": {"done": {"type": "final", "output": {"answer": 42}}},
        }
    )
    data = serialize_snapshot(machine.initial_state)
    del data["output"]

    restored = deserialize_snapshot(machine, data)

    assert restored.status == "done"
    assert restored.output == {"answer": 42}


def test_legacy_completed_snapshot_without_output_does_not_compute_it():
    calls = []

    def output(context, event):
        calls.append(event.name)
        return {"answer": 42}

    machine = Machine(
        {
            "id": "legacy-computed",
            "initial": "working",
            "states": {
                "working": {"on": {"FINISH": "done"}},
                "done": {"type": "final", "output": output},
            },
        }
    )
    snapshot = machine.transition(machine.initial_state, "FINISH")
    data = serialize_snapshot(snapshot)
    del data["output"]

    restored = deserialize_snapshot(machine, data)

    assert restored.status == "done"
    assert restored.output is None
    assert calls == ["FINISH"]


@pytest.mark.parametrize("include_output", [False, True])
def test_active_snapshot_does_not_gain_completed_output(include_output):
    machine = _toggle_machine()
    data = json.loads(json.dumps(serialize_snapshot(machine.initial_state)))
    if include_output:
        data["output"] = {"answer": 42}
    else:
        del data["output"]

    restored = deserialize_snapshot(machine, data)

    assert restored.status == "active"
    assert restored.output is None


# ---------------------------------------------------------------------------
# Round-trip: serialize → deserialize → continue
# ---------------------------------------------------------------------------


def test_round_trip_toggle():
    machine = _toggle_machine()
    actor1 = create_actor(machine).start()
    actor1.send("TOGGLE")
    assert actor1.get_snapshot().value == "active"

    data = serialize_snapshot(actor1.get_snapshot())
    restored = deserialize_snapshot(machine, data)

    actor2 = create_actor(machine, snapshot=restored).start()
    assert actor2.get_snapshot().value == "active"
    actor2.send("TOGGLE")
    assert actor2.get_snapshot().value == "inactive"


def test_round_trip_preserves_context():
    machine = _counter_machine()
    actor1 = create_actor(machine).start()
    for _ in range(5):
        actor1.send("INC")

    data = serialize_snapshot(actor1.get_snapshot())
    restored = deserialize_snapshot(machine, data)
    actor2 = create_actor(machine, snapshot=restored).start()
    assert actor2.get_snapshot().context == {"count": 5}
    actor2.send("INC")
    assert actor2.get_snapshot().context == {"count": 6}


# ---------------------------------------------------------------------------
# create_actor(machine, snapshot=...) convenience
# ---------------------------------------------------------------------------


def test_create_actor_with_snapshot_kwarg():
    machine = _toggle_machine()
    actor1 = create_actor(machine).start()
    actor1.send("TOGGLE")

    data = serialize_snapshot(actor1.get_snapshot())
    restored = deserialize_snapshot(machine, data)

    actor2 = create_actor(machine, snapshot=restored).start()
    assert actor2.get_snapshot().value == "active"


def test_snapshot_kwarg_none_uses_initial():
    machine = _toggle_machine()
    actor = create_actor(machine, snapshot=None).start()
    assert actor.get_snapshot().value == "inactive"


# ---------------------------------------------------------------------------
# History state round-trip
# ---------------------------------------------------------------------------


def test_round_trip_with_history():
    machine = Machine(
        {
            "id": "m",
            "initial": "a",
            "states": {
                "a": {
                    "initial": "a1",
                    "states": {
                        "a1": {"on": {"NEXT": "a2"}},
                        "a2": {},
                        "hist": {"type": "history", "id": "a_hist"},
                    },
                    "on": {"BACK": "b"},
                },
                "b": {"on": {"RESUME": "#a_hist"}},
            },
        }
    )
    actor1 = create_actor(machine).start()
    actor1.send("NEXT")
    assert actor1.get_snapshot().value == {"a": "a2"}
    actor1.send("BACK")
    assert actor1.get_snapshot().value == "b"

    data = serialize_snapshot(actor1.get_snapshot())
    restored = deserialize_snapshot(machine, data)
    actor2 = create_actor(machine, snapshot=restored).start()
    assert actor2.get_snapshot().value == "b"

    actor2.send("RESUME")
    assert actor2.get_snapshot().value == {"a": "a2"}


def test_round_trip_with_deep_history():
    machine = Machine(
        {
            "id": "deep_m",
            "initial": "a",
            "states": {
                "a": {
                    "initial": "sub",
                    "states": {
                        "sub": {
                            "initial": "s1",
                            "states": {"s1": {"on": {"STEP": "s2"}}, "s2": {}},
                        },
                        "hist": {"type": "history", "history": "deep", "id": "deep_h"},
                    },
                    "on": {"LEAVE": "b"},
                },
                "b": {"on": {"RETURN": "#deep_h"}},
            },
        }
    )
    actor1 = create_actor(machine).start()
    actor1.send("STEP")
    actor1.send("LEAVE")
    payload = json.loads(json.dumps(serialize_snapshot(actor1.get_snapshot())))
    actor1.stop()

    restored = deserialize_snapshot(machine, payload)
    actor2 = create_actor(machine, snapshot=restored).start()
    try:
        actor2.send("RETURN")
        assert actor2.get_snapshot().value == {"a": {"sub": "s2"}}
    finally:
        actor2.stop()


# ---------------------------------------------------------------------------
# Root configuration, final-root, parallel, invoked-child & error restoration
# ---------------------------------------------------------------------------


def test_root_final_machine_computed_output_round_trip():
    calls = []

    def output(context, event):
        calls.append(event.name)
        return {"answer": context["answer"]}

    machine = Machine(
        {
            "id": "root-final",
            "type": "final",
            "context": {"answer": 42},
            "output": output,
        }
    )
    initial = machine.initial_state
    assert initial.status == "done"
    assert initial.output == {"answer": 42}

    payload = json.loads(json.dumps(serialize_snapshot(initial)))
    restored = deserialize_snapshot(machine, payload)

    assert restored.configuration == initial.configuration
    assert restored.value == {}
    assert restored.status == "done"
    assert restored.output == {"answer": 42}
    assert calls == ["xstate.init"]

    resumed = create_actor(machine, snapshot=restored).start()
    try:
        assert resumed.status == "done"
        assert resumed.get_snapshot().output == {"answer": 42}
        assert calls == ["xstate.init"]
    finally:
        resumed.stop()


def test_restored_snapshot_preserves_root_configuration_tags_meta_invoke_and_after():
    from xstate import SimulatedClock, from_callback

    invoked = []
    machine = Machine(
        {
            "id": "root-resources",
            "tags": ["root-tag"],
            "meta": {"schema": 1},
            "invoke": {"id": "root-svc", "src": "svc"},
            "initial": "waiting",
            "after": {100: "timed_out"},
            "states": {
                "waiting": {"tags": ["child-tag"]},
                "timed_out": {},
            },
        },
        actors={"svc": from_callback(lambda: invoked.append("started"))},
    )
    initial = machine.initial_state
    payload = json.loads(json.dumps(serialize_snapshot(initial)))
    restored = deserialize_snapshot(machine, payload)

    assert restored.configuration == initial.configuration
    assert restored.tags == frozenset({"root-tag", "child-tag"})
    assert dict(restored.meta) == dict(initial.meta)

    clock = SimulatedClock()
    resumed = create_actor(machine, snapshot=restored, clock=clock).start()
    try:
        assert invoked == ["started"]
        clock.increment(100)
        assert resumed.get_snapshot().value == "timed_out"
    finally:
        resumed.stop()


def test_completed_parallel_root_and_nested_parallel_round_trip():
    machine = Machine(
        {
            "id": "par-root",
            "type": "parallel",
            "states": {
                "a": {
                    "initial": "a1",
                    "states": {
                        "a1": {"on": {"DONE_A": "a_done"}},
                        "a_done": {"type": "final"},
                    },
                },
                "b": {
                    "initial": "b1",
                    "states": {
                        "b1": {"on": {"DONE_B": "b_done"}},
                        "b_done": {"type": "final"},
                    },
                },
            },
        }
    )
    done_state = machine.transition(
        machine.transition(machine.initial_state, "DONE_A"),
        "DONE_B",
    )
    assert done_state.status == "done"

    payload = json.loads(json.dumps(serialize_snapshot(done_state)))
    restored = deserialize_snapshot(machine, payload)

    assert restored.configuration == done_state.configuration
    assert restored.value == {"a": "a_done", "b": "b_done"}
    assert restored.status == "done"
    assert restored.output is None


def test_invoked_child_computed_output_round_trips_through_parent():
    child_calls = []
    parent_calls = []

    def child_output(context, event):
        child_calls.append(event.name)
        return {"child_answer": context["n"] * 2}

    def parent_output(context, event):
        parent_calls.append(event.name)
        return {"from_child": event.data}

    child = Machine(
        {
            "id": "child-work",
            "context": {"n": 21},
            "initial": "done",
            "states": {"done": {"type": "final", "output": child_output}},
        }
    )
    parent = Machine(
        {
            "id": "parent-work",
            "initial": "running",
            "states": {
                "running": {
                    "invoke": {"id": "worker", "src": child, "onDone": "finished"}
                },
                "finished": {"type": "final", "output": parent_output},
            },
        }
    )

    actor = create_actor(parent).start()
    try:
        completed = actor.get_snapshot()
        assert completed.status == "done"
        assert completed.output == {"from_child": {"child_answer": 42}}
        payload = json.loads(json.dumps(serialize_snapshot(completed)))
    finally:
        actor.stop()

    restored = deserialize_snapshot(parent, payload)
    assert restored.configuration == completed.configuration
    assert restored.status == "done"
    assert restored.output == {"from_child": {"child_answer": 42}}
    assert child_calls == ["xstate.init"]
    assert parent_calls == ["done.invoke.worker"]


def test_error_snapshot_round_trip_is_idempotent_and_detached():
    machine = _toggle_machine()
    state = machine.initial_state
    state.status = "error"
    state.error = RuntimeError("boom")

    first = json.loads(json.dumps(serialize_snapshot(state)))
    assert first["status"] == "error"
    assert first["error"] == "RuntimeError('boom')"

    restored = deserialize_snapshot(machine, first)
    assert restored.status == "error"
    assert restored.error == "RuntimeError('boom')"
    assert restored.output is None

    second = json.loads(json.dumps(serialize_snapshot(restored)))
    assert second == first


def test_error_status_on_final_configuration_clears_completed_output():
    machine = Machine(
        {
            "id": "err-final",
            "initial": "done",
            "states": {"done": {"type": "final", "output": {"answer": 42}}},
        }
    )
    payload = {
        "value": "done",
        "context": {},
        "status": "error",
        "output": {"answer": 42},
        "error": {"code": "E_FAIL"},
    }
    restored = deserialize_snapshot(machine, payload)
    payload["error"]["code"] = "MUTATED"

    assert restored.status == "error"
    assert restored.output is None
    assert restored.error == {"code": "E_FAIL"}


# ---------------------------------------------------------------------------
# Incompatible & malformed snapshot payload validation
# ---------------------------------------------------------------------------


def test_deserialize_rejects_non_mapping_or_missing_value():
    from xstate import InvalidConfigError

    machine = _toggle_machine()
    for bad in ("oops", None, [], 42, {}):
        with pytest.raises(InvalidConfigError):
            deserialize_snapshot(machine, bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_value", [None, 123, ["inactive"], {}])
def test_deserialize_rejects_invalid_value_types_for_compound_root(bad_value):
    from xstate import InvalidConfigError

    machine = _toggle_machine()
    with pytest.raises(InvalidConfigError):
        deserialize_snapshot(machine, {"value": bad_value})


def test_deserialize_rejects_compound_as_atomic_string():
    from xstate import InvalidConfigError

    machine = Machine(
        {
            "id": "hier",
            "initial": "outer",
            "states": {"outer": {"initial": "inner", "states": {"inner": {}}}},
        }
    )
    with pytest.raises(InvalidConfigError, match="outer"):
        deserialize_snapshot(machine, {"value": "outer"})


def test_deserialize_rejects_multiple_active_children_in_compound_state():
    from xstate import InvalidConfigError

    machine = Machine(
        {
            "id": "comp2",
            "initial": "a",
            "states": {
                "a": {"initial": "a1", "states": {"a1": {}}},
                "b": {"initial": "b1", "states": {"b1": {}}},
            },
        }
    )
    with pytest.raises(InvalidConfigError, match="multiple active children"):
        deserialize_snapshot(machine, {"value": {"a": "a1", "b": "b1"}})


def test_deserialize_rejects_incomplete_or_non_dict_parallel_value():
    from xstate import InvalidConfigError

    machine = Machine(
        {
            "id": "par",
            "type": "parallel",
            "states": {
                "a": {"initial": "a1", "states": {"a1": {}}},
                "b": {"initial": "b1", "states": {"b1": {}}},
            },
        }
    )
    with pytest.raises(InvalidConfigError, match="missing active region"):
        deserialize_snapshot(machine, {"value": {"a": "a1"}})
    with pytest.raises(InvalidConfigError):
        deserialize_snapshot(machine, {"value": "a"})


def test_deserialize_rejects_history_pseudo_state_as_active_value():
    from xstate import InvalidConfigError

    machine = Machine(
        {
            "id": "hm",
            "initial": "a",
            "states": {
                "a": {"initial": "a1", "states": {"a1": {}, "h": {"type": "history"}}},
                "b": {},
            },
        }
    )
    with pytest.raises(InvalidConfigError, match="History pseudo-state"):
        deserialize_snapshot(machine, {"value": {"a": "h"}})


def test_deserialize_rejects_atomic_state_with_child_value():
    from xstate import InvalidConfigError

    machine = _toggle_machine()
    with pytest.raises(InvalidConfigError):
        deserialize_snapshot(machine, {"value": {"inactive": "sub"}})
    with pytest.raises(InvalidConfigError):
        deserialize_snapshot(machine, {"value": {"inactive": {"sub": {}}}})


def test_deserialize_rejects_invalid_or_contradictory_status():
    from xstate import InvalidConfigError

    machine = Machine(
        {
            "id": "status-check",
            "initial": "working",
            "states": {
                "working": {"on": {"FINISH": "done"}},
                "done": {"type": "final"},
            },
        }
    )
    with pytest.raises(InvalidConfigError, match="Invalid snapshot status"):
        deserialize_snapshot(machine, {"value": "working", "status": "bogus"})
    with pytest.raises(InvalidConfigError, match="incompatible"):
        deserialize_snapshot(machine, {"value": "working", "status": "done"})
    with pytest.raises(InvalidConfigError, match="incompatible"):
        deserialize_snapshot(machine, {"value": "done", "status": "active"})


def test_deserialize_rejects_invalid_or_incompatible_history_value():
    from xstate import InvalidConfigError

    machine = Machine(
        {
            "id": "hm",
            "initial": "a",
            "states": {
                "a": {
                    "initial": "a1",
                    "states": {
                        "a1": {},
                        "hist": {"type": "history", "id": "a_hist"},
                    },
                },
                "b": {},
            },
        }
    )
    for bad_history in (
        "not-a-dict",
        ["a_hist"],
        {123: ["hm.a.a1"]},
        {"unknown_hist": ["hm.a.a1"]},
        {"hm.a": ["hm.a.a1"]},
        {"a_hist": "hm.a.a1"},
        {"a_hist": [123]},
        {"a_hist": ["hm.a.nonexistent"]},
        {"a_hist": ["hm.b"]},
        {"a_hist": ["a_hist"]},
    ):
        with pytest.raises(InvalidConfigError):
            deserialize_snapshot(machine, {"value": "b", "history_value": bad_history})

    # Empty recorded target list for a valid history state is ignored cleanly.
    restored = deserialize_snapshot(
        machine, {"value": "b", "history_value": {"a_hist": []}}
    )
    assert dict(restored.history_value) == {}


def test_deserialize_rejects_non_string_keys_and_history_in_nested_values():
    from xstate import InvalidConfigError

    comp = Machine(
        {
            "id": "comp_h",
            "initial": "a",
            "states": {
                "a": {"initial": "a1", "states": {"a1": {}}},
                "h": {"type": "history"},
            },
        }
    )
    for bad in ({1: "a1"}, {"h": {}}, "h", {"missing": "a1"}):
        with pytest.raises(InvalidConfigError):
            deserialize_snapshot(comp, {"value": bad})

    par = Machine(
        {
            "id": "par_h",
            "type": "parallel",
            "states": {
                "r1": {"initial": "r1a", "states": {"r1a": {}}},
                "r2": {"initial": "r2a", "states": {"r2a": {}}},
                "h": {"type": "history"},
            },
        }
    )
    for bad in (
        {1: "r1a", "r2": "r2a"},
        {"missing": "r1a", "r2": "r2a"},
        {"r1": "r1a", "r2": "r2a", "h": {}},
    ):
        with pytest.raises(InvalidConfigError):
            deserialize_snapshot(par, {"value": bad})


def test_live_dict_context_mutation_vs_detached_snapshot_serialization():
    actor = create_actor(_counter_machine()).start()
    try:
        serialized = serialize_snapshot(actor.get_snapshot())
        # Live snapshot exposes the mutable dict under default DeepCopyContextAdapter
        actor.get_snapshot().context["count"] = 99
        assert actor.get_snapshot().context["count"] == 99
        # Detached serialized snapshot and restored copy remain unaffected
        assert serialized["context"] == {"count": 0}
        restored = deserialize_snapshot(_counter_machine(), serialized)
        assert restored.context == {"count": 0}
    finally:
        actor.stop()
