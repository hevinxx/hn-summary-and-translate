"""Checks that find common LLM translation errors without another request."""

import re
from typing import List, Optional

SCRIPTS = {
    'Hangul': '\u1100-\u11ff\u3131-\u318e\uac00-\ud7a3',
    'Kana': '\u3041-\u3096\u30a1-\u30fa',
    'Han': '\u3400-\u4dbf\u4e00-\u9fff',
    'Cyrillic': '\u0400-\u04ff',
    'Arabic': '\u0600-\u06ff',
    'Thai': '\u0e00-\u0e7f',
    'Devanagari': '\u0900-\u097f',
    'Hebrew': '\u0590-\u05ff',
}

# Scripts of a language besides Latin. Languages that are not listed are not checked.
LANGUAGE_SCRIPTS = {
    'ko': {'Hangul'}, 'ja': {'Kana', 'Han'}, 'zh': {'Han'},
    'ru': {'Cyrillic'}, 'uk': {'Cyrillic'},
    **{code: set() for code in ('de', 'en', 'es', 'fr', 'id', 'it', 'nl', 'pl', 'pt', 'tr', 'vi')},
}

_ENGLISH_SCALES = {'million': 10**6, 'billion': 10**9, 'trillion': 10**12}
_ENGLISH_NUMBER = re.compile(r'(?<![\d.,])(\d[\d,]*(?:\.\d+)?)[\s-]+(million|billion|trillion)\b',
                             re.IGNORECASE)

# Korean, Japanese and Chinese count in units of 10,000: 5.5 million is 550만 or 550万
_SMALL_UNITS = {'': 1, '십': 10, '十': 10, '백': 100, '百': 100, '천': 1000, '千': 1000}
_LARGE_UNITS = {'만': 10**4, '万': 10**4, '萬': 10**4, '억': 10**8, '億': 10**8, '亿': 10**8,
                '조': 10**12, '兆': 10**12}
_TERM = r'(\d[\d,]*(?:\.\d+)?)\s*([십十백百천千]?)\s*([만万萬억億亿조兆])'
_EAST_ASIAN_TERM = re.compile(_TERM)
_EAST_ASIAN_NUMBER = re.compile(rf'{_TERM}(?:\s*{_TERM})*')


def find_problem(source: str, translation: str, target: str) -> Optional[str]:
    """Return a description of the first problem, or None if no check fails."""
    language = target.lower().split('-')[0]
    return _foreign_script(source, translation, language) or _wrong_number(source, translation, language)


def _foreign_script(source: str, translation: str, language: str) -> Optional[str]:
    """Find a script that neither the target language nor the source text uses."""
    if language not in LANGUAGE_SCRIPTS:
        return None
    # Original names are often added in parentheses
    text = re.sub(r'[(（][^()（）]*[)）]', '', translation)
    for script, characters in SCRIPTS.items():
        if script in LANGUAGE_SCRIPTS[language] or re.search(f'[{characters}]', source):
            continue
        if re.search(f'[{characters}]', text):
            return f"contains {script} characters"
    return None


def _wrong_number(source: str, translation: str, language: str) -> Optional[str]:
    """Find a number in millions or more whose value is missing in the translation."""
    if language not in ('ko', 'ja', 'zh'):
        return None
    values = _east_asian_values(translation)
    for number, scale in _ENGLISH_NUMBER.findall(source):
        expected = _to_float(number) * _ENGLISH_SCALES[scale.lower()]
        if any(abs(value - expected) <= expected * 0.001 for value in values):
            continue
        if re.search(rf'(?<![\d.,]){re.escape(number)}\s*{scale}', translation, re.IGNORECASE):
            continue  # Kept in English, for example in a product name
        return f"does not contain the value of '{number} {scale}'"
    return None


def _east_asian_values(text: str) -> List[float]:
    """Return the values of numbers such as 1억 5,300만, and the digits-only numbers."""
    values = [_to_float(n) for n in re.findall(r'\d[\d,]*(?:\.\d+)?', text)]
    for match in _EAST_ASIAN_NUMBER.finditer(text):
        terms = [_to_float(number) * _SMALL_UNITS[small] * _LARGE_UNITS[large]
                 for number, small, large in _EAST_ASIAN_TERM.findall(match.group())]
        values += terms + [sum(terms)]
    return values


def _to_float(number: str) -> float:
    return float(number.replace(',', ''))
