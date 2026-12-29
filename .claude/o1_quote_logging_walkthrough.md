# O1 quote logging: walkthrough

12-28 rejections could not be diagnosed from the log. On 12-29 at 10:13 ET Yahoo returned a usable SPY bid/ask, so
the fault was not present to reproduce. The probe also showed the bid/ask and option quotes are delayed while the
last price is live. That ruled out the fallback source first considered (a live quote would not match the delayed
option quotes). The changes are a log line with the rejected values, and the delayed quote mid as SPY for strike and
delta (the coordinating session's pick, changeable until 2027-01-04).
