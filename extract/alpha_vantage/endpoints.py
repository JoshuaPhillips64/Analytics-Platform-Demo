"""Endpoint fetchers — ported ``fetch_*`` functions.

Each returns the **raw** Alpha Vantage payload (structurally validated, never
coerced). The legacy split-adjustment math in ``fetch_time_series_data`` is
deliberately NOT ported — that is transformation and now lives in dbt
(golden rule #1). Technical indicators are not fetched at all: dbt calculates
them from daily closes (int_technicals__from_prices), which saves four calls per
stock per day on the free tier.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from extract.alpha_vantage import schemas
from extract.alpha_vantage.client import AlphaVantageClient


@dataclass(frozen=True)
class EconomicSpec:
    code: str
    function: str
    raw_table: str
    params: dict[str, Any] = field(default_factory=dict)


ECONOMIC_SPECS: dict[str, EconomicSpec] = {
    "real_gdp": EconomicSpec("real_gdp", "REAL_GDP", "av_real_gdp", {"interval": "quarterly"}),
    "inflation": EconomicSpec("inflation", "INFLATION", "av_inflation", {"interval": "annual"}),
    "unemployment": EconomicSpec("unemployment", "UNEMPLOYMENT", "av_unemployment"),
}


def fetch_daily_prices(
    client: AlphaVantageClient,
    symbol: str,
    function: str = "TIME_SERIES_DAILY",
    outputsize: str = "compact",
) -> dict[str, Any]:
    """Daily OHLCV for equities, sector ETFs, and index proxies.

    ``function``: ``TIME_SERIES_DAILY`` (free) or ``TIME_SERIES_DAILY_ADJUSTED``
    (premium; adds adjusted close/dividend/split). ``outputsize``: ``compact``
    (~100 latest points, free) or ``full`` (whole history, premium). Both return
    the same ``Time Series (Daily)`` shape, so validation is unchanged.
    """
    data = client.get(function, symbol, {"outputsize": outputsize})
    return schemas.validate_daily_prices(data, symbol)


def fetch_company_overview(client: AlphaVantageClient, symbol: str) -> dict[str, Any]:
    data = client.get("OVERVIEW", symbol)
    return schemas.validate_company_overview(data, symbol)


def fetch_earnings(client: AlphaVantageClient, symbol: str) -> dict[str, Any]:
    data = client.get("EARNINGS", symbol)
    return schemas.validate_earnings(data, symbol)


def fetch_news_sentiment(
    client: AlphaVantageClient,
    symbol: str,
    *,
    time_from: str | None = None,
    time_to: str | None = None,
    limit: int = 1000,
) -> dict[str, Any]:
    """Article-level news sentiment. ``time_from``/``time_to`` are ``YYYYMMDDTHHMM``."""
    params: dict[str, Any] = {"tickers": symbol, "sort": "LATEST", "limit": limit}
    if time_from:
        params["time_from"] = time_from
    if time_to:
        params["time_to"] = time_to
    data = client.get("NEWS_SENTIMENT", None, params)
    return schemas.validate_news_sentiment(data, symbol)


def fetch_economic(client: AlphaVantageClient, indicator: str) -> dict[str, Any]:
    spec = ECONOMIC_SPECS[indicator]
    data = client.get(spec.function, None, spec.params or None)
    return schemas.validate_economic(data, indicator)
