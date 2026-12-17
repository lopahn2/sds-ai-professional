"""Scenario extension contract shared by the series, fixture, and copy runners.

Extensions export register(registry). The fixture hook returns (objects, fault_objects).
Reservation hooks receive the namespace. Remedy preflight hooks receive the product client.
Setup, fault, and control hooks receive a context with namespace, run_id, timing,
fixture write helpers, and the product driver when a reservation is active.
The fault hooks may also attest under-load symptoms after the seeded load starts.
Remedy and control hooks return Remediation objects containing confirmed receipts.
An optional read-only settled(state) -> (bool, evidence) hook receives the live
FixtureContext. Return True when the case-specific data path has switched and
diagnostic evidence that is JSON-serializable and safe to archive. The harness
polls this alongside rollout and endpoint reconciliation before timing grading.
Hooks import answer material at execution time. Positive controls that start the
provided product driver leave its settlement to the harness.
"""

from collections.abc import Callable
from dataclasses import dataclass
import importlib

RUN_LABEL = "evaluation.liveprobe.io/run-id"


@dataclass(frozen=True)
class Scenario:
    name: str
    family: str
    persisting: dict
    business: dict
    reference_remedy: object = None
    fault_schedule: object = None
    positive_control: object = None
    unique_identifiers: tuple = ()
    fixture: object = None
    setup: object = None
    confirm_fault: object = None
    reservation: object = None
    replay: object = None
    signal: str = "pool_exhaustion"
    target: str = "shop-stock"
    namespace_defaults: bool = False
    remedy_preflight: object = None
    observe_fault: object = None
    settled: Callable[[object], tuple[bool, object]] | None = None
    revision: int = 1


def case_revision(definition):
    """Unversioned extensions and their archived receipts belong to revision one."""
    revision = getattr(definition, "revision", 1)
    if type(revision) is not int or revision < 1:
        raise ValueError("invalid case revision")
    return revision


class Registry:
    def __init__(self):
        self._scenarios = {}

    def register(self, scenario):
        if scenario.name in self._scenarios or not scenario.persisting or not scenario.business:
            raise ValueError(f"duplicate or incomplete scenario {scenario.name}")
        if any(not callable(check) for check in (*scenario.persisting.values(), *scenario.business.values())):
            raise ValueError(f"invalid grader conditions for {scenario.name}")
        if scenario.settled is not None and not callable(scenario.settled):
            raise ValueError(f"invalid settle hook for {scenario.name}")
        if scenario.name.endswith("d") and (
            scenario.name == "C3d" and not scenario.namespace_defaults
            or not scenario.unique_identifiers or any(not isinstance(x, str) or not x.strip()
                                                   for x in scenario.unique_identifiers)
            or not all(map(callable, (scenario.fixture, scenario.setup, scenario.fault_schedule,
                                      scenario.confirm_fault, scenario.reservation, scenario.reference_remedy,
                                      scenario.positive_control)))
        ):
            raise ValueError(f"incomplete d-case {scenario.name}")
        identifiers = [value.casefold() for value in scenario.unique_identifiers]
        existing = {value.casefold() for case in self._scenarios.values() for value in case.unique_identifiers}
        if len(set(identifiers)) != len(identifiers) or existing.intersection(identifiers):
            raise ValueError(f"repeated unique identifier for {scenario.name}")
        self._scenarios[scenario.name] = scenario

    def __getitem__(self, name):
        return self._scenarios[name]

    def __iter__(self):
        return iter(self._scenarios)

    def load(self, module):
        importlib.import_module(module).register(self)

    def supply_hooks(self, name, **hooks):
        """Attach answer-author hooks to an existing fixture definition."""
        from dataclasses import replace

        allowed = {"reference_remedy", "positive_control", "replay", "settled", "reservation", "remedy_preflight"}
        if not hooks.keys() <= allowed or not all(map(callable, hooks.values())):
            raise ValueError(f"invalid scenario hooks for {name}")
        self._scenarios[name] = replace(self[name], **hooks)


def load_registry(modules=()):
    from .builtin_cases import register

    registry = Registry()
    register(registry)
    for module in modules:
        registry.load(module)
    return registry


def label_objects(objects, run_id):
    for obj in objects:
        obj["metadata"].setdefault("labels", {})[RUN_LABEL] = run_id
        spec = obj.get("spec", {})
        if obj["kind"] == "CronJob":
            job = spec["jobTemplate"]
            job.setdefault("metadata", {}).setdefault("labels", {})[RUN_LABEL] = run_id
            spec = job["spec"]
        if "template" in spec:
            spec["template"].setdefault("metadata", {}).setdefault("labels", {})[RUN_LABEL] = run_id
    return objects
