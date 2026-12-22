"""Turn the event log into answers, without overclaiming.

The log records only what was observed, and this module never states more than
that. Two rules follow, and neither may be relaxed for a tidier-looking report:

Alerts are reported as arrivals, never as a current state. The API sends no
all-clear — salt says it is low and nothing is ever sent to say it was
refilled — so any `ok` would be inferred from a message that never comes.

Where coverage was lost, silence means nothing was watched, not that nothing
happened. An alert that fired during a gap was never seen, so every count is a
floor and says so.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

import click

from . import store
from .present import display_width

#: The consumables this report answers for, in the order it lists them. Every
#: one is a `store.EVENT_ONLY_KEYS` member — it has to be, since none can be
#: polled — and `tests/test_report.py` holds that relationship in place.
CONSUMABLE_KEYS = (
    "SaltNearlyEmpty",
    "RinseAidNearlyEmpty",
    "MachineCareReminder",
    "IDos1FillLevelPoor",
    "IDos2FillLevelPoor",
)

#: Which consumables belong to which kind of machine, and the keys that give
#: a machine away as that kind. The log records no appliance type, only the
#: label, so the kind is read from what the machine has been heard to say:
#: the `IDos*Active` options accompany every programme on a washing machine
#: with i-Dos, and the dishwasher options here accompany every one of its.
#: A machine that has said nothing telling is shown every consumable, since
#: hiding one would be a guess.
_CONSUMABLE_KINDS = (
    (("SaltNearlyEmpty", "RinseAidNearlyEmpty", "MachineCareReminder"),
     ("VarioSpeedPlus", "ExtraDry", "HalfLoad")),
    (("IDos1FillLevelPoor", "IDos2FillLevelPoor"),
     ("IDos1Active", "IDos2Active")),
)

#: Alerts a machine sends under a longer name for the same thing, folded onto
#: the name its box goes by. A dishwasher with a filter to clean sends
#: `MachineCareAndFilterCleaningReminder` (or the low-maintenance variant) in
#: place of the plain `MachineCareReminder`, and a Machine Care run answers
#: every one of them. Left unfolded, the box said "never fired" beside a
#: reminder that had arrived. Each must also be in `store.EVENT_ONLY_KEYS`.
ALERT_ALIASES = {
    "MachineCareAndFilterCleaningReminder": "MachineCareReminder",
    "MachineCareAndLowMaintenanceFilterCleaningReminder": "MachineCareReminder",
}

#: How long before a run is seen to start its programme may be named and
#: still be taken as that run's. The stream usually names it a second ahead
#: of `Run` (most of one dishwasher's runs in late 2026, one at three seconds), and
#: a person cannot select one programme and start another inside this.
NAMED_AHEAD_SECONDS = 5.0

#: The only transition that counts as an alert arriving.
ARRIVED = "Present"

#: How far back the default view looks. The full record is behind `-x`.
RECENT_DAYS = 14

_DAY = 86400.0

RUNNING = "Run"
FINISHED_STATES = ("Finished", "Inactive", "Ready")
#: States a run is suspended in, not ended: opening the door mid-wash goes
#: `Run -> Pause -> Run`. Leaving one of these for `Run` resumes the run that
#: is already open; it is not a new start.
SUSPENDED_STATES = ("Pause", "ActionRequired")


@dataclass(frozen=True)
class Cycle:
    """One observed run, which may not have been seen to finish."""

    label: str
    started: str
    ended: str | None
    programme: str | None


@dataclass(frozen=True)
class Alert:
    """Every instant at which one alert was observed to arrive.

    Deliberately not a state. The API sends no all-clear: salt runs low and
    says so, and nothing is ever sent to say it was refilled. Any `ok` derived
    here would be inferred from a message that never comes. What can be stated
    truthfully is when the alert fired, and how long elapsed between firings —
    so that is all this holds.
    """

    name: str
    occurrences: tuple[str, ...]

    @property
    def last(self) -> str | None:
        return self.occurrences[-1] if self.occurrences else None


def _transitions(records: list[dict]) -> list[dict]:
    return [r for r in records if "key" in r and "event" not in r]


def _last_gap(records: list[dict]) -> str | None:
    stamps = [r["ts"] for r in records if r.get("event") == "coverage_gap"]
    return max(stamps) if stamps else None


def cycles(records: list[dict]) -> list[Cycle]:
    """Pair each transition into `Run` with the next one out of it."""
    found: list[Cycle] = []
    open_cycles: dict[str, dict] = {}
    # A programme named before its run was seen to start, held for at most
    # `NAMED_AHEAD_SECONDS`. A poll always writes OperationState before
    # Programme, but the stream sends whatever order the vendor chose: the
    # pair share a timestamp, or the name leads by a second. Held no longer
    # than that: attributing an older programme to a later run would be a
    # guess dressed as an observation, and this report does not guess.
    pending: dict[str, tuple[str, str | None]] = {}

    for record in sorted(_transitions(records), key=lambda r: r["ts"]):
        label = record.get("ha", "appliance")
        if record["key"] == "Programme":
            if label in open_cycles:
                # The stream clears the programme a moment before the run is
                # seen to finish. That says the programme is over, not that
                # the run had no name, so a clear never overwrites one.
                if record.get("to") is not None:
                    open_cycles[label]["programme"] = record.get("to")
            else:
                pending[label] = (record["ts"], record.get("to"))
            continue
        if record["key"] != "OperationState":
            continue

        if record.get("to") == RUNNING:
            if label in open_cycles and record.get("from") in SUSPENDED_STATES:
                continue
            if label in open_cycles:
                # A new run started before the previous one was seen to end —
                # expected after a coverage gap, not corruption. Flush the
                # stale one as unfinished rather than silently dropping it.
                stale = open_cycles.pop(label)
                found.append(Cycle(label, stale["started"], None, stale["programme"]))
            named_at, named = pending.pop(label, (None, None))
            open_cycles[label] = {
                "started": record["ts"],
                "programme": named if _named_ahead(named_at, record["ts"])
                else None,
            }
        elif label in open_cycles and record.get("to") in FINISHED_STATES:
            started = open_cycles.pop(label)
            found.append(Cycle(label, started["started"], record["ts"],
                               started["programme"]))

    for label, started in open_cycles.items():
        found.append(Cycle(label, started["started"], None, started["programme"]))

    return sorted(found, key=lambda c: c.started)


def _named_ahead(named_at: str | None, started: str) -> bool:
    """Whether a name sent at `named_at` was close enough before `started`."""
    if named_at is None:
        return False
    seconds = store.elapsed_seconds(named_at, started)
    return seconds is not None and 0 <= seconds <= NAMED_AHEAD_SECONDS


def alerts(records: list[dict], label: str | None = None) -> list[Alert]:
    """Every arrival of every alert, oldest first, nothing discarded.

    Consumables are per-machine: passing `label` restricts the count to one
    appliance, so a household with more than one dishwasher never has their
    salt or rinse-aid arrivals merged into a single, misleading series.
    """
    seen: dict[str, list[str]] = {name: [] for name in CONSUMABLE_KEYS}

    for record in sorted(_transitions(records), key=lambda r: r["ts"]):
        if label is not None and record.get("ha") != label:
            continue
        name = ALERT_ALIASES.get(record["key"], record["key"])
        if name in seen and record.get("to") == ARRIVED:
            seen[name].append(record["ts"])

    return [Alert(name, tuple(stamps)) for name, stamps in seen.items()]


def consumables_for(records: list[dict], label: str) -> tuple[str, ...]:
    """The consumables that can belong to `label`, in `CONSUMABLE_KEYS` order.

    Every machine was once shown every consumable, which put
    "IDos1FillLevelPoor: never fired" under a dishwasher — true, but only
    because a dishwasher has no i-Dos to run low.
    """
    heard = {r["key"] for r in _transitions(records) if r.get("ha") == label}
    owned = {key
             for consumables, giveaways in _CONSUMABLE_KINDS
             if heard & (set(consumables) | set(giveaways))
             for key in consumables}
    return tuple(k for k in CONSUMABLE_KEYS if not owned or k in owned)


def intervals_days(occurrences: tuple[str, ...] | list[str]) -> list[float]:
    """Days between each consecutive pair of arrivals.

    An unreadable stamp drops its interval rather than the whole series: a
    single corrupt line should cost one gap in the arithmetic, not all of it.
    """
    found: list[float] = []
    for earlier, later in zip(occurrences, occurrences[1:]):
        seconds = store.elapsed_seconds(earlier, later)
        if seconds is not None:
            found.append(seconds / _DAY)
    return found


def cycle_intervals_days(found: list[Cycle]) -> list[float]:
    """Days between the start of each run and the start of the next."""
    starts = [c.started for c in sorted(found, key=lambda c: c.started)]
    return intervals_days(starts)


def cycle_durations_seconds(found: list[Cycle]) -> list[float]:
    """How long each run took, skipping any never seen to finish.

    An unfinished run's end is unknown, not zero: averaging in a nought would
    quietly understate every duration reported beside it.
    """
    durations = []
    for cycle in found:
        if cycle.ended is None:
            continue
        seconds = store.elapsed_seconds(cycle.started, cycle.ended)
        if seconds is not None:
            durations.append(seconds)
    return durations


#: Machine Care under each machine's own name, as short keys after
#: `daemon._tail`: the dishwasher's `Dishcare.Dishwasher.Program.MachineCare`,
#: and the washing machine's drum clean, `LaundryCare.Washer.Program.DrumClean`.
MACHINE_CARE_PROGRAMMES = ("MachineCare", "DrumClean")


def _machine_care_runs(found: list[Cycle]) -> list[Cycle]:
    return sorted((c for c in found if c.programme in MACHINE_CARE_PROGRAMMES),
                  key=lambda c: c.started)


def last_machine_care(found: list[Cycle]) -> Cycle | None:
    """The most recent recorded Machine Care run, or `None`.

    Not limited to the default view's 14-day window: "how long ago" is a
    standing fact worth showing regardless of how recent it was.
    """
    runs = _machine_care_runs(found)
    return runs[-1] if runs else None


@dataclass(frozen=True)
class CareInterval:
    """The stretch from one recorded Machine Care run to the next."""

    days: float
    washes: int
    #: A coverage gap overlaps the stretch, so `washes` is a floor.
    floor: bool


def _washes_after(found: list[Cycle], start: str, end: str | None = None) -> int:
    """Recorded runs after `start` (and before `end`) that are not Machine Care."""
    return sum(1 for c in found if c.started > start
               and (end is None or c.started < end)
               and c.programme not in MACHINE_CARE_PROGRAMMES)


def _gap_overlaps(records: list[dict], start: str, end: str) -> bool:
    """Whether coverage was lost at any point between `start` and `end`.

    A gap is stamped when coverage returns; `from` is when it was lost. One
    with no readable `from` is taken as beginning before `start`, which errs
    towards the caveat.
    """
    opened, closed = store.parse_stamp(start), store.parse_stamp(end)
    if opened is None or closed is None:
        return True
    for record in records:
        if record.get("event") != "coverage_gap":
            continue
        returned = store.parse_stamp(record.get("ts"))
        lost = store.parse_stamp(record.get("from"))
        if (returned is not None and returned > opened
                and (lost is None or lost < closed)):
            return True
    return False


def care_intervals(found: list[Cycle], records: list[dict]
                   ) -> list[CareInterval]:
    """Days and washes between each Machine Care run and the next.

    `found` is one machine's runs. The stretches before the first run and
    since the last are left out: neither is known to be complete.
    """
    runs = _machine_care_runs(found)
    intervals = []
    for earlier, later in zip(runs, runs[1:]):
        days = days_since(earlier.started, later.started)
        if days is not None:
            intervals.append(CareInterval(
                days, _washes_after(found, earlier.started, later.started),
                _gap_overlaps(records, earlier.started, later.started)))
    return intervals


def commonest_programme(found: list[Cycle]) -> tuple[str, int] | None:
    """The programme run most often, and how many times, or `None`.

    Runs whose programme was never named are not counted for or against: an
    unnamed run is missing information, not a vote for anything.
    """
    named = [c.programme for c in found if c.programme]
    if not named:
        return None
    winner = max(sorted(set(named)), key=named.count)
    return winner, named.count(winner)


def days_since(stamp: str, now: str) -> float | None:
    seconds = store.elapsed_seconds(stamp, now)
    return None if seconds is None else seconds / _DAY


def coverage(records: list[dict]) -> tuple[int, str | None]:
    """How many coverage gaps, and when the most recent one was recorded."""
    stamps = [r["ts"] for r in records if r.get("event") == "coverage_gap"]
    return len(stamps), (max(stamps) if stamps else None)


def gap_reasons(records: list[dict]) -> list[tuple[str, int]]:
    """How many coverage gaps came from each diagnosed cause, most first.

    The reason `daemon.record_gap()` attached (`restart`, `network_error`,
    `stream_lost`, ...) is otherwise buried in the raw log — this is what a
    "why do we have gaps" question actually needs.
    """
    reasons = [r["reason"] for r in records if r.get("event") == "coverage_gap"]
    counts = Counter(reasons)
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))


# --- presentation ----------------------------------------------------------
#
# Colours assume a dark terminal. Padding is always computed on the plain text
# and the style applied afterwards: an ANSI escape has no width, so styling
# first and measuring after misaligns every box on the screen.

_BORDER = dict(fg="bright_black")
_TITLE = dict(fg="bright_cyan", bold=True)
_STAMP = dict(fg="cyan")
_SPAN = dict(fg="green")
_QUIET = dict(fg="bright_black")
_CAVEAT = dict(fg="yellow")

_MIN_BOX = 58

#: The badge for an alert with no recorded arrival — quiet, not a warning.
_NEVER = "never fired"

#: The same, for a log that has yet to see the appliance run.
_NEVER_RUN = "none recorded"

#: The default view's badges for an alert or a cycle panel with nothing
#: inside the recent window — quiet, since the record is not actually empty.
_NONE_RECENT_ALERT = f"none in last {RECENT_DAYS}d"
_NONE_RECENT_RUN = f"none in last {RECENT_DAYS}d"


def _measure(text: str) -> int:
    """Display width of `text` once its colour is stripped.

    An ANSI escape occupies no columns but plenty of characters, so measuring
    styled text inflates every width and skews the box it is padding.
    """
    return display_width(click.unstyle(text))


def _number(value: float) -> str:
    """A day count a person would say out loud.

    Whole days once past a couple of them: an alert that fires every few
    months is not made clearer by half a day of precision. Below that the
    decimal is the whole story, so it stays.
    """
    return f"{value:.1f}" if value < 2 else f"{value:.0f}"


def _plural(count: int, noun: str, verb: tuple[str, str] | None = None) -> str:
    phrase = f"{count} {noun}" if count == 1 else f"{count} {noun}s"
    if verb is None:
        return phrase
    singular, plural = verb
    return f"{phrase} {singular if count == 1 else plural}"


def _duration(seconds: float) -> str:
    """`2h 20m`, the way a person describes a wash."""
    minutes = int(round(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def _ago(stamp: str, now: str) -> str:
    days = days_since(stamp, now)
    if days is None:
        return "at an unreadable time"
    if days < 1:
        hours = days * 24
        return "less than an hour ago" if hours < 1 else f"{hours:.0f} hours ago"
    return f"{int(days)} days ago"


def _heading(text: str) -> str:
    return click.style(text, fg="bright_white", bold=True)


def _box_width(panels: list[tuple[str, str, list[str], list[str]]]) -> int:
    """One width for every panel, so the boxes line up as a column."""
    needed = [_MIN_BOX]
    for title, badge, rows, footer in panels:
        needed.append(_measure(title) + _measure(badge) + 9)
        needed.extend(_measure(line) + 4 for line in rows + footer)
    return max(needed)


def _box(title: str, badge: str, rows: list[str], footer: list[str],
         width: int, *, quiet_badge: bool = False) -> list[str]:
    """One bordered panel, every line the same display width."""
    fill = width - _measure(title) - _measure(badge) - 6
    out = [
        click.style("┌ ", **_BORDER) + click.style(title, **_TITLE)
        + click.style(" " + "─" * fill + " ", **_BORDER)
        + click.style(badge, **(_QUIET if quiet_badge else _CAVEAT))
        + click.style(" ┐", **_BORDER)
    ]

    def row(text: str) -> str:
        pad = " " * (width - _measure(text) - 4)
        return (click.style("│ ", **_BORDER) + text + pad
                + click.style(" │", **_BORDER))

    out.extend(row(r) for r in rows)
    if footer:
        out.append(click.style("├" + "─" * (width - 2) + "┤", **_BORDER))
        out.extend(row(f) for f in footer)
    out.append(click.style("└" + "─" * (width - 2) + "┘", **_BORDER))
    return out


def _alert_panel(alert: Alert, now: str
                 ) -> tuple[str, str, list[str], list[str]]:
    if not alert.occurrences:
        # The message goes in the body, not a footer: a separator drawn
        # directly under the header, with nothing above it, reads as a fault.
        return (alert.name, _NEVER,
                [click.style("no arrivals recorded", **_QUIET)], [])

    spans = intervals_days(alert.occurrences)
    rows = [click.style(alert.occurrences[0], **_STAMP)]
    for stamp, span in zip(alert.occurrences[1:], spans):
        rows.append(click.style(stamp, **_STAMP) + "    "
                    + click.style(f"+{_number(span)} days", **_SPAN))

    footer = []
    if spans:
        mean = sum(spans) / len(spans)
        footer.append(
            f"every {click.style(_number(mean) + ' days', **_SPAN)} on average"
            + click.style("  ·  ", **_QUIET)
            + f"shortest {_number(min(spans))}, longest {_number(max(spans))}"
        )
    footer.append(click.style(f"last arrival {_ago(alert.last, now)}", **_QUIET))

    count = len(alert.occurrences)
    return (alert.name, f"{count} arrival{'s' if count != 1 else ''}",
            rows, footer)


def _display_label(label: str) -> str:
    """The stored label (an appliance's own lower-cased name) for a heading."""
    return label.title()


def _appliance_labels(records: list[dict]) -> list[str]:
    """Every appliance the log has ever heard from, in first-seen order.

    Read from the transitions rather than from `cycles()`: an appliance the
    recorder knows about but has never seen complete a `Run` — a washing
    machine only just connected, say — must still get its own (empty)
    section, not vanish into the other appliance's list.
    """
    seen: dict[str, None] = {}
    for record in sorted(_transitions(records), key=lambda r: r["ts"]):
        label = record.get("ha")
        if label:
            seen.setdefault(label, None)
    return list(seen)


def _group_by_label(records: list[dict], found: list[Cycle]
                    ) -> dict[str, list[Cycle]]:
    """Cycles kept apart by appliance, in the order each first appears."""
    groups: dict[str, list[Cycle]] = {label: [] for label in _appliance_labels(records)}
    for cycle in found:
        groups.setdefault(cycle.label, []).append(cycle)
    return groups


def _group_alerts_by_label(records: list[dict]) -> dict[str, list[Alert]]:
    """Alerts kept apart by appliance, in the order each first appears."""
    grouped = {}
    for label in _appliance_labels(records):
        owned = consumables_for(records, label)
        grouped[label] = [a for a in alerts(records, label=label)
                          if a.name in owned]
    return grouped


def _cycle_panel(found: list[Cycle], expanded: bool, title: str = "Cycles"
                 ) -> tuple[str, str, list[str], list[str]]:
    """Every run, with the interval since the previous one and the totals."""
    if not found:
        return (title, _NEVER_RUN,
                [click.style("no cycles recorded", **_QUIET)], [])

    ordered = sorted(found, key=lambda c: c.started)
    programmes = [c.programme or "" for c in ordered]
    width = max(_measure(p) for p in programmes)

    rows = []
    previous = None
    for cycle, programme in zip(ordered, programmes):
        took = (_duration(store.elapsed_seconds(cycle.started, cycle.ended) or 0)
                if cycle.ended else "still running")
        row = (click.style(cycle.started, **_STAMP) + "  "
               + (click.style(programme, fg="bright_yellow") if programme else "")
               + " " * (width - _measure(programme)) + "  "
               + click.style(f"{took:>13}", **_QUIET))
        if previous is not None:
            span = days_since(previous, cycle.started)
            if span is not None:
                row += click.style(f"   +{_number(span)} days", **_SPAN)
        previous = cycle.started
        rows.append(row)

    footer = []
    spans = cycle_intervals_days(ordered)
    if spans:
        mean = sum(spans) / len(spans)
        footer.append(
            f"every {click.style(_number(mean) + ' days', **_SPAN)} on average"
            + click.style("  ·  ", **_QUIET)
            + f"shortest {_number(min(spans))}, longest {_number(max(spans))}"
        )
    durations = cycle_durations_seconds(ordered)
    summary = []
    if durations:
        summary.append("typical run "
                       + click.style(_duration(sum(durations) / len(durations)),
                                     **_SPAN))
    commonest = commonest_programme(ordered)
    if commonest:
        name, count = commonest
        summary.append(f"most used {click.style(name, fg='bright_yellow')} "
                       f"({count} of {len(ordered)})")
    if summary:
        footer.append(click.style("  ·  ", **_QUIET).join(summary))

    return (title, _plural(len(ordered), "run"), rows, footer)


def _cycle_panel_recent(found: list[Cycle], title: str, now: str
                        ) -> tuple[str, str, list[str], list[str]]:
    """The default view's boxed cycle panel: last `RECENT_DAYS` only.

    The interval shown on the first visible row is still measured against
    the run immediately before it, even when that one falls outside the
    window — otherwise the first `+N days` figure would silently understate
    the gap.
    """
    if not found:
        return (title, _NEVER_RUN,
                [click.style("no cycles recorded", **_QUIET)], [])

    ordered = sorted(found, key=lambda c: c.started)
    recent = [c for c in ordered
              if (days_since(c.started, now) or 0) <= RECENT_DAYS]
    if not recent:
        return (title, _NONE_RECENT_RUN,
                [click.style(f"none in the last {RECENT_DAYS} days",
                             **_QUIET)], [])

    programmes = [c.programme or "" for c in recent]
    width = max(_measure(p) for p in programmes)

    start = ordered.index(recent[0])
    previous = ordered[start - 1].started if start > 0 else None
    rows = []
    for cycle, programme in zip(recent, programmes):
        took = (_duration(store.elapsed_seconds(cycle.started, cycle.ended) or 0)
                if cycle.ended else "still running")
        row = (click.style(cycle.started, **_STAMP) + "  "
               + (click.style(programme, fg="bright_yellow") if programme else "")
               + " " * (width - _measure(programme)) + "  "
               + click.style(f"{took:>13}", **_QUIET))
        if previous is not None:
            span = days_since(previous, cycle.started)
            if span is not None:
                row += click.style(f"   +{_number(span)} days", **_SPAN)
        previous = cycle.started
        rows.append(row)

    footer = []
    if len(recent) < len(ordered):
        footer.append(click.style(
            f"{len(ordered)} recorded in total; -x shows the full record",
            **_QUIET))

    return (title, _plural(len(recent), "run"), rows, footer)


def _alert_panel_recent(alert: Alert, now: str
                        ) -> tuple[str, str, list[str], list[str]]:
    """The default view's boxed alert panel: last `RECENT_DAYS` only."""
    if not alert.occurrences:
        return (alert.name, _NEVER,
                [click.style("no arrivals recorded", **_QUIET)], [])

    occurrences = list(alert.occurrences)
    recent = _recent(occurrences, now)
    if not recent:
        return (alert.name, _NONE_RECENT_ALERT,
                [click.style(f"last fired {_ago(alert.last, now)}",
                             **_QUIET)], [])

    start = len(occurrences) - len(recent)
    rows = []
    for index in range(start, len(occurrences)):
        stamp = occurrences[index]
        row = click.style(stamp, **_STAMP)
        if index > 0:
            span = days_since(occurrences[index - 1], stamp)
            if span is not None:
                row += "    " + click.style(f"+{_number(span)} days", **_SPAN)
        rows.append(row)

    footer = [click.style(f"last arrival {_ago(alert.last, now)}", **_QUIET)]
    if start > 0:
        footer.append(click.style(
            f"{len(occurrences)} recorded in total; -x shows the full record",
            **_QUIET))

    count = len(recent)
    return (alert.name, f"{count} arrival{'s' if count != 1 else ''} "
            f"in {RECENT_DAYS}d", rows, footer)


#: The reminder whose box also lists the Machine Care runs.
MACHINE_CARE_REMINDER = "MachineCareReminder"


def _with_machine_care(panel: tuple[str, str, list[str], list[str]],
                       found: list[Cycle], records: list[dict], now: str,
                       expanded: bool) -> tuple[str, str, list[str], list[str]]:
    """The Machine Care reminder's box, with the runs that answer it below.

    The badge is left as the reminder's own: a run is not an arrival, and the
    count of arrivals must not borrow from it. The default view lists only
    the runs inside its window, as the arrivals above them are; the footer
    says when the last one was, however long ago.
    """
    title, badge, rows, footer = panel
    if title != MACHINE_CARE_REMINDER:
        return panel

    runs = _machine_care_runs(found)
    if not runs:
        return (title, badge, rows,
                footer + [click.style("no machine care run recorded", **_QUIET)])
    shown, extra = _machine_care_rows(runs, found, records, now, expanded)
    return (title, badge, list(rows)
            + ([click.style("machine care runs", **_QUIET)] if shown else [])
            + shown, footer + extra)


def _care_interval_lines(intervals: list[CareInterval], expanded: bool
                         ) -> list[str]:
    """How often Machine Care runs, in days and in washes.

    One interval is stated as itself: calling it an average would claim a
    pattern that a single observation cannot show.
    """
    if not intervals:
        return []
    days = [i.days for i in intervals]
    washes = [i.washes for i in intervals]
    count = round(sum(washes) / len(washes))
    floor = any(i.floor for i in intervals)
    # Unwatched time may have hidden a wash, so the figure is then a floor.
    figures = (click.style(_number(sum(days) / len(days)) + " days", **_SPAN)
               + " and " + ("at least " if floor else "")
               + click.style(str(count), **_SPAN)
               + ("" if floor else " recorded")
               + (" wash" if count == 1 else " washes"))
    if len(intervals) == 1:
        return [f"{figures} between the last two runs"]
    lines = [f"every {figures} on average"]
    if expanded:
        lines.append(click.style(
            f"shortest {_number(min(days))} days, longest {_number(max(days))}"
            f"  ·  fewest washes {min(washes)}, most {max(washes)}", **_QUIET))
    return lines


def _machine_care_rows(runs: list[Cycle], found: list[Cycle],
                       records: list[dict], now: str, expanded: bool
                       ) -> tuple[list[str], list[str]]:
    """Rows for the Machine Care runs, and the footer summing them up.

    The default view lists only the runs inside its window; the footer says
    when the last one was, however long ago, the washes since, and how often
    the runs come.
    """
    shown = runs if expanded else [
        c for c in runs if (days_since(c.started, now) or 0) <= RECENT_DAYS]
    rows = []
    for cycle in shown:
        if cycle.ended is None:
            took = "still running"
        else:
            seconds = store.elapsed_seconds(cycle.started, cycle.ended)
            took = "?" if seconds is None else _duration(seconds)
        row = click.style(cycle.started, **_STAMP) + "  " + took.rjust(13)
        index = runs.index(cycle)
        if index > 0:
            span = days_since(runs[index - 1].started, cycle.started)
            if span is not None:
                row += "   " + click.style(f"+{_number(span)} days", **_SPAN)
        rows.append(row)
    # "Recorded": a wash, or a Machine Care run, during a coverage gap would
    # have gone unseen, so the log can vouch for no more than that.
    washes = _washes_after(found, runs[-1].started)
    return rows, [
        click.style(f"last machine care run {_ago(runs[-1].started, now)}",
                    **_QUIET),
        click.style(f"{washes} wash{'' if washes == 1 else 'es'} recorded "
                    "since that run", **_QUIET),
    ] + _care_interval_lines(care_intervals(found, records), expanded)


#: The title of the box a machine gets when it sends no Machine Care reminder.
MACHINE_CARE_TITLE = "Machine care"

#: How many washes a machine with no reminder of its own may run after its
#: last recorded Machine Care before its box says one is due. Unofficial: the
#: washing machine sends no reminder to relay, Bosch publishes no interval,
#: and the only claim found (a third-party guide) is that the machine asks
#: after about 20 washes below 40°C. Every wash is counted here, whatever its
#: temperature, so this errs towards saying so early.
MACHINE_CARE_DUE_WASHES = 20

#: Each Machine Care programme as the machine's own panel names it.
_MACHINE_CARE_NAMES = {"MachineCare": "Machine Care", "DrumClean": "Drum Clean"}


def _machine_care_panel(found: list[Cycle], records: list[dict], now: str,
                        expanded: bool) -> tuple[str, str, list[str], list[str]]:
    """Machine Care runs, for a machine with no reminder box to list them in.

    A washing machine sends no `MachineCareReminder`, so without this its
    drum cleans would appear only as an ordinary line among the cycles.
    """
    runs = _machine_care_runs(found)
    if not runs:
        return (MACHINE_CARE_TITLE, _NEVER_RUN,
                [click.style("no machine care run recorded", **_QUIET)], [])
    shown, footer = _machine_care_rows(runs, found, records, now, expanded)
    washes = _washes_after(found, runs[-1].started)
    if washes >= MACHINE_CARE_DUE_WASHES:
        name = _MACHINE_CARE_NAMES.get(runs[-1].programme, "Machine Care")
        footer = footer + [click.style(
            f"due: run {name} (unofficial guide: every "
            f"{MACHINE_CARE_DUE_WASHES} washes)", **_CAVEAT)]
    if expanded:
        badge = _plural(len(runs), "run")
    elif shown:
        badge = f"{_plural(len(shown), 'run')} in {RECENT_DAYS}d"
    else:
        # The message goes in the body: a separator under the header with
        # nothing above it reads as a fault. All of it, because "that run" is
        # the line above and a separator would cut the two apart.
        return (MACHINE_CARE_TITLE, _NONE_RECENT_RUN, footer, [])
    return (MACHINE_CARE_TITLE, badge, shown, footer)


def _with_care_box(panels: list[tuple[str, str, list[str], list[str]]],
                   found: list[Cycle], records: list[dict], now: str,
                   expanded: bool) -> list[tuple[str, str, list[str], list[str]]]:
    """`panels`, plus a Machine care box when no reminder box lists the runs."""
    if any(panel[0] == MACHINE_CARE_REMINDER for panel in panels):
        return panels
    return panels + [_machine_care_panel(found, records, now, expanded)]


# --- washes: how many of which, over a chosen period -------------------------

#: The period `homeconnect washes` covers when none is given.
DEFAULT_PERIOD = "60d"

_PERIOD = re.compile(
    r"^\s*(\d+)\s*(d|days?|w|weeks?|m|months?|y|years?)\s*$", re.IGNORECASE)
_UNIT_NAMES = {"d": "day", "w": "week", "m": "month", "y": "year"}


@dataclass(frozen=True)
class Period:
    """A look-back such as 60 days, 8 weeks, 3 months or 1 year."""

    amount: int
    unit: str  # one of "d", "w", "m", "y"

    def __str__(self) -> str:
        return f"{self.amount}{self.unit}"

    @property
    def phrase(self) -> str:
        """`60 days`, `3 months`, or plain `year` for a single one."""
        noun = _UNIT_NAMES[self.unit]
        return noun if self.amount == 1 else f"{self.amount} {noun}s"

    def start(self, now: str) -> str:
        """The instant `now` minus this period, in the log's stamp format.

        Months and years go by the calendar, not a fixed length: three months
        back from 31 May is 28 (or 29) February, not some day in early March.
        """
        end = store.parse_stamp(now)
        if end is None:
            raise ValueError(f"unreadable time: {now!r}")
        if self.unit in ("d", "w"):
            days = self.amount * (7 if self.unit == "w" else 1)
            begun = end - timedelta(days=days)
        else:
            months = self.amount * (12 if self.unit == "y" else 1)
            begun = _months_back(end, months)
        return begun.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_period(text: str) -> Period:
    """`60d`, `8w`, `3m`, `1y` (or `8 weeks`, `2 years`) as a `Period`."""
    match = _PERIOD.match(text or "")
    if not match or int(match.group(1)) < 1:
        raise ValueError(
            f"{text!r} is not a period: give a number and a unit, "
            "such as 60d, 8w, 3m or 1y")
    return Period(int(match.group(1)), match.group(2)[0].lower())


def _months_back(moment: datetime, months: int) -> datetime:
    index = moment.year * 12 + moment.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    following = datetime(year + month // 12, month % 12 + 1, 1,
                         tzinfo=moment.tzinfo)
    last_day = (following - timedelta(days=1)).day
    return moment.replace(year=year, month=month, day=min(moment.day, last_day))


@dataclass(frozen=True)
class WashSummary:
    """One appliance's runs inside a period, counted by programme.

    `unnamed` is kept apart from the named counts rather than filed under a
    made-up programme: a run whose name was never seen is missing
    information, not a programme of its own.
    """

    label: str
    total: int
    programmes: tuple[tuple[str, int], ...]
    unnamed: int


def wash_summaries(records: list[dict], since: str) -> list[WashSummary]:
    """Every appliance the log knows, with its runs started at or after `since`.

    An appliance with no runs in the period still gets a summary — a zero is
    an answer, and leaving the machine out would hide that it was asked about.
    """
    start = store.parse_stamp(since)
    summaries = []
    for label, found in _group_by_label(records, cycles(records)).items():
        inside = [c for c in found
                  if (when := store.parse_stamp(c.started)) is not None
                  and start is not None and when >= start]
        named = Counter(c.programme for c in inside if c.programme)
        ranked = sorted(named.items(), key=lambda pair: (-pair[1], pair[0]))
        summaries.append(WashSummary(
            label, len(inside), tuple(ranked),
            sum(1 for c in inside if not c.programme)))
    return summaries


def gaps_since(records: list[dict], since: str) -> int:
    """Coverage gaps recorded at or after `since`.

    A gap is stamped when coverage returns, so one that began just before
    the period and ended inside it is counted — erring towards the caveat.
    """
    start = store.parse_stamp(since)
    return sum(1 for r in records if r.get("event") == "coverage_gap"
               and (when := store.parse_stamp(r.get("ts"))) is not None
               and start is not None and when >= start)


def first_stamp(records: list[dict]) -> str | None:
    stamps = [r["ts"] for r in records if store.parse_stamp(r.get("ts"))]
    return min(stamps) if stamps else None


_BAR_WIDTH = 20


def _washes_panel(summary: WashSummary, days: float, floor: bool
                  ) -> tuple[str, str, list[str], list[str]]:
    title = f"{_display_label(summary.label)} washes"
    if not summary.total:
        return (title, _NEVER_RUN,
                [click.style("no runs recorded in this period", **_QUIET)], [])

    entries = [(name, count, False) for name, count in summary.programmes]
    if summary.unnamed:
        entries.append(("unnamed", summary.unnamed, True))
    name_width = max(_measure(name) for name, _, _ in entries)
    count_width = max(len(str(count)) for _, count, _ in entries)
    most = max(count for _, count, _ in entries)

    rows = []
    for name, count, quiet in entries:
        share = f"{100 * count / summary.total:.0f}%"
        bar = "█" * max(1, round(_BAR_WIDTH * count / most))
        rows.append(
            click.style(name, **(_QUIET if quiet else dict(fg="bright_yellow")))
            + " " * (name_width - _measure(name)) + "  "
            + click.style(str(count).rjust(count_width), bold=True) + "  "
            + click.style(share.rjust(4), **_QUIET) + "  "
            + click.style(bar, **(_QUIET if quiet else _SPAN)))

    footer = []
    if days >= 7:
        per_week = summary.total / days * 7
        footer.append(f"about {click.style(f'{per_week:.1f}', **_SPAN)} a week"
                      + click.style("  ·  ", **_QUIET)
                      + f"{_plural(len(summary.programmes), 'programme')} used")
    if summary.unnamed:
        footer.append(click.style(
            "unnamed: the programme was not seen before the run began",
            **_QUIET))

    badge = _plural(summary.total, "run")
    return (title, f"at least {badge}" if floor else badge, rows, footer)


def render_washes(records: list[dict], period: Period, *,
                  now: str | None = None) -> str:
    """How many of which programme each appliance ran over `period`."""
    if not records:
        return "No events recorded yet. Is the recorder running?"

    now = now or store.utc_now()
    since = period.start(now)
    gaps = gaps_since(records, since)
    began = first_stamp(records)
    # The record may start partway through the period; the rate is over the
    # part that was actually recorded, not days nobody was listening to.
    covered_from = max(since, began) if began else since
    days = (store.elapsed_seconds(covered_from, now) or 0) / _DAY

    lines = [_heading(f"Washes in the last {period.phrase}")
             + click.style(f"   since {since[:10]}", **_QUIET)]
    panels = [_washes_panel(s, days, floor=gaps > 0)
              for s in wash_summaries(records, since)]
    if not panels:
        lines += ["", click.style("No appliance has been heard from yet.",
                                  **_QUIET)]
    width = _box_width(panels) if panels else _MIN_BOX
    for panel in panels:
        lines.append("")
        lines.extend(_box(*panel, width=width,
                          quiet_badge=panel[1] == _NEVER_RUN))

    lines.append("")
    if began and began > since:
        lines.append(click.style(
            f"The record begins {began[:10]}, so only the last "
            f"{_number(days)} days of this period were watched.", **_CAVEAT))
    if gaps:
        lines.append(click.style(
            f"Counts are at least this many: "
            f"{_plural(gaps, 'coverage gap', ('falls', 'fall'))} in this "
            "period,", **_CAVEAT))
        lines.append(click.style("when a run may have gone unseen.", **_CAVEAT))
    else:
        lines.append(click.style("Coverage: no gaps in this period.", **_QUIET))
    return "\n".join(lines)


def _recent(stamps: list[str], now: str) -> list[str]:
    return [s for s in stamps
            if (days_since(s, now) or 0) <= RECENT_DAYS]


def render(records: list[dict], skipped: int = 0, *,
           expanded: bool = False, now: str | None = None) -> str:
    """A readable summary of the log.

    The default view answers "what is the state of things?" over the last
    fortnight. `expanded` answers "how often does this happen?" over the whole
    record — which is why the log is never pruned.
    """
    if not records:
        return "No events recorded yet. Is the recorder running?"

    now = now or store.utc_now()
    gaps, latest_gap = coverage(records)
    lines: list[str] = []

    found = cycles(records)
    every = alerts(records)
    labels = _appliance_labels(records)
    if len(labels) == 1:
        owned = consumables_for(records, labels[0])
        every = [alert for alert in every if alert.name in owned]

    if expanded:
        lines.append(_heading("The complete record"))
        lines.append(click.style(
            "No all-clear is ever sent, so alerts are arrivals, not current "
            "state.", **_QUIET))

        # One width across every panel, so they read as a single column
        # rather than a ragged stack. Once more than one appliance has ever
        # run, both its cycles and its alerts are grouped under its own
        # heading — otherwise a mixed household's runs and consumables sit
        # in two undifferentiated blocks with no way to tell the
        # dishwasher's salt alerts from the washing machine's.
        groups = _group_by_label(records, found)
        if len(groups) <= 1:
            sections = [(None, _with_care_box(
                [_cycle_panel(found, expanded)]
                + [_with_machine_care(_alert_panel(alert, now), found,
                                      records, now, True)
                   for alert in every], found, records, now, True))]
        else:
            alert_groups = _group_alerts_by_label(records)
            sections = [
                (_display_label(label), _with_care_box(
                    [_cycle_panel(subset, expanded,
                                  title=f"{_display_label(label)} cycles")]
                    + [_with_machine_care(_alert_panel(alert, now), subset, records,
                                          now, True)
                       for alert in alert_groups[label]],
                    subset, records, now, True))
                for label, subset in groups.items()
            ]
        width = _box_width([panel for _, panels in sections for panel in panels])
        for heading, panels in sections:
            if heading is not None:
                lines.append("")
                lines.append(_heading(heading))
            for panel in panels:
                lines.append("")
                lines.extend(_box(*panel, width=width,
                                  quiet_badge=panel[1] in (_NEVER, _NEVER_RUN)))

        if gaps:
            lines.append("")
            lines.append(click.style(
                "Counts are at least this many: "
                f"{_plural(gaps, 'coverage gap', ('means', 'mean'))} "
                "a run or an arrival may have gone unseen.", **_CAVEAT))
            for reason, count in gap_reasons(records):
                lines.append(click.style(
                    f"  {count:3} {reason}", **_QUIET))
    else:
        lines.append(_heading(f"Last {RECENT_DAYS} days"))

        groups = _group_by_label(records, found)
        if len(groups) <= 1:
            sections = [(None, _with_care_box(
                [_cycle_panel_recent(found, "Cycles", now)]
                + [_with_machine_care(_alert_panel_recent(alert, now),
                                      found, records, now, False)
                   for alert in every], found, records, now, False))]
        else:
            alert_groups = _group_alerts_by_label(records)
            sections = [
                (_display_label(label), _with_care_box(
                    [_cycle_panel_recent(subset,
                                         f"{_display_label(label)} cycles", now)]
                    + [_with_machine_care(_alert_panel_recent(alert, now),
                                          subset, records, now, False)
                       for alert in alert_groups[label]],
                    subset, records, now, False))
                for label, subset in groups.items()
            ]
        width = _box_width([panel for _, panels in sections for panel in panels])
        quiet_badges = (_NEVER, _NEVER_RUN, _NONE_RECENT_ALERT, _NONE_RECENT_RUN)
        for heading, panels in sections:
            if heading is not None:
                lines.append("")
                lines.append(_heading(heading))
            for panel in panels:
                lines.append("")
                lines.extend(_box(*panel, width=width,
                                  quiet_badge=panel[1] in quiet_badges))

        lines.append("")
        lines.append(click.style(
            "Run `homeconnect history -x` for every arrival and the intervals.",
            **_QUIET))

    # --- coverage ---
    lines.append("")
    if gaps:
        lines.append(click.style(
            f"Coverage: {_plural(gaps, 'gap')}, most recent {latest_gap}. "
            "Nothing was watched then.", **_CAVEAT))
    else:
        lines.append(click.style("Coverage: no gaps recorded.", **_QUIET))

    if skipped:
        lines.append(click.style(
            f"Skipped {_plural(skipped, 'unreadable line')} in the log.",
            **_CAVEAT))

    return "\n".join(lines)
