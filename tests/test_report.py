import click
import pytest

from homeconnect import report
from homeconnect.present import display_width

RUN = {"ts": "2026-08-26T19:00:00Z", "ha": "dishwasher",
       "key": "OperationState", "from": "Ready", "to": "Run"}
PROG = {"ts": "2026-08-26T19:00:00Z", "ha": "dishwasher",
        "key": "Programme", "from": None, "to": "Eco50"}
FINISHED = {"ts": "2026-08-26T21:00:00Z", "ha": "dishwasher",
            "key": "OperationState", "from": "Run", "to": "Finished"}
GAP = {"ts": "2026-08-27T07:00:00Z", "event": "coverage_gap",
       "from": "2026-08-26T23:00:00Z", "reason": "stream_lost"}
SALT_LOW = {"ts": "2026-08-26T08:00:00Z", "ha": "dishwasher",
            "key": "SaltNearlyEmpty", "from": None, "to": "Present"}


def test_a_completed_cycle_is_paired():
    found = report.cycles([RUN, PROG, FINISHED])
    assert len(found) == 1
    assert found[0].started == "2026-08-26T19:00:00Z"
    assert found[0].ended == "2026-08-26T21:00:00Z"
    assert found[0].programme == "Eco50"


def test_the_name_cleared_as_a_run_ends_does_not_erase_it():
    """The stream sends `Programme -> null` a moment before the run is seen
    to finish. That says the programme is over, not that it never had a
    name — every real run in the log ended this way and lost its name."""
    cleared = {"ts": "2026-08-26T20:59:59Z", "ha": "dishwasher",
               "key": "Programme", "from": "Eco50", "to": None}
    found = report.cycles([RUN, PROG, cleared, FINISHED])
    assert found[0].programme == "Eco50"


def test_an_unfinished_cycle_has_no_end():
    found = report.cycles([RUN, PROG])
    assert found[0].ended is None


def test_a_cycle_with_no_programme_line_is_still_counted():
    found = report.cycles([RUN, FINISHED])
    assert len(found) == 1
    assert found[0].programme is None


def test_a_second_run_flushes_the_unseen_end_of_the_first():
    """Missing the end of one cycle before the next starts is expected after
    a coverage gap, not corruption — it must not silently vanish."""
    run_1 = {"ts": "2026-08-26T08:00:00Z", "ha": "dishwasher",
             "key": "OperationState", "from": "Ready", "to": "Run"}
    run_2 = {"ts": "2026-08-26T09:00:00Z", "ha": "dishwasher",
             "key": "OperationState", "from": "Ready", "to": "Run"}
    end_2 = {"ts": "2026-08-26T10:00:00Z", "ha": "dishwasher",
             "key": "OperationState", "from": "Run", "to": "Finished"}

    found = report.cycles([run_1, run_2, end_2])

    assert len(found) == 2
    by_start = {c.started: c for c in found}
    assert by_start["2026-08-26T08:00:00Z"].ended is None
    assert by_start["2026-08-26T09:00:00Z"].ended == "2026-08-26T10:00:00Z"


def test_resuming_from_a_pause_continues_the_same_run():
    """Opening the door mid-wash goes `Run -> Pause -> Run`. The resume is
    the same run carrying on, not a new one: counting it as a start used to
    show one wash as a phantom `still running` run plus a nameless second."""
    def op(ts, frm, to):
        return {"ts": ts, "ha": "washer", "key": "OperationState",
                "from": frm, "to": to}
    events = [
        op("2026-11-04T14:35:33Z", "Ready", "Run"),
        {"ts": "2026-11-04T14:35:36Z", "ha": "washer", "key": "Programme",
         "from": None, "to": "Mix"},
        op("2026-11-04T14:36:00Z", "Run", "Pause"),
        op("2026-11-04T14:36:04Z", "Pause", "Run"),
        op("2026-11-04T15:43:47Z", "Run", "Finished"),
    ]

    found = report.cycles(events)

    assert len(found) == 1
    assert found[0].started == "2026-11-04T14:35:33Z"
    assert found[0].ended == "2026-11-04T15:43:47Z"
    assert found[0].programme == "Mix"


def test_an_end_with_no_preceding_start_is_not_a_phantom_cycle():
    found = report.cycles([FINISHED])
    assert found == []


def test_interleaved_cycles_from_two_appliances_are_kept_apart():
    washer_run = {"ts": "2026-08-26T08:00:00Z", "ha": "washer",
                  "key": "OperationState", "from": "Ready", "to": "Run"}
    dryer_run = {"ts": "2026-08-26T09:00:00Z", "ha": "dryer",
                 "key": "OperationState", "from": "Ready", "to": "Run"}
    washer_end = {"ts": "2026-08-26T10:00:00Z", "ha": "washer",
                  "key": "OperationState", "from": "Run", "to": "Finished"}
    dryer_end = {"ts": "2026-08-26T11:00:00Z", "ha": "dryer",
                 "key": "OperationState", "from": "Run", "to": "Finished"}

    found = {c.label: c for c in
             report.cycles([washer_run, dryer_run, washer_end, dryer_end])}

    assert found["washer"].started == "2026-08-26T08:00:00Z"
    assert found["washer"].ended == "2026-08-26T10:00:00Z"
    assert found["dryer"].started == "2026-08-26T09:00:00Z"
    assert found["dryer"].ended == "2026-08-26T11:00:00Z"


