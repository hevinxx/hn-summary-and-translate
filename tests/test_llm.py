"""Tests for LLM providers and API key safety."""

import json
import logging
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer
from unittest.mock import Mock, patch

import pytest
import requests
import yaml

from src import credentials
from src.credentials import (
    KEY_ENV_VARS, MissingKeyError, RedactingFormatter, reject_keys_in_config,
    remove_files_with_secrets
)
from src.llm import (
    PROVIDERS, LLMClient, LLMError, LLMSummarizer, TimeBudget, UnusableOutputError
)
from src.translator import MultiTranslator
from src.utils import load_config

KEY = 'test-key-1234567890'
ROOT = Path(__file__).parent.parent


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    """Set every key to a fake value and never sleep."""
    for name in KEY_ENV_VARS:
        monkeypatch.setenv(name, KEY)
    monkeypatch.setattr('src.llm.time.sleep', Mock())


def response(body=None, status=200, headers=None):
    """Create a mock HTTP response."""
    return Mock(status_code=status, headers=headers or {}, json=Mock(return_value=body),
                text=f'Incorrect API key provided: {KEY}')


def chat(text, reason='stop'):
    """Create a Chat Completions response."""
    return response({'choices': [{'finish_reason': reason, 'message': {'content': text}}]})


@pytest.mark.parametrize('provider', [p for p in PROVIDERS if p not in ('anthropic', 'custom')])
@patch('src.llm.requests.post')
def test_openai_compatible_request(post, provider):
    """The key goes to the provider's own host in a header."""
    post.return_value = chat('<think>hm</think> answer ')
    assert LLMClient(provider, 'm').complete('system', 'text') == 'answer'
    assert post.call_args.args[0] == PROVIDERS[provider].base_url + '/chat/completions'
    assert post.call_args.kwargs['headers'] == {'Authorization': f'Bearer {KEY}'}
    assert KEY not in json.dumps(post.call_args.kwargs['json'])


@patch('src.llm.requests.post')
def test_anthropic_request(post):
    """The Messages API has its own headers, body and response format."""
    post.return_value = response({'stop_reason': 'end_turn', 'content': [
        {'type': 'thinking', 'thinking': ''}, {'type': 'text', 'text': 'answer'}]})
    assert LLMClient('anthropic', 'm').complete('system', 'text') == 'answer'
    assert post.call_args.args[0] == 'https://api.anthropic.com/v1/messages'
    assert post.call_args.kwargs['headers']['x-api-key'] == KEY
    assert post.call_args.kwargs['json']['system'] == 'system'

    post.return_value = response({'stop_reason': 'refusal', 'content': []})
    with pytest.raises(UnusableOutputError):
        LLMClient('anthropic', 'm').complete('system', 'text')


@pytest.mark.parametrize('result', [chat('cut', 'length'), chat(None), chat('x', 'content_filter')])
@patch('src.llm.requests.post')
def test_unusable_output_is_an_error(post, result):
    """Cut off, empty and filtered answers are never published."""
    post.return_value = result
    with pytest.raises(UnusableOutputError):
        LLMClient('openai', 'm').complete('system', 'text')


@pytest.mark.parametrize('status,calls,stops', [
    (400, 1, False), (403, 1, False), (401, 1, True), (402, 1, True), (404, 1, True),
    (307, 1, True), (429, 4, False), (503, 4, False),
])
@patch('src.llm.requests.post')
def test_http_errors(post, status, calls, stops):
    """Only 429 and 5xx are retried, and the response body is not in the error."""
    post.return_value = response(status=status)
    with pytest.raises(LLMError) as error:
        LLMClient('openai', 'm').complete('system', 'text')
    assert post.call_count == calls
    assert error.value.stops_run is stops
    assert KEY not in str(error.value)


@patch('src.llm.requests.post')
def test_retries_are_bounded(post):
    """A long outage or an exhausted quota stops the run's requests."""
    post.side_effect = requests.ReadTimeout('timed out')
    client = LLMClient('openai', 'm')
    for _ in range(4):
        with pytest.raises(LLMError) as error:
            client.complete('system', 'text')
    assert error.value.stops_run
    assert client.retry_count == client.MAX_RETRIES_PER_RUN

    post.reset_mock()
    post.side_effect = [response(status=429, headers={'Retry-After': '3600'})]
    with pytest.raises(LLMError) as error:
        LLMClient('openai', 'm').complete('system', 'text')
    assert error.value.stops_run


