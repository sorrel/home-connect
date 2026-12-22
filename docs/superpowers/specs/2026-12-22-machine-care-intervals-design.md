# Days and washes between machine care runs

Approved 22 December 2026.

**Why.** `homeconnect history` says when machine care last ran, but not how
often it runs. The useful measure is both days and washes between runs, to set
beside the washes since the last one.

**What.** One footer line in each machine care box (the dishwasher's reminder
box and the washing machine's own), in both views:

- one interval: `31 days and 26 recorded washes between the last two runs`,
  which is not called an average;
- two or more: `every 45 days and 23 recorded washes on average`, with the
  shortest and longest beneath it under `-x`;
- no line until two runs are recorded.

The dishwasher's box also gains the "washes recorded since that run" line the
washing machine's already has.

**Honesty.** Only stretches between two recorded runs count: the one before the
first run and the one since the last are incomplete. Care runs are not washes.
If a coverage gap overlaps any stretch, the wash figure reads `at least N
washes`. A care run missed in a gap would lengthen an interval; the report's
existing coverage caveat covers that.

**Non-goals.** No new "due" rule and no prediction. The unofficial 20-wash
guide for the washing machine is unchanged.

**Approaches.** Derived from the event log on each run (chosen), or a stored
running average (rejected: it could drift from the log, and would miss the runs
already recorded).