def test_render_groups_cycles_and_alerts_under_each_machine():
    """With more than one appliance ever seen, both the cycles and the
    alerts belonging to one machine must sit together under its own
    heading, not be split into an all-cycles block and an all-alerts block
    that mixes both machines' consumables together."""
    washer_run = {"ts": "2026-08-26T08:00:00Z", "ha": "washer",
                  "key": "OperationState", "from": "Ready", "to": "Run"}
    washer_end = {"ts": "2026-08-26T10:00:00Z", "ha": "washer",
                  "key": "OperationState", "from": "Run", "to": "Finished"}
    dryer_run = {"ts": "2026-08-26T09:00:00Z", "ha": "dryer",
                 "key": "OperationState", "from": "Ready", "to": "Run"}
    dryer_end = {"ts": "2026-08-26T11:00:00Z", "ha": "dryer",
                 "key": "OperationState", "from": "Run", "to": "Finished"}
    washer_salt = dict(SALT_LOW, ha="washer", ts="2026-08-26T07:00:00Z")

    for expanded in (False, True):
        text = plain(report.render(
            [washer_run, washer_end, dryer_run, dryer_end, washer_salt],
            expanded=expanded, now=NOW))

        washer_at = text.index("Washer")
        washer_cycles_at = text.index("Washer cycles")
        washer_salt_at = text.index("SaltNearlyEmpty")
        dryer_at = text.index("Dryer")
        dryer_cycles_at = text.index("Dryer cycles")

        # The washer's heading, its cycles panel and its alert panel all
        # come before the dryer's section starts.
        assert washer_at < washer_cycles_at < washer_salt_at < dryer_at
        assert dryer_at < dryer_cycles_at


def test_each_machine_is_shown_only_its_own_kind_of_consumable():
    """i-Dos detergent is a washing machine's; salt, rinse aid and machine
    care are a dishwasher's. Listing every consumable under every machine
    put "IDos1FillLevelPoor: never fired" under the dishwasher, which reads
    as a fact about the dishwasher when it is merely a key it cannot have."""
    dishwasher_rinse = {"ts": "2026-08-26T07:00:00Z", "ha": "hektor",
                        "key": "RinseAidNearlyEmpty", "from": None,
                        "to": "Present"}
    washer_idos = {"ts": "2026-08-26T08:00:00Z", "ha": "otto",
                   "key": "IDos1FillLevelPoor", "from": None, "to": "Present"}

    for expanded in (False, True):
        text = plain(report.render([dishwasher_rinse, washer_idos],
                                   expanded=expanded, now=NOW))
        dishwasher, washer = text.split("\nOtto")

        assert "SaltNearlyEmpty" in dishwasher
        assert "IDos" not in dishwasher
        assert "IDos1FillLevelPoor" in washer
        assert "IDos2FillLevelPoor" in washer
        assert "SaltNearlyEmpty" not in washer
        assert "RinseAidNearlyEmpty" not in washer


def test_a_machine_of_unknown_kind_is_still_shown_every_consumable():
    """With nothing yet to say which kind of machine it is, hiding a panel
    would be a guess; showing them all is merely untidy."""
    text = plain(report.render([RUN, FINISHED], now=NOW))
    for name in report.CONSUMABLE_KEYS:
        assert name in text


def test_coverage_counts_gaps():
    count, latest = report.coverage([RUN, GAP, FINISHED])
    assert count == 1
    assert latest == "2026-08-27T07:00:00Z"


def test_gap_reasons_counts_each_reason_most_common_first():
    network = {"ts": "2026-08-28T07:00:00Z", "event": "coverage_gap",
               "from": "2026-08-28T06:00:00Z", "reason": "network_error"}
    network_2 = {"ts": "2026-08-29T07:00:00Z", "event": "coverage_gap",
                 "from": "2026-08-29T06:00:00Z", "reason": "network_error"}

    breakdown = report.gap_reasons([GAP, network, network_2])

    assert breakdown == [("network_error", 2), ("stream_lost", 1)]


def test_gap_reasons_is_empty_with_no_gaps():
    assert report.gap_reasons([RUN, FINISHED]) == []


def test_expanded_render_breaks_down_gap_reasons():
    text = report.render([RUN, GAP, FINISHED], expanded=True)
    assert "stream_lost" in text


def test_render_mentions_skipped_lines_when_there_are_any():
    text = report.render([RUN], skipped=3)
    assert "3" in text


def test_render_says_so_when_the_log_is_empty():
    assert "no" in report.render([], skipped=0).lower()


def test_a_programme_named_in_the_same_batch_as_the_start_is_attached():
    """The stream may name the programme either side of the state change.

    A poll always writes OperationState before Programme; the stream sends
    whatever order the vendor chose, and the pair then share a timestamp.
    """
    found = report.cycles([PROG, RUN, FINISHED])

    assert found[0].programme == "Eco50"


