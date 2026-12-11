"""Shared usage ladders, independent cutoffs, and explainable rotation."""
import json
from unittest.mock import patch

import pytest

from claude_swap.autoswitch import (
    AutoSwitchEngine, NoSwitchEvent, PollEvent, SwitchEvent, TickOutcome,
    _consumption_status, _headroom_by_account,
)
from claude_swap.exceptions import ConfigError
from claude_swap.settings import (
    AutoSwitchSettings, load_settings, parse_ladder, save_settings,
    set_setting, settings_path, unset_setting,
)
from claude_swap.usage_store import UsageEntry
from tests.test_autoswitch import _entry_for
from tests.test_priority_strategy import fleet, usage


POINTS = (20.0, 40.0, 60.0, 80.0)


class TestLadderSettings:
    def test_roundtrip_csv_json_and_unset(self, tmp_path):
        for key in ("fiveHourLadder", "weeklyLadder"):
            set_setting(tmp_path, f"autoswitch.{key}", "20, 40,60,80")
        loaded = load_settings(tmp_path)
        assert loaded.five_hour_ladder == loaded.weekly_ladder == POINTS
        assert loaded.ladder_enabled and loaded.reserve_enabled
        assert json.loads(settings_path(tmp_path).read_text())["autoswitch"]["fiveHourLadder"] == list(POINTS)
        save_settings(tmp_path, loaded)
        assert load_settings(tmp_path) == loaded
        unset_setting(tmp_path, "autoswitch.fiveHourLadder")
        unset_setting(tmp_path, "autoswitch.weeklyLadder")
        assert not load_settings(tmp_path).ladder_enabled

    @pytest.mark.parametrize("value", ["", "20,", "40,20", "20,20", "0,20", "20,100", "nan", "inf", "bad"])
    def test_invalid_cli_ladder_writes_nothing(self, tmp_path, value):
        with pytest.raises(ConfigError):
            set_setting(tmp_path, "autoswitch.fiveHourLadder", value)
        assert not settings_path(tmp_path).exists()

    @pytest.mark.parametrize("value", [[], [True, 20], [40, 20], [20, 20], [0, 50], [float("nan")], {}, 20])
    def test_corrupt_file_ladder_falls_back_without_changing_cutoffs(self, tmp_path, value):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {
            "fiveHourLadder": value, "threshold": 95, "weeklyThreshold": 80,
        }}))
        loaded = load_settings(tmp_path)
        assert loaded.five_hour_ladder is None
        assert loaded.threshold == 95 and loaded.weekly_threshold == 80

    def test_legacy_reserve_points_supply_unconfigured_window(self):
        settings = AutoSwitchSettings(five_hour_ladder=POINTS, weekly_reserve_threshold=50)
        assert settings.five_hour_boundaries == POINTS
        assert settings.weekly_boundaries == (50,)
        assert parse_ladder("0.1,25.5,99.9") == (0.1, 25.5, 99.9)


def ladder_fleet(temp_home, **settings):
    h = fleet(temp_home, **{
        "threshold": 95, "weekly_threshold": 95, "five_hour_ladder": POINTS,
        "weekly_ladder": POINTS, **settings,
    })
    h.switcher.set_account_priority("2", 99)
    h.switcher.set_account_disabled("4", True)
    h.switcher.set_account_threshold("3", 50)
    h.switcher.set_account_threshold("3", 80, weekly=True)
    return h


def readings(h, pcts=(0, 0, 0, 0), weekly=(0, 0, 0, 0)):
    return usage(h, pcts=pcts, weekly=weekly)


def last_switch(h):
    return next(event for event in reversed(h.events) if isinstance(event, SwitchEvent))


@pytest.mark.parametrize("pct,rung", [(0, 0), (19.9, 0), (20, 1), (39.9, 1), (40, 2), (60, 3), (80, 4), (94.9, 4)])
def test_boundary_enters_next_rung_and_progress_is_derived(pct, rung):
    settings = AutoSwitchSettings(five_hour_ladder=POINTS, weekly_ladder=POINTS, weekly_threshold=95)
    status = _consumption_status({"five_hour": {"pct": pct}, "seven_day": {"pct": 10}}, settings, 95)
    assert status["fiveHour"]["rung"] == rung
    assert status["weekly"]["rung"] == 0
    assert 0 <= status["fiveHour"]["progressPct"] <= 100


def test_complete_rotation_priority_return_and_no_switches_on_unchanged_usage(temp_home):
    h = ladder_fleet(temp_home)
    values = readings(h)
    assert h.tick_with_usage(values) is TickOutcome.NO_ACTION
    for changed, expected in (("1", 2), ("2", 3), ("3", 1)):
        values[changed]["five_hour"]["pct"] = 20
        assert h.tick_with_usage(values) is TickOutcome.SWITCHED
        assert h.active_number() == expected
    assert last_switch(h).decision["reason"] == "account-priority"
    for _ in range(10):
        h.clock.advance(60)
        assert h.tick_with_usage(values) is TickOutcome.NO_ACTION
    for changed, expected in (("1", 2), ("2", 3), ("3", 1)):
        values[changed]["five_hour"]["pct"] = 40
        assert h.tick_with_usage(values) is TickOutcome.SWITCHED
        assert h.active_number() == expected
    assert h.state()["lastDecision"] == last_switch(h).decision