@patch('src.llm.requests.post')
def test_rejected_texts_stop_the_run(post):
    """Only 3 different texts rejected since the last success stop the requests."""
    client = LLMClient('openai', 'm')

    def stops(text, status):
        post.return_value = response(status=status)
        with pytest.raises(LLMError) as error:
            client.complete('system', text)
        assert KEY not in str(error.value)
        return error.value.stops_run

    assert not any(stops(text, 403) for text in ['title', 'summary'] * 3)
    post.return_value = chat('answer')
    client.complete('system', 'accepted')
    assert [stops(text, status) for text, status in [('a', 400), ('b', 403), ('c', 400)]] == [
        False, False, True]


@patch('src.llm.requests.post')
def test_time_budget(post, monkeypatch):
    """Clients share the budget, and a retry that does not fit in it is not awaited."""
    clock = Mock()
    clock.monotonic.return_value = 0

    def wait(seconds):
        clock.monotonic.return_value += seconds

    def fail(*_, **__):
        wait(40)
        return response(status=503)

    clock.sleep.side_effect = wait
    monkeypatch.setattr('src.llm.time', clock)
    post.side_effect = fail
    budget = TimeBudget(100)
    # 40 + 5 + 40 seconds, and the wait of 10 seconds still fits; the third request exceeds 100
    with pytest.raises(LLMError, match='HTTP 503.*time limit') as error:
        LLMClient('openai', 'm', budget=budget).complete('system', 'text')
    assert error.value.stops_run
    assert post.call_count == 3
    assert [call.args[0] for call in clock.sleep.call_args_list] == [5, 10]
    assert budget.spent == 135

    with pytest.raises(LLMError, match='time limit') as error:
        LLMClient('gemini', 'm', budget=budget).complete('system', 'text')
    assert error.value.stops_run
    assert post.call_count == 3


def test_redirect_does_not_forward_the_key(monkeypatch):
    """A real redirect is refused, so the second host receives nothing."""
    paths = []

    class Handler(BaseHTTPRequestHandler):
        """Redirects every request."""

        def do_POST(self):  # pylint: disable=invalid-name
            """Record the path and redirect."""
            paths.append(self.path)
            self.send_response(307)
            self.send_header('Location', '/stolen')
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *_):  # pylint: disable=arguments-differ
            """Keep test output clean."""

    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    server = TCPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = LLMClient('custom', 'm', f'http://127.0.0.1:{server.server_address[1]}/v1')
        with pytest.raises(LLMError):
            client.complete('system', 'text')
    finally:
        server.shutdown()
        server.server_close()
    assert paths == ['/v1/chat/completions']


@pytest.mark.parametrize('url', [
    None, 'http://example.com/v1', 'https://user:pass@example.com', 'https://example.com/?key=x',
    'http://localhost.example.com',
])
def test_unsafe_base_url_is_rejected(url):
    """A key is never sent over plain HTTP to a remote host."""
    with pytest.raises(ValueError):
        LLMClient('custom', 'm', url)


def test_base_url_cannot_redirect_a_provider_key():
    """A named provider's key cannot be sent to another host."""
    with pytest.raises(ValueError):
        LLMClient('openai', 'm', 'https://example.com/v1')


def test_missing_and_malformed_keys(monkeypatch):
    """An unset secret is an empty string in GitHub Actions."""
    monkeypatch.setenv('OPENAI_API_KEY', ' \n')
    with pytest.raises(MissingKeyError):
        LLMClient('openai', 'm')
    monkeypatch.setenv('OPENAI_API_KEY', f'{KEY}\nother')
    with pytest.raises(ValueError) as error:
        LLMClient('openai', 'm')
    assert KEY not in str(error.value)
    monkeypatch.delenv('LLM_API_KEY')
    LLMClient('custom', 'm', 'http://localhost:11434/v1')


@pytest.mark.parametrize('config', [
    {'translation': {'api_key': 'x'}},
    {'translation': {'target_languages': [{'openai-api-key': 'x'}]}},
    {'translation': {'model': 'sk-proj-abcdefghijklmnopqrstuvwx'}},
])
def test_key_in_config_is_rejected(config):
    """The error names the setting but does not repeat its value."""
    with pytest.raises(ValueError, match='revoke') as error:
        reject_keys_in_config(config)
    assert 'abcdefghijkl' not in str(error.value)


def test_repository_config_is_valid():
    """The published configuration has supported providers and no key."""
    config = load_config(str(ROOT / 'config.yaml'))
    for section in ('summarization', 'translation'):
        LLMClient(config[section]['provider'], config[section]['model'])