def test_a_programme_named_at_an_earlier_instant_is_not_attributed():
    """Attributing an older programme to a later run would be a guess."""
    earlier = dict(PROG, ts="2026-08-26T10:00:00Z")

    found = report.cycles([earlier, RUN, FINISHED])

    assert found[0].programme is None


def test_a_programme_named_a_second_before_the_start_is_attached():
    """The stream usually sends the name a second ahead of `Run`: a
    dishwasher's Machine Care in December 2026 went `Programme` at 19:17:20 and `Run` at
    19:17:21, and was listed unnamed, so it never counted as Machine Care."""
    named = dict(PROG, ts="2026-08-26T18:59:59Z", to="MachineCare")

    found = report.cycles([named, RUN, FINISHED])

    assert found[0].programme == "MachineCare"
    assert report.last_machine_care(found) is not None


def test_a_programme_named_just_outside_the_window_is_not_attributed():
    named = dict(PROG, ts="2026-08-26T18:59:54Z")

    found = report.cycles([named, RUN, FINISHED])

    assert found[0].programme is None


def test_a_programme_named_between_runs_belongs_to_the_next_one_only():
    """A name sent whilst no run is open is held for the run it precedes; it
    must never be pinned on the run that has just ended."""
    after = dict(PROG, ts="2026-08-26T21:00:01Z")
    run_2 = dict(RUN, ts="2026-08-26T21:00:03Z")

    found = report.cycles([RUN, FINISHED, after, run_2])

    assert found[0].programme is None
    assert found[1].programme == "Eco50"


def test_every_consumable_key_is_one_the_recorder_carries_across_a_poll():
    from homeconnect import store

    assert set(report.CONSUMABLE_KEYS) <= set(store.EVENT_ONLY_KEYS)


# --- Machine care: a standing "last run" fact, not a recent-activity list ---

def test_last_machine_care_picks_out_the_most_recent_run():
    older = {"ts": "2026-08-01T00:00:00Z", "ha": "dishwasher",
              "key": "OperationState", "from": "Ready", "to": "Run"}
    older_prog = {"ts": "2026-08-01T00:00:00Z", "ha": "dishwasher",
                  "key": "Programme", "from": None, "to": "MachineCare"}
    older_end = {"ts": "2026-08-01T02:00:00Z", "ha": "dishwasher",
                 "key": "OperationState", "from": "Run", "to": "Finished"}
    newer = {"ts": "2026-08-20T00:00:00Z", "ha": "dishwasher",
             "key": "OperationState", "from": "Ready", "to": "Run"}
    newer_prog = {"ts": "2026-08-20T00:00:00Z", "ha": "dishwasher",
                  "key": "Programme", "from": None, "to": "MachineCare"}
    newer_end = {"ts": "2026-08-20T02:00:00Z", "ha": "dishwasher",
                 "key": "OperationState", "from": "Run", "to": "Finished"}

    found = report.cycles([older, older_prog, older_end, newer, newer_prog,
                            newer_end, PROG, RUN, FINISHED])

    care = report.last_machine_care(found)
    assert care is not None
    assert care.started == "2026-08-20T00:00:00Z"


def test_last_machine_care_is_none_when_never_run():
    found = report.cycles([RUN, PROG, FINISHED])
    assert report.last_machine_care(found) is None


def _care_run(start: str, end: str) -> list[dict]:
    """A Machine Care run as the stream really sends it: the name arrives with
    the start, and is cleared again just before the run is seen to finish."""
    return [
        {"ts": start, "ha": "dishwasher", "key": "Programme",
         "from": None, "to": "MachineCare"},
        {"ts": start, "ha": "dishwasher", "key": "OperationState",
         "from": "Ready", "to": "Run"},
        {"ts": end, "ha": "dishwasher", "key": "Programme",
         "from": "MachineCare", "to": None},
        {"ts": end, "ha": "dishwasher", "key": "OperationState",
         "from": "Run", "to": "Finished"},
    ]


