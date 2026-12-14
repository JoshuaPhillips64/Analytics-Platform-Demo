-- Event study: how each stock moved after its quarterly earnings, next to the
-- earnings surprise. Grain: (symbol, fiscal_date_ending), active companies only,
-- for reports inside the loaded price history.
--
-- Reaction window: "before" is the last close the report could not have
-- affected, "after" is the first close it could have.
-- * pre-market report: before = the prior session's close, after = that day's close
-- * post-market report (or unknown time): before = that day's close, after = the
--   next session's close
-- reaction_5d runs from the same "before" close to 5 sessions later. Market
-- reactions are SPY over the same dates, so excess_reaction_* is the stock's move
-- beyond the market's.

with watchlist as (
    select symbol, short_name, peer_group
    from {{ ref('security_watchlist') }}
    where is_active and not is_benchmark
),

prices as (
    select
        symbol,
        date,
        close,
        row_number() over (partition by symbol order by date) as session_n
    from {{ ref('int_prices__daily_returns') }}
),

spy as (
    select prices.date, prices.close
    from prices
    inner join {{ ref('security_watchlist') }} as w on prices.symbol = w.symbol and w.is_benchmark
),

reports as (
    select
        e.symbol,
        watchlist.short_name,
        watchlist.peer_group,
        e.fiscal_date_ending,
        e.reported_date,
        e.report_time,
        e.reported_eps,
        e.estimated_eps,
        e.surprise,
        e.surprise_percentage
    from {{ ref('int_earnings__reported') }} as e
    inner join watchlist on e.symbol = watchlist.symbol
),

anchored as (
    select
        reports.*,
        before_day.session_n as before_n,
        before_day.date as before_date,
        before_day.close as before_close
    from reports
    left join lateral (
        select p.session_n, p.date, p.close
        from prices as p
        where
            p.symbol = reports.symbol
            and (
                (reports.report_time = 'pre-market' and p.date < reports.reported_date)
                or (coalesce(reports.report_time, '') <> 'pre-market' and p.date <= reports.reported_date)
            )
        order by p.date desc
        limit 1
    ) as before_day on true
),

reaction_windows as (
    select
        anchored.*,
        after_1.date as reaction_date,
        after_1.close as after_close_1d,
        after_5.close as after_close_5d,
        after_5.date as reaction_5d_end_date
    from anchored
    left join prices as after_1
        on anchored.symbol = after_1.symbol and after_1.session_n = anchored.before_n + 1
    left join prices as after_5
        on anchored.symbol = after_5.symbol and after_5.session_n = anchored.before_n + 5
)

select
    cast(reaction_windows.symbol as text) as symbol,
    cast(reaction_windows.short_name as text) as short_name,
    cast(reaction_windows.peer_group as text) as peer_group,
    cast(reaction_windows.fiscal_date_ending as date) as fiscal_date_ending,
    cast(reaction_windows.reported_date as date) as reported_date,
    cast(reaction_windows.report_time as text) as report_time,
    cast(reaction_windows.reported_eps as numeric) as reported_eps,
    cast(reaction_windows.estimated_eps as numeric) as estimated_eps,
    cast(reaction_windows.surprise as numeric) as eps_surprise,
    cast(reaction_windows.surprise_percentage as numeric) as eps_surprise_pct,
    case
        when reaction_windows.surprise is null then null
        when reaction_windows.surprise > 0 then 'Beat'
        when reaction_windows.surprise < 0 then 'Missed'
        else 'Met'
    end as result_vs_estimate,
    cast(reaction_windows.reaction_date as date) as reaction_date,
    cast(reaction_windows.after_close_1d / nullif(reaction_windows.before_close, 0) - 1 as numeric) as reaction_1d,
    cast(reaction_windows.after_close_5d / nullif(reaction_windows.before_close, 0) - 1 as numeric) as reaction_5d,
    cast(spy_after_1.close / nullif(spy_before.close, 0) - 1 as numeric) as spy_reaction_1d,
    cast(
        reaction_windows.after_close_1d / nullif(reaction_windows.before_close, 0)
        - spy_after_1.close / nullif(spy_before.close, 0) as numeric
    ) as excess_reaction_1d,
    cast(
        reaction_windows.after_close_5d / nullif(reaction_windows.before_close, 0)
        - spy_after_5.close / nullif(spy_before.close, 0) as numeric
    ) as excess_reaction_5d
from reaction_windows
left join spy as spy_before on reaction_windows.before_date = spy_before.date
left join spy as spy_after_1 on reaction_windows.reaction_date = spy_after_1.date
left join spy as spy_after_5 on reaction_windows.reaction_5d_end_date = spy_after_5.date
-- Only reports the loaded price history can measure.
where reaction_windows.before_close is not null and reaction_windows.reaction_date is not null
