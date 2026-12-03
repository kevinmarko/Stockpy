# CNN-LSTM model cache: implementation plan

Goal: cut the forecasting step's cached-inference cost without changing recorded numbers.

- Measure (done): load 41 ms, predict 39 ms, call 21 ms, tf.function 0.9 ms; call == predict bit for bit;
  RSS ~306 MB per 260 loaded+called models, ~739 MB with tf.function (rejected).
- Design: worker-side LRU keyed by path, validated by (mtime_ns, size); `model(x, training=False)`;
  `CNN_LSTM_MODEL_CACHE_MAX_MODELS` default 320 (0 = old path), passed as an optional 4th arg from
  `ForecastingEngine`.
- Docs: `docs/known_issues/cnn_lstm_inference_model_cache_2026_12.md` + README row,
  `docs/architecture/signal-engines.md` line. CLAUDE.md unchanged (no rule or command changed).
- Defaults changed: new setting ships on (forecast-ledger behavior only; outputs identical).