def test_rungs_outrank_priority_and_legacy_group_floor(temp_home):
    h = ladder_fleet(temp_home, reserve_priority_floor=1)
    assert h.tick_with_usage(readings(h, pcts=(40, 20, 0, 0))) is TickOutcome.SWITCHED
    assert h.active_number() == 3
    event = last_switch(h)
    assert event.decision["reason"] == "lower-five-hour-rung"
    assert "lower 5h rung 2 -> 0" in event.human()


def test_weekly_rung_wins_after_equal_five_hour_rungs(temp_home):
    h = ladder_fleet(temp_home)
    assert h.tick_with_usage(readings(h, pcts=(10, 10, 10, 0), weekly=(60, 40, 0, 0))) is TickOutcome.SWITCHED
    assert h.active_number() == 3
    assert last_switch(h).decision["reason"] == "lower-weekly-rung"


def test_weekly_rung_is_compared_before_five_hour_rung(temp_home):
    h = ladder_fleet(temp_home)
    values = readings(h, pcts=(19, 21, 41, 0), weekly=(79, 0, 0, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 2
    assert last_switch(h).decision["reason"] == "lower-weekly-rung"
    assert "lower weekly rung 3 -> 0" in last_switch(h).decision["detail"]
    values["1"]["five_hour"]["pct"] = 20
    assert h.tick_with_usage(values) is TickOutcome.NO_ACTION
    assert h.active_number() == 2


def test_five_hour_reset_cannot_reclaim_traffic_from_lower_weekly_band(temp_home):
    h = ladder_fleet(temp_home)
    # Prefrontal, Disco and personal at the observed reset; both work accounts
    # outrank personal, while Prefrontal has the higher work priority.
    h.switcher.set_account_priority("1", 101)
    h.switcher.set_account_priority("2", 100)
    values = readings(h, pcts=(25, 0, 20, 0), weekly=(9, 76, 6, 0))
    assert h.tick_with_usage(values) is TickOutcome.NO_ACTION
    assert h.active_number() == 1
    h.switcher.switch_to("2", json_output=True)
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 1
    assert last_switch(h).decision["reason"] == "lower-weekly-rung"


@pytest.mark.parametrize("window,cutoff", [("five_hour", 95), ("seven_day", 95)])
def test_lower_weekly_band_cannot_bypass_work_cutoffs(temp_home, window, cutoff):
    h = ladder_fleet(temp_home)
    h.switcher.set_account_disabled("3", True)
    values = readings(h, pcts=(25, 0, 0, 0), weekly=(9, 76, 0, 0))
    values["1"][window]["pct"] = cutoff
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 2
    assert last_switch(h).decision["reason"] == "eligibility-cutoff"


@pytest.mark.parametrize("window,cutoff", [("five_hour", 50), ("seven_day", 80)])
def test_personal_cutoff_truncates_rungs_and_bypasses_cooldown(temp_home, window, cutoff):
    h = ladder_fleet(temp_home, cooldown_seconds=300)
    values = readings(h, pcts=(20, 20, 0, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 3
    h.clock.advance(1)
    values["3"][window]["pct"] = cutoff
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 1
    assert last_switch(h).trigger == "cutoff"
    assert last_switch(h).decision["reason"] == "eligibility-cutoff"


def test_normal_rung_moves_wait_for_cooldown_and_reset_reclaims_work(temp_home):
    h = ladder_fleet(temp_home, cooldown_seconds=300)
    values = readings(h, pcts=(20, 20, 0, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    values["1"]["five_hour"]["pct"] = 0
    assert h.tick_with_usage(values) is TickOutcome.NO_ACTION
    assert h.active_number() == 3
    h.clock.advance(301)
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 1


def test_personal_over_cutoff_is_not_a_last_resort_landing(temp_home):
    h = ladder_fleet(temp_home)
    assert h.tick_with_usage(readings(h, pcts=(100, 95, 50, 0))) is TickOutcome.BLOCKED
    assert h.active_number() == 1


def test_missing_five_hour_window_and_selected_model_weekly_rung(temp_home):
    h = ladder_fleet(temp_home, model="Fable")
    values = readings(h, pcts=(20, 0, 0, 0))
    del values["2"]["five_hour"]
    values["2"]["scoped"] = [{"name": "Fable", "pct": 60}]
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 3
    assert last_switch(h).decision["toConsumption"]["weekly"]["rung"] == 0


def test_pre_switch_refresh_can_veto_lower_rung_target(temp_home):
    h = ladder_fleet(temp_home)
    initial = readings(h, pcts=(20, 0, 20, 0))
    fresh = readings(h, pcts=(20, 20, 20, 0))
    with patch.object(h.engine, "_collect_scheduled_usage", return_value=(
        {n: _entry_for(v, h.clock.now) for n, v in initial.items()}, initial,
        _headroom_by_account(initial, h.engine._models),
    )), patch.object(h.switcher, "usage_entries_by_account", return_value={n: _entry_for(v, h.clock.now) for n, v in fresh.items()}):
        assert h.engine.tick() is TickOutcome.NO_ACTION
    assert h.active_number() == 1


def test_stale_lowest_rung_cannot_hide_a_fresh_escape(temp_home):
    h = ladder_fleet(temp_home)
    values = readings(h, pcts=(95, 0, 20, 0))
    entries = {n: _entry_for(v, h.clock.now) for n, v in values.items()}
    entries["2"] = UsageEntry(last_good=values["2"], fetched_at=h.clock.now - 600,
                              age_s=600, trust_extended=True)
    assert h.tick_with_entries(entries) is TickOutcome.SWITCHED
    assert h.active_number() == 3


def test_cutoff_recovery_during_refresh_restores_cooldown(temp_home):
    h = ladder_fleet(temp_home, cooldown_seconds=300)
    h.engine._mutate_state(lambda state: state.update(lastSwitchAt=h.clock.now))
    initial = readings(h, pcts=(95, 0, 20, 0))
    fresh = readings(h, pcts=(20, 0, 20, 0))
    with patch.object(h.engine, "_collect_scheduled_usage", return_value=(
        {n: _entry_for(v, h.clock.now) for n, v in initial.items()}, initial,
        _headroom_by_account(initial, h.engine._models),
    )), patch.object(h.switcher, "usage_entries_by_account", return_value={n: _entry_for(v, h.clock.now) for n, v in fresh.items()}):
        assert h.engine.tick() is TickOutcome.NO_ACTION
    assert h.active_number() == 1


def test_poll_explains_positions_progress_cutoffs_and_eligibility(temp_home):
    h = ladder_fleet(temp_home)
    assert h.tick_with_usage(readings(h, pcts=(10, 45, 50, 0))) is TickOutcome.NO_ACTION
    event = next(e for e in h.events if isinstance(e, PollEvent))
    fields = event.to_json()
    assert fields["ladders"] == {"fiveHour": list(POINTS), "weekly": list(POINTS)}
    assert fields["consumption"]["1"]["fiveHour"]["progressPct"] == 50
    assert fields["consumption"]["2"]["fiveHour"]["nextBoundary"] == 60
    assert fields["consumption"]["3"]["fiveHour"]["nextBoundary"] == 50
    assert fields["consumption"]["3"]["eligibilityReason"] == "cutoff"
    assert "5h rung 0 -> 20%" in event.human()
    assert "5h 10%" in event.human()
    assert "7d 0%" in event.human()
    assert "(cutoff 95%)" in event.human()
    assert "5h rung 2 -> 50% (cutoff 50%)" in event.human()
    assert "(ladder policy)" in event.human()
    assert "switch at" not in event.human()


def test_dry_run_and_restart_do_not_need_a_global_tier_counter(temp_home):
    h = ladder_fleet(temp_home)
    values = readings(h, pcts=(20, 20, 0, 0))
    h.engine.dry_run = True
    before = h.switcher.sequence_file.read_bytes()
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert last_switch(h).decision["toConsumption"]["fiveHour"]["rung"] == 0
    assert h.switcher.sequence_file.read_bytes() == before
    assert not h.engine.state_path.exists()
    h.engine.dry_run = False
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    h.engine = AutoSwitchEngine(h.switcher, h.engine.settings, h.events.append, clock=h.clock)
    assert h.tick_with_usage(values) is TickOutcome.NO_ACTION
    assert h.active_number() == 3


@pytest.mark.parametrize("strategy", ["best", "weekly-first", "consume-first"])
def test_other_strategies_ignore_ladders(temp_home, strategy):
    h = ladder_fleet(temp_home, strategy=strategy)
    h.switcher.set_account_disabled("3", True)
    assert h.tick_with_usage(readings(h, pcts=(20, 0, 0, 0))) is TickOutcome.NO_ACTION
    assert not next(e for e in h.events if isinstance(e, PollEvent)).consumption


def test_cutoff_escape_does_not_override_a_concurrent_account_switch(temp_home):
    h = ladder_fleet(temp_home)
    def concurrent_switch(*args):
        h.switcher.switch_to("3", json_output=True)
        return "ok"
    with patch.object(h.engine, "_freshen_target", side_effect=concurrent_switch):
        assert h.tick_with_usage(readings(h, pcts=(95, 0, 20, 0))) is TickOutcome.NO_ACTION
    assert h.active_number() == 3
    assert any(isinstance(event, NoSwitchEvent) and event.reason == "active-account-changed" for event in h.events)


def test_cutoff_with_no_eligible_replacement_holds_current_login(temp_home):
    h = ladder_fleet(temp_home, cooldown_seconds=300)
    values = readings(h, pcts=(20, 20, 0, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    values["1"]["five_hour"]["pct"] = 95
    values["2"]["five_hour"]["pct"] = 95
    values["3"]["five_hour"]["pct"] = 50
    assert h.tick_with_usage(values) is TickOutcome.BLOCKED
    assert h.active_number() == 3
