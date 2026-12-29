"""Tests for summarizer module."""

from unittest.mock import patch

import pytest

pytest.importorskip('torch')
pytest.importorskip('transformers')

from src.summarizer import Summarizer


@patch('src.summarizer.pipeline')
def test_cache_dir_is_not_passed_to_pipeline(mock_pipeline, monkeypatch):
    """pipeline() forwards unknown arguments to generate(), which rejects cache_dir."""
    monkeypatch.setenv('HF_HOME', '/tmp/hf')
    mock_pipeline.return_value.return_value = [{'summary_text': 'short'}]

    summarizer = Summarizer()

    assert 'cache_dir' not in mock_pipeline.call_args.kwargs
    assert summarizer.model_name == Summarizer.DEFAULT_MODEL
    assert summarizer.summarize('A long sentence about compilers. ' * 10) == 'short'