def _panel(text: str, title: str) -> str:
    """The lines of one box, from its title bar to its bottom border."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if f"┌ {title} " in line)
    end = next(i for i in range(start, len(lines)) if lines[i].startswith("└"))
    return "\n".join(lines[start:end + 1])


def test_machine_care_runs_are_listed_in_the_reminder_box():
    records = (_care_run("2026-08-01T00:00:00Z", "2026-08-01T02:16:00Z")
               + _care_run("2026-08-20T00:00:00Z", "2026-08-20T02:00:00Z"))

    box = _panel(plain(report.render(records, now=NOW)), "MachineCareReminder")

    assert "2026-08-20T00:00:00Z" in box
    assert "2h 00m" in box
    assert "last machine care run 6 days ago" in box
    # The default view keeps to its window, as the alerts above do.
    assert "2026-08-01T00:00:00Z" not in box


def test_the_full_record_lists_every_machine_care_run_with_its_interval():
    records = (_care_run("2026-08-01T00:00:00Z", "2026-08-01T02:16:00Z")
               + _care_run("2026-08-20T00:00:00Z", "2026-08-20T02:00:00Z"))

    box = _panel(plain(report.render(records, expanded=True, now=NOW)),
                 "MachineCareReminder")

    assert "2026-08-01T00:00:00Z" in box
    assert "2h 16m" in box
    assert "+19 days" in box


def test_a_run_never_seen_to_finish_is_shown_as_still_running():
    records = _care_run("2026-08-20T00:00:00Z", "2026-08-20T02:00:00Z")[:2]

    box = _panel(plain(report.render(records, now=NOW)), "MachineCareReminder")

    assert "still running" in box


def test_the_reminder_box_says_when_no_machine_care_run_was_recorded():
    box = _panel(plain(report.render([RUN, FINISHED], now=NOW)),
                 "MachineCareReminder")
    assert "no machine care run recorded" in box


def test_the_reminder_box_still_says_never_fired_beside_a_recorded_run():
    """A run is not an arrival: the badge must not borrow from it."""
    records = _care_run("2026-08-20T00:00:00Z", "2026-08-20T02:00:00Z")
    box = _panel(plain(report.render(records, now=NOW)), "MachineCareReminder")
    assert "never fired" in box.splitlines()[0]


def _care_reminder(key: str, stamp: str) -> dict:
    return {"ts": stamp, "ha": "dishwasher", "key": key,
            "from": None, "to": "Present"}


def test_the_filter_cleaning_variants_arrive_as_the_machine_care_reminder():
    """A dishwasher may send `MachineCareAndFilterCleaningReminder`, never the plain
    `MachineCareReminder`, so its box said "never fired" after one fired. Every variant answers the same Machine Care run."""
    records = [
        _care_reminder("MachineCareAndFilterCleaningReminder",
                       "2026-08-10T00:00:00Z"),
        _care_reminder("MachineCareAndLowMaintenanceFilterCleaningReminder",
                       "2026-08-20T00:00:00Z"),
    ]

    by_name = {a.name: a for a in report.alerts(records)}

    assert by_name["MachineCareReminder"].occurrences == (
        "2026-08-10T00:00:00Z", "2026-08-20T00:00:00Z")
    assert "MachineCareAndFilterCleaningReminder" not in by_name


def test_a_filter_cleaning_reminder_fills_the_machine_care_box():
    records = ([_care_reminder("MachineCareAndFilterCleaningReminder",
                               "2026-08-20T00:00:00Z")]
               + _care_run("2026-08-20T00:05:00Z", "2026-08-20T02:20:00Z"))

    box = _panel(plain(report.render(records, now=NOW)), "MachineCareReminder")

    assert "never fired" not in box
    assert "1 arrival" in box.splitlines()[0]
    assert "2h 15m" in box


def test_every_reminder_variant_is_one_the_recorder_carries_across_a_poll():
    from homeconnect import store

    assert set(report.ALERT_ALIASES) <= set(store.EVENT_ONLY_KEYS)


def _drum_clean(start: str, end: str) -> list[dict]:
    """A washing machine's Machine Care, which it calls `DrumClean`, with the
    i-Dos option that gives the machine away as a washer."""
    return [
        {"ts": start, "ha": "washer", "key": "IDos1Active",
         "from": None, "to": True},
        {"ts": start, "ha": "washer", "key": "OperationState",
         "from": "Ready", "to": "Run"},
        {"ts": start, "ha": "washer", "key": "Programme",
         "from": None, "to": "DrumClean"},
        {"ts": end, "ha": "washer", "key": "OperationState",
         "from": "Run", "to": "Finished"},
    ]


def test_a_drum_clean_is_a_machine_care_run():
    found = report.cycles(_drum_clean("2026-08-20T00:00:00Z",
                                      "2026-08-20T01:08:00Z"))
    care = report.last_machine_care(found)
    assert care is not None
    assert care.started == "2026-08-20T00:00:00Z"


def test_a_machine_with_no_reminder_box_gets_a_machine_care_box_of_its_own():
    """A washing machine sends no MachineCareReminder, so there is no reminder
    box to list its drum cleans under — they must still be shown."""
    records = (_drum_clean("2026-07-01T00:00:00Z", "2026-07-01T01:08:00Z")
               + _drum_clean("2026-08-20T00:00:00Z", "2026-08-20T01:08:00Z"))

    recent = _panel(plain(report.render(records, now=NOW)), "Machine care")
    assert "2026-08-20T00:00:00Z" in recent
    assert "1h 08m" in recent
    assert "last machine care run 6 days ago" in recent
    assert "2026-07-01T00:00:00Z" not in recent

    full = _panel(plain(report.render(records, expanded=True, now=NOW)),
                  "Machine care")
    assert "2026-07-01T00:00:00Z" in full
    assert "+50 days" in full
    assert "2 runs" in full.splitlines()[0]


def test_an_old_drum_clean_is_still_named_in_the_default_view():
    records = _drum_clean("2026-07-01T00:00:00Z", "2026-07-01T01:08:00Z")
    box = _panel(plain(report.render(records, now=NOW)), "Machine care")
    assert "none in last 14d" in box.splitlines()[0]
    assert "last machine care run 56 days ago" in box


def test_a_washer_that_never_ran_machine_care_says_so():
    records = [dict(r, ha="washer") for r in (RUN, FINISHED)] + [
        {"ts": "2026-08-26T19:00:00Z", "ha": "washer", "key": "IDos1Active",
         "from": None, "to": True}]
    box = _panel(plain(report.render(records, now=NOW)), "Machine care")
    assert "none recorded" in box.splitlines()[0]
    assert "no machine care run recorded" in box


def _washes(count: int) -> list[dict]:
    """`count` ordinary washes, an hour each, one every half-day from 1 August."""
    from datetime import datetime, timedelta
    records = []
    for n in range(count):
        start = datetime(2026, 8, 1) + timedelta(hours=12 * n)
        stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        records += [
            {"ts": stamp(start), "ha": "washer", "key": "OperationState",
             "from": "Ready", "to": "Run"},
            {"ts": stamp(start), "ha": "washer", "key": "Programme",
             "from": None, "to": "Mix"},
            {"ts": stamp(start + timedelta(hours=1)), "ha": "washer",
             "key": "OperationState", "from": "Run", "to": "Finished"},
        ]
    return records


def _care_box(records: list[dict], expanded: bool = False) -> str:
    return _panel(plain(report.render(records, expanded=expanded, now=NOW)),
                  "Machine care")


def test_the_box_counts_the_washes_since_the_last_drum_clean():
    """Washes before the drum clean, and the drum clean itself, do not count."""
    records = (_washes(3)
               + _drum_clean("2026-08-02T06:00:00Z", "2026-08-02T07:08:00Z")
               + _washes(5)[9:])   # the two washes after it
    for expanded in (False, True):
        assert "2 washes recorded since that run" in _care_box(records, expanded)
        assert "due:" not in _care_box(records, expanded)


def test_the_wash_count_sits_directly_under_the_run_it_counts_from():
    """"That run" is the line above, so no divider may come between them."""
    records = _drum_clean("2026-07-01T00:00:00Z", "2026-07-01T01:08:00Z")
    lines = _care_box(records, False).splitlines()
    run = next(i for i, line in enumerate(lines)
               if "last machine care run" in line)
    assert "0 washes recorded since that run" in lines[run + 1]


def test_a_drum_clean_is_due_once_enough_washes_follow_it():
    due = report.MACHINE_CARE_DUE_WASHES
    records = (_drum_clean("2026-07-31T00:00:00Z", "2026-07-31T01:08:00Z")
               + _washes(due))
    for expanded in (False, True):
        box = _care_box(records, expanded)
        assert f"{due} washes recorded since that run" in box
        assert "due: run Drum Clean" in box
        # The figure is not Bosch's, and the box must not pass it off as such.
        assert "unofficial" in box

    one_short = (_drum_clean("2026-07-31T00:00:00Z", "2026-07-31T01:08:00Z")
                 + _washes(due - 1))
    assert "due:" not in _care_box(one_short, True)


def _gap(lost: str | None, returned: str) -> dict:
    return {"ts": returned, "event": "coverage_gap", "from": lost,
            "reason": "restart"}


#: Two drum cleans ten days apart, with two washes before the first, four
#: between them and none after.
TWO_CLEANS = (_washes(6)
              + _drum_clean("2026-08-01T18:00:00Z", "2026-08-01T19:08:00Z")
              + _drum_clean("2026-08-11T18:00:00Z", "2026-08-11T19:08:00Z"))


def test_one_interval_between_care_runs_is_not_called_an_average():
    """Only washes between the two runs count, and not the runs themselves."""
    for expanded in (False, True):
        box = _care_box(TWO_CLEANS, expanded)
        assert "10 days and 4 recorded washes between the last two runs" in box
        assert "on average" not in box


def test_two_intervals_between_care_runs_are_averaged():
    records = TWO_CLEANS + _drum_clean("2026-08-25T18:00:00Z",
                                       "2026-08-25T19:08:00Z")
    line = "every 12 days and 2 recorded washes on average"
    spread = "shortest 10 days, longest 14  ·  fewest washes 0, most 4"
    assert line in _care_box(records)
    assert spread not in _care_box(records)
    assert line in _care_box(records, True)
    assert spread in _care_box(records, True)


def test_a_single_care_run_has_no_interval_to_show():
    box = _care_box(_drum_clean("2026-08-20T00:00:00Z",
                                "2026-08-20T01:08:00Z"), True)
    assert "between the last two runs" not in box
    assert "on average" not in box


@pytest.mark.parametrize("lost, returned, floor", [
    ("2026-08-05T00:00:00Z", "2026-08-05T09:00:00Z", True),    # inside
    ("2026-08-01T12:30:00Z", "2026-08-01T20:00:00Z", True),    # over the start
    ("2026-08-11T12:00:00Z", "2026-08-12T00:00:00Z", True),    # over the end
    (None, "2026-08-05T09:00:00Z", True),                      # start unknown
    ("2026-07-30T00:00:00Z", "2026-07-31T00:00:00Z", False),   # before
    ("2026-08-20T00:00:00Z", "2026-08-21T00:00:00Z", False),   # after
])
def test_washes_between_care_runs_are_a_floor_when_a_gap_overlaps(
        lost, returned, floor):
    box = _care_box(TWO_CLEANS + [_gap(lost, returned)])
    assert ("at least 4 washes" in box) is floor
    assert ("4 recorded washes" in box) is not floor


def test_the_dishwashers_reminder_box_shows_washes_and_interval_too():
    records = (_care_run("2026-08-01T00:00:00Z", "2026-08-01T02:00:00Z")
               + _care_run("2026-08-20T00:00:00Z", "2026-08-20T02:00:00Z"))
    box = _panel(plain(report.render(records, now=NOW)), "MachineCareReminder")
    assert "0 washes recorded since that run" in box
    assert "19 days and 0 recorded washes between the last two runs" in box


def test_a_dishwasher_lists_machine_care_only_in_its_reminder_box():
    records = _care_run("2026-08-20T00:00:00Z", "2026-08-20T02:00:00Z")
    assert "┌ Machine care " not in plain(report.render(records, now=NOW))


def test_machine_care_no_longer_has_a_line_of_its_own_below_the_boxes():
    text = plain(report.render([RUN, FINISHED], now=NOW))
    assert "Machine care:" not in text


# --- Alerts as arrivals, never as a current state ---------------------------
#
# The API sends no all-clear. A consumable alert arrives and is never
# withdrawn, so the only honest record is *when it fired*, not what is true
# now. These tests hold that line: nothing here may infer a state.

NOW = "2026-08-26T12:00:00Z"


def plain(text):
    """Strip the ANSI colour so assertions read the words, not the escapes."""
    import click
    return click.unstyle(text)


def salt_at(stamp):
    return dict(SALT_LOW, ts=stamp)


def test_an_arrival_is_recorded_with_its_instant():
    found = {a.name: a for a in report.alerts([SALT_LOW])}
    assert found["SaltNearlyEmpty"].occurrences == ("2026-08-26T08:00:00Z",)


def test_every_arrival_is_kept_not_merely_the_latest():
    """Data once recorded is never discarded — the intervals are the point."""
    records = [salt_at("2025-09-02T08:10:00Z"),
               salt_at("2026-01-14T07:55:00Z"),
               salt_at("2026-04-30T19:02:00Z")]

    found = {a.name: a for a in report.alerts(records)}

    assert found["SaltNearlyEmpty"].occurrences == (
        "2025-09-02T08:10:00Z", "2026-01-14T07:55:00Z", "2026-04-30T19:02:00Z")


def test_an_alert_never_seen_has_no_occurrences():
    found = {a.name: a for a in report.alerts([SALT_LOW])}
    assert found["RinseAidNearlyEmpty"].occurrences == ()


def test_a_transition_away_from_present_is_not_an_arrival():
    """Only a transition *to* Present is news. Were the appliance ever to
    send something else, it must not be counted as the alert firing."""
    found = {a.name: a for a in report.alerts([dict(SALT_LOW, to="Absent")])}
    assert found["SaltNearlyEmpty"].occurrences == ()


def test_alerts_can_be_filtered_to_one_appliance():
    """Consumables are per-machine: two dishwashers' salt alerts must not be
    merged into one series, or neither machine's true frequency is reported."""
    washer_salt = dict(SALT_LOW, ha="washer", ts="2026-08-01T00:00:00Z")
    dryer_salt = dict(SALT_LOW, ha="dryer", ts="2026-08-02T00:00:00Z")

    found = {a.name: a for a in report.alerts([washer_salt, dryer_salt],
                                               label="washer")}

    assert found["SaltNearlyEmpty"].occurrences == ("2026-08-01T00:00:00Z",)


