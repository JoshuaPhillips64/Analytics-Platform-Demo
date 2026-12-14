-- How each company moved against the market (SPY) and against its peer group.
-- Grain: (symbol, date), active non-benchmark companies only.
--
-- * spy_*: the benchmark's close, and its return over the same window and dates.
-- * beta_60d / correlation_60d: regression slope and correlation of the stock's
--   daily returns on SPY's over the last 60 shared trading days. NULL until 40
--   paired days exist. Calculated from prices, not the provider's static beta.
-- * peer_*: equal-weighted average return of the stock's peer group (every
--   active company in the group, this stock included). An average of period
--   returns is exactly the return of an equal-weight basket bought at the start
--   of the period.

with watchlist as (
    select symbol, peer_group, is_benchmark
    from {{ ref('security_watchlist') }}
    where is_active
),

returns as (
    select * from {{ ref('int_prices__daily_returns') }}
),

benchmark as (
    select
        returns.date,
        returns.close as spy_close,
        returns.daily_return as spy_daily_return,
        returns.return_5d as spy_return_5d,
        returns.return_20d as spy_return_20d,
        returns.return_60d as spy_return_60d
    from returns
    inner join watchlist on returns.symbol = watchlist.symbol and watchlist.is_benchmark
),

companies as (
    select
        returns.symbol,
        returns.date,
        returns.daily_return,
        returns.return_5d,
        returns.return_20d,
        returns.return_60d,
        watchlist.peer_group
    from returns
    inner join watchlist on returns.symbol = watchlist.symbol and not watchlist.is_benchmark
),

peer as (
    select
        peer_group,
        date,
        avg(daily_return) as peer_daily_return,
        avg(return_5d) as peer_return_5d,
        avg(return_20d) as peer_return_20d,
        avg(return_60d) as peer_return_60d,
        count(*) as peer_count
    from companies
    group by peer_group, date
),

joined as (
    select
        companies.*,
        benchmark.spy_close,
        benchmark.spy_daily_return,
        benchmark.spy_return_5d,
        benchmark.spy_return_20d,
        benchmark.spy_return_60d,
        peer.peer_daily_return,
        peer.peer_return_5d,
        peer.peer_return_20d,
        peer.peer_return_60d,
        peer.peer_count
    from companies
    left join benchmark on companies.date = benchmark.date
    left join peer on companies.peer_group = peer.peer_group and companies.date = peer.date
),

rolling as (
    select
        joined.*,
        regr_slope(daily_return, spy_daily_return) over w60 as beta_raw,
        corr(daily_return, spy_daily_return) over w60 as correlation_raw,
        regr_count(daily_return, spy_daily_return) over w60 as paired_days
    from joined
    window w60 as (partition by symbol order by date rows between 59 preceding and current row)
)

select
    symbol,
    date,
    peer_group,
    spy_close,
    spy_daily_return,
    spy_return_5d,
    spy_return_20d,
    spy_return_60d,
    return_5d - spy_return_5d as excess_return_5d,
    return_20d - spy_return_20d as excess_return_20d,
    return_60d - spy_return_60d as excess_return_60d,
    peer_daily_return,
    peer_return_5d,
    peer_return_20d,
    peer_return_60d,
    peer_count,
    case when paired_days >= 40 then beta_raw end as beta_60d,
    case when paired_days >= 40 then correlation_raw end as correlation_60d
from rolling
