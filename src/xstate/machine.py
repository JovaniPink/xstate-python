from __future__ import annotations

import functools
import warnings
from collections.abc import Callable, Iterable, Mapping
from typing import Any, cast

from xstate.action import INTERPRETER_TYPES, Action, _BoundAction
from xstate.algorithm import (
    AlgorithmMicrostep,
    EmittedAction,
    MacrostepResult,
    initial_event_loop,
    main_event_loop,
)
from xstate.config_parser import StateNodeConfigParser
from xstate.config_validation import find_config_issues
from xstate.context import ContextAdapter, DeepCopyContextAdapter
from xstate.event import Event, EventInput, RuntimeEventPayload, to_event
from xstate.exceptions import InvalidConfigError, UnregisteredImplementationError
from xstate.handlers import HandlerAdapter, adapt_handler
from xstate.schema import MachineConfig
from xstate.state import State
from xstate.state_node import StateNode
from xstate.trace import MacrostepTrace, MicrostepTrace, TransitionTrace

__all__ = ["Machine", "get_microsteps", "get_initial_microsteps"]

ActionCallable = Callable[[], Any]
ResolvedAction = Action | ActionCallable


class Machine[ContextT = Any, EventDataT = Any, OutputT = Any]:
    id: str
    root: StateNode
    _id_map: dict[str, StateNode]
    config: dict[str, Any]
    states: dict[str, StateNode]
    actions: dict[str, Any]
    guards: dict[str, Any]
    delays: dict[str, Any]
    actors: dict[str, Any]
    _order: int
    strict: bool
    context: ContextT
    context_adapter: ContextAdapter[ContextT]
    max_iterations: int | None

    def __init__(
        self,
        config: MachineConfig[ContextT, EventDataT, OutputT] | dict[str, Any],
        actions: dict[str, Any] | None = None,
        guards: dict[str, Any] | None = None,
        delays: dict[str, Any] | None = None,
        actors: dict[str, Any] | None = None,
        context_adapter: ContextAdapter[ContextT] | None = None,
        strict: bool = False,
        max_iterations: int | None = None,
    ):
        if "id" not in config:
            raise InvalidConfigError(
                "Machine config must include an 'id' key. "
                "Example: Machine({'id': 'myMachine', 'initial': ..., 'states': {...}})"
            )
        if strict:
            issues = find_config_issues(cast(dict[str, Any], config))
            if issues:
                raise InvalidConfigError(
                    "Strict machine config check failed:\n"
                    + "\n".join(f"  - {issue.message}" for issue in issues)
                )
        self.id = config["id"]
        self._id_map = {}
        self._order = 0
        self.strict = strict
        self.context_adapter = context_adapter or DeepCopyContextAdapter()
        options = config.get("options")
        if options is not None and not isinstance(options, dict):
            raise InvalidConfigError("Machine options must be a dict.")
        configured_limit = (
            options.get("maxIterations") if isinstance(options, dict) else None
        )
        effective_limit = (
            max_iterations if max_iterations is not None else configured_limit
        )
        self.max_iterations = self._validate_max_iterations(effective_limit)
        # Registries must be populated *before* the state tree is built: node and
        # transition construction resolves named actions against `self.actions`
        # (see action.build_action), so a named assign/raise/send is expanded to
        # its real type and applied by the engine in declared order.
        self.actions = self._adapt_registry(actions or {}, kind="action")
        self.guards = self._adapt_registry(guards or {}, kind="guard")
        self.delays = self._adapt_registry(delays or {}, kind="delay")
        # Named actor logic referenced by `invoke: {"src": "<name>"}`; resolved
        # by the actor layer when an invoking state is entered.
        self.actors = actors if actors is not None else {}
        raw_config = cast(dict[str, Any], config)
        self.root = StateNodeConfigParser(self).parse(raw_config)
        self.states = self.root.states
        self.config = raw_config
        self.context = cast(
            ContextT,
            config.get("context") if config.get("context") is not None else {},
        )

    @staticmethod
    def _validate_max_iterations(value: Any) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise InvalidConfigError(
                "options.maxIterations and max_iterations must be a non-negative "
                "integer or None."
            )
        return cast(int, value)

    def _adapt_registry(self, registry: dict[str, Any], *, kind: str) -> dict[str, Any]:
        return {
            name: adapt_handler(
                value,
                kind=f"{kind} '{name}'",
                strict=self.strict,
                path=f"{kind}s.{name}",
            )
            for name, value in registry.items()
        }

    def _get_order(self) -> int:
        order = self._order
        self._order += 1
        return order

    def _to_event(self, event: EventInput[EventDataT]) -> Event[EventDataT]:
        return to_event(event)

    def transition(
        self,
        state: State[ContextT, EventDataT, OutputT],
        event: EventInput[EventDataT],
    ) -> State[ContextT, EventDataT, OutputT]:
        next_state, _event, _result = self._transition_core(
            state, event, capture_microsteps=False
        )
        return next_state

    def _transition_with_trace(
        self,
        state: State[ContextT, EventDataT, OutputT],
        event: EventInput[EventDataT],
    ) -> tuple[
        State[ContextT, EventDataT, OutputT],
        MacrostepTrace[ContextT, EventDataT, OutputT],
    ]:
        next_state, event_object, result = self._transition_core(
            state, event, capture_microsteps=True
        )
        trace = MacrostepTrace[ContextT, EventDataT, OutputT](
            event=event_object,
            previous_snapshot=state,
            snapshot=next_state,
            microsteps=self._build_microstep_traces(result.microsteps),
        )
        return next_state, trace

    def _transition_core(
        self,
        state: State[ContextT, EventDataT, OutputT],
        event: EventInput[EventDataT],
        *,
        capture_microsteps: bool,
    ) -> tuple[
        State[ContextT, EventDataT, OutputT],
        Event[EventDataT],
        MacrostepResult[ContextT, Any],
    ]:
        event_object = self._to_event(event)
        configuration = set(state.configuration)
        if any(node.machine is not self for node in configuration):
            raise InvalidConfigError(
                f"State snapshot does not belong to machine '{self.id}'."
            )
        context = self.context_adapter.snapshot(state.context)
        history_value = {
            state_id: set(states) for state_id, states in state.history_value.items()
        }
        if state.status == "done":
            result = MacrostepResult(configuration, [], context, state.output, ())
        else:
            result = main_event_loop(
                configuration,
                event_object,
                context,
                history_value=history_value,
                context_snapshot=self.context_adapter.snapshot,
                machine_id=self.id,
                max_iterations=self.max_iterations,
                capture_microsteps=capture_microsteps,
            )

        actions, unknown = self._get_actions(result.actions)
        self._warn_unknown_actions(unknown)

        next_state = State[ContextT, EventDataT, OutputT](
            configuration=result.configuration,
            context=result.context,
            actions=actions,
            history_value=history_value,
            output=result.output,
        )
        next_state._exited_states = result.exited_states
        return next_state, event_object, result

    def _build_microstep_traces(
        self,
        microsteps: tuple[AlgorithmMicrostep[ContextT, Any], ...],
    ) -> tuple[MicrostepTrace[ContextT, EventDataT, OutputT], ...]:
        result: list[MicrostepTrace[ContextT, EventDataT, OutputT]] = []
        for microstep in microsteps:
            actions, _unknown = self._get_actions(microstep.actions)
            snapshot = State[ContextT, EventDataT, OutputT](
                configuration=microstep.configuration,
                context=microstep.context,
                actions=actions,
                history_value=microstep.history_value,
                output=cast(OutputT | None, microstep.output),
            )
            result.append(
                MicrostepTrace[ContextT, EventDataT, OutputT](
                    event=cast(
                        Event[RuntimeEventPayload[EventDataT, OutputT]],
                        microstep.event,
                    ),
                    snapshot=snapshot,
                    transitions=tuple(
                        TransitionTrace(
                            event_type=transition.event or "",
                            source_id=transition.source.id,
                            target_ids=tuple(target.id for target in transition.target),
                        )
                        for transition in microstep.transitions
                    ),
                )
            )
        return tuple(result)

    def _get_actions(
        self, actions: Iterable[EmittedAction[ContextT]]
    ) -> tuple[list[ResolvedAction], list[str]]:
        """Resolve resolved-engine actions for the caller.

        Assigns and raises were already applied/queued by the SCXML engine and
        do not reach here. What remains is: interpreter-owned actions (send /
        cancel / send_parent / send_to — carried as ``Action`` instances with
        their captured environment), named side-effect callables (resolved to
        the callable registered in ``self.actions``), and inline callables.
        Names with no implementation are collected in ``unknown`` so the caller
        can warn.
        """
        result: list[ResolvedAction] = []
        unknown: list[str] = []
        for occurrence in actions:
            action = occurrence.action
            if action.type in INTERPRETER_TYPES:
                result.append(
                    _BoundAction(action, occurrence.context, occurrence.event)
                )
            elif action.type in self.actions:
                result.append(
                    self._bind_action(
                        action,
                        self.actions[action.type],
                        occurrence.context,
                        occurrence.event,
                        occurrence.params,
                    )
                )
            elif callable(action.type):
                result.append(
                    self._bind_action(
                        action,
                        action.type,
                        occurrence.context,
                        occurrence.event,
                        occurrence.params,
                    )
                )
            else:
                unknown.append(str(action.type))
        return result, unknown

    def _bind_action(
        self,
        action: Any,
        implementation: Any,
        context: Any,
        event: Event | None,
        params: Any,
    ) -> ActionCallable:
        if isinstance(implementation, HandlerAdapter):
            return functools.partial(implementation, context, event, params=params)
        if callable(implementation):
            adapter = HandlerAdapter(implementation, kind="action")
            return functools.partial(adapter, context, event, params=params)
        raise InvalidConfigError(
            f"Action implementation for '{action.type}' is not callable."
        )

    def _warn_unknown_actions(self, unknown: list[str]) -> None:
        """Warn once per action name that has no registered implementation."""
        for name in unknown:
            warnings.warn(
                f"No implementation found for action '{name}'. "
                f"Pass it via Machine(config, actions={{'{name}': ...}}).",
                UnregisteredImplementationError,
                stacklevel=3,
            )

    def state_from(self, state_value: Any) -> State[ContextT, EventDataT, OutputT]:
        configuration = set(self._get_configuration(state_value=state_value))
        return State[ContextT, EventDataT, OutputT](
            configuration=configuration,
            context=cast(ContextT, {}),
        )

    def _register(self, state_node: StateNode) -> None:
        existing = self._id_map.get(state_node.id)
        if existing is not None:

            def config_path(node: StateNode) -> str:
                parts: list[str] = []
                while node.parent is not None:
                    if not node.key or any(char in node.key for char in ".[]"):
                        parts.append(f"states[{node.key!r}]")
                    else:
                        parts.append(f"states.{node.key}")
                    node = node.parent
                return ".".join(reversed(parts)) or "<root>"

            raise InvalidConfigError(
                f"Duplicate resolved state id {state_node.id!r} at "
                f"{config_path(state_node)}; already used by {config_path(existing)}."
            )
        state_node.machine = self
        self._id_map[state_node.id] = state_node

    def _get_by_id(self, id: str) -> StateNode | None:
        return self._id_map.get(id, None)

    def _get_configuration(
        self, state_value: Any, parent: StateNode | None = None
    ) -> list[StateNode]:
        if parent is None:
            return [self.root, *self._get_configuration(state_value, parent=self.root)]

        if parent.type in ("atomic", "final"):
            if isinstance(state_value, Mapping) and len(state_value) == 0:
                return []
            raise InvalidConfigError(
                f"State node '{parent.id}' of type '{parent.type}' cannot have "
                f"child state value {state_value!r}."
            )

        if parent.type == "compound":
            if isinstance(state_value, str):
                state_node = parent.states.get(state_value)
                if state_node is None:
                    raise InvalidConfigError(f"State node '{state_value}' is missing")
                if state_node.type == "history":
                    raise InvalidConfigError(
                        f"History pseudo-state '{state_value}' cannot be an "
                        "active state."
                    )
                if state_node.type in ("compound", "parallel"):
                    raise InvalidConfigError(
                        f"State node '{state_value}' is a {state_node.type} state "
                        "and requires a nested state value."
                    )
                return [state_node]

            if not isinstance(state_value, Mapping):
                raise InvalidConfigError(
                    f"Invalid state value for '{parent.id}': expected str or "
                    f"mapping, got {type(state_value).__name__}."
                )
            if len(state_value) == 0:
                raise InvalidConfigError(
                    f"Compound state '{parent.id}' requires an active child state."
                )
            if len(state_value) > 1:
                raise InvalidConfigError(
                    f"Compound state '{parent.id}' cannot have multiple active "
                    f"children: {sorted(map(str, state_value))!r}."
                )
            key, child_value = next(iter(state_value.items()))
            if not isinstance(key, str):
                raise InvalidConfigError(
                    f"Invalid state key {key!r} under '{parent.id}': expected str."
                )
            state_node = parent.states.get(key)
            if state_node is None:
                raise InvalidConfigError(f"State node '{key}' is missing")
            if state_node.type == "history":
                raise InvalidConfigError(
                    f"History pseudo-state '{key}' cannot be an active state."
                )
            return [
                state_node,
                *self._get_configuration(child_value, parent=state_node),
            ]

        if parent.type == "parallel":
            if not isinstance(state_value, Mapping):
                raise InvalidConfigError(
                    f"Parallel state '{parent.id}' requires a mapping state value, "
                    f"got {type(state_value).__name__}."
                )
            expected_regions = {
                child.key for child in parent.states.values() if child.type != "history"
            }
            provided_keys: set[str] = set()
            configuration: list[StateNode] = []
            for key, child_value in state_value.items():
                if not isinstance(key, str):
                    raise InvalidConfigError(
                        f"Invalid state key {key!r} under '{parent.id}': expected str."
                    )
                state_node = parent.states.get(key)
                if state_node is None:
                    raise InvalidConfigError(f"State node '{key}' is missing")
                if state_node.type == "history":
                    raise InvalidConfigError(
                        f"History pseudo-state '{key}' cannot be an active state."
                    )
                provided_keys.add(key)
                configuration.append(state_node)
                configuration.extend(
                    self._get_configuration(child_value, parent=state_node)
                )
            missing_regions = expected_regions - provided_keys
            if missing_regions:
                raise InvalidConfigError(
                    f"Parallel state '{parent.id}' is missing active region(s): "
                    f"{sorted(missing_regions)!r}."
                )
            return configuration

        raise InvalidConfigError(
            f"State node '{parent.id}' of type '{parent.type}' cannot contain "
            "active child states."
        )

    @property
    def initial_state(self) -> State[ContextT, EventDataT, OutputT]:
        state, _event, _result = self._initial_transition_core(capture_microsteps=False)
        return state

    def _initial_transition(
        self,
    ) -> tuple[
        State[ContextT, EventDataT, OutputT],
        MacrostepTrace[ContextT, EventDataT, OutputT],
    ]:
        state, init_event, result = self._initial_transition_core(
            capture_microsteps=True
        )
        trace = MacrostepTrace[ContextT, EventDataT, OutputT](
            event=init_event,
            previous_snapshot=None,
            snapshot=state,
            microsteps=self._build_microstep_traces(result.microsteps),
        )
        return state, trace

    def _initial_transition_core(
        self, *, capture_microsteps: bool
    ) -> tuple[
        State[ContextT, EventDataT, OutputT],
        Event[EventDataT],
        MacrostepResult[ContextT, OutputT],
    ]:
        context = self.context_adapter.snapshot(self.context)
        history_value: dict[str, Any] = {}
        result: MacrostepResult[ContextT, OutputT] = initial_event_loop(
            self.root.initial,
            context,
            history_value=history_value,
            context_snapshot=self.context_adapter.snapshot,
            machine_id=self.id,
            max_iterations=self.max_iterations,
            capture_microsteps=capture_microsteps,
        )
        init_event: Event[EventDataT] = Event("xstate.init")

        actions, unknown = self._get_actions(result.actions)
        self._warn_unknown_actions(unknown)

        state = State[ContextT, EventDataT, OutputT](
            configuration=result.configuration,
            context=result.context,
            actions=actions,
            history_value=history_value,
            output=result.output,
        )
        state._exited_states = result.exited_states
        return state, init_event, result


def get_microsteps[ContextT, EventDataT, OutputT](
    machine: Machine[ContextT, EventDataT, OutputT],
    snapshot: State[ContextT, EventDataT, OutputT],
    event: EventInput[EventDataT],
) -> tuple[MicrostepTrace[ContextT, EventDataT, OutputT], ...]:
    """Return immutable microstep traces for one pure machine transition."""
    _state, trace = machine._transition_with_trace(snapshot, event)
    return trace.microsteps


def get_initial_microsteps[ContextT, EventDataT, OutputT](
    machine: Machine[ContextT, EventDataT, OutputT],
) -> tuple[MicrostepTrace[ContextT, EventDataT, OutputT], ...]:
    """Return immutable microstep traces for machine initialization."""
    _state, trace = machine._initial_transition()
    return trace.microsteps
