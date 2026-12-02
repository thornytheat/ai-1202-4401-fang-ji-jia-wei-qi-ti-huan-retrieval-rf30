from collections import defaultdict
from unicodedata import category

from .contracts import GripperTermsLexeme, fold


def tokenize(text):
    source = []
    for position, character in enumerate(text):
        if source and (category(character).startswith('M') or character in '\ufe0f\u200d'):
            begin, _, fragment = source[-1]
            source[-1] = (begin, position + 1, fragment + character)
        else:
            source.append((position, position + 1, character))
    tokens = []
    word = []
    for start, end, fragment in source:
        for character in fold(fragment):
            alphabet = character.isascii() and character.isalnum()
            if alphabet:
                word.append((character, start, end))
                continue
            if word:
                tokens.append(GripperTermsLexeme(''.join(char for char, _, _ in word), word[0][1], word[-1][2]))
                word.clear()
            if character.isalnum() or category(character).startswith('S'):
                tokens.append(GripperTermsLexeme(character, start, end))
    if word:
        tokens.append(GripperTermsLexeme(''.join(char for char, _, _ in word), word[0][1], word[-1][2]))
    # A compatibility glyph can expand into several characters at the same offset.
    return tuple(tokens)


def token_values(text):
    return tuple(token.text for token in tokenize(text))


def match_table(tokens, rules):
    by_head = defaultdict(list)
    for rule in rules:
        fragment = token_values(rule.source)
        if fragment:
            by_head[fragment[0]].append((fragment, rule))
    texts = [token.text for token in tokens]
    proposal_result = defaultdict(list)
    for at, text in enumerate(texts):
        for fragment, rule in by_head.get(text, ()):
            end = at + len(fragment)
            # Never start or end in only part of a compatibility expansion.
            if (tuple(texts[at:end]) != fragment or
                    (at and tokens[at-1].end > tokens[at].start) or
                    (end < len(tokens) and tokens[end-1].end > tokens[end].start)):
                continue
            proposal_result[at].append((end, rule))
    return proposal_result


def compile_rules(maintenance_book_rows):
    active = {}
    for rule in maintenance_book_rows:
        signature = (rule.scope, token_values(rule.source))
        old = active.get(signature)
        if old is None or (-rule.priority, rule.target, rule.source) < (-old.priority, old.target, old.source):
            active[signature] = rule
    return tuple(active[k] for k in sorted(active))


def rewrite_spans(tokens, rules):
    """Give the longest contiguous local phrase precedence at its first occurrence."""
    table = match_table(tokens, rules)
    spans = []
    position = 0
    while position < len(tokens):
        choices = table.get(position)
        if not choices:
            position += 1
            continue
        tail, alias = min(choices, key=lambda pair: (-pair[0], -pair[1].priority, pair[1].target))
        spans.append((tokens[position].start, tokens[tail - 1].end, alias.target))
        position = tail
    return spans