def test_alerts_default_to_every_appliance_when_no_label_given():
    washer_salt = dict(SALT_LOW, ha="washer", ts="2026-08-01T00:00:00Z")
    dryer_salt = dict(SALT_LOW, ha="dryer", ts="2026-08-02T00:00:00Z")

    found = {a.name: a for a in report.alerts([washer_salt, dryer_salt])}

    assert found["SaltNearlyEmpty"].occurrences == (
        "2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z")


def test_intervals_are_the_days_between_consecutive_arrivals():
    days = report.intervals_days(("2026-01-01T00:00:00Z",
                                  "2026-01-11T00:00:00Z",
                                  "2026-02-10T00:00:00Z"))
    assert days == [10.0, 30.0]


def test_one_arrival_yields_no_interval():
    assert report.intervals_days(("2026-01-01T00:00:00Z",)) == []


def test_the_expanded_view_shows_every_arrival_and_the_arithmetic():
    records = [salt_at("2026-01-01T00:00:00Z"),
               salt_at("2026-01-11T00:00:00Z"),
               salt_at("2026-02-10T00:00:00Z")]

    text = plain(report.render(records, expanded=True, now=NOW))

    for stamp in ("2026-01-01T00:00:00Z", "2026-01-11T00:00:00Z",
                  "2026-02-10T00:00:00Z"):
        assert stamp in text
    assert "3 arrivals" in text
    assert "+10 days" in text and "+30 days" in text
    assert "20 days" in text          # the mean of 10 and 30
    assert "shortest 10" in text and "longest 30" in text


