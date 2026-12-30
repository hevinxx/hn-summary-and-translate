#!/usr/bin/env python3
"""Main orchestrator for HN RSS Translator."""

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from dotenv import load_dotenv

# Import our modules
from src.credentials import MissingKeyError, remove_files_with_secrets
from src.fetcher import RSSFetcher
from src.llm import PROVIDERS as LLM_PROVIDERS, LLMClient, LLMSummarizer, TimeBudget
from src.scraper import batch_scrape
from src.summarizer import Summarizer, LightweightSummarizer
from src.translator import TranslatorWithCache
from src.generator import MultiLanguageRSSGenerator, generate_index_page, generate_sitemap, generate_robots_txt
from src.utils import (
    CacheManager,
    ModelCache,
    setup_logging,
    load_config,
    deduplicate_items,
    ensure_directories,
    clean_text_for_processing,
    calculate_processing_stats,
    print_processing_summary,
    RateLimiter
)

logger = logging.getLogger(__name__)

# Used when config.yaml has no output.feed_items
DEFAULT_FEED_ITEMS = 100


class HNRSSTranslator:
    """Main orchestrator for the HN RSS translation pipeline."""

    def __init__(self, config_path: str = 'config.yaml'):
        """
        Initialize the translator.

        Args:
            config_path: Path to configuration file
        """
        self.config = load_config(config_path)
        self.cache_manager = CacheManager(
            cache_dir='cache',
            ttl_days=self.config['output']['keep_days']
        )
        # Items with at least one failed translation, retried on every run until
        # they succeed or expire, and items over the per-run limit.
        # processed_at is the time an item was first held.
        self.pending_manager = CacheManager(
            cache_dir='cache',
            ttl_days=self.config['output']['keep_days'],
            filename='pending_items.json'
        )
        self.model_cache = ModelCache(cache_dir='cache')
        self.rate_limiter = RateLimiter(calls_per_second=2.0)
        self.llm_budget = TimeBudget(
            requests_per_minute=(self.config.get('llm') or {}).get('requests_per_minute')
        )

        # Initialize components (lazy loading)
        self.fetcher = None
        self.summarizer = None
        self.translator = None
        self.rss_generator = None

        # Statistics
        self.stats = {
            'items_fetched': 0,
            'items_scraped': 0,
            'items_summarized': 0,
            'items_translated': 0,
            'items_generated': 0
        }

    def initialize_components(self):
        """Initialize all components."""
        logger.info("Initializing components...")

        # RSS Fetcher
        self.fetcher = RSSFetcher(self.config['general']['source_feed'])

        # Summarizer
        self.summarizer = self._create_summarizer()

        # Translator
        # Only include languages that need translation (skip those with skip_translation=true)
        target_languages = [
            lang['code']
            for lang in self.config['translation']['target_languages']
            if not lang.get('skip_translation', False)
        ]
        translation = self.config['translation']
        try:
            self.translator = TranslatorWithCache(
                target_languages=target_languages,
                provider=translation['provider'],
                model=translation.get('model'),
                base_url=translation.get('base_url'),
                budget=self.llm_budget
            )
        except MissingKeyError as e:
            self._warn('API key missing', f"{e}; translating with the free provider 'google'")
            self.translator = TranslatorWithCache(target_languages=target_languages, provider='google')

        # RSS Generator
        self.rss_generator = MultiLanguageRSSGenerator(
            base_url=self.config['output']['base_url'],
            languages=self.config['translation']['target_languages']
        )

        logger.info("Components initialized successfully")

    def _create_summarizer(self):
        """Create the configured summarizer, or the free one if its key is missing."""
        settings = self.config['summarization']
        provider = settings.get('provider', 'local')
        if provider == 'local':
            return self._create_local_summarizer(settings['model'])
        if provider not in LLM_PROVIDERS:
            raise ValueError(f"Summarization provider {provider} not supported")
        try:
            # Half of the time stays available for translation, so a slow or failing
            # summarization provider cannot stop it. Summaries are 1 of 3 or more requests.
            client = LLMClient(provider, settings.get('model'), settings.get('base_url'),
                               self.llm_budget, budget_share=0.5)
        except MissingKeyError as e:
            self._warn('API key missing', f"{e}; summarizing with the free local model")
            return self._create_local_summarizer()
        return LLMSummarizer(client, settings['max_length'], self._create_local_summarizer)

    def _create_local_summarizer(self, model_name: str = None):
        """Create the summarizer that needs no API key (default model if None)."""
        try:
            return Summarizer(
                model_name=model_name,
                max_length=self.config['summarization']['max_length'],
                min_length=self.config['summarization']['min_length']
            )
        except Exception as e:
            logger.error(f"Failed to initialize transformer summarizer: {e}")
            logger.info("Using lightweight summarizer as fallback")
            return LightweightSummarizer(max_sentences=3)

    @staticmethod
    def _warn(title: str, message: str):
        """Log a warning and show it on the workflow run summary."""
        logger.warning(message)
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            print(f"::warning title={title}::{message}")

    def run(self):
        """Run the complete translation pipeline."""
        start_time = datetime.now()
        logger.info("=" * 50)
        logger.info("Starting HN RSS Translator")
        logger.info("=" * 50)

        try:
            # Ensure directories exist
            ensure_directories('cache', 'output')

            # Initialize components
            self.initialize_components()

            # Step 1: Fetch RSS feed
            logger.info("📡 Fetching RSS feed...")
            items = self.fetcher.fetch_feed(
                max_age_hours=self.config['filtering']['max_age_hours'],
                max_items=self.config['filtering']['max_items'],
                skip_jobs=self.config['filtering']['skip_jobs']
            )
            self.stats['items_fetched'] = len(items)
            logger.info(f"Fetched {len(items)} items from RSS feed")

            pending_items = list(self.pending_manager.cache.values())
            if not items and not pending_items and not self._get_cached_items():
                logger.warning("No items to process")
                return

            # Step 2: Deduplicate against cache
            logger.info("🔍 Checking for duplicates...")
            new_items = deduplicate_items(
                items, {**self.cache_manager.cache, **self.pending_manager.cache}
            )
            logger.info(f"Found {len(new_items)} new items to process")
            if pending_items:
                logger.info(f"Retrying {len(pending_items)} items held by earlier translation failures")
            items_to_process = self._select_items_to_process(new_items, pending_items)

            # Step 3: Process items or use cached items
            if items_to_process:
                # Step 3a: Scrape web content for items not summarized yet
                logger.info("🌐 Scraping web content...")
                urls = [item['link'] for item in items_to_process if 'summary' not in item]
                content_map = batch_scrape(urls, max_workers=5)
                self.stats['items_scraped'] = sum(1 for v in content_map.values() if v)
                logger.info(f"Successfully scraped {self.stats['items_scraped']} pages")

                # Step 4a: Process new items (summarize and translate)
                logger.info("🤖 Processing items...")
                processed_items = self._process_items(items_to_process, content_map)
                self.stats['items_generated'] = len(processed_items)
            else:
                # Step 3b: No new items, use cached items for RSS generation
                logger.info("No new items found, using cached items for RSS generation")
                processed_items = self._get_cached_items()
                logger.info(f"Retrieved {len(processed_items)} items from cache")
                self.stats['items_generated'] = len(processed_items)

            # Step 5: Generate RSS feeds
            logger.info("📝 Generating RSS feeds...")
            items_by_language = self._organize_items_by_language(processed_items)
            feeds = self.rss_generator.generate_all_feeds(items_by_language)

            # Step 6: Save feeds
            logger.info("💾 Saving RSS feeds...")
            self.rss_generator.save_all_feeds(feeds, 'output')

            # Step 7: Generate index page
            if self.config['output']['generate_index']:
                generate_index_page(
                    self.config['output']['base_url'],
                    self.config['translation']['target_languages'],
                    'output'
                )

            # Step 8: Generate SEO files (sitemap and robots.txt)
            logger.info("🔍 Generating SEO files...")
            generate_sitemap(
                self.config['output']['base_url'],
                self.config['translation']['target_languages'],
                'output'
            )
            generate_robots_txt(
                self.config['output']['base_url'],
                'output'
            )

            # Step 9: Save cache
            logger.info("💾 Saving cache...")
            self.cache_manager.save_cache()
            self.pending_manager.save_cache()

            # Print summary
            stats = calculate_processing_stats(
                start_time,
                self.stats['items_generated'],
                len(items_to_process) - self.stats['items_generated']
            )
            print_processing_summary(stats)
            self._report_translation_failures()
            if isinstance(self.summarizer, LLMSummarizer):
                reason = self.summarizer.stop_error or self.summarizer.client.rejection_error
                if reason:
                    self._warn('Summarization failed', f"{reason}; used the free local model instead")

            logger.info("✅ Translation pipeline completed successfully!")

        except Exception as e:
            logger.error(f"Pipeline failed: {e}", exc_info=True)
            raise

        finally:
            # Also after a failure, because the workflow uploads output/ as an artifact
            remove_files_with_secrets(['output', 'cache'])

    def _select_items_to_process(self, new_items: List[Dict], pending_items: List[Dict]) -> List[Dict]:
        """
        Limit the items processed in a run to max_items.

        Held items get at least half of the slots, oldest first, so a steady flow
        of new items cannot delay them until they expire. New items over the limit
        are held without a summary; held items over the limit stay held.

        Args:
            new_items: Items seen for the first time
            pending_items: Held items, oldest first

        Returns:
            List of items to process in this run
        """
        max_items = self.config['filtering']['max_items']
        reserved = min(len(pending_items), (max_items + 1) // 2)
        selected_new = new_items[:max_items - reserved]
        selected_pending = pending_items[:max_items - len(selected_new)]

        for item in new_items[len(selected_new):]:
            self.pending_manager.set(item['guid'], dict(item))

        postponed = len(new_items) + len(pending_items) - len(selected_new) - len(selected_pending)
        if postponed:
            logger.info(f"Postponing {postponed} items over the limit of {max_items} to the next run")
        return selected_new + selected_pending

    def _process_items(self, items: List[Dict], content_map: Dict[str, str]) -> List[Dict]:
        """
        Process items through summarization and translation.

        A language whose translation failed is left out of the item's translations,
        so the item is not published in that language. The item is held in
        pending_manager and retried on the next run.

        Args:
            items: List of RSS items
            content_map: Mapping of URLs to scraped content

        Returns:
            List of processed items
        """
        processed_items = []
        run_at = datetime.now().isoformat()

        for i, item in enumerate(items, 1):
            try:
                logger.debug(f"Processing item {i}/{len(items)}: {item['title'][:50]}...")

                # Get content (scraped only - HN RSS description is just "Comments" link)
                content = content_map.get(item['link'])
                if 'summary' in item:
                    # Held item: already summarized when its translation failed
                    summary = item['summary']
                elif not content:
                    logger.warning(f"No scraped content for {item['link'][:50]}..., using empty summary")
                    summary = ""
                else:
                    # Clean content for processing
                    content = clean_text_for_processing(content)

                    # Summarize
                    if not content:
                        logger.warning(f"Empty content after cleaning for {item['title'][:50]}..., using empty summary")
                        summary = ""
                    else:
                        # Check cache first
                        summary = self.model_cache.get_summary(content)
                        if not summary:
                            if isinstance(self.summarizer, Summarizer):
                                summary = self.summarizer.summarize(content)
                            else:
                                summary = self.summarizer.summarize(content)
                            self.model_cache.set_summary(content, summary)
                            self.stats['items_summarized'] += 1

                        if not summary:
                            logger.warning(f"Failed to generate summary for {item['title'][:50]}..., using empty summary")
                            summary = ""

                # Translate
                translations = {}
                translation_failed = False
                for lang_config in self.config['translation']['target_languages']:
                    lang_code = lang_config['code']
                    skip_translation = lang_config.get('skip_translation', False)

                    # Skip translation for specified languages (e.g., English)
                    if skip_translation:
                        translations[lang_code] = {
                            'title': item['title'],
                            'description': summary
                        }
                        logger.debug(f"Skipping translation for {lang_config['name']} (using original)")
                    else:
                        # Check cache first (entries equal to the original are failed
                        # translations cached by earlier versions, so treat them as misses)
                        cached_title = self.model_cache.get_translation(item['title'], lang_code)
                        cached_summary = self.model_cache.get_translation(summary, lang_code)

                        if (cached_title and cached_title != item['title']
                                and cached_summary and cached_summary != summary):
                            translations[lang_code] = {
                                'title': cached_title,
                                'description': cached_summary
                            }
                        else:
                            # Translate with rate limiting
                            self.rate_limiter.wait()
                            failures_before = self.translator.failure_count + self.translator.skipped_count
                            translated_title = self.translator.translate_text(item['title'], lang_code)
                            translated_summary = self.translator.translate_text(summary, lang_code)

                            if self.translator.failure_count + self.translator.skipped_count > failures_before:
                                translation_failed = True
                            else:
                                translations[lang_code] = {
                                    'title': translated_title,
                                    'description': translated_summary
                                }

                            # Cache only actual translations so failures are retried next run
                            if translated_title != item['title']:
                                self.model_cache.set_translation(item['title'], lang_code, translated_title)
                            if translated_summary != summary:
                                self.model_cache.set_translation(summary, lang_code, translated_summary)
                            self.stats['items_translated'] += 1

                # Store processed item
                processed_item = {
                    **item,
                    'summary': summary,
                    'translations': translations,
                    'original_title': item['title'],
                    'run_at': run_at,
                    'processed_at': datetime.now().isoformat()
                }

                processed_items.append(processed_item)

                if translation_failed:
                    logger.warning(f"Translation failed for {item['title'][:50]}..., holding item for next run")
                    # A held item keeps its first processed_at, so held items expire
                    self.pending_manager.cache[item['guid']] = {
                        'processed_at': datetime.now().isoformat(),
                        **item,
                        'summary': summary
                    }
                else:
                    self.cache_manager.set(item['guid'], processed_item)
                    self.pending_manager.cache.pop(item['guid'], None)

            except Exception as e:
                logger.error(f"Failed to process item {item.get('title', 'Unknown')}: {e}")
                continue

        return processed_items

    def _report_translation_failures(self):
        """
        Warn when every request failed, an LLM error stopped them, or the LLM only rejected them.

        Items without a translation are held. Rejected texts are translated by Google.
        """
        attempts = self.translator.attempt_count
        failures = self.translator.failure_count
        if attempts == 0:
            return

        skipped = self.translator.skipped_count
        logger.info(f"Translation requests: {attempts - failures}/{attempts} succeeded, "
                    f"{skipped} skipped after the provider blocked requests")
        stop_error = self.translator.stop_error
        client = self.translator.llm_client
        rejection = client.rejection_error if client else None
        if failures == attempts:
            reason = stop_error or rejection
            message = (f"All {attempts} translation requests failed "
                       f"({skipped} more skipped after the provider blocked requests); "
                       "new items are held until translation succeeds")
            self._warn('Translation failed', f"{message}. Reason: {reason}" if reason else message)
        elif stop_error:
            self._warn('Translation stopped',
                       f"{stop_error}; skipped {skipped} translation requests, "
                       "the affected items are held for the next run")
        elif rejection:
            self._warn('Translation failed',
                       f"{rejection}; used Google Translate for the rejected texts")

    def _get_cached_items(self) -> List[Dict]:
        """
        Get recent items from cache for RSS generation.

        Returns:
            List of up to output.feed_items cached items: newest run first, and in
            processing order (new items in source feed order, then held items) within a run
        """
        cached_items = []

        for key, value in self.cache_manager.cache.items():
            if isinstance(value, dict) and 'translations' in value:
                cached_items.append(value)

        # The items of a run share run_at, and the sort is stable, so they keep the
        # insertion order of the cache. Items cached by earlier versions have no run_at.
        cached_items.sort(
            key=lambda x: x.get('run_at') or x.get('processed_at', ''),
            reverse=True
        )

        return cached_items[:self._feed_items_limit()]

    def _feed_items_limit(self) -> int:
        """Return the maximum number of items in each feed."""
        return self.config['output'].get('feed_items', DEFAULT_FEED_ITEMS)

    def _organize_items_by_language(self, items: List[Dict]) -> Dict[str, List[Dict]]:
        """
        Organize items by language for feed generation.

        Every feed is filled with recent cached items up to output.feed_items, so a
        reader that skips some runs still gets their items while they fit in the feed.

        Args:
            items: List of items processed in this run

        Returns:
            Dictionary mapping language codes to items
        """
        items_by_language = {}
        cached_items = self._get_cached_items()
        feed_items_limit = self._feed_items_limit()

        for lang_config in self.config['translation']['target_languages']:
            lang_code = lang_config['code']
            lang_items = []

            seen_guids = set()

            for item in items + cached_items:
                if len(lang_items) >= feed_items_limit:
                    break
                if lang_code in item.get('translations', {}) and item['guid'] not in seen_guids:
                    seen_guids.add(item['guid'])
                    translation = item['translations'][lang_code]
                    lang_item = {
                        'title': translation['title'],
                        'description': translation['description'],
                        'link': item['link'],
                        'guid': item['guid'],
                        'published': item['published'],
                        'comments': item.get('comments'),
                        'author': item.get('author'),
                        'score': item.get('score'),
                        'original_title': item.get('original_title')
                    }
                    lang_items.append(lang_item)

            items_by_language[lang_code] = lang_items

        return items_by_language


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description='HN RSS Translator')
    parser.add_argument(
        '--config',
        default='config.yaml',
        help='Path to configuration file'
    )
    parser.add_argument(
        '--log-level',
        default='INFO',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        help='Logging level'
    )
    parser.add_argument(
        '--test',
        action='store_true',
        help='Run in test mode with limited items'
    )

    args = parser.parse_args()

    # Local API keys; the workflow uses GitHub Actions secrets instead
    load_dotenv(Path(__file__).parent / '.env')

    # Setup logging
    setup_logging(args.log_level)

    # Modify config for test mode
    if args.test:
        logger.info("Running in test mode")
        # Override some settings for testing
        import yaml
        config = load_config(args.config)
        config['filtering']['max_items'] = 3
        with open('config_test.yaml', 'w') as f:
            yaml.dump(config, f)
        args.config = 'config_test.yaml'

    try:
        # Run the translator
        translator = HNRSSTranslator(args.config)
        translator.run()
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == '__main__':
    main()