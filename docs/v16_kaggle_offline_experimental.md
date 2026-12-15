# V16 Kaggle: experimental offline components

The Kaggle-related transport, receiver, and model bridge are isolated research components. Their tests cover the synthetic transport/receiver path only. They do not establish broker-origin attestation, an always-on Kaggle HTTP receiver, a private Kaggle notebook owned by the intended account, a live-data handoff, or production inference.

Kaggle Kernels run as batch executions. The current signed HTTPS receiver protocol is not an endpoint hosted by Kaggle, and the current Kaggle account discovery returned a public notebook belonging to the profile `liaalmeida`; do not overwrite it or send live market snapshots until account ownership, a new private kernel, and a private input/output lifecycle are explicitly verified. Never enable internet for the research notebook or permit it to fetch candles, broker credentials, news, or place orders. Use synthetic fixtures for CI.

Until the private batch workflow and provenance boundary are implemented and tested end to end, do not transmit live candles to Kaggle. Any Kaggle output is diagnostic only: `origin_verified=false`, `signal_actionable=false`, `execution_allowed=false`.