def test_the_default_view_does_not_list_the_whole_record():
    """Two weeks is the default horizon; the rest is behind -x."""
    records = [salt_at("2026-01-01T00:00:00Z"), salt_at("2026-08-20T00:00:00Z")]

    text = plain(report.render(records, now=NOW))

    assert "2026-01-01T00:00:00Z" not in text
    assert "-x" in text


def test_the_default_view_still_says_when_an_old_alert_last_fired():
    """An alert that has not fired in months is current status, not history:
    saying nothing about it would read as if it had never fired at all."""
    text = plain(report.render([salt_at("2026-01-01T00:00:00Z")], now=NOW))

    assert "SaltNearlyEmpty" in text
    assert "237 days ago" in text


def test_an_alert_never_seen_says_so_rather_than_being_omitted():
    text = plain(report.render([RUN, FINISHED], now=NOW))
    assert "never" in text.lower()
    assert "RinseAidNearlyEmpty" in text


def test_counts_are_declared_a_floor_when_coverage_was_lost():
    """An alert that fired whilst nothing was listening was never seen, so a
    count is a lower bound. Saying `x2` without that caveat overclaims."""
    text = plain(report.render([SALT_LOW, GAP], expanded=True, now=NOW))
    assert "floor" in text or "at least" in text


def test_no_caveat_about_counts_when_coverage_was_unbroken():
    text = plain(report.render([SALT_LOW], expanded=True, now=NOW))
    assert "at least" not in text


