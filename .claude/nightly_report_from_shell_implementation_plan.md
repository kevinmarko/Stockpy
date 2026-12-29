# Send the second Mac's nightly report from the shell: plan

1. Failing tests: the shell starts `ssh` with the dedicated key; a failed, missing or hung send is
   named and exits 0; the Python script prints one JSON line and opens no connection.
2. `scripts/nightly_ci_send_report.sh` sends; `scripts/nightly_ci_report.py` only builds;
   `scripts/nightly_local_ci.sh` calls the shell script.
3. Docs: RUNBOOK 5.1b table row, a known-issues entry. The low-priority step is already on main (#1836).
4. Quick local CI, two reviews, PR, merge, then send the Studio's last green result from a launchd job.
