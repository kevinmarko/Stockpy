---
tags: [cycle-profile]
max_turns: 20
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

The daemon log is getting huge and I think something is logging far too much per cycle. investyo.log in this folder is a copy of the last cycle. Which lines are the noisiest, is any of it a real performance problem, and where in the code should I look?

Input files: investyo.log
