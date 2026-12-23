# Memory by app log: walkthrough

After each cycle and on each timer wake the daemon now logs, for example:

    Memory by app (after run …), compressed pages included: Google Chrome 6.3 GiB (45 processes); Claude 2.6 GiB (30 processes); python desktop.orchestrator_daemon 1.9 GiB

Why `top` and not RSS: when macOS is short of memory it compresses or swaps pages out, and RSS stops
counting them. The app that filled the swap can then look small. `top`'s MEM column keeps counting them.
The sizes can add up to more than the machine's RAM, so use them to compare apps.

Only the app or script name is logged. A command line can hold a token, so its arguments never are.
