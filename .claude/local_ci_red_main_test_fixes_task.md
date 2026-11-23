# local-ci red on main — task tracker
- [x] Reproduce forward-test failure at b4f943e (market_hours gate rejections, 08:06 ET)
- [x] Fake-clock matrix: b4f943e fails off-hours / passes in RTH; main passes everywhere
- [x] Fixture: gate hours check on (pinned True), NOW pin carries it
- [x] Reproduce TF test failure via stub-module collection (no xdist needed)
- [x] PathFinder-based skip + child-side tf_installed assertion
- [x] Known-issues doc + README row
- [x] First local-ci run: found a third red (Kelly test, leaked KELLY_FRACTION)
- [x] Root conftest settings-restore fixture + regression test (mutation-checked)
- [ ] `scripts/local_ci.py --profile pr` table in the PR
