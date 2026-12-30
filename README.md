# HN RSS Translator 🌐

Automatically summarize and translate Hacker News RSS feeds into multiple languages using AI, running completely free on GitHub Actions.

## Features ✨

- 📡 **Automatic RSS Processing**: Fetches HN RSS feed every 3 hours
- 🌐 **Web Content Extraction**: Scrapes actual article content, not just RSS descriptions
- 🤖 **AI Summarization**: Uses Facebook's BART model for intelligent summarization
- 🌍 **Multi-Language Translation**: Supports 100+ languages via Google Translate
- 🧠 **Choice of Models**: Free models by default, or Claude, GPT, Gemini and others with your own API key
- 💰 **Free by Default**: Runs on GitHub Actions and GitHub Pages without an API key
- 🚀 **Serverless**: No server required, fully automated
- ⚡ **Cached & Optimized**: Smart caching to avoid reprocessing

## Quick Start 🚀

### 1. Fork this Repository

Click the "Fork" button at the top right of this page.

### 2. Enable GitHub Actions

Go to Settings → Actions → General and enable "Allow all actions and reusable workflows"

### 3. Configure Your Languages

Edit `config.yaml` to set your desired languages:

```yaml
translation:
  target_languages:
    - code: "ko"
      name: "Korean"
      feed_name: "rss-ko.xml"
    - code: "ja"
      name: "Japanese"
      feed_name: "rss-ja.xml"
```

### 4. Enable GitHub Pages

1. Go to Settings → Pages
2. Set Source to "Deploy from a branch"
3. Choose branch: `gh-pages` (will be created automatically)

### 5. Trigger First Run

Go to Actions tab → "Update RSS Feeds" → "Run workflow"

### 6. Subscribe to Your Feed

After the first run completes, your feeds will be available at:
```
https://YOUR_USERNAME.github.io/hn-summary-and-translate/rss-ko.xml
```

## Configuration 🔧

### config.yaml

```yaml
general:
  source_feed: "https://news.ycombinator.com/rss"
  update_frequency: "0 */3 * * *"  # Every 3 hours

summarization:
  provider: "local"  # See "Choosing Models"
  model: "facebook/bart-large-cnn"  # Or "sshleifer/distilbart-cnn-12-6" for speed
  max_length: 150
  min_length: 50

translation:
  provider: "google"  # Options: google, libre, mymemory
  target_languages:
    - code: "ko"
      name: "Korean"
      feed_name: "rss-ko.xml"

filtering:
  max_items: 30  # Items processed per run (limits GitHub Actions runtime)
  max_age_hours: 24
  skip_jobs: false  # Filter out job postings

output:
  base_url: "https://USERNAME.github.io/hn-summary-and-translate"
  feed_items: 100  # Items in each feed: new items, then recent cached items. Keep it at or above max_items
  keep_days: 7  # Older items leave the cache and the feeds
  generate_index: true
```

## Choosing Models 🧠

Without an API key, the feeds use free models: BART for summaries and Google Translate. For better quality, select an LLM provider for summarization, translation, or both.

This repository's `config.yaml` selects Gemini (`gemini-3.5-flash-lite`), which has a free tier. In a fork without the `GEMINI_API_KEY` secret, the free models are used and each run shows a warning. To remove the warning, set the summarization `provider` to `local` with `model` `facebook/bart-large-cnn`, and the translation `provider` to `google`.

| `provider` | Used for | Secret name | Example `model` |
|---|---|---|---|
| `local` | Summaries | none | `facebook/bart-large-cnn` |
| `google`, `libre`, `mymemory` | Translation | none | not used |
| `anthropic` | Both | `ANTHROPIC_API_KEY` | `claude-haiku-5-5`, `claude-opus-5-6` |
| `openai` | Both | `OPENAI_API_KEY` | `gpt-6-luna`, `gpt-6.2-sol` |
| `gemini` | Both | `GEMINI_API_KEY` | `gemini-3.8-flash` |
| `openrouter` | Both | `OPENROUTER_API_KEY` | `openai/gpt-6.2-sol` |
| `groq` | Both | `GROQ_API_KEY` | `openai/gpt-oss-120b` |
| `deepseek` | Both | `DEEPSEEK_API_KEY` | `deepseek-flash` |
| `custom` | Both | `LLM_API_KEY` | any model on your OpenAI-compatible server |

Model IDs change. Check the provider's documentation for current IDs and prices.

### Setup

1. In **your fork**, go to Settings → Secrets and variables → Actions → **Secrets** → New repository secret. Do not use the "Variables" tab: variables are not masked.
2. Enter the secret name from the table and paste your key as the value.
3. Edit `config.yaml`:

```yaml
summarization:
  provider: "anthropic"
  model: "claude-haiku-5-5"
  max_length: 150  # Words
  min_length: 50   # Used by the free model only

translation:
  provider: "gemini"  # Can differ from the summarization provider
  model: "gemini-3.8-flash"
```

For your own server, also set `base_url`. It must use `https`, except for `localhost`:

```yaml
translation:
  provider: "custom"
  model: "your-model"
  base_url: "https://llm.example.com/v1"
```

For local runs, copy `.env.example` to `.env` and write the key there. Git ignores `.env`.

To stay within a provider's limit per minute, set one value for summaries and translations together:

