"""CLI entrypoint for the EL layer.

Examples
--------
    uv run python -m extract.run_extract \
        --symbols KO,PEP --endpoints prices,overview,earnings,news \
        --start 2022-01-01 --end 2025-01-01
    uv run python -m extract.run_extract --endpoints economic
    uv run python -m extract.run_extract --scheduled   # the daily job: see extract/schedule.py

Each requested endpoint is applied to each symbol (``economic`` is symbol-
independent and runs once). Per-symbol failures are logged and skipped so one bad
symbol/endpoint does not abort the whole backfill.
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, date, datetime

import boto3

from extract import load, schedule
from extract.alpha_vantage.client import AlphaVantageClient
from extract.alpha_vantage.endpoints import ECONOMIC_SPECS
from extract.config import Settings, get_settings
from extract.db import create_engine_from_url

logger = logging.getLogger("extract")

# Alpha Vantage free-tier limit messages. Hitting these is expected on the free
# tier (25/day, premium-only endpoints), so they are treated as soft warnings —
# the daily pipeline should not go red just because the quota is exhausted.
_SOFT_AV_LIMIT_HINTS = (
    "rate limit",
    "per day",
    "per minute",
    "premium endpoint",
    "premium feature",
    "higher api call",
    "api call frequency",
    "25 requests",
)


def _is_soft_av_limit(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in _SOFT_AV_LIMIT_HINTS)


# Technical indicators are calculated in dbt from prices, so they are not
# endpoints here.
SYMBOL_ENDPOINTS = ["prices", "overview", "earnings", "news"]
ALL_ENDPOINTS = [*SYMBOL_ENDPOINTS, "economic"]
DEFAULT_ENDPOINTS = ["prices", "overview", "earnings", "news", "economic"]


def _expand_endpoints(requested: list[str]) -> list[str]:
    """Validate and de-duplicate the requested endpoints, preserving order."""
    unknown = [ep for ep in requested if ep not in ALL_ENDPOINTS]
    if unknown:
        raise ValueError(f"unknown endpoint(s): {', '.join(unknown)}")
    seen: set[str] = set()
    return [e for e in requested if not (e in seen or seen.add(e))]


def _av_timestamp(value: str | None, *, end: bool) -> str | None:
    """Convert a YYYY-MM-DD date to Alpha Vantage's YYYYMMDDTHHMM form."""
    if not value:
        return None
    d = datetime.strptime(value, "%Y-%m-%d")
    return d.strftime("%Y%m%dT2359") if end else d.strftime("%Y%m%dT0000")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Alpha Vantage -> S3 -> RDS raw EL")
    p.add_argument("--symbols", default="", help="Comma-separated symbols")
    p.add_argument(
        "--endpoints",
        default=",".join(DEFAULT_ENDPOINTS),
        help=f"Comma-separated; any of: {', '.join(ALL_ENDPOINTS)}",
    )
    p.add_argument("--start", help="History/news start date YYYY-MM-DD (news time_from)")
    p.add_argument("--end", help="News time_to date YYYY-MM-DD")
    p.add_argument("--run-date", help="S3 partition date YYYY-MM-DD (default: today)")
    p.add_argument(
        "--scheduled",
        action="store_true",
        help="The daily job: plan calls within the free-tier budget (extract/schedule.py)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="With --scheduled: print the plan and make no calls",
    )
    return p.parse_args(argv)


def build_client(settings: Settings) -> AlphaVantageClient:
    return AlphaVantageClient(
        api_key=settings.alpha_vantage_api_key,
        base_url=settings.av_base_url,
        min_interval_s=settings.min_interval_s,
        timeout_s=settings.av_request_timeout_s,
        max_retries=settings.av_max_retries,
        rate_limit_backoff_s=settings.av_rate_limit_backoff_s,
    )


