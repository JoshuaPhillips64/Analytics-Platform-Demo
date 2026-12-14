"""CLI helper units (no network, no DB)."""

from __future__ import annotations

import pytest

from extract import run_extract


def test_expand_dedupes_preserving_order():
    out = run_extract._expand_endpoints(["news", "prices", "news"])
    assert out == ["news", "prices"]


def test_expand_rejects_retired_indicator_endpoints():
    # Indicators are calculated in dbt now; asking for them is a mistake.
    with pytest.raises(ValueError, match="rsi"):
        run_extract._expand_endpoints(["prices", "rsi"])


def test_av_timestamp_start_and_end():
    assert run_extract._av_timestamp("2022-01-01", end=False) == "20220101T0000"
    assert run_extract._av_timestamp("2022-12-31", end=True) == "20221231T2359"
    assert run_extract._av_timestamp(None, end=False) is None


def test_parse_args_defaults():
    args = run_extract.parse_args(["--symbols", "KO,JNJ"])
    assert args.symbols == "KO,JNJ"
    assert "economic" in args.endpoints


def test_soft_av_limit_classification():
    soft = Exception("API returned 'Information': standard API rate limit is 25 requests per day")
    premium = Exception("daily_prices[KO]: API returned 'Information': This is a premium endpoint")
    hard = Exception("permission denied for database equities")
    assert run_extract._is_soft_av_limit(soft) is True
    assert run_extract._is_soft_av_limit(premium) is True
    assert run_extract._is_soft_av_limit(hard) is False