def test_the_boxes_stay_square_whatever_the_content():
    """Padding is computed on display width, never len()."""
    records = [salt_at("2026-01-01T00:00:00Z"), salt_at("2026-01-11T00:00:00Z")]

    box = [line for line in plain(report.render(records, expanded=True, now=NOW))
           .splitlines() if line.startswith(("┌", "│", "├", "└"))]

    assert len({report_width(line) for line in box}) == 1, box


def report_width(line):
    from homeconnect.present import display_width
    return display_width(line)


def test_a_lone_gap_is_described_in_the_singular():
    """`1 gap(s) mean an arrival may have gone unseen` is not English."""
    text = plain(report.render([SALT_LOW, GAP], expanded=True, now=NOW))
    assert "1 coverage gap means" in text and "gap(s)" not in text


# --- Cycles, given the same arithmetic ------------------------------------

def run_at(started, ended=None, programme=None):
    records = [{"ts": started, "ha": "dishwasher", "key": "OperationState",
                "from": "Ready", "to": "Run"}]
    if programme:
        records.append({"ts": started, "ha": "dishwasher", "key": "Programme",
                        "from": None, "to": programme})
    if ended:
        records.append({"ts": ended, "ha": "dishwasher", "key": "OperationState",
                        "from": "Run", "to": "Finished"})
    return records


