# pip-audit exceptions: walkthrough

`make local-ci ARGS="--only pip-audit"` now passes and prints:

    ALLOWED lightgbm 4.7.0 CVE-2026-92786 until 2027-01-23: ...
    ALLOWED pillow 13.0.0 CVE-2026-137940 until 2027-01-23: ...

Checked against the real tool: it audited 199 packages (199 installed, 0 skipped); a directory with no
packages fails; on 2027-01-24 both findings are blocked as expired.

pip warns that "your local environment will not be audited". The old step printed it too; the package
count above shows the project's `.venv` is what gets audited.

Added beyond the approved plan: a report that audited no packages fails, because a wrong directory
otherwise reads as clean.

Not checked: the packages installed on the operator's Mac.
