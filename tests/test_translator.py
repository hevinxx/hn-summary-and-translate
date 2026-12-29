"""Tests for translator module."""

import pytest
from unittest.mock import Mock, patch
import requests
from deep_translator.exceptions import ServerException, TooManyRequests
from src.translator import GoogleWebAPITranslator, MultiTranslator


def make_response(payload, status_code=200):
    """Create a mock HTTP response returning the given JSON payload."""
    response = Mock()
    response.status_code = status_code
    response.json.return_value = payload
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(
            f"{status_code} Error", response=response
        )
    else:
        response.raise_for_status.return_value = None
    return response


class TestGoogleWebAPITranslator:
    """Test cases for GoogleWebAPITranslator class."""

    @patch('src.translator.requests.post')
    def test_joins_sentence_segments(self, mock_post):
        """Test that sentence segments are joined into one translation."""
        mock_post.return_value = make_response([[
            ["첫 문장. ", "First sentence. ", None, None, 3],
            ["두 번째 문장.", "Second sentence.", None, None, 3]
        ], None, "en"])

        translator = GoogleWebAPITranslator(source='en', target='ko')
        result = translator.translate("First sentence. Second sentence.")

        assert result == "첫 문장. 두 번째 문장."
        _, kwargs = mock_post.call_args
        assert kwargs['params']['tl'] == 'ko'
        assert kwargs['data'] == {'q': "First sentence. Second sentence."}

    @patch('src.translator.requests.post')
    def test_raises_on_http_error(self, mock_post):
        """Test that HTTP errors propagate to the caller."""
        mock_post.return_value = make_response(None, status_code=429)

        translator = GoogleWebAPITranslator(source='en', target='ko')
        with pytest.raises(requests.HTTPError):
            translator.translate("Hello")


class TestMultiTranslatorFailureCount:
    """Test cases for MultiTranslator failure tracking."""

    @pytest.fixture
    def translator(self):
        """Create MultiTranslator instance for Korean."""
        return MultiTranslator(target_languages=['ko'], provider='google')

    @patch('src.translator.requests.post')
    def test_success_is_not_counted_as_failure(self, mock_post, translator):
        """Test that a successful translation increments attempts only."""
        mock_post.return_value = make_response([[["안녕", "Hello"]], None, "en"])

        assert translator.translate_text("Hello", 'ko') == "안녕"
        assert translator.attempt_count == 1
        assert translator.failure_count == 0

    @patch('src.translator.requests.post')
    def test_error_returns_original_and_counts_failure(self, mock_post, translator):
        """Test that request errors fall back to the original text."""
        mock_post.return_value = make_response(None, status_code=429)

        assert translator.translate_text("Hello", 'ko') == "Hello"
        assert translator.attempt_count == 1
        assert translator.failure_count == 1

    @patch('src.translator.requests.post')
    def test_same_text_is_not_counted_as_failure(self, mock_post, translator):
        """Test that untranslatable names are not treated as failures."""
        mock_post.return_value = make_response([[["AlphaNIST", "AlphaNIST"]], None, "en"])

        assert translator.translate_text("AlphaNIST", 'ko') == "AlphaNIST"
        assert translator.failure_count == 0

    def test_empty_text_is_not_attempted(self, translator):
        """Test that empty text skips the API call."""
        assert translator.translate_text("", 'ko') == ""
        assert translator.attempt_count == 0


@patch('src.translator.time.sleep')
@patch('src.translator.requests.post')
class TestMultiTranslatorRetry:
    """Test cases for retrying transient errors."""

    OK = [[["안녕", "Hello"]], None, "en"]

    @pytest.fixture
    def translator(self):
        """Create MultiTranslator instance for Korean."""
        return MultiTranslator(target_languages=['ko'], provider='google')

    @pytest.mark.parametrize('error', [
        make_response(None, status_code=500),
        requests.ReadTimeout("timed out"),
        requests.ConnectionError("reset"),
    ])
    def test_transient_error_is_retried(self, mock_post, _sleep, translator, error):
        """Test that a request succeeding on retry is not a failure."""
        mock_post.side_effect = [error, make_response(self.OK)]

        assert translator.translate_text("Hello", 'ko') == "안녕"
        assert translator.failure_count == 0
        assert mock_post.call_count == 2

    def test_429_is_not_retried(self, mock_post, _sleep, translator):
        """Test that an IP block fails immediately."""
        mock_post.return_value = make_response(None, status_code=429)

        assert translator.translate_text("Hello", 'ko') == "Hello"
        assert translator.failure_count == 1
        assert mock_post.call_count == 1

    @pytest.mark.parametrize('error', [
        requests.HTTPError('429', response=Mock(status_code=429)),  # google
        TooManyRequests(),                                          # mymemory
        ServerException(429),                                       # libre
    ])
    def test_429_stops_the_remaining_requests(self, mock_post, _sleep, error):
        """Test that no language sends a request after a 429."""
        translator = MultiTranslator(target_languages=['ko', 'ja'], provider='google')
        mock_post.side_effect = error

        assert translator.translate_text("Hello", 'ko') == "Hello"
        assert translator.translate_text("World", 'ko') == "World"
        assert translator.translate_text("Hello", 'ja') == "Hello"
        assert mock_post.call_count == 1
        assert (translator.attempt_count, translator.failure_count) == (1, 1)
        assert translator.skipped_count == 2

    @pytest.mark.parametrize('error', [
        requests.HTTPError('400', response=Mock(status_code=400)),
        ServerException(500),
    ])
    def test_other_errors_do_not_stop_requests(self, mock_post, _sleep, translator, error):
        """Test that only a 429 stops the remaining requests."""
        mock_post.side_effect = [error, make_response(self.OK)]

        assert translator.translate_text("World", 'ko') == "World"
        assert translator.translate_text("Hello", 'ko') == "안녕"
        assert translator.skipped_count == 0

    def test_retries_are_limited(self, mock_post, _sleep, translator):
        """Test the per-request and per-run retry limits."""
        mock_post.side_effect = requests.ReadTimeout("timed out")

        translator.translate_text("Hello", 'ko')
        assert mock_post.call_count == 1 + translator.MAX_RETRIES

        for _ in range(20):
            translator.translate_text("Hello", 'ko')
        assert translator.failure_count == 21
        assert mock_post.call_count == 21 + translator.MAX_RETRIES_PER_RUN
