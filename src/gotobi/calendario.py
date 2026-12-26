"""Días gotobi: los días de pago de las empresas japonesas, con los festivos de Japón calculados por sus reglas.

No cubre los festivos extraordinarios (una coronación, por ejemplo): los aprueba el Parlamento para un solo año.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import cache

PAYMENT_DAYS = (5, 10, 15, 20, 25, 30)
MON, SAT, SUN = 0, 5, 6
DAY = timedelta(days=1)


def _nth_monday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=-first.weekday() % 7 + 7 * (n - 1))


def _equinox(year: int, month: int, day_in_1980: float) -> date:
    """Fórmula habitual para 1980-2099; el Gobierno confirma la fecha cada febrero para el año siguiente."""
    since = year - 1980
    return date(year, month, int(day_in_1980 + 0.242194 * since - since // 4))


@cache
def holidays(year: int) -> frozenset[date]:
    """Festivos de Japón con las reglas en vigor desde 2022."""
    fixed = ((1, 1), (2, 11), (2, 23), (4, 29), (5, 3), (5, 4), (5, 5), (8, 11), (11, 3), (11, 23))
    days = {date(year, month, day) for month, day in fixed}
    days |= {_nth_monday(year, month, n) for month, n in ((1, 2), (7, 3), (9, 3), (10, 2))}
    days |= {_equinox(year, 3, 20.8431), _equinox(year, 9, 23.2488)}
    # Un día suelto entre dos festivos también lo es, y el que cae en domingo pasa al siguiente que no lo sea.
    between = {day + DAY for day in days if day + 2 * DAY in days and (day + DAY).weekday() != SUN}
    moved = set()
    for day in days:
        if day.weekday() == SUN:
            while day in days:
                day += DAY
            moved.add(day)
    return frozenset(days | between | moved)


def is_business_day(day: date) -> bool:
    return day.weekday() < SAT and day not in holidays(day.year)


def is_gotobi(day: date) -> bool:
    """Si es día de pago: 5, 10, 15, 20, 25 o 30, o el último día hábil anterior si ese no lo es."""
    if not is_business_day(day):
        return False
    while day.day not in PAYMENT_DAYS:
        day += DAY
        if is_business_day(day):
            return False
    return True


def is_traded(day: date) -> bool:
    """Los de lunes no se operan: obligarían a tener la posición todo el fin de semana."""
    return day.weekday() != MON and is_gotobi(day)


def previous_traded(day: date) -> date:
    day -= DAY
    while not is_traded(day):
        day -= DAY
    return day


def next_traded(day: date) -> date:
    day += DAY
    while not is_traded(day):
        day += DAY
    return day
