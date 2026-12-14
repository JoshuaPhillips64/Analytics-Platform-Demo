-- Risk app: rolling volatility, market sensitivity (beta, correlation with
-- SPY), drawdowns, and distance from the high. Grain: (symbol, date). Reads the
-- fact + dim_security only.
-- distance_from_52w_high uses up to 252 trading days of closes. While a stock's
-- history is shorter (free tier: ~100 days at first load), it is the distance
-- from the highest close loaded; high_window_days says how many days that covers.

with fct as (
    select * from {{ ref('fct_daily_equity_metrics') }}
),

drawdown as (
    select
        fct.symbol,
        fct.date,
        fct.close,
        fct.high_52w,
        fct.price_history_days,
        fct.beta_60d,
        fct.correlation_60d,
        fct.volatility_20d,
        fct.daily_return,
        max(fct.close) over (partition by fct.symbol order by fct.date) as running_peak
    from fct
)

select
    drawdown.symbol,
    dim_security.company_name,
    dim_security.short_name,
    dim_security.peer_group,
    dim_security.sector,
    drawdown.date,
    drawdown.close,
    drawdown.volatility_20d,
    stddev_samp(drawdown.daily_return) over (
        partition by drawdown.symbol order by drawdown.date rows between 59 preceding and current row
    ) as volatility_60d,
    drawdown.beta_60d,
    drawdown.correlation_60d,
    drawdown.close / nullif(drawdown.high_52w, 0) - 1 as distance_from_52w_high,
    least(drawdown.price_history_days, 252) as high_window_days,
    drawdown.close / nullif(drawdown.running_peak, 0) - 1 as current_drawdown,
    min(drawdown.close / nullif(drawdown.running_peak, 0) - 1) over (
        partition by drawdown.symbol order by drawdown.date
    ) as max_drawdown_to_date
from drawdown
left join {{ ref('dim_security') }} as dim_security on drawdown.symbol = dim_security.symbol
