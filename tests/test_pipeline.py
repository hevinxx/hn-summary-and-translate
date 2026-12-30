"""End-to-end tests for holding items whose translation failed."""

import json
import sys
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest
import requests
import yaml
from lxml import etree

try:
    import src.summarizer  # noqa: F401
except ImportError:
    # The summarizer is replaced in these tests, so torch is not required
    sys.modules['src.summarizer'] = Mock(Summarizer=type('Summarizer', (), {}))

import main

ALL = {'ko', 'ja'}


class FakeSummarizer:
    """Summarizer that needs no model."""

    def __init__(self, **_):
        pass

    def summarize(self, content):
        """Return a deterministic summary."""
        return f'summary of {content}'


def make_item(name):
    """Create a feed item as returned by RSSFetcher."""
    return {
        'title': f'Title {name}',
        'link': f'https://example.com/{name}',
        'guid': f'https://example.com/{name}',
        'description': 'Comments',
        'published': datetime(2026, 12, 28, 1, 2, 3),
    }


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Return a function that runs the pipeline once and returns the feeds."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'config.yaml').write_text(yaml.dump({
        'general': {'source_feed': 'https://example.com/rss'},
        'summarization': {'model': 'm', 'max_length': 150, 'min_length': 50},
        'translation': {'provider': 'google', 'target_languages': [
            {'code': 'ko', 'name': 'Korean', 'feed_name': 'rss-ko.xml'},
            {'code': 'en', 'name': 'English', 'feed_name': 'rss-en.xml', 'skip_translation': True},
            {'code': 'ja', 'name': 'Japanese', 'feed_name': 'rss-ja.xml'},
        ]},
        'filtering': {'max_items': 30, 'max_age_hours': 24, 'skip_jobs': False},
        'output': {'base_url': 'https://example.com', 'keep_days': 7, 'generate_index': False},
    }))

    def _run(names, blocked=(), status=429, allowed=0, max_items=30, feed_items=None):
        """
        Fail requests for blocked languages after the first `allowed` requests.

        Without feed_items, the config has no such key.
        """
        config = yaml.safe_load((tmp_path / 'config.yaml').read_text())
        config['filtering']['max_items'] = max_items
        config['output'].pop('feed_items', None)
        if feed_items is not None:
            config['output']['feed_items'] = feed_items
        (tmp_path / 'config.yaml').write_text(yaml.dump(config))
        _run.requests = 0

        def translate(self, text):
            _run.requests += 1
            if self.target in blocked and _run.requests > allowed:
                raise requests.HTTPError(str(status), response=Mock(status_code=status))
            return f'[{self.target}] {text}'

        for old in (tmp_path / 'output').glob('*.xml'):
            old.unlink()

        with patch('main.RSSFetcher') as fetcher, \
                patch('main.Summarizer', FakeSummarizer), \
                patch('main.RateLimiter'), \
                patch('main.batch_scrape') as scrape, \
                patch('src.translator.GoogleWebAPITranslator.translate', translate):
            scrape.side_effect = lambda urls, **_: {u: f'body {u}' for u in urls}
            fetcher.return_value.fetch_feed.return_value = [make_item(n) for n in names]
            main.HNRSSTranslator('config.yaml').run()
            _run.scraped = [u for call in scrape.call_args_list for u in call.args[0]]

        feeds = {}
        for lang in ('ko', 'en', 'ja'):
            root = etree.parse(str(tmp_path / 'output' / f'rss-{lang}.xml'))
            feeds[lang] = [i.findtext('title') for i in root.iter('item')]
        return feeds

    return _run


def test_blocked_item_is_held_and_published_later(run, tmp_path):
    """Held items are translated even after they leave the source feed."""
    run(['a'])
    feeds = run(['b'], blocked=ALL)
    assert feeds['ko'] == ['[ko] Title a']  # cached translation, not English
    assert feeds['ja'] == ['[ja] Title a']
    assert feeds['en'] == ['Title b', 'Title a']

    feeds = run([])
    assert feeds['ko'] == ['[ko] Title b', '[ko] Title a']
    assert feeds['ja'] == ['[ja] Title b', '[ja] Title a']
    assert run.scraped == []  # the stored summary is reused
    assert '[ko] summary of body' in (tmp_path / 'output/rss-ko.xml').read_text()
    assert json.loads((tmp_path / 'cache/pending_items.json').read_text()) == {}


