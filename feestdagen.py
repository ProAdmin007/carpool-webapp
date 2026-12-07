"""Nederlandse feestdagen waarop (bijna) iedereen vrij is.

Op deze dagen staat een vaste carpooldag niet in de planning. Wil iemand toch naar kantoor,
dan kan hij de dag als extra dag toevoegen.

Goede Vrijdag telt niet mee (de meeste mensen werken dan gewoon). Bevrijdingsdag alleen
in lustrumjaren (2025, 2030, ...), zoals in de meeste cao's.
"""
from datetime import date, timedelta
from functools import lru_cache


def easter(year):
    """Eerste Paasdag (Gregoriaanse kalender, anonieme algoritme van Meeus/Jones/Butcher)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


@lru_cache(maxsize=32)
def holidays(year):
    """{datum: naam} voor één jaar."""
    e = easter(year)
    king = date(year, 4, 27)
    if king.weekday() == 6:          # valt Koningsdag op zondag, dan is het zaterdag de 26e
        king = date(year, 4, 26)
    days = {
        date(year, 1, 1): 'Nieuwjaarsdag',
        e + timedelta(days=1): 'Tweede Paasdag',
        king: 'Koningsdag',
        e + timedelta(days=39): 'Hemelvaartsdag',
        e + timedelta(days=50): 'Tweede Pinksterdag',
        date(year, 12, 25): 'Eerste Kerstdag',
        date(year, 12, 26): 'Tweede Kerstdag',
    }
    if year % 5 == 0:
        days[date(year, 5, 5)] = 'Bevrijdingsdag'
    return days


def name(d):
    """Naam van de feestdag op deze datum, of None."""
    return holidays(d.year).get(d)
