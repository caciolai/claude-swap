# Automatic switching: the exact rules

Reference for `cswap auto`, and for the menu bar's auto-switch, which runs the same engine. Everyday use is in the [README](../README.md#automatic-switching).

## Strategies

Set with `--strategy`, or `cswap config set autoswitch.strategy`.

- `best` (default) stays put until the active account nears its limit, then moves to the account with the most quota left.
- `weekly-first` switches at the same lines as `best`, with the same landing rules and hysteresis margin, but among the accounts that qualify it lands on the one whose **weekly window resets soonest** (most quota left breaks ties), so weekly quota that would otherwise expire unused gets spent first. Its at-limit and failover escapes, and the all-over-the-lines case, rank by quota left exactly as `best` does.
- `consume-first` proactively keeps you on the account whose **weekly window resets soonest** — use-it-or-lose-it — switching to a sooner-resetting account (with room to spare) even below the threshold, so perishable weekly quota isn't wasted.
- `priority-consume-first` uses shared consumption ladders when configured, then account priority and the soonest weekly reset. Without ladders it follows your own ranking first (see *Account priority tiers* below).

## Cooldown and hysteresis

A cooldown (default 5 min) and a hysteresis margin stop it flip-flopping near the threshold: a proactive switch only lands on an account that's below the threshold *and* better than the current one by the margin — a candidate that clears the margin is always taken, but two accounts hovering at the line never ping-pong. When every account is already over its switch lines, it moves to the one with the most quota left before a limit (the lowest usage on its fullest window, whatever line that window carries) under `best`, `weekly-first` and `consume-first` alike, once that account has twice the current one's remaining quota or 3 points more than it, whichever is less. When every account is exhausted it keeps checking on a bounded slow cadence, waking sooner for an imminent reset. `priority-consume-first` does neither: it holds rather than land on an account over its lines (see [Account priority tiers](#account-priority-tiers)).

Under `consume-first` the margin (10 points by default, `autoswitch.hysteresisPct`) is instead the room a landing needs. A move made below the threshold only lands on an account with at least that many points left under every one of its lines, each window against its own line: the cooldown that move starts would otherwise hold it on an account that crosses its line minutes later. Setting the margin to 0 removes that bar. A move forced by the active account's line prefers targets with that room, under `weekly-first` too, and still takes the soonest reset when none has it. An at-limit or failover escape lands on an account below its lines before one over them under every strategy; under `consume-first` it keeps the soonest-reset order only among accounts with that room, and otherwise takes the one with the most quota left.

## A separate line for the weekly windows

Set with `--weekly-threshold 97`, or `cswap config set autoswitch.weeklyThreshold 97`.

One threshold compared against the busiest window forces the same number on windows that want different ones — the 5-hour window recycles in hours (an overshoot costs one interrupted turn), while the weekly window is the budget (quota unspent before its reset is gone). With a weekly line, the 7-day window and any per-model window (`--model`) are judged against it and the threshold keeps governing the 5-hour window; every window is compared against its own line, so 7d 93% under a 97 line holds while 5h 95% under an 85 line switches, and the log names the window it measured (`7d 93% < 97%`). Points on different windows are not the same amount of work — the lines are comparable, the clocks are not.

## Per-account threshold

`cswap threshold <num|email> <pct>` gives one account its own switch-away line (50–99.9) in place of the global one: auto-switch leaves that account when *its* line is reached and prefers candidates still under *theirs*, with ranking and the hysteresis margin counting room under each account's own line rather than raw headroom. Like the global threshold it is a switch-away line, not a hard cap — with nothing under its line, or the active account at its limit, it still lands somewhere rather than stall (`priority-consume-first` is the exception: it holds, see below). With a weekly line set, the override applies to the 5-hour window only. Accounts without one keep the global threshold. `cswap threshold` alone lists the default and every override, `--unset` clears one, and the [TUI](../README.md#interactive-dashboard-tui) shows a `th 85%` badge.

### A per-account weekly line

`cswap threshold personal 80 --weekly` gives personal its own 80% line for the
7-day window and any selected per-model weekly windows, independently of its
5-hour override. Work accounts without a weekly override keep the global
`autoswitch.weeklyThreshold`. Use `cswap threshold --weekly` to list weekly
overrides and `cswap threshold personal --weekly --unset` to inherit again.
The engine reads these per-account changes on every tick; no restart is needed.

Under `priority-consume-first`, an account at or above its weekly line is never
a landing target, even during failover or when all other accounts are spent.
If the active account crosses its line, rotation switches to an eligible peer.
This is a switching safeguard, not request enforcement: polling and in-flight
turns can overshoot, and if no peer is eligible the current login remains active.
The other strategies retain their documented above-the-lines escape behavior.

## Account priority tiers

`cswap priority <num|email> <tier>` ranks an account for the `priority-consume-first` strategy: higher tiers are used first, accounts without one are tier 0 (valid tiers are 0–1000), and within a tier the account whose weekly window resets soonest goes first. It moves back to a higher tier as soon as that account is usable again (after the cooldown), and it never lands on an account at or over its switch lines — when nothing qualifies, even at the limit, it holds and keeps polling instead of relaxing them. Tiers alone change nothing; `best`, `weekly-first`, `consume-first`, and manual switching ignore them. It uses neither the hysteresis margin nor the exhausted slow cadence described above: equal tiers and reset times keep the active account, and a blocked state keeps polling at the normal interval. `cswap priority` lists every account's tier and `--unset` clears one.

## Shared consumption ladders

Configure the same percentage boundaries for every account, independently for
the 5-hour and weekly windows:

```bash
cswap config set autoswitch.fiveHourLadder 20,40,60,80
cswap config set autoswitch.weeklyLadder 20,40,60,80
```

These settings apply to `priority-consume-first`. They define five zero-based
rungs: below 20%, 20–40%, 40–60%, 60–80%, and 80% up to the account's cutoff.
Exactly 20% enters rung 1. Positions are derived from raw utilization on every
tick, including after resets, manual switches and usage on other machines;
there is no global counter to advance. The weekly rung uses the fullest 7-day
or selected per-model weekly window. An account with no 5-hour window has no
5-hour restriction and ranks as rung 0 for that window.

First exclude disabled, quarantined, unreadable and at/above-cutoff accounts.
Rank the remainder by lowest weekly rung, lowest 5-hour rung, highest account
priority, then earliest weekly reset. Exact ties keep the active account. The
legacy `reservePriorityFloor` pool separation does not apply with explicit
ladders: consumption position precedes account preference across the fleet.
If only one ladder is configured, the other window keeps its legacy reserve
point as a one-boundary ladder, or has only rung 0 if no reserve point is set.

Account-specific cutoffs remain independent of rungs. Personal at a 50% 5-hour
cutoff uses only part of its 40–60% rung; an 80% weekly cutoff excludes the final
weekly rung. Work accounts can continue to their own 95% cutoffs. The engine
refreshes usage and ranks again before committing a switch.

Ordinary rung transitions and priority returns respect the configured cooldown
(five minutes by default). Within the same weekly rung, discover at 20% 5-hour
usage yields to prefrontal below 20%; when prefrontal also reaches 20%,
higher-priority discover can reclaim work after cooldown. Reaching an eligibility
cutoff bypasses this proactive cooldown if a replacement is available. If fresh readings show the active
account recovered, the ordinary cooldown applies again. A concurrent switch
cannot be overwritten by an escape based on the previous account's cutoff.
Cutoffs govern automatic selection, not outgoing requests: in-flight work can
overshoot, and an active login remains when no replacement qualifies.

The monitor logs both usage windows, each account's rungs, next boundary and
eligibility cutoffs (not a promised switch percentage), flags ineligibility
and stale readings, and explains each switch (lower 5h rung, lower weekly rung,
priority return, earlier reset, or cutoff escape). JSON also carries progress
within a rung and the per-account cutoffs; the latest switch decision is saved
with the auto-switch state. Weekly rungs take precedence over 5-hour rungs, so
a 5-hour reset cannot pull traffic onto an account in a higher weekly band.
This balances consumption in bands and does not guarantee lasting to a weekly
reset. Other auto-switch strategies ignore ladder settings.

Restart a long-running `cswap auto` after changing global ladder settings.
Clear a ladder with `cswap config unset autoswitch.fiveHourLadder` or
`cswap config unset autoswitch.weeklyLadder` to resume legacy reserve behavior.

## Durable event history

Keep the full auto-switch event stream independently of terminal scrollback:

```bash
cswap config set autoswitch.eventLogPath /absolute/path/to/events.jsonl
cswap config set autoswitch.eventLogMaxBytes 5242880
cswap config set autoswitch.eventLogBackups 7
```

Restart the monitor after changing these global settings. Logging is opt-in;
`cswap config unset autoswitch.eventLogPath` disables it on the next launch.
All real auto-engine surfaces use the setting, including `cswap auto --once`,
the dashboard and menu bar. Dry-run never writes event history. The terminal
output and `--json` stdout stream keep their existing formats.

Every poll, switch, hold, cooldown, sleep and error event is appended as one
JSON object per line, preserving the existing event schema and full ladder
decision snapshots. Records add `monitorId` (one engine instance), `pid` and
`host` so multiple monitors or restarts can be distinguished. The file receives
typed events, not credential files, authentication headers or conversation text.
The [JSON reference](json-output.md#durable-event-files) documents the fields.

The defaults rotate at 5 MiB and retain seven backups plus the current file,
roughly 40 MiB total. `.1` is the newest archive; `.7` is the oldest. Each record
stays complete: a single event larger than the size limit occupies an oversized
file rather than being truncated. New files are private (0600 on POSIX), and a
dedicated lock serializes append and rotation across processes. Writes are
flushed to disk before the terminal receives the event. File symlinks are
followed; archives and the lock live beside the resolved target.

An unavailable/full disk, permission error or busy log lock does not stop
rotation. The monitor reports the write failure once, retries later events,
and reports a new failure if logging recovers and then fails again. Events
during a write failure may be absent from history. Existing terminal history
is not backfilled into the JSONL stream.

Inspect switches in the current file:

```bash
jq -c 'select(.event == "switch") | {ts, from, to, decision}' /absolute/path/to/events.jsonl
```

## Keeping weekly quota in reserve

The single reserve points below apply when explicit shared ladders are unset.

For `priority-consume-first`, `autoswitch.weeklyReserveThreshold` adds an optional
early line for the 7-day window and any selected per-model weekly windows:

```bash
cswap config set autoswitch.weeklyReserveThreshold 80
cswap config set autoswitch.fiveHourReserveThreshold 50
cswap config set autoswitch.weeklyThreshold 95
cswap config set autoswitch.reservePriorityFloor 1
```

Accounts at 80% weekly are parked while another account in their pool remains
below 80%. They can still be used up to the ordinary 95% weekly line when normal
capacity in that pool runs out, including when a peer reaches its 5-hour line.
`autoswitch.fiveHourReserveThreshold` provides the same early parking for the
5-hour window, independently of the weekly reserve setting. Its ordinary line
remains `autoswitch.threshold` (or its per-account override).
Every landing must stay strictly below all ordinary lines, with fresh usage;
disabled, quarantined and unreadable accounts remain excluded.

`reservePriorityFloor` separates preferred accounts from fallback accounts. With
the example's floor of 1, work accounts at priorities 100 and 99 use their normal
capacity first, then their reserves, before a personal account at priority 0.
The default floor of 0 puts all accounts in one pool. Within the selected pool,
first prefer accounts below the early 5-hour line, then accounts below the early
weekly lines. Each preference applies only if an account clears it. This means
5-hour rotation still works when every work account is using weekly reserves;
when both 5-hour windows reach their early line, their remaining reserves are
used rather than abandoning usable work capacity. Within the resulting capacity class,
higher priority wins, then the earliest weekly reset; ties keep the active
account. An active reserve stays put while no normal capacity in its pool is
usable, and a parked reserve cannot reclaim a healthy normal account's work.
This prevents alternating accounts on every cooldown without requiring extra
state across restarts. Recovery and proactive moves respect the usual cooldown.

An early line at or above the corresponding ordinary line adds no reserve for
that window. Both reserve settings are off by default and have no effect on other
strategies. Clear either with `cswap config unset autoswitch.weeklyReserveThreshold`
or `cswap config unset autoswitch.fiveHourReserveThreshold`.
Restart a long-running `cswap auto` after changing these global settings.

## Holding an account out of rotation

To hold an account out of rotation yourself — a work account you don't want touched, one you're resting — run `cswap disable <num|email>`; `cswap enable <num|email>` puts it back. Disabled accounts are skipped by auto-switch, bare `cswap switch`, and the `best` / `next-available` strategies, but stay fully managed and remain a valid explicit `cswap switch <num|email>` target. They show a `(disabled)` marker in `cswap list`, in the [TUI](../README.md#interactive-dashboard-tui), and in the [menu bar](../README.md#menu-bar-macos) — both of which also let you toggle the state in place (TUI: menu → *Disable / enable account…*; menu bar: *Disable / enable account*).

## Per-model limits

By default only the account-wide 5h/7d windows drive switching. If you work on one model and hit its **weekly per-model limit** first (e.g. Fable), add `--model Fable` (or `cswap config set autoswitch.model Fable`) to fold that model's window into the decision, so it switches off an account whose model quota is spent even while its 5h/7d windows still have room.

**Model names** are Anthropic's own per-model `display_name`s, matched case-insensitively. The exact strings for your accounts are the per-model rows in `cswap list` (e.g. a line reading `Fable: 100%`).

A setup-token account (`cswap add-token`) has a Fable row only with `usage.fableProbe` on, next to `usage.headerProbe`. Without it, `--model Fable` leaves that account's reading shown but not used for switching.

## Accounts with no 5-hour window

When the usage API reports no `five_hour` window for an account (verified Ultra accounts have no 5-hour limit), cswap judges it on its 7-day window and any `--model` window alone and shows no 5h row. A setup-token read through the rate-limit headers (`usage.headerProbe`) is judged the same way when its response carries no 5-hour headers at all; a 5-hour header without a usable utilization fails the reading instead.

## Usage polling

Usage polling is adaptive — a couple of accounts per check, busy alternates watched more closely, and exhausted ones checked about every ten minutes (or slower after 429s) — so API traffic stays flat no matter how many accounts you manage.

## When something fails

It fails safe: if a usage check errors it keeps trusting the last-known numbers, for a bounded time, while retries back off, and an expired token on an idle machine makes it hold rather than fail over (Claude Code refreshes the token on your next message).

An account whose refresh token has died is quarantined and reported until you either log in with it and re-run `cswap add --slot N`, or replace its stored credentials from a known-good export — a plain `cswap import backup.cswap` replaces dead-token slots on its own (`--force` is still required to replace other existing accounts; note a stale export can carry an already-superseded token). API-key accounts are never rotated onto unless you pass `--include-api-key-accounts`.

## Running alongside Claude Code

Runs safely alongside Claude Code: switches take the same credential locks Claude Code uses, so a swap never collides with a token refresh.

## Cron and systemd timers

For cron/systemd timers, `--once` reports the outcome in its exit code (`0` switched, `1` error, `2` nothing to do, `3` blocked — no viable target), and `--json` emits one JSON event per line:

```bash
*/5 * * * * cswap auto --once --json >> ~/.cswap-auto.log 2>&1
```

## Defaults

Defaults like the threshold and cooldown are configurable with `cswap config set autoswitch.threshold 80` — flags override them (see [Configuration](../README.md#configuration)).
