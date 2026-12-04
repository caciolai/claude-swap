"""Per-account weekly cutoffs, independent of the existing 5h overrides."""
from unittest.mock import patch

import pytest

from claude_swap.autoswitch import PollEvent, TickOutcome, _headroom_by_account
from claude_swap.json_output import account_row
from claude_swap.models import AccountPolicy
from claude_swap.switcher import ClaudeAccountSwitcher
from tests.test_account_policy_cli import PolicyCliBase
from tests.test_autoswitch import _entry_for
from tests.test_priority_strategy import fleet, usage


class TestWeeklyThresholdCli(PolicyCliBase):
    def test_set_list_and_clear_weekly_preserves_five_hour_policy(self, temp_home, capsys):
        s = self._fleet(temp_home)
        self._alias(s, "3", "personal")
        self._main(["threshold", "personal", "50"])
        self._main(["threshold", "personal", "80", "--weekly"])
        assert s.account_policies()["3"].threshold == 50
        assert s.account_policies()["3"].weekly_threshold == 80
        self._main(["threshold", "--weekly"])
        output = capsys.readouterr().out
        assert "Weekly switch-away thresholds" in output
        assert "Account-3  80%" in output
        self._main(["threshold", "personal", "--weekly", "--unset"])
        assert "weeklyThreshold" not in self._record(s, "3")
        assert s.account_policies()["3"].threshold == 50

    @pytest.mark.parametrize("value", ["49", "100", "NaN", "inf", "bad"])
    def test_invalid_weekly_value_does_not_change_store(self, temp_home, value):
        s = self._fleet(temp_home)
        before = self._bytes(s)
        with pytest.raises(SystemExit):
            self._main(["threshold", "3", value, "--weekly"])
        assert self._bytes(s) == before

    def test_setting_same_value_and_clearing_missing_value_are_noops(self, temp_home):
        s = self._fleet(temp_home)
        s.set_account_threshold("3", None, weekly=True)
        s.set_account_threshold("3", 80, weekly=True)
        before = self._bytes(s)
        s.set_account_threshold("3", 80, weekly=True)
        assert self._bytes(s) == before


@pytest.mark.parametrize("bad", [True, [], {}, "bad", float("nan"), 100])
def test_corrupt_weekly_policy_inherits_without_losing_other_fields(bad):
    policy = ClaudeAccountSwitcher._policy_from_data({"accounts": {"3": {
        "threshold": 50, "weeklyThreshold": bad, "priority": 7,
    }}}, "3")
    assert policy.weekly_threshold is None
    assert policy.threshold == 50
    assert policy.priority == 7


def test_weekly_policy_is_carried_across_relogin_and_reported_in_json():
    assert ClaudeAccountSwitcher._carried_settings({
        "weeklyThreshold": 80, "threshold": 50, "email": "old@example.test",
    }) == {"weeklyThreshold": 80, "threshold": 50}
    row = account_row(3, "personal@example.test", "", "", False, None,
                      policy=AccountPolicy(threshold=50, weekly_threshold=80))
    assert row["threshold"] == 50
    assert row["weeklyThreshold"] == 80
    assert "weeklyThreshold" not in account_row(3, "personal@example.test", "", "", False, None)


def protected_fleet(temp_home, **settings):
    h = fleet(temp_home, threshold=95, weekly_threshold=95, **settings)
    h.switcher.set_account_disabled("4", True)
    h.switcher.set_account_threshold("3", 50)
    h.switcher.set_account_threshold("3", 80, weekly=True)
    return h


def test_personal_weekly_reserve_is_never_a_landing_at_or_above_eighty(temp_home):
    h = protected_fleet(temp_home, weekly_reserve_threshold=50,
                        five_hour_reserve_threshold=50, reserve_priority_floor=0)
    values = usage(h, pcts=(95, 95, 10, 0), weekly=(50, 50, 79.9, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 3
    values["3"]["seven_day"]["pct"] = 80
    values["1"]["five_hour"]["pct"] = 0
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 1
    event = next(e for e in reversed(h.events) if isinstance(e, PollEvent))
    assert event.weekly_threshold == 80
    values["1"]["five_hour"]["pct"] = 100
    assert h.tick_with_usage(values) is TickOutcome.BLOCKED
    assert h.active_number() == 1
    values["3"]["seven_day"]["pct"] = 0
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 3
    # The independent 50% 5h line also still prevents a landing.
    values["3"]["five_hour"]["pct"] = 50
    values["1"]["five_hour"]["pct"] = 0
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 1
    values["1"]["five_hour"]["pct"] = 100
    assert h.tick_with_usage(values) is TickOutcome.BLOCKED


def test_selected_model_weekly_limit_obeys_personal_override(temp_home):
    h = protected_fleet(temp_home, model="Fable")
    values = usage(h, pcts=(100, 95, 0, 0), weekly=(50, 50, 0, 0))
    values["3"]["scoped"] = [{"name": "Fable", "pct": 80}]
    assert h.tick_with_usage(values) is TickOutcome.BLOCKED
    values["3"]["scoped"][0]["pct"] = 79.9
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 3


@pytest.mark.parametrize("strategy", ["best", "weekly-first", "consume-first", "priority-consume-first"])
def test_own_weekly_departure_line_applies_across_strategies(temp_home, strategy):
    h = fleet(temp_home, strategy=strategy, threshold=95, weekly_threshold=95)
    for num in ("3", "4"):
        h.switcher.set_account_disabled(num, True)
    h.switcher.set_account_threshold("1", 80, weekly=True)
    values = usage(h, pcts=(0, 0, 0, 0), weekly=(80, 20, 0, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 2


def test_weekly_override_can_be_above_global_and_inherits_when_cleared(temp_home):
    h = protected_fleet(temp_home)
    h.switcher.set_account_threshold("2", 99, weekly=True)
    values = usage(h, pcts=(100, 0, 50, 0), weekly=(95, 97, 0, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    assert h.active_number() == 2
    h.switcher.set_account_threshold("2", None, weekly=True)
    assert h.tick_with_usage(values) is TickOutcome.BLOCKED


def test_pre_switch_refresh_rejects_personal_if_it_crossed_its_weekly_line(temp_home):
    h = protected_fleet(temp_home)
    initial = usage(h, pcts=(100, 95, 0, 0), weekly=(95, 95, 79, 0))
    fresh = usage(h, pcts=(100, 95, 0, 0), weekly=(95, 95, 80, 0))
    initial_entries = {n: _entry_for(v, h.clock.now) for n, v in initial.items()}
    fresh_entries = {n: _entry_for(v, h.clock.now) for n, v in fresh.items()}
    with patch.object(h.engine, "_collect_scheduled_usage", return_value=(
        initial_entries, initial, _headroom_by_account(initial, h.engine._models),
    )), patch.object(h.switcher, "usage_entries_by_account", return_value=fresh_entries):
        assert h.engine.tick() is TickOutcome.BLOCKED
    assert h.active_number() == 1


def test_unavailable_peers_do_not_turn_a_switcher_into_a_usage_blocker(temp_home):
    h = protected_fleet(temp_home)
    values = usage(h, pcts=(95, 95, 0, 0), weekly=(95, 95, 79, 0))
    assert h.tick_with_usage(values) is TickOutcome.SWITCHED
    values["3"]["seven_day"]["pct"] = 80
    assert h.tick_with_usage(values) is TickOutcome.BLOCKED
    assert h.active_number() == 3  # No eligible login to replace it with.
