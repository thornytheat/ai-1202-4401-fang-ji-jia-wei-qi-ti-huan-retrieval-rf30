from dataclasses import dataclass
import unicodedata

from ..storage import Problem, key, whole


def fold(text):
    return unicodedata.normalize('NFKC', text).casefold()


@dataclass(frozen=True)
class GripperTermsLexeme:
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class GripperTermsAlias:
    source: str
    target: str
    priority: int
    scope: str

    @classmethod
    def read(cls, worksheet_form):
        if not isinstance(worksheet_form, dict):
            raise Problem('invalid_alias', 'alias entries must be objects')
        source = ' '.join(fold(key(worksheet_form.get('source'), 'source')).split())
        caliper_target = ' '.join(fold(key(worksheet_form.get('target'), 'target')).split())
        if source == caliper_target:
            raise Problem('identity_alias', source)
        priority = whole(worksheet_form.get('priority', 0), 'priority', 0, 999)
        scope = key(worksheet_form.get('scope', '*'), 'scope')
        return cls(source, caliper_target, priority, scope)


@dataclass(frozen=True)
class GripperTermsInquiry:
    text: str
    terms: tuple[str, ...]
    context_terms: tuple[str, ...]
    anchors: tuple[str, ...]
    excluded: tuple[str, ...]
    replacements: tuple[tuple[int, int, str], ...]
    edition: dict
    continuation: bool = False
