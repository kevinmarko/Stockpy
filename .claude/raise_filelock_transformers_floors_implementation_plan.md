# Raise the filelock and transformers security floors

## Why
`requirements.txt` allowed versions that `pip-audit` reports as vulnerable (`filelock>=4.2.1`, `transformers>=5.10.0`).
An install that already satisfied a floor was never upgraded, so an existing environment could stay on them.

## Change
* `filelock>=4.2.1` -> `>=4.3.0` (the lowest release with no finding: 30 findings on 4.2.10).
* `transformers>=5.10.0` -> `>=5.25.0` (fixes CVE-2026-145808).
* No other file. No product code, setting or default changes.

## Verification
Audit the two new floor versions, resolve both requirement files together, then the full `make local-ci`.

## Docs
The reason for each floor lives in the comment beside it in `requirements.txt`; no other doc names these versions.