def run(args: argparse.Namespace, settings: Settings) -> int:
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    endpoints = _expand_endpoints([e.strip() for e in args.endpoints.split(",") if e.strip()])
    run_date = args.run_date or date.today().isoformat()
    time_from = _av_timestamp(args.start, end=False)
    time_to = _av_timestamp(args.end, end=True)

    client = build_client(settings)
    engine = create_engine_from_url(settings.sqlalchemy_url)
    s3_client = boto3.client("s3", region_name=settings.aws_region)
    bucket = settings.s3_bucket

    total = 0
    failures = 0
    soft = 0

    # Symbol-independent economic indicators (run once).
    if "economic" in endpoints:
        for indicator in ECONOMIC_SPECS:
            try:
                n = load.ingest_economic(client, engine, s3_client, bucket, indicator, run_date)
                logger.info("economic[%s]: %d rows", indicator, n)
                total += n
            except Exception as exc:
                if _is_soft_av_limit(exc):
                    soft += 1
                    logger.warning("economic[%s] skipped (AV limit): %s", indicator, exc)
                else:
                    failures += 1
                    logger.exception("economic[%s] failed", indicator)

    symbol_endpoints = [e for e in endpoints if e in SYMBOL_ENDPOINTS]
    for symbol in symbols:
        for ep in symbol_endpoints:
            try:
                n = _ingest_symbol_endpoint(
                    ep,
                    client,
                    engine,
                    s3_client,
                    bucket,
                    symbol,
                    run_date,
                    time_from=time_from,
                    time_to=time_to,
                    prices_function=settings.av_prices_function,
                    prices_outputsize=settings.av_prices_outputsize,
                )
                logger.info("%s[%s]: %d rows", ep, symbol, n)
                total += n
            except Exception as exc:
                if _is_soft_av_limit(exc):
                    soft += 1
                    logger.warning("%s[%s] skipped (AV limit): %s", ep, symbol, exc)
                else:
                    failures += 1
                    logger.exception("%s[%s] failed", ep, symbol)

    logger.info(
        "DONE: %d rows upserted, %d hard failures, %d soft (AV-limit) skips",
        total,
        failures,
        soft,
    )
    return failures


def _ingest_symbol_endpoint(
    ep: str,
    client: AlphaVantageClient,
    engine,
    s3_client,
    bucket: str,
    symbol: str,
    run_date: str,
    *,
    time_from: str | None,
    time_to: str | None,
    prices_function: str,
    prices_outputsize: str,
) -> int:
    if ep == "prices":
        return load.ingest_daily_prices(
            client,
            engine,
            s3_client,
            bucket,
            symbol,
            run_date,
            prices_function=prices_function,
            prices_outputsize=prices_outputsize,
        )
    if ep == "overview":
        return load.ingest_company_overview(client, engine, s3_client, bucket, symbol, run_date)
    if ep == "earnings":
        return load.ingest_earnings(client, engine, s3_client, bucket, symbol, run_date)
    if ep == "news":
        return load.ingest_news_sentiment(
            client,
            engine,
            s3_client,
            bucket,
            symbol,
            run_date,
            time_from=time_from,
            time_to=time_to,
        )
    raise ValueError(f"unknown endpoint: {ep}")


def _outcome(exc: Exception) -> str:
    """How a failed call is logged: 'premium' backs off for a month, 'soft' is a
    free-tier limit, 'error' is anything else."""
    message = str(exc).lower()
    if "premium" in message:
        return "premium"
    return "soft" if _is_soft_av_limit(exc) else "error"


def run_scheduled(args: argparse.Namespace, settings: Settings) -> int:
    """Run today's planned calls (schedule.plan) and log every outcome."""
    now = datetime.now(UTC)
    run_date = args.run_date or now.date().isoformat()
    universe = schedule.load_universe()
    engine = create_engine_from_url(settings.sqlalchemy_url)
    schedule.ensure_log(engine)
    tasks = schedule.plan(now, universe, schedule.read_last_calls(engine))
    logger.info("plan for %s: %d calls (%s)", run_date, len(tasks), schedule.summarize(tasks))
    if args.dry_run:
        for task in tasks:
            logger.info("  %s", task)
        return 0

    client = build_client(settings)
    s3_client = boto3.client("s3", region_name=settings.aws_region)
    failures = 0
    for task in tasks:
        try:
            if task.endpoint == "economic":
                n = load.ingest_economic(
                    client, engine, s3_client, settings.s3_bucket, task.target, run_date
                )
            else:
                since = None
                if task.endpoint == "news":
                    since = schedule.news_since(schedule.last_ok(engine, task), now)
                n = _ingest_symbol_endpoint(
                    task.endpoint,
                    client,
                    engine,
                    s3_client,
                    settings.s3_bucket,
                    task.target,
                    run_date,
                    time_from=since,
                    time_to=None,
                    prices_function=settings.av_prices_function,
                    prices_outputsize=settings.av_prices_outputsize,
                )
            schedule.record(engine, task, "ok", n)
            logger.info("%s: %d rows", task, n)
        except Exception as exc:
            outcome = _outcome(exc)
            schedule.record(engine, task, outcome, detail=str(exc))
            if outcome == "error":
                failures += 1
                logger.exception("%s failed", task)
            else:
                logger.warning("%s skipped (%s): %s", task, outcome, exc)
    logger.info("DONE: %d calls, %d hard failures", len(tasks), failures)
    return failures


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    args = parse_args(argv)
    settings = get_settings()
    if args.scheduled:
        return run_scheduled(args, settings)
    return run(args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
