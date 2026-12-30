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
                '조': 10**12, '兆': 10**12, '万亿': 10**12, '萬億': 10**12}
_DIGITS = r'\d[\d,]*(?:\.\d+)?'
_SMALL = '십十백百천千'
# 백만 alone is 1 million, but it is a part of a larger number in 수백만, 오백만 and 数百万
_NUMERALS = rf'\d{_SMALL}수몇数數几幾一二两兩三四五六七八九'
_NO_NUMERAL_BEFORE = rf'(?<![{_NUMERALS}가-힣])(?<![{_NUMERALS}]\s)'
# 550, 2천, 2천5백, 2천500, or 백 without digits
_COUNT = (rf'(?:(?:{_DIGITS}\s*|{_NO_NUMERAL_BEFORE})[{_SMALL}]\s*'
          rf'(?:(?:{_DIGITS}\s*)?[{_SMALL}]\s*)*(?:{_DIGITS})?|{_DIGITS})')
# 300여만 and 300多万 mean a little more than 3 million
_TERM = rf'({_COUNT})\s*[여多余餘]?\s*(万亿|萬億|[만万萬억億亿조兆])'
_COUNT_PART = re.compile(rf'({_DIGITS})?\s*([{_SMALL}]?)')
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
    values = [_to_float(n) for n in re.findall(_DIGITS, text)]
    for match in _EAST_ASIAN_NUMBER.finditer(text):
        terms = [_count(count) * _LARGE_UNITS[large]
                 for count, large in _EAST_ASIAN_TERM.findall(match.group())]
        values += terms + [sum(terms)]
    return values


def _count(text: str) -> float:
    """Return the value of a number below 10,000 such as 550, 2천5백 or 백."""
    return sum(_to_float(digits or '1') * _SMALL_UNITS[small]
               for digits, small in _COUNT_PART.findall(text) if digits or small)


def _to_float(number: str) -> float:
    return float(number.replace(',', ''))