def test_cycle_intervals_are_the_days_between_consecutive_starts():
    found = report.cycles(run_at("2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
                          + run_at("2026-01-04T00:00:00Z", "2026-01-04T02:00:00Z"))
    assert report.cycle_intervals_days(found) == [3.0]


def test_a_run_never_seen_to_finish_contributes_no_duration():
    """Its end is unknown, not zero. Averaging in a nought would understate
    every duration around it."""
    found = report.cycles(run_at("2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z")
                          + run_at("2026-01-04T00:00:00Z"))
    assert report.cycle_durations_seconds(found) == [7200.0]


def test_the_expanded_view_boxes_the_cycles_with_their_arithmetic():
    records = (run_at("2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z", "Eco50")
               + run_at("2026-01-04T00:00:00Z", "2026-01-04T03:00:00Z", "Eco50")
               + run_at("2026-01-09T00:00:00Z", "2026-01-09T02:00:00Z", "Auto65"))

    text = plain(report.render(records, expanded=True, now=NOW))

    assert "3 runs" in text
    assert "+3 days" in text and "+5 days" in text
    assert "4 days" in text            # the mean of 3 and 5
    assert "Eco50 (2 of 3)" in text    # the programme used most
    assert "2h 20m" in text            # the mean of 2h, 3h and 2h


def test_the_cycle_box_and_the_alert_boxes_share_one_width():
    """Every panel is one column down the page, not a ragged stack."""
    records = (run_at("2026-01-01T00:00:00Z", "2026-01-01T02:00:00Z", "Eco50")
               + [salt_at("2026-01-02T00:00:00Z")])

    box = [line for line in plain(report.render(records, expanded=True, now=NOW))
           .splitlines() if line.startswith(("┌", "│", "├", "└"))]

    assert len({report_width(line) for line in box}) == 1, box


def test_a_log_with_no_cycles_says_so_inside_the_box():
    text = plain(report.render([SALT_LOW], expanded=True, now=NOW))
    assert "no cycles recorded" in text


# --- washes ----------------------------------------------------------------


def _run(ha, start, end, programme):
    return [
        {"ts": start, "ha": ha, "key": "Programme", "from": None, "to": programme},
        {"ts": start, "ha": ha, "key": "OperationState", "from": "Ready", "to": "Run"},
        {"ts": end, "ha": ha, "key": "OperationState", "from": "Run", "to": "Finished"},
    ]


@pytest.mark.parametrize("text, amount, unit", [
    ("60d", 60, "d"), ("8w", 8, "w"), ("3m", 3, "m"), ("1y", 1, "y"),
    ("2 years", 2, "y"), ("6 Months", 6, "m"), ("1 week", 1, "w"),
])
def test_periods_parse_in_days_weeks_months_and_years(text, amount, unit):
    assert report.parse_period(text) == report.Period(amount, unit)


@pytest.mark.parametrize("text", ["", "60", "d", "0d", "3x", "-1w", "1.5m"])
def test_nonsense_periods_are_refused(text):
    with pytest.raises(ValueError):
        report.parse_period(text)


def test_months_and_years_go_by_the_calendar():
    now = "2026-05-31T12:00:00Z"
    assert report.parse_period("3m").start(now) == "2026-02-28T12:00:00Z"
    assert report.parse_period("1y").start(now) == "2025-05-31T12:00:00Z"
    assert report.parse_period("2w").start(now) == "2026-05-17T12:00:00Z"
    assert report.parse_period("60d").start(now) == "2026-04-01T12:00:00Z"


def test_washes_are_counted_by_programme_for_each_appliance():
    records = (
        _run("hektor", "2026-11-01T19:00:00Z", "2026-11-01T21:00:00Z", "Eco50")
        + _run("hektor", "2026-11-05T19:00:00Z", "2026-11-05T20:00:00Z", "QuickD")
        + _run("hektor", "2026-11-09T19:00:00Z", "2026-11-09T21:00:00Z", "Eco50")
        + _run("otto", "2026-11-02T09:00:00Z", "2026-11-02T11:00:00Z", "Mix")
        + _run("otto", "2026-11-03T09:00:00Z", "2026-11-03T11:00:00Z", None)
    )
    summaries = {s.label: s for s in report.wash_summaries(
        records, "2026-10-01T00:00:00Z")}

    assert summaries["hektor"].total == 3
    assert summaries["hektor"].programmes == (("Eco50", 2), ("QuickD", 1))
    assert summaries["otto"].programmes == (("Mix", 1),)
    assert summaries["otto"].unnamed == 1


def test_runs_before_the_period_are_left_out_but_the_appliance_is_not():
    records = _run("otto", "2026-06-01T09:00:00Z", "2026-06-01T11:00:00Z", "Mix")
    [summary] = report.wash_summaries(records, "2026-10-01T00:00:00Z")
    assert (summary.label, summary.total) == ("otto", 0)


def test_the_washes_report_names_the_period_and_counts():
    records = (
        _run("hektor", "2026-11-01T19:00:00Z", "2026-11-01T21:00:00Z", "Eco50")
        + _run("otto", "2026-11-02T09:00:00Z", "2026-11-02T11:00:00Z", "Mix")
    )
    text = click.unstyle(report.render_washes(
        records, report.parse_period("8w"), now="2026-12-01T00:00:00Z"))
    assert "Washes in the last 8 weeks" in text
    assert "Hektor washes" in text and "Otto washes" in text
    assert "Eco50" in text and "Mix" in text
    assert "no gaps in this period" in text


def test_a_gap_in_the_period_makes_every_count_a_floor():
    records = (_run("hektor", "2026-11-01T19:00:00Z", "2026-11-01T21:00:00Z", "Eco50")
               + [dict(GAP, ts="2026-11-10T07:00:00Z")])
    text = click.unstyle(report.render_washes(
        records, report.parse_period("60d"), now="2026-12-01T00:00:00Z"))
    assert "at least 1 run" in text
    assert "Counts are at least this many" in text


def test_a_record_younger_than_the_period_says_so():
    records = _run("hektor", "2026-11-20T19:00:00Z", "2026-11-20T21:00:00Z", "Eco50")
    text = click.unstyle(report.render_washes(
        records, report.parse_period("1y"), now="2026-12-01T00:00:00Z"))
    assert "The record begins 2026-11-20" in text


def test_washes_boxes_line_up():
    records = (
        _run("hektor", "2026-11-01T19:00:00Z", "2026-11-01T21:00:00Z", "IntensivPower")
        + _run("otto", "2026-11-02T09:00:00Z", "2026-11-02T11:00:00Z", None)
    )
    text = click.unstyle(report.render_washes(
        records, report.parse_period("60d"), now="2026-12-01T00:00:00Z"))
    widths = {display_width(line) for line in text.splitlines()
              if line and line[0] in "┌│├└"}
    assert len(widths) == 1
