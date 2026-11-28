"""Profiles: allowed time windows per weekday. Outside them, access is cut.

Pure functions only (no I/O), so the rules can be tested exhaustively.
Days: 0 = Monday ... 6 = Sunday (datetime.weekday()). Minutes: 0..1440, end exclusive.
A window cannot cross midnight: 22:00-07:00 is written as 22:00-24:00 and 00:00-07:00 next day.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

DAYS_FR = ("Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche")


@dataclass(frozen=True)
class Window:
    day: int
    start: int   # minutes since midnight
    end: int     # exclusive, up to 1440

    def validate(self) -> None:
        if not 0 <= self.day <= 6:
            raise ValueError(f"jour {self.day} inconnu (0 = lundi … 6 = dimanche)")
        if not (0 <= self.start < self.end <= 1440):
            day = DAYS_FR[self.day]
            if self.end <= self.start:
                raise ValueError(f"{day} {fmt_min(self.start)} → {fmt_min(self.end)} : la fin doit être après le début. "
                                 f"Une plage ne passe pas minuit : faites {fmt_min(self.start)} → 24:00 le {day.lower()}, "
                                 f"puis 00:00 → {fmt_min(self.end)} le jour suivant")
            raise ValueError(f"{day} {fmt_min(self.start)} → {fmt_min(self.end)} : horaire hors de la journée")


@dataclass(frozen=True)
class Profile:
    id: int
    name: str
    always_free: bool
    windows: tuple[Window, ...] = field(default_factory=tuple)
    system: int = 0        # 0 = user profile, 1 = "Pas de restriction", 2 = "Pas d'internet" (fixed, not deletable)

    def validate(self) -> None:
        if not self.name.strip() or len(self.name.strip()) > 30:
            raise ValueError("le nom doit faire de 1 à 30 caractères")
        for w in self.windows:
            w.validate()
        for d in range(7):
            ws = sorted((w for w in self.windows if w.day == d), key=lambda w: w.start)
            for a, b in zip(ws, ws[1:]):
                if b.start < a.end:
                    raise ValueError(f"{DAYS_FR[d]} : les plages {fmt_min(a.start)} → {fmt_min(a.end)} "
                                     f"et {fmt_min(b.start)} → {fmt_min(b.end)} se chevauchent")
        if self.system == 1 and not self.always_free:
            raise ValueError("the « Pas de restriction » profile must stay always free")
        if self.system == 2 and (self.always_free or self.windows):
            raise ValueError("the « Pas d'internet » profile must stay always cut")

    def minutes_per_week(self) -> int:
        return 7 * 1440 if self.always_free else sum(w.end - w.start for w in self.windows)


def fmt_min(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def parse_hhmm(s: str) -> int:
    h, m = s.strip().split(":")
    v = int(h) * 60 + int(m)
    if not 0 <= v <= 1440 or not 0 <= int(m) < 60:
        raise ValueError(f"heure invalide : {s!r}")
    return v


def is_allowed(p: Profile, at: datetime) -> bool:
    if p.always_free:
        return True
    minute = at.hour * 60 + at.minute
    day = at.weekday()
    return any(w.day == day and w.start <= minute < w.end for w in p.windows)


def next_change(p: Profile, at: datetime) -> datetime | None:
    """First instant after `at` where is_allowed() flips, or None if it never does."""
    if p.always_free or not p.windows:
        return None
    current = is_allowed(p, at)
    base = at.replace(hour=0, minute=0, second=0, microsecond=0)
    candidates = []
    for offset in range(0, 8):
        day_start = base + timedelta(days=offset)
        wd = day_start.weekday()
        for w in p.windows:
            if w.day == wd:
                for m in (w.start, w.end):
                    t = day_start + timedelta(minutes=m)
                    if t > at:
                        candidates.append(t)
    for t in sorted(set(candidates)):
        if is_allowed(p, t) != current:
            return t
    return None
