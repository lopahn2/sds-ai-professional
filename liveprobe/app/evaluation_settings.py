"""Read-only evaluation evidence from the configuration a product process is using."""

import hashlib
import json

from pydantic_core import to_jsonable_python


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _canonical_config(value):
    if isinstance(value, dict):
        return {key: _canonical_config(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        items = [_canonical_config(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(to_jsonable_python(item), sort_keys=True))
    if isinstance(value, (list, tuple)):
        return [_canonical_config(item) for item in value]
    return value


def config_fingerprint(cfg):
    # Python mode retains set types; convert them before JSON serialization loses that information.
    return fingerprint(to_jsonable_python(_canonical_config(cfg.model_dump(mode="python"))))


def profile_limits(cfg):
    return {
        "autonomy": cfg.autonomy.model_dump(include={"max_loops", "max_minutes", "same_cause_limit"}),
        "workflows": cfg.workflows.model_dump(include={"deadline_s", "max_cost_usd", "max_agent_calls",
                                                        "incident_max_cost_usd", "incident_max_attempts",
                                                        "incident_deadline_s"}),
    }


def evaluation_idle(session):
    from sqlalchemy import select

    from .evalrun import FINAL_INCIDENTS, QUARANTINE_PREFIX
    from .models import Incident, Setting

    active = session.scalar(select(Incident.id).where(Incident.evaluation_run_id.is_not(None),
                            Incident.status.not_in(FINAL_INCIDENTS)).limit(1))
    quarantine = session.scalar(select(Setting.key).where(Setting.key.startswith(QUARANTINE_PREFIX)).limit(1))
    return active is None and quarantine is None


def runtime_status(cfg, settings):
    from sqlalchemy import select

    from . import db, remediation_plans
    from .dependency_exec import ENABLED_WRITE_TYPES
    from .eval_corpus import _active_entries, epoch_state, required_sources
    from .models import Setting
    from .rag_tuning import SETTING_ACTIVE, current_config
    from .resolution_memory import past_analysis_enabled

    config_hash = config_fingerprint(cfg)
    with db.session() as session:
        overrides = {row.key: row.value for row in session.scalars(select(Setting).where(
            Setting.key.in_((remediation_plans.SETTING, SETTING_ACTIVE, "group_model_settings", "rag_past_analysis"))))}
        runtime = {"rag": current_config(session).key(), "autonomy": remediation_plans.flags(session),
                   "safe_mode": remediation_plans.safe_mode(), "dependency_write_types": sorted(ENABLED_WRITE_TYPES),
                   "embedding_model": settings.embedding_model, "policy_profile": settings.policy_profile}
        past_analysis = past_analysis_enabled(session)
        entries = [row for row in _active_entries(session, epoch_state(session))
                   if row["kind"] in ("runbook", "public_doc", "reference_guide")]
        idle = evaluation_idle(session)

    return {"settings_hash": fingerprint([config_hash, overrides, past_analysis, runtime]),
            "config_hash": config_hash, "provider": cfg.llm.provider, "idle": idle,
            "evaluation_profile": profile_limits(cfg), "past_analysis_enabled": past_analysis,
            "namespaces": cfg.history_namespaces, "general_documents": entries, "required_sources": sorted(required_sources()),
            "prices": cfg.llm.prices, "settings": {**runtime, "past_analysis_enabled": past_analysis,
                "dependency_services": [service.model_dump(mode="json", exclude={"secret_name"})
                                        for service in cfg.autonomy.dependency_services]}}
