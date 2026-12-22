# Nightly skip reasons: walkthrough
`-q` hid why tests skipped, so a Yahoo-outage skip could not be told apart from any other.
`-r` replaces pytest's default `fE`, so plain `-rs` would have dropped the `FAILED`/`ERROR` summary
lines that `scripts/nightly_ci_notify.py` uses to name failing tests (checked on a demo file:
`-rs` printed only the SKIPPED line, `-rfEs` printed all three). Only the `nightly` step changed.
