"""Typed view of the observation contract (schema_version 1.0), the consumer's only input.

Every vocabulary below -- cores, procedures, sources, severities -- is read from the bundled JSON Schema
(consumer/contract/observation-v1.schema.json, a byte-identical copy of the analytics-service contract), so this
package names no core, NF, metric or backend query of its own. An answer that does not validate is rejected
whole: a consumer never guesses the meaning of a malformed field.
"""
import json
from dataclasses import dataclass
from pathlib import Path

import jsonschema

SCHEMA_PATH = Path(__file__).resolve().parent / 'contract' / 'observation-v1.schema.json'
SCHEMA = json.loads(SCHEMA_PATH.read_text())
_DEFS = SCHEMA['$defs']
SCHEMA_VERSION = SCHEMA['properties']['schema_version']['const']
CORES = tuple(_DEFS['core']['enum'])
PROCEDURES = tuple(_DEFS['procedureItem']['properties']['procedure']['enum'])
PROCEDURE_OUTCOMES = tuple(_DEFS['procedureItem']['properties']['outcome']['properties']['status']['enum'])
SOURCES = tuple(_DEFS['source']['enum'])
LOG_SEVERITIES = tuple(_DEFS['logEventsData']['properties']['severity_filter']['anyOf'][0]['enum'])
AVAILABILITY = tuple(_DEFS['availability']['enum'])
OBSERVED = ('available', 'stale')
OBSERVATION_STATUSES = tuple(SCHEMA['properties']['status']['enum'])
_VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)


class ContractViolation(ValueError):
    """The analytics-service answered something that is not a valid observation of the expected kind."""


@dataclass(frozen=True)
class Observation:
    observation_type: str
    core: str
    subject_kind: str
    subject_name: str
    window: str
    status: str
    partial: bool
    observed_at: str
    unavailable_sources: tuple
    limitations: tuple
    data: dict
    document: dict


def contract_errors(document):
    """Schema violations of one answer, as short deterministic strings (empty when valid)."""
    errors = sorted(_VALIDATOR.iter_errors(document), key=lambda e: (list(map(str, e.path)), e.message))
    return ['%s: %s' % ('/'.join(map(str, e.path)) or '$', e.message[:200]) for e in errors]


def parse(document, expected_type, expected_core):
    """Validated Observation of `expected_type` for `expected_core`, or ContractViolation."""
    errors = contract_errors(document)
    if errors:
        raise ContractViolation('answer violates the observation contract %s: %s' % (SCHEMA_VERSION, '; '.join(errors[:3])))
    if document['observation_type'] != expected_type:
        raise ContractViolation('expected observation_type %r, got %r' % (expected_type, document['observation_type']))
    if document['core'] != expected_core:
        raise ContractViolation('answer for core %r while %r was requested' % (document['core'], expected_core))
    return Observation(
        observation_type=document['observation_type'], core=document['core'], subject_kind=document['subject']['kind'],
        subject_name=document['subject']['name'], window=document['window'], status=document['status'],
        partial=document['partial'], observed_at=document['observed_at'], unavailable_sources=tuple(document['unavailable_sources']),
        limitations=tuple((l['code'], l['message']) for l in document['limitations']), data=document['data'], document=document)
