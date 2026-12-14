"""Daily equities pipeline: extract+load raw -> source freshness -> snapshot ->
dbt build (run + test) -> notify + docs -> publish the public status feed.

A failed dbt test fails `dbt build`, which fails the task; downstream tasks
(notify) are skipped — bad data never propagates (Phase 6 gate). The EL is atomic
per endpoint (archive to S3 then upsert to RDS in one step), so extract and load
are a single task here rather than two.

dbt writes to /tmp (the project is mounted read-only). On the free AV tier, a
daily-cap hit is a soft warning, so the extract step stays green.

After the universe or the fact's columns change, run the fact once with
--full-refresh (incremental runs only insert dates from the latest loaded date):
    dbt build --full-refresh --select fct_daily_equity_metrics+
"""

from __future__ import annotations

import pendulum
from airflow.models.dag import DAG
from airflow.operators.bash import BashOperator
from airflow.operators.python import PythonOperator
from airflow.utils.trigger_rule import TriggerRule
from ops.status_feed import publish

PROJECT = "/opt/airflow/project"
TRANSFORM = f"{PROJECT}/transform"
# dbt target/log dirs must be writable (project mount is read-only).
DBT_FLAGS = "--profiles-dir . --target-path /tmp/dbt/target --log-path /tmp/dbt/logs"

default_args = {
    "retries": 1,
    "retry_delay": pendulum.duration(minutes=2),
}

with DAG(
    dag_id="equities_daily",
    description="Alpha Vantage -> S3 -> RDS raw -> dbt models/tests -> notify",
    schedule="0 6 * * 1-6",  # weekdays + Sat, after US market close (UTC)
    start_date=pendulum.datetime(2026, 1, 1, tz="UTC"),
    catchup=False,
    default_args=default_args,
    tags=["equities", "dbt", "alpha_vantage"],
) as dag:
    extract_and_load = BashOperator(
        task_id="extract_and_load",
        # The free-tier call plan (extract/schedule.py): prices for the 20
        # companies + SPY after each trading day, then the stalest fundamentals,
        # earnings, news and macro data with what's left of the 25 daily calls.
        # The universe comes from transform/seeds/security_watchlist.csv.
        bash_command=f"cd {PROJECT} && python -m extract.run_extract --scheduled",
    )

    dbt_source_freshness = BashOperator(
        task_id="dbt_source_freshness",
        # Freshness is informational here; don't fail the run on a stale warning.
        bash_command=f"cd {TRANSFORM} && dbt source freshness {DBT_FLAGS} || true",
    )

    dbt_snapshot = BashOperator(
        task_id="dbt_snapshot",
        bash_command=f"cd {TRANSFORM} && dbt snapshot {DBT_FLAGS}",
    )

    dbt_build = BashOperator(
        task_id="dbt_build",
        # Runs every model AND every test. A failing test => non-zero => task fails
        # => notify is skipped. Snapshots already ran above, so exclude them here.
        bash_command=f"cd {TRANSFORM} && dbt build {DBT_FLAGS} --exclude resource_type:snapshot",
    )

    notify = BashOperator(
        task_id="notify",
        bash_command='echo "equities_daily completed successfully"',
    )

    # Catalog for the portfolio site's Data Finder. Its own target path keeps the
    # build's run_results.json intact for the status feed.
    dbt_docs = BashOperator(
        task_id="dbt_docs",
        bash_command=(
            f"cd {TRANSFORM} && dbt docs generate --profiles-dir . "
            "--target-path /tmp/dbt/docs --log-path /tmp/dbt/logs"
        ),
    )

    # Runs however the earlier tasks ended and writes the public status feed to
    # S3 (ops/status_feed.py). It then fails itself if the run failed, so the DAG
    # run's state stays honest.
    publish_status = PythonOperator(
        task_id="publish_status",
        python_callable=publish,
        trigger_rule=TriggerRule.ALL_DONE,
        retries=0,
    )

    extract_and_load >> dbt_source_freshness >> dbt_snapshot >> dbt_build >> [notify, dbt_docs]
    [notify, dbt_docs] >> publish_status
