-- Technical indicators calculated from daily closes, in SQL, instead of four
-- Alpha Vantage indicator calls per stock per day. That keeps the daily extract
-- within the free tier's 25 calls for 20 stocks + SPY, and every formula is
-- visible and tested here. Grain: (symbol, date).
--
-- * RSI (14): the simple-average form (Cutler's RSI): average gain and loss over
--   the last 14 close-to-close changes. Wilder's version smooths exponentially,
--   so values differ slightly from charting sites. NULL until 14 changes exist.
-- * SMA 20 / 50: simple moving averages of the close. NULL until the window is full.
-- * Bollinger Bands (20, 2): SMA 20 +/- 2 population standard deviations of the
--   close, the textbook definition.

with changes as (
    select
        symbol,
        date,
        close,
        close - lag(close) over (partition by symbol order by date) as change
    from {{ ref('stg_av__daily_prices') }}
),

rolling_windows as (
    select
        symbol,
        date,
        avg(greatest(change, 0)) over w14 as avg_gain_14,
        avg(greatest(-change, 0)) over w14 as avg_loss_14,
        count(change) over w14 as changes_14,
        avg(close) over w20 as sma_20,
        stddev_pop(close) over w20 as sd_20,
        count(close) over w20 as closes_20,
        avg(close) over w50 as sma_50,
        count(close) over w50 as closes_50
    from changes
    window
        w14 as (partition by symbol order by date rows between 13 preceding and current row),
        w20 as (partition by symbol order by date rows between 19 preceding and current row),
        w50 as (partition by symbol order by date rows between 49 preceding and current row)
)

select
    symbol,
    date,
    case
        when changes_14 < 14 then null
        when avg_loss_14 = 0 then 100
        else 100 - 100 / (1 + avg_gain_14 / avg_loss_14)
    end as rsi,
    case when closes_20 = 20 then sma_20 end as sma_20,
    case when closes_50 = 50 then sma_50 end as sma_50,
    case when closes_20 = 20 then sma_20 + 2 * sd_20 end as bb_upper,
    case when closes_20 = 20 then sma_20 end as bb_middle,
    case when closes_20 = 20 then sma_20 - 2 * sd_20 end as bb_lower
from rolling_windows
