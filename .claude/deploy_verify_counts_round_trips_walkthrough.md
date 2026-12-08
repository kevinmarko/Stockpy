# deploy_verify counts round trips (walkthrough)

The paper broker caps an exit at a share of the bar's volume (ADV participation; tighter
pre-market). A capped exit fills in pieces and the transactions bridge writes one closed
row per piece, the earlier ones tagged "(partial close)". Every reader of the track record
counts a position round trip once (`execution/model_trade_policy.py` module docstring);
the deploy script's reader 3 was the one place that took `len()` of the unmerged rows.
`kelly_basis_count` applies the same `group_round_trips_df` Kelly applies, so the four
readers again measure the same thing and a real drift still shows.