```yaml
llm:
  requests_per_minute: 14
```

**Gemini free tier**: create the key in a project without billing, so requests over the limit fail instead of costing money. Google can use free tier content to improve its products.

The free tier also has a daily request limit, which `requests_per_minute` does not protect you from. It applies per project and resets at midnight Pacific time; see your value in [Google AI Studio](https://aistudio.google.com/rate-limit). If you use it up, LLM requests stop for the rest of the run after a few retries: missing translations are held for the next run, not sent to Google Translate, and the local model writes the remaining summaries, which Gemini does not redo later.

### Keeping Your API Key Private

**Never write a key in `config.yaml`, code, an issue, or a commit.** Your fork is public. If you publish a key by mistake, revoke it at the provider first; deleting the commit is not enough.

- Keys are read from environment variables only. A run stops if `config.yaml` appears to contain a key.
- Only the workflow step that runs the translator receives the keys. GitHub does not give secrets to pull requests from forks.
- Each key is sent only to its own provider, over HTTPS, and redirects are not followed.
- Keys are removed from logs. Error messages omit the provider's response, which can contain part of a key.
- Generated files are checked before deployment. A file that contains a key is deleted and the run fails.

Also set a spending limit at your provider, and use a key that you created only for this project.

### When a Provider Fails

- **The secret is missing**: the free model is used and the workflow run shows a warning.
- **Summarization fails**: the free local model writes that summary.
- **An LLM translation looks wrong**: a translation with characters of another script, or with a wrong value for a number in millions or more (Korean, Japanese and Chinese), is requested once more. If it fails again, Google Translate translates the text.
- **Translation fails**: the item is held and retried on the next run. If the provider or model refuses a text, Google Translate translates it.
- **The provider rejects requests**: an invalid key, a missing credit or an unknown model stops the LLM requests of that run. For HTTP 400 and 403, which one text can also cause, they stop after 3 different texts are rejected without a success in between. Until then, the free models process the rejected texts.
- **The LLM requests take too long**: they stop after 15 minutes per run, retries included. Summaries can use at most half of that time. The free model writes the remaining summaries, and items without a translation are held for the next run.

When LLM requests stop, or when a provider rejects requests with HTTP 400 or 403 and none succeeds, the workflow run shows a warning with the reason.

One item needs 1 summary request, and 2 translation requests (title and summary) per language.

## Architecture 🏗️

```
HN RSS Feed → Fetch → Scrape Articles → Summarize (BART) → Translate → Generate RSS → Deploy to GitHub Pages
```

### Components

- **Fetcher**: Retrieves and filters RSS feed items
- **Scraper**: Extracts full article content from web pages
- **Summarizer**: Uses BART model for intelligent summarization
- **Translator**: Multi-language translation with fallback providers
- **Generator**: Creates RSS 2.0 compliant XML feeds
- **Cache Manager**: Prevents reprocessing with intelligent caching

## Local Development 💻

### Setup

```bash
# Clone your fork
git clone https://github.com/YOUR_USERNAME/hn-summary-and-translate
cd hn-summary-and-translate

# Create virtual environment
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

### Run Locally

```bash
# Full run
python main.py

# Test mode (3 items only)
python main.py --test

# Debug mode
python main.py --log-level DEBUG
```

### Run Tests

```bash
pytest tests/ -v
```

## GitHub Actions Details ⚙️

The workflow runs automatically every 3 hours and:

1. **Caches Models**: ~1.6GB BART model cached between runs
2. **Processes Efficiently**: Completes in 10-20 minutes
3. **Handles Errors**: Continues even if individual items fail
4. **Deploys Automatically**: Updates GitHub Pages with new feeds

### Resource Usage

- **GitHub Actions**: ~480 minutes/month (well under 2000 free minutes)
- **Storage**: ~2GB for model cache
- **Runtime**: 10-20 minutes per run

## Troubleshooting 🔍

### Common Issues

**No feeds generated**
- Check Actions tab for error logs
- Ensure GitHub Pages is enabled
- Verify config.yaml syntax

**Translation fails**
- API might be rate limited, wait and retry
- Try switching provider in config.yaml

**Summarization too slow**
- Switch to DistilBART model for faster processing
- Reduce max_items in config.yaml

**GitHub Actions timeout**
- Reduce max_items to 20 or less
- Use lighter summarization model

## Advanced Features 🎯

### Custom Summarization Models

```yaml
summarization:
  model: "sshleifer/distilbart-cnn-12-6"  # Faster, lighter
  # model: "facebook/bart-large-cnn"  # Better quality
```

### Multiple Translation Providers

```yaml
translation:
  provider: "mymemory"  # Alternative to Google
  # provider: "libre"  # Open source option
```

### Filtering Options

```yaml
filtering:
  skip_jobs: true  # Skip job postings
  max_age_hours: 12  # Only recent items
```

## Contributing 🤝

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests if applicable
5. Submit a pull request

## License 📄

MIT License - See [LICENSE](LICENSE) file

## Credits 🙏

- **BART Model**: Facebook AI Research
- **Translation**: Google Translate via deep-translator
- **Infrastructure**: GitHub Actions & GitHub Pages

---

Made with ❤️ for the Hacker News community

**Note**: This project is not affiliated with Y Combinator or Hacker News.