# DXY/VIX macro quote contract

- Request DXY (`TVC:DXY`) and VIX (`TVC:VIX`) together from TradingView's America scanner using one-minute close, percent change, one-minute bar timestamp, and update mode.
- The value, change, bar timestamp, and feed mode must be from the same symbol row. Do not join Yahoo timestamps or response timestamps to TradingView values.
- Treat the timestamp as the M1 bar timestamp, not exchange tick time. Require a fresh M1 bar within 300 seconds and block timestamps more than 30 seconds in the future.
- Accept only `update_mode=streaming`; delayed or unknown modes are blocked even if their reported bar timestamp appears recent.
- Missing/invalid values, timestamp, duplicate symbols, stale/future bars, network/schema errors block the complete macro snapshot. Never silently replace a failed DXY/VIX component with a delayed feed.
- The existing macro readiness step fails closed unless both DXY and VIX have status `ok` and freshness `fresh`.
