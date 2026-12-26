"""Sesiones de la bolsa de Nueva York, calculadas con sus reglas de festivos.

El US500 cotiza también en muchos festivos, así que el precio no dice si hay sesión. No cubre los cierres
extraordinarios (un luto nacional, por ejemplo).
"""

from __future__ import annotations

from datetime import date, time, timedelta

OPEN, CLOSE, EARLY_CLOSE = time(9, 30), time(16), time(13)
MON, THU, FRI, SAT, SUN = 0, 3, 4, 5, 6


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _observed(day: date) -> date:
    return day + timedelta(days={SAT: -1, SUN: 1}.get(day.weekday(), 0))


def _easter(year: int) -> date:
    """Algoritmo gregoriano anónimo."""
    a, b, c = year % 19, year // 100, year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    month, day = divmod(h + k - 7 * m + 114, 31)
    return date(year, month, day + 1)


def holidays(year: int) -> set[date]:
    new_year = date(year, 1, 1)
    last_of_may = date(year, 5, 31)
    days = {
        _nth(year, 1, MON, 3), _nth(year, 2, MON, 3), _easter(year) - timedelta(days=2),
        last_of_may - timedelta(days=last_of_may.weekday()), _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)), _nth(year, 9, MON, 1), _nth(year, 11, THU, 4), _observed(date(year, 12, 25)),
    }
    if new_year.weekday() != SAT:  # en sábado no se traslada al viernes, que es del año anterior
        days.add(_observed(new_year))
    return days


def close_of(day: date) -> time | None:
    """Hora de cierre de ese día, en Nueva York; None si no hay sesión."""
    if day.weekday() >= SAT or day in holidays(day.year):
        return None
    eve = (day.month, day.day) in ((7, 3), (12, 24))
    after_thanksgiving = day == _nth(day.year, 11, THU, 4) + timedelta(days=1)
    return EARLY_CLOSE if eve or after_thanksgiving else CLOSE


def previous_session(day: date) -> date:
    day -= timedelta(days=1)
    while close_of(day) is None:
        day -= timedelta(days=1)
    return day
