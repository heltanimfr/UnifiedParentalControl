"""Equipment (0.21): one model for the Switch, the PS4, the TV and the children's phones.

An equipment is what a child uses: one or more network devices (MAC), an optional platform
driver (Nintendo, Sony PS4, Google Family Link since 0.23), a planning and a timer
(« +N »: added time, in clock time, up to HH:MM, which goes on after midnight).

One rule, computed at every tick:  allowed = timer running OR planning open now.
It is applied to every MAC of the equipment (box, through the enforcer) and to its platform
(Nintendo: no limit / limit 0; PS4: PS4_UNLOCK_MIN per day / limit 0 + FORCE_LOGOUT; Family Link
(0.23.1): allowed = a Family Link bonus up to the end of the allowed range, blocked = every
bonus and unlock cancelled, then locked (1); pc-home overrides whatever Family Link holds). Exception kept from 0.15: the PS4's Internet is never cut (it must stay
online to get the Sony block); a phone's Wi-Fi follows the same rule as any equipment.
Pure functions only here, so the rule can be tested without I/O.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, tzinfo

from .profiles import Profile, is_allowed, next_change

PLATFORMS = ("none", "nintendo", "ps4", "familylink")
READ_ONLY: tuple[str, ...] = ()              # platforms only read (0.22: Family Link; written since 0.23)
DRIVEN = ("nintendo", "ps4")                  # consoles the agent writes to (one equipment each)
EXTRA_CHOICES = (15, 30, 60, 120, 180)        # « +N » (minutes), the same for every equipment
MAX_TIMER_S = 24 * 3600                       # the timer never runs more than 24 h ahead
PLATFORM_LABEL = {"none": "aucune", "nintendo": "Nintendo Switch", "ps4": "PlayStation 4",
                  "familylink": "Family Link"}
EVENT_SOURCE = {"nintendo": "switch", "ps4": "ps4"}   # journal source; other equipment: "equipment"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    by: str                 # "timer" | "planning"
    until: float | None     # epoch of the next change (end of the timer, or of the planning range)
    reason: str


def decide(profile: Profile, timer_until: float | None, now_ts: float, tz: tzinfo | None) -> Decision:
    """allowed = timer running OR planning open now. The timer is an absolute end time, so it
    goes on after midnight; once over, the planning applies again."""
    at = datetime.fromtimestamp(now_ts, tz)
    if timer_until and timer_until > now_ts:
        end = datetime.fromtimestamp(timer_until, tz)
        return Decision(True, "timer", timer_until, f"temps additionnel jusqu'à {end:%H:%M}")
    nc = next_change(profile, at)
    return Decision(is_allowed(profile, at), "planning", nc.timestamp() if nc else None,
                    f"planning {profile.name}")


def new_timer(current_until: float | None, now_ts: float, minutes: int) -> float:
    """« +N »: N more minutes, added to the time already running (as the TV and phones did)."""
    return min(max(now_ts, current_until or 0) + minutes * 60, now_ts + MAX_TIMER_S)


def state_word(allowed: bool) -> str:
    return "allowed" if allowed else "blocked"

