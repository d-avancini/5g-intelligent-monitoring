"""Request/response models of `POST /v1/query` (services/README.md, "API").

The response shape is the same for every outcome (`status`: answered | clarification_needed | refused |
error), so a client never has to special-case missing keys.
"""
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Core = Literal['free5gc', 'oai', 'all']
Confidence = Literal['high', 'medium', 'low']


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(min_length=3, max_length=2000)
    core: Optional[Core] = None
    window: Optional[str] = Field(default=None, pattern=r'^[1-9][0-9]{0,3}[smhd]$')


class Fact(BaseModel):
    statement: str
    tool_call_ids: list[str] = []


class Interpretation(BaseModel):
    statement: str
    basis: str = ''


class Hypothesis(BaseModel):
    """A possible explanation, never presented as a proven cause (services/README.md, "Diagnostic flow")."""
    model_config = ConfigDict(extra='ignore')
    statement: str
    confidence: Confidence = 'low'
    supporting_evidence: list[str] = []
    contradicting_evidence: list[str] = []
    missing_evidence: list[str] = []


class Recommendation(BaseModel):
    """A suggestion proposed by the model: accepted only when it names an item a playbook actually returned."""
    model_config = ConfigDict(extra='ignore')
    statement: str
    playbook_id: Optional[str] = None
    playbook_version: Optional[int] = None
    item_id: Optional[str] = None


class FinalAnswer(BaseModel):
    """What the model must return (validated, extra keys ignored)."""
    model_config = ConfigDict(extra='ignore')
    answer: str
    language: str = ''
    confidence: Confidence = 'low'
    observed_facts: list[Fact] = []
    interpretation: list[Interpretation] = []
    unavailable_sources: list[str] = []
    limitations: list[str] = []
    needs_clarification: bool = False
    clarification_question: Optional[str] = None
    hypotheses: list[Hypothesis] = []
    recommendations: list[Recommendation] = []


# language = language of `answer` (always 'en', equal to output_language); input_language = language detected in the question
RESPONSE_KEYS = ('status', 'answer', 'language', 'input_language', 'output_language', 'scope', 'confidence', 'observed_facts', 'interpretation', 'hypotheses', 'evidence',
                 'unavailable_sources', 'limitations', 'limitations_detail', 'recommendations', 'assessment', 'tools_used', 'grounding',
                 'model', 'error', 'request_id', 'generated_at')
