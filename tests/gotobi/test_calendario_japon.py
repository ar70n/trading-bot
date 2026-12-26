"""Festivos de Japón y días gotobi."""

from datetime import date

import pytest

from gotobi.calendario import holidays, is_gotobi, is_traded, next_traded, previous_traded


def test_holidays_of_a_year_with_moved_and_sandwiched_days():
    # Lista oficial de 2026: el 6/5 es el traslado del domingo 3/5 y el 22/9 está entre dos festivos.
    assert sorted((d.month, d.day) for d in holidays(2026)) == [
        (1, 1), (1, 12), (2, 11), (2, 23), (3, 20), (4, 29), (5, 3), (5, 4), (5, 5), (5, 6), (7, 20), (8, 11),
        (9, 21), (9, 22), (9, 23), (10, 12), (11, 3), (11, 23)]


@pytest.mark.parametrize("day,gotobi", [
    ("2026-12-30", True), ("2026-12-29", False),
    ("2027-01-08", True),  # el 10 es domingo
    ("2027-01-10", False),
    ("2027-04-30", True),  # vale por el 30 y por el 5 de mayo, tras la Semana Dorada
    ("2026-02-20", True), ("2026-02-27", False),  # febrero no tiene día 30
    ("2026-03-19", True), ("2026-03-20", False),  # el 20 es el equinoccio
])
def test_gotobi_moves_to_the_previous_business_day(day, gotobi):
    assert is_gotobi(date.fromisoformat(day)) == gotobi


def test_mondays_are_not_traded():
    monday = date(2027, 1, 25)
    assert is_gotobi(monday) and not is_traded(monday)
    assert (previous_traded(monday), next_traded(monday)) == (date(2027, 1, 20), date(2027, 1, 29))
