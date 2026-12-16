# L11 phase 1: net-issuance coverage pass (walkthrough, 2026-12-16)

**What it does.** For every quarterly signal day (last session of March, June, September, December) and every
lab-universe name, it reads two cover-page share counts from EDGAR facts, one filed about a year before the other,
puts the old one in the new one's share units (splits between the two filing dates), and records
`ln(S_new / S_old)` plus a status. The statuses explain every name that cannot be measured. It then applies the
study file's STOP rule. It never computes a return.

**Why coverage first.** The signal needs two usable share counts a year apart, which is harder to get than L8's one.
If fewer than 8 years have at least half the universe measured at every signal, or the sector groups leave fewer
than 25 ranked names, the group stops before any return exists, so a thin data set can never be rescued by looking
at results.

**Reuse.** Share counts come from `lab_value.share_count` (L8's reader, including the dei-then-us-gaap order and the
multi-class screen), splits from `lab_quality.split_index`, peer groups from `sector_peer_groups`, the universe and
signal days from L8's builder. The only new vendor call is the same EDGAR facts fetch with a share-only trim.

**What is deliberately not here.** No `low_issuance` book, no gate, no guards, no freeze, no scheduler entry, no
registry arms, no sleeve. The CLI refuses `--study l11` without `--coverage-only`.

**Choices fixed in a dated note before any data was read.** 2005 data start (reuses the existing bars cache),
the STOP rule's median taken over usable-year quarters, no FMP market-value screen in the coverage pass, an
inclusive 1.2 split threshold.

**Verification.** See the PR. The real run needs the Mac's database and bars cache, so it follows the merge.