def test_requests_per_minute_is_shared(monkeypatch):
    """Summaries and translations together keep the interval, retries included."""
    clock = [1000.0]
    sent = []
    monkeypatch.setattr('src.llm.time.monotonic', lambda: clock[0])
    monkeypatch.setattr('src.llm.time.sleep', lambda s: clock.__setitem__(0, clock[0] + s))
    results = [chat('a'), response(status=429, headers={'Retry-After': '1'}), chat('b'), chat('c')]
    monkeypatch.setattr('src.llm.requests.post',
                        lambda *_, **__: sent.append(clock[0]) or results.pop(0))
    budget = TimeBudget(seconds=14, requests_per_minute=15)
    first, second = (LLMClient('gemini', 'm', budget=budget) for _ in range(2))
    first.complete('s', 't')
    second.complete('s', 't')
    first.complete('s', 't')
    assert [t - sent[0] for t in sent] == [0, 4, 8, 12]
    assert budget.spent == 12
    with pytest.raises(LLMError, match='time limit') as error:
        second.complete('s', 't')
    assert error.value.stops_run

    with pytest.raises(ValueError):
        TimeBudget(requests_per_minute=0)


def test_logs_are_redacted():
    """Keys are removed from messages and tracebacks."""
    try:
        raise RuntimeError(f'header {KEY}')
    except RuntimeError as e:
        record = logging.LogRecord('n', logging.ERROR, 'f', 1, 'message %s', (KEY,),
                                   (type(e), e, e.__traceback__))
    output = RedactingFormatter('%(message)s').format(record)
    assert KEY not in output
    assert output.count('***') == 2


def test_generated_file_with_key_is_deleted(tmp_path):
    """Only the file that contains the key is deleted."""
    (tmp_path / 'bad.xml').write_text(f'<a>{KEY}</a>')
    (tmp_path / 'good.xml').write_text('<a/>')
    with pytest.raises(RuntimeError, match='bad.xml') as error:
        remove_files_with_secrets([str(tmp_path)])
    assert KEY not in str(error.value)
    assert [p.name for p in tmp_path.iterdir()] == ['good.xml']


def test_workflow_passes_keys_to_one_step_only():
    """The key names in the code and the workflow match."""
    text = (ROOT / '.github/workflows/update-rss.yml').read_text()
    job = yaml.safe_load(text)['jobs']['update-feeds']
    steps = {s['name']: s for s in job['steps']}
    env = steps['Run RSS translator']['env']
    assert {n for n in env if n.endswith('_API_KEY')} == set(KEY_ENV_VARS)
    assert {p.key_env for p in PROVIDERS.values()} == set(credentials.KEY_ENV_VARS)
    assert len(re.findall(r'secrets\.\w+_API_KEY', text)) == len(KEY_ENV_VARS)


def test_workflow_keeps_the_llm_base_url():
    """The Pages URL replaces only output.base_url."""
    text = (ROOT / '.github/workflows/update-rss.yml').read_text()
    script = re.search(r'sed -i "(.*)" config\.yaml', text).group(1).replace('\\"', '"')
    script = script.replace('${REPO_OWNER}', 'owner').replace('${REPO_NAME}', 'repo')
    config = ('translation:\n  base_url: "https://llm.example.com/v1"\n'
              'output:\n  base_url: "old"\n  keep_days: 7\nother:\n  base_url: "x"\n')
    result = yaml.safe_load(subprocess.run(
        ['sed', script], input=config, capture_output=True, text=True, check=True).stdout)
    assert result['translation']['base_url'] == 'https://llm.example.com/v1'
    assert result['output']['base_url'] == 'https://owner.github.io/repo'
    assert result['other']['base_url'] == 'x'


def test_summarizer_falls_back():
    """The free model is created once, and the LLM is not called after a fatal error."""
    client, factory = Mock(), Mock()
    factory.return_value.summarize.return_value = 'free'
    client.complete.side_effect = ['good', LLMError('once'), LLMError('fatal', stops_run=True)]
    summarizer = LLMSummarizer(client, 150, factory)
    assert summarizer.summarize('a') == 'good'
    factory.assert_not_called()
    assert [summarizer.summarize('a') for _ in range(3)] == ['free'] * 3
    assert client.complete.call_count == 3
    factory.assert_called_once()
    assert summarizer.stop_error == 'fatal'


@patch('src.translator.GoogleWebAPITranslator.translate', return_value='google')
@patch('src.llm.requests.post')
def test_translator(post, _google):
    """Refused texts use Google; an invalid key stops the remaining requests."""
    translator = MultiTranslator(['ko', 'zh-CN'], provider='openai', model='m')
    post.side_effect = [chat('안녕'), chat(None, 'content_filter'), response(status=401)]
    assert translator.translate_text('Hello', 'ko') == '안녕'
    assert translator.translate_text('Hello', 'zh-CN') == 'google'
    assert "'zh-CN'" in post.call_args.kwargs['json']['messages'][0]['content']
    assert translator.failure_count == 0
    assert translator.translate_text('World', 'ko') == 'World'
    assert translator.translate_text('World', 'zh-CN') == 'World'
    assert post.call_count == 3
    assert (translator.failure_count, translator.skipped_count) == (1, 1)