def test_only_the_failed_language_is_held(run):
    """A failure in one language does not delay the others."""
    run(['a'])
    feeds = run(['b'], blocked={'ja'}, status=400)
    assert feeds['ko'] == ['[ko] Title b', '[ko] Title a']
    assert feeds['ja'] == ['[ja] Title a']
    assert run(['b'])['ja'] == ['[ja] Title b', '[ja] Title a']


def test_held_items_expire(run, tmp_path):
    """Repeated failures keep the first failure time, so items expire."""
    run(['a'])
    run(['b'], blocked=ALL)
    path = tmp_path / 'cache/pending_items.json'
    first = json.loads(path.read_text())
    run(['c'], blocked=ALL)
    second = json.loads(path.read_text())
    key = 'https://example.com/b'
    assert len(second) == 2
    assert second[key]['processed_at'] == first[key]['processed_at']

    for item in second.values():
        item['processed_at'] = (datetime.now() - timedelta(days=8)).isoformat()
    path.write_text(json.dumps(second))
    assert run(['a'], blocked=ALL)['ko'] == ['[ko] Title a']
    assert json.loads(path.read_text()) == {}


def test_restored_items_have_rfc822_dates(run, tmp_path):
    """Dates restored from the JSON cache are formatted for RSS."""
    run(['a'])
    run(['b'], blocked=ALL)
    run([])
    root = etree.parse(str(tmp_path / 'output/rss-ko.xml'))
    assert root.findtext('.//item/pubDate') == 'Mon, 28 Dec 2026 01:02:03 +0000'


def test_429_stops_requests_and_holds_skipped_items(run, tmp_path, monkeypatch, capsys):
    """Items skipped after a 429 are held, never published in English."""
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    run(['a'])
    feeds = run(['b', 'c', 'd'], blocked=ALL)
    assert run.requests == 1
    assert feeds['ko'] == ['[ko] Title a']
    assert feeds['ja'] == ['[ja] Title a']
    assert feeds['en'] == ['Title b', 'Title c', 'Title d', 'Title a']
    assert len(json.loads((tmp_path / 'cache/pending_items.json').read_text())) == 3
    assert '::warning title=Translation failed::' in capsys.readouterr().out


def test_429_in_the_middle_of_a_run(run, monkeypatch, capsys):
    """Items translated before the 429 are published, the rest are held."""
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    # 2 texts x 2 languages for item a, then the title of item b in Korean
    feeds = run(['a', 'b', 'c'], blocked=ALL, allowed=5)
    assert run.requests == 6
    assert feeds['ko'] == ['[ko] Title a']
    assert feeds['ja'] == ['[ja] Title a']
    assert '::warning' not in capsys.readouterr().out

    feeds = run(['a', 'b', 'c'])
    assert feeds['ko'][:2] == ['[ko] Title b', '[ko] Title c']


def test_held_items_over_the_limit_are_all_published(run, tmp_path):
    """Every item is published in every language while new items keep arriving."""
    run(['seed'])
    names = []
    published = {'ko': set(), 'en': set(), 'ja': set()}

    def step(i, **kwargs):
        # A full feed of new items on every run is the worst case
        new = [f'{i}-{n}' for n in range(4)]
        names.extend(new)
        feeds = run(new, max_items=4, feed_items=4, **kwargs)
        for lang, titles in feeds.items():
            assert len(titles) <= 4
            published[lang].update(titles)

    for i in range(3):
        step(i, blocked=ALL)
    outage_names = list(names)
    # At least 2 held items are processed per run, so 12 need at most 6 runs
    for i in range(3, 9):
        step(i)
    assert {f'[ko] Title {n}' for n in outage_names} <= published['ko']
    assert {f'[ja] Title {n}' for n in outage_names} <= published['ja']

    path = tmp_path / 'cache/pending_items.json'
    while json.loads(path.read_text()):
        for lang, titles in run([], max_items=4, feed_items=4).items():
            assert len(titles) <= 4
            published[lang].update(titles)
    assert {f'[ko] Title {n}' for n in names} <= published['ko']
    assert {f'[ja] Title {n}' for n in names} <= published['ja']
    assert {f'Title {n}' for n in names} <= published['en']
    # Items postponed before they were summarized still get a summary
    processed = json.loads((tmp_path / 'cache/processed_items.json').read_text())
    assert all(processed[f'https://example.com/{n}']['summary'] for n in names)


