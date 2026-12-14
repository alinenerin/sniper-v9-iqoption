# V16 Kaggle: experimental offline components

The four source files previously stored as fragments are now reconstructed and checked into this branch: `market_data_contract.py`, `scripts/v16_candle_adapter.py`, `scripts/v16_analysis_contract.py`, and `scripts/v16_kaggle_transport.py`. Their SHA-256 hashes were verified against the checked-in fragment manifest. To revalidate a fresh checkout, run `python scripts/restore_v16_experimental_sources.py` (it replaces `market_data_contract.py` and recreates the three files under `scripts/`).

Run the synthetic tests with `python -m unittest tests.test_v16_kaggle_producer tests.test_v16_kaggle_transport tests.test_v16_kaggle_receiver`.

This is an offline experiment, not a deployment or complete end-to-end integration. Source provenance, a safe live channel and execution with real market candles have not been established. Do not transmit real candles or place orders. No gateway or deployment is enabled by this branch.
