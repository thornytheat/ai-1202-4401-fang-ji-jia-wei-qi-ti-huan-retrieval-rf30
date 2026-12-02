from dataclasses import dataclass, field
from math import isfinite


@dataclass(frozen=True)
class PartRecallMatch:
    part_number: str
    strengths: tuple[tuple[str, float], ...]
    relevance: float
    coverage: float

    def describe(self):
        return {'relevance': round(self.relevance, 8), 'coverage': round(self.coverage, 6),
                'channels': {spare_name: round(survey_value, 6) for spare_name, survey_value in self.strengths}}


@dataclass(frozen=True)
class PartRecallRetrieval:
    matches: tuple[PartRecallMatch, ...]
    context_key: str
    channels: dict[str, int]
    reason: str | None
    diagnostics: dict = field(default_factory=dict)


def valid_scores(scores, caliper_permitted):
    return {spare_reference: survey_value for spare_reference, survey_value in scores.items() if spare_reference in caliper_permitted
            and isfinite(survey_value) and survey_value > 0}
