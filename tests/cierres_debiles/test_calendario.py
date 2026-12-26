"""Sesiones de la bolsa de Nueva York de 2026 a 2028, contra el calendario publicado por la NYSE."""

from datetime import date, time, timedelta

import pytest

from cierres_debiles.calendario import EARLY_CLOSE, close_of, previous_session

CLOSED = {
    2026: ["01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "07-03", "09-07", "11-26", "12-25"],
    2027: ["01-01", "01-18", "02-15", "03-26", "05-31", "06-18", "07-05", "09-06", "11-25", "12-24"],
    2028: ["01-17", "02-21", "04-14", "05-29", "06-19", "07-04", "09-04", "11-23", "12-25"],  # el 1/1 cae en sábado
}
EARLY = {2026: ["11-27", "12-24"], 2027: ["11-26"], 2028: ["07-03", "11-24"]}


@pytest.mark.parametrize("year", CLOSED)
def test_holidays_and_early_closes(year):
    first = date(year, 1, 1)
    days = [day for i in range(366) if (day := first + timedelta(days=i)).year == year]
    weekdays = [day for day in days if day.weekday() < 5]
    assert [f"{day:%m-%d}" for day in weekdays if close_of(day) is None] == CLOSED[year]
    assert [f"{day:%m-%d}" for day in weekdays if close_of(day) == EARLY_CLOSE] == EARLY[year]
    assert {close_of(day) for day in weekdays} == {None, time(13), time(16)}
    assert all(close_of(day) is None for day in days if day.weekday() >= 5)


@pytest.mark.parametrize("day,expected", [
    (date(2027, 1, 6), date(2027, 1, 5)),
    (date(2026, 12, 28), date(2026, 12, 24)),  # fin de semana y Navidad
    (date(2027, 1, 4), date(2026, 12, 31)),
])
def test_previous_session(day, expected):
    assert previous_session(day) == expected
