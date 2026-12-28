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

    def _run(names, blocked=()):
        def translate(self, text):
            if self.target in blocked:
                raise requests.HTTPError('429', response=Mock(status_code=429))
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
    assert feeds['en'] == ['Title b']

    feeds = run([])
    assert feeds['ko'] == ['[ko] Title b']
    assert feeds['ja'] == ['[ja] Title b']
    assert run.scraped == []  # the stored summary is reused
    assert '[ko] summary of body' in (tmp_path / 'output/rss-ko.xml').read_text()
    assert json.loads((tmp_path / 'cache/pending_items.json').read_text()) == {}


def test_only_the_failed_language_is_held(run):
    """A failure in one language does not delay the others."""
    run(['a'])
    feeds = run(['b'], blocked={'ja'})
    assert feeds['ko'] == ['[ko] Title b']
    assert feeds['ja'] == ['[ja] Title a']
    assert run(['b'])['ja'] == ['[ja] Title b']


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
