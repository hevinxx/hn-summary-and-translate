"""Tests for the translation checks."""

from unittest.mock import Mock

import pytest

from src.llm import LLMError, LLMTranslator, UnusableOutputError
from src.translation_check import find_problem

LISTENERS = 'falling from 17.3 million in June to 5.5 million in December'


@pytest.mark.parametrize('source,translation,target', [
    ('particle rendering', '파티クル 렌더링', 'ko'),
    ('a cyber incident', 'サイバーインцидент', 'ja'),
    ('a cyber incident', '网络インシデント', 'zh-CN'),
    ('a cyber incident', 'ein 사고', 'de'),
    (LISTENERS, '1,730万人から5,500万人に急減した', 'ja'),
    ('$1.5 billion', '1억 5천만 달러', 'ko'),
    ('153 million licenses', '1530 万份', 'zh-CN'),
    ('$1.5 trillion', '1.5万美元', 'zh-CN'),
    ('$1.5 trillion', '1.5亿美元', 'zh-CN'),
    ('1 million people', '5백만 명', 'ko'),
    ('1 million people', '5 백만 명', 'ko'),
    ('1 million people', '오백만 명', 'ko'),
    ('1 million people', '수백만 명', 'ko'),
    ('1 million people', '수 백만 명', 'ko'),
    ('1 million people', '몇백만 명', 'ko'),
    ('1 million people', '数百万人', 'ja'),
    ('1 million people', '几百万人', 'zh-CN'),
    ('1 million people', '三百万人', 'zh-CN'),
    ('10 million people', '수천만 명', 'ko'),
    ('$5 million', '2천5백만 달러', 'ko'),
    ('3 million people', '300여 명', 'ko'),
    ('3 million people', '30多万人', 'zh-CN'),
])
def test_errors_are_found(source, translation, target):
    """Errors seen in published feeds, and similar ones."""
    assert find_problem(source, translation, target)


@pytest.mark.parametrize('source,translation,target', [
    ('particle rendering', '파티클 렌더링(GPU)', 'ko'),
    ('Baidu released a model', '바이두(百度)가 모델을 공개했다', 'ko'),
    ('The word 머무르 means stay', '머무르は「とどまる」という意味', 'ja'),
    ('Masahiro Hara', '原昌宏・デンソーウェーブ', 'ja'),
    ('an incident', 'инцидент', 'ru'),
    ('an incident', 'சம்பவம்', 'ta'),
    (LISTENERS, '1,730만 명에서 550만 명으로', 'ko'),
    (LISTENERS, '1,730万人から550万人に', 'ja'),
    (LISTENERS, '从 1730 万跌至 550 万', 'zh-CN'),
    ('153 million licenses', '1억 5,300만 개', 'ko'),
    ('153 million licenses', '1.53 亿份', 'zh-CN'),
    ('$20 million', '2천만 달러', 'ko'),
    ('$1.5 trillion', '1조 5천억 달러', 'ko'),
    ('$1.5 trillion', '1.5万亿美元', 'zh-CN'),
    ('$1.5 trillion', '1.5 萬億美元', 'zh-TW'),
    ('1 million people', '백만 명', 'ko'),
    ('1 million people', '약 백만 명', 'ko'),
    ('1 million people', '百万人', 'ja'),
    ('1 million people', '超过百万人', 'zh-CN'),
    ('1 billion people', '十亿人', 'zh-CN'),
    ('$25 million', '2천5백만 달러', 'ko'),
    ('$25 million', '2천500만 달러', 'ko'),
    ('$125 million', '1억 2천5백만 달러', 'ko'),
    ('3 million people', '300여만 명', 'ko'),
    ('3 million people', '300多万人', 'zh-CN'),
    ('2 million rows', '2,000,000개 행', 'ko'),
    ('the 5 Million Dollar Homepage', '5 Million Dollar Homepage', 'ko'),
    ('17.3 million', '17,3 Millionen', 'de'),
])
def test_correct_translations_pass(source, translation, target):
    """Correct translations are not requested again."""
    assert find_problem(source, translation, target) is None


def translator(answers, fallback=None):
    """Create a Korean translator whose model gives these answers."""
    client = Mock(provider='gemini')
    client.complete.side_effect = answers
    return LLMTranslator(client, 'en', 'ko', fallback), client


def test_second_answer_is_used():
    """One more request fixes a random error, without the fallback."""
    fallback = Mock()
    subject, client = translator(['파티クル', '파티클'], fallback)
    assert subject.translate('particle') == '파티클'
    assert client.complete.call_count == 2
    fallback.translate.assert_not_called()


def test_fallback_after_two_wrong_answers():
    """The fallback translates the text, and the item is held if it fails too."""
    fallback = Mock()
    fallback.translate.return_value = '입자'
    subject, client = translator(['파티クル'] * 2, fallback)
    assert subject.translate('particle') == '입자'
    assert client.complete.call_count == 2

    fallback.translate.side_effect = RuntimeError('429')
    subject, _ = translator(['파티クル'] * 2, fallback)
    with pytest.raises(UnusableOutputError) as error:
        subject.translate('particle')
    assert not error.value.stops_run


def test_exhausted_quota_on_the_second_request():
    """An error that stops the run is not hidden by the fallback."""
    subject, _ = translator(['파티クル', LLMError('HTTP 429', stops_run=True)], Mock())
    with pytest.raises(LLMError) as error:
        subject.translate('particle')
    assert error.value.stops_run
