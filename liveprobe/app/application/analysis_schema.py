"""Application model output contracts. Commands, build images and targets are server-owned."""
from .team_policy import ROLES, TIERS, TEMPLATES

CITATION = {'type': 'object', 'properties': {'ref': {'type': 'string'}, 'quote': {'type': 'string'}},
            'required': ['ref', 'quote'], 'additionalProperties': False}
CITATIONS = {'type': 'array', 'items': CITATION, 'minItems': 1, 'maxItems': 20}


def schema(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


CLASSIFIER = schema({'level': {'type': 'integer', 'minimum': 1, 'maximum': 3},
    'risk': {'type': 'string', 'enum': ['low', 'medium', 'high']}, 'reason_ko': {'type': 'string'},
    'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1}, 'citations': CITATIONS})
# Older classifier outputs can omit the proposal; the worker still enforces the team floors.
CLASSIFIER['properties']['team'] = {'type': 'object', 'additionalProperties': False,
    'required': ['template', 'roles', 'why_ko'], 'properties': {
        'template': {'type': 'string', 'enum': list(TEMPLATES)},
        'roles': {'type': 'array', 'minItems': 1, 'maxItems': 5, 'items': schema({
            'role': {'type': 'string', 'enum': list(ROLES)},
            'purpose_ko': {'type': 'string', 'maxLength': 200},
            'tier': {'type': 'string', 'enum': list(TIERS)}})},
        'why_ko': {'type': 'string', 'maxLength': 400}}}
ANALYSIS = schema({'summary_ko': {'type': 'string'}, 'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
    'fixable': {'type': 'boolean'}, 'unresolved': {'type': 'array', 'items': {'type': 'string'}}, 'citations': CITATIONS})
REVIEW = schema({'summary_ko': {'type': 'string'}, 'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
    'accepted': {'type': 'boolean'}, 'unresolved': {'type': 'array', 'items': {'type': 'string'}}, 'citations': CITATIONS})
CAUSE_CANDIDATE = schema({
    'cause_ko': {'type': 'string', 'minLength': 1, 'maxLength': 300},
    'evidence_refs': {'type': 'array', 'items': {'type': 'string', 'minLength': 1},
                      'minItems': 1, 'maxItems': 8},
})
# Optional observations have no effect on acceptance. Only unresolved blockers stop execution.
for role_schema in (ANALYSIS, REVIEW):
    role_schema['properties']['follow_up'] = {'type': 'array', 'items': {'type': 'string'}}
    role_schema['properties']['cause_candidates'] = {'type': 'array', 'maxItems': 3, 'items': CAUSE_CANDIDATE}

# 2026-11-28 독립 검증: the verifier judges every cause candidate on its own (supported / refuted / unconfirmed),
# so the operator sees which claim the evidence carries and which it does not.
VERIFIER = {**REVIEW, 'properties': {**REVIEW['properties'], 'candidate_verdicts': {'type': 'array', 'maxItems': 3, 'items': schema({
    'index': {'type': 'integer', 'minimum': 0, 'maximum': 2},
    'verdict': {'type': 'string', 'enum': ['supported', 'refuted', 'unconfirmed']},
    'reason_ko': {'type': 'string', 'maxLength': 300}})}}}
# Optional like follow_up and cause_candidates: an output without it still validates; the card then shows the overall verdict.
VERIFIER['required'] = list(REVIEW['required'])

PATCH = schema({'source_snapshot_id': {'type': 'string'}, 'diff': {'type': 'string', 'maxLength': 100000},
    'summary_ko': {'type': 'string'}, 'risk_ko': {'type': 'string'},
    'tests_added': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
    'code_refs': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1}})