def test_held_items_are_merged_with_cached_items(run):
    """Without new items, feeds contain held and cached items without duplicates."""
    run(['a', 'b'])
    run(['c'], blocked={'ja'}, status=400)

    feeds = run([], blocked={'ja'}, status=400)
    assert feeds['ko'][0] == '[ko] Title c'
    assert sorted(feeds['ko']) == ['[ko] Title a', '[ko] Title b', '[ko] Title c']
    assert sorted(feeds['en']) == ['Title a', 'Title b', 'Title c']
    assert sorted(feeds['ja']) == ['[ja] Title a', '[ja] Title b']

    feeds = run([])
    assert sorted(feeds['ja']) == ['[ja] Title a', '[ja] Title b', '[ja] Title c']
    assert len(run(['a'], feed_items=2)['ko']) == 2


def test_feeds_keep_recent_items(run):
    """New items do not replace the items that readers may not have read yet."""
    run(['a', 'b'])
    run(['c'])
    feeds = run(['d'], feed_items=3)
    assert feeds['ko'][:2] == ['[ko] Title d', '[ko] Title c']
    for titles in feeds.values():
        assert len(titles) == 3
    assert set(run(['d'])['en']) == {'Title a', 'Title b', 'Title c', 'Title d'}


def test_feed_size_is_separate_from_the_processing_limit(run):
    """Two runs with many new items lose nothing, and a run still processes max_items."""
    first = [f'a{n}' for n in range(25)]
    second = [f'b{n}' for n in range(25)]
    run(first)
    feeds = run(second)  # no feed_items in the config
    assert feeds['en'] == [f'Title {n}' for n in second + first]
    assert feeds['ko'] == [f'[ko] Title {n}' for n in second + first]

    feeds = run([f'c{n}' for n in range(35)], feed_items=60)
    assert len(run.scraped) == 30
    assert all(len(titles) == 60 for titles in feeds.values())


def test_default_feed_size(run):
    """Without feed_items in the config, a feed has at most 100 items."""
    for i in range(4):
        feeds = run([f'{i}-{n}' for n in range(30)])
    assert all(len(titles) == 100 for titles in feeds.values())


def test_top_items_of_a_run_stay_when_the_feed_is_full(run):
    """The last items of the source feed leave first, also in a run without new items."""
    run('abcd')
    assert run('ef', max_items=4, feed_items=4)['en'] == [f'Title {n}' for n in 'efab']
    assert run([], max_items=4, feed_items=4)['en'] == [f'Title {n}' for n in 'efab']


def test_items_cached_by_earlier_versions_stay_in_the_feeds(run, tmp_path):
    """Cached items without run_at are sorted by processed_at, after the newer runs."""
    run('ab')
    path = tmp_path / 'cache/processed_items.json'
    cache = json.loads(path.read_text())
    for item in cache.values():
        item.pop('run_at', None)
    path.write_text(json.dumps(cache))
    run('cd')
    assert run('e')['en'] == [f'Title {n}' for n in 'ecdba']


def test_empty_source_feed_keeps_the_feeds(run):
    """The deployment replaces every file, so an empty source must not delete the feeds."""
    run(['a'])
    assert run([]) == {'ko': ['[ko] Title a'], 'en': ['Title a'], 'ja': ['[ja] Title a']}


