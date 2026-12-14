-- Returns, rolling volatility, 52-week high/low and "unusual move" scores via
-- window functions. Grain: (symbol, date), every loaded symbol (companies and
-- the SPY benchmark).
-- Free tier: a symbol's first load brings ~100 trading days ("compact"), and
-- history grows by a day per run after that. Windows longer than the history use
-- what exists; price_history_days says how much that is, so consumers can label
-- a "52-week" high honestly while the history is still short.
-- Returns use the (non-adjusted) close on the free tier.

with prices as (
    select symbol, date, close
    from {{ ref('stg_av__daily_prices') }}
),

returns as (
    select
        symbol,
        date,
        close,
        lag(close) over w as prev_close,
        close / nullif(lag(close) over w, 0) - 1 as daily_return,
        ln(close / nullif(lag(close) over w, 0)) as log_return,
        close / nullif(lag(close, 5) over w, 0) - 1 as return_5d,
        close / nullif(lag(close, 20) over w, 0) - 1 as return_20d,
        close / nullif(lag(close, 60) over w, 0) - 1 as return_60d,
        max(close) over w_52w as high_52w,
        min(close) over w_52w as low_52w,
        row_number() over w as price_history_days
    from prices
    window
        w as (partition by symbol order by date),
        w_52w as (partition by symbol order by date rows between 251 preceding and current row)
),

volatility as (
    select
        returns.*,
        stddev_samp(daily_return) over (
            partition by symbol order by date rows between 19 preceding and current row
        ) as volatility_20d,
        -- The "normal" daily move before today / before this week, so a big move
        -- isn't measured against a window that already contains it.
        stddev_samp(daily_return) over (
            partition by symbol order by date rows between 20 preceding and 1 preceding
        ) as volatility_20d_prior,
        stddev_samp(daily_return) over (
            partition by symbol order by date rows between 24 preceding and 5 preceding
        ) as volatility_20d_before_week,
        count(daily_return) over (
            partition by symbol order by date rows between 20 preceding and 1 preceding
        ) as prior_return_days
    from returns
)

select
    symbol,
    date,
    close,
    prev_close,
    daily_return,
    log_return,
    return_5d,
    return_20d,
    return_60d,
    high_52w,
    low_52w,
    price_history_days,
    volatility_20d,
    -- Today's move in units of the stock's normal daily move (a z-score). NULL
    -- until 20 prior returns exist.
    case when prior_return_days = 20 then daily_return / nullif(volatility_20d_prior, 0) end as move_zscore,
    -- The last 5 days' move against the normal 5-day move (daily vol x sqrt(5)),
    -- with "normal" measured over the 20 days before the week began.
    case
        when price_history_days >= 26 then return_5d / nullif(volatility_20d_before_week * sqrt(5), 0)
    end as move_zscore_5d
from volatility