def _select_llm(tmp_path):
    path = tmp_path / 'config.yaml'
    config = yaml.safe_load(path.read_text())
    config['summarization'].update(provider='anthropic', model='claude')
    config['translation'].update(provider='openai', model='gpt')
    path.write_text(yaml.dump(config))


def test_llm_providers(run, tmp_path, monkeypatch):
    """Summaries and translations can come from different LLM providers."""
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'anthropic-key-123')
    monkeypatch.setenv('OPENAI_API_KEY', 'openai-key-123')
    _select_llm(tmp_path)

    def complete(self, _system, text):
        return f'{self.provider}({text})'

    with patch('src.llm.LLMClient.complete', complete):
        feeds = run(['a'])
    assert feeds['ko'] == ['openai(Title a)']
    assert feeds['en'] == ['Title a']
    assert 'anthropic(body' in (tmp_path / 'output/rss-en.xml').read_text()
    assert run.requests == 0


class FakeLLM:
    """Answers the HTTP requests of both LLM providers and simulates the time they take."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv('GITHUB_ACTIONS', 'true')
        monkeypatch.setenv('ANTHROPIC_API_KEY', 'anthropic-key-123')
        monkeypatch.setenv('OPENAI_API_KEY', 'openai-key-123')
        _select_llm(tmp_path)
        self.now = 0
        self.seconds = 0  # Duration of a request
        self.reject = lambda provider, text: None  # Returns an HTTP status or an exception
        self.summaries = self.translations = 0
        monkeypatch.setattr('src.llm.time', Mock(monotonic=lambda: self.now, sleep=self.sleep))
        monkeypatch.setattr('src.llm.requests.post', self.post)

    def sleep(self, seconds):
        """Advance the clock."""
        self.now += seconds

    def post(self, url, json, **_):  # pylint: disable=redefined-outer-name
        """Count the request and return a response."""
        self.sleep(self.seconds)
        provider = 'anthropic' if 'anthropic' in url else 'openai'
        if provider == 'anthropic':
            self.summaries += 1
        else:
            self.translations += 1
        text = json['messages'][-1]['content']
        failure = self.reject(provider, text)
        if isinstance(failure, Exception):
            raise failure
        if failure:
            return Mock(status_code=failure, headers={}, text='response body')
        answer = f'{provider}({text})'
        return Mock(status_code=200, json=lambda: {
            'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': answer}],
            'choices': [{'finish_reason': 'stop', 'message': {'content': answer}}]})


@pytest.fixture
def llm(run, tmp_path, monkeypatch):  # pylint: disable=unused-argument
    """Select LLM providers for both steps and fake their HTTP responses."""
    return FakeLLM(tmp_path, monkeypatch)


def _pending(tmp_path):
    return set(json.loads((tmp_path / 'cache/pending_items.json').read_text()))


def test_llm_rejects_every_request(run, llm, tmp_path, capsys):
    """An invalid key that returns 400 stops the requests and shows warnings."""
    run(['seed'])
    llm.summaries = llm.translations = 0
    llm.reject = lambda *_: 400
    feeds = run('abcde')
    assert llm.summaries == 3
    assert llm.translations == 5  # item a: 2 texts x 2 languages, then the title of item b
    # Google translated item a, which did not reset the count, and nothing after the stop
    assert feeds['ko'] == ['[ko] Title a', 'openai(Title seed)']
    assert run.requests == 4
    assert _pending(tmp_path) == {f'https://example.com/{n}' for n in 'bcde'}
    output = capsys.readouterr().out
    assert '::warning title=Summarization failed::anthropic returned HTTP 400' in output
    assert '::warning title=Translation stopped::openai returned HTTP 400' in output
    assert output.count('::warning') == 2
    assert 'response body' not in output


def test_llm_rejects_the_only_item(run, llm, tmp_path, capsys):
    """The fallbacks publish the item, but an invalid key still shows warnings."""
    llm.reject = lambda *_: 400
    assert run('a')['ko'] == ['[ko] Title a']
    assert not _pending(tmp_path)
    output = capsys.readouterr().out
    assert '::warning title=Summarization failed::anthropic returned HTTP 400' in output
    assert '::warning title=Translation failed::openai returned HTTP 400' in output
    assert output.count('::warning') == 2
    assert 'response body' not in output


def test_rejected_items_do_not_block_later_items(run, llm, tmp_path, capsys):
    """Two rejected items in a row stop one run, but not the same items on every run."""
    llm.reject = lambda _, text: 403 if text.endswith(('b', 'c')) else None
    assert run('bcde')['ko'] == ['[ko] Title b']
    assert _pending(tmp_path) == {f'https://example.com/{n}' for n in 'cde'}
    capsys.readouterr()

    feeds = run('f')
    assert feeds['ko'] == ['openai(Title f)', '[ko] Title c', 'openai(Title d)',
                           'openai(Title e)', '[ko] Title b']
    assert feeds['ja'] == ['openai(Title f)', '[ja] Title c', 'openai(Title d)',
                           'openai(Title e)', '[ja] Title b']
    assert not _pending(tmp_path)
    assert '::warning' not in capsys.readouterr().out


@pytest.mark.parametrize('status', [400, 403])
def test_llm_rejects_one_item(run, llm, tmp_path, capsys, status):
    """Google translates an item rejected in every language, and the others are unaffected."""
    llm.reject = lambda _, text: status if text.endswith('b') else None
    feeds = run('abcd')
    for lang in ('ko', 'ja'):
        assert feeds[lang] == [
            'openai(Title a)', f'[{lang}] Title b', 'openai(Title c)', 'openai(Title d)']
    assert (llm.summaries, llm.translations) == (4, 16)
    assert not _pending(tmp_path)
    assert '::warning' not in capsys.readouterr().out


def test_llm_stops_at_the_time_budget(run, llm, tmp_path, capsys):
    """Summaries and translations share 15 minutes; held items are not summarized again."""
    llm.seconds = 60
    feeds = run('abcde')
    # 5 requests of 1 minute per item
    assert feeds['ko'] == feeds['ja'] == [f'openai(Title {n})' for n in 'abc']
    assert (llm.summaries, llm.translations) == (3, 12)
    assert len(_pending(tmp_path)) == 2
    output = capsys.readouterr().out
    assert '::warning title=Summarization failed::anthropic reached the time limit' in output
    assert '::warning title=Translation stopped::openai reached the time limit' in output

    feeds = run('')
    assert feeds['ko'][:2] == ['openai(Title d)', 'openai(Title e)']
    assert (llm.summaries, llm.translations) == (3, 20)
    assert not _pending(tmp_path)


def test_slow_summaries_leave_time_for_translation(run, llm, tmp_path):
    """An outage of the summarization provider does not stop translation."""

    def reject(provider, _):
        if provider == 'openai':
            return None
        llm.sleep(60)
        return requests.ReadTimeout('timed out')

    llm.seconds = 1
    llm.reject = reject
    feeds = run('abcde')
    assert feeds['ko'] == feeds['ja'] == [f'openai(Title {n})' for n in 'abcde']
    assert not _pending(tmp_path)
    assert llm.now < 15 * 60


def test_missing_key_uses_free_providers(run, tmp_path, monkeypatch, capsys):
    """A fork without the secret still publishes, and the run shows a warning."""
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('ANTHROPIC_API_KEY', '')
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    _select_llm(tmp_path)
    assert run(['a'])['ko'] == ['[ko] Title a']
    assert capsys.readouterr().out.count('::warning title=API key missing::') == 2


def test_leaked_key_stops_the_run(run, tmp_path, monkeypatch):
    """A feed that contains a key is deleted before deployment."""
    monkeypatch.setenv('LLM_API_KEY', 'leaked-key-123')
    with pytest.raises(RuntimeError, match='rss-en.xml'):
        run(['leaked-key-123'])
    for directory in ('output', 'cache'):
        for path in (tmp_path / directory).iterdir():
            assert b'leaked-key-123' not in path.read_bytes()
