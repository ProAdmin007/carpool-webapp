"""Tests voor het jaaroverzicht, mijlpalen, tastbare besparing, het weer en feestdagen."""
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rare_acties import A, TODAY, fresh, login, post, text  # noqa: E402

import feestdagen  # noqa: E402


def add_ride(iso, driver, passengers):
    with A.app.app_context():
        A.db().execute('INSERT INTO rides(ride_date,driver_id,confirmed_at) VALUES (?,?,?)', (iso, driver, iso + 'T18:00'))
        for p in passengers:
            A.db().execute('INSERT INTO ride_passengers(ride_date,user_id) VALUES (?,?)', (iso, p))
        A.db().commit()


def setting(key, value):
    with A.app.app_context():
        A.db().execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, value))
        A.db().commit()


# --- Feestdagen ----------------------------------------------------------------------
def test_feestdagen_kloppen():
    assert feestdagen.easter(2024) == date(2024, 3, 31)
    assert feestdagen.easter(2026) == date(2026, 4, 5)
    assert feestdagen.easter(2027) == date(2027, 3, 28)
    h = feestdagen.holidays(2026)
    assert h[date(2026, 4, 6)] == 'Tweede Paasdag' and h[date(2026, 4, 27)] == 'Koningsdag'
    assert h[date(2026, 5, 14)] == 'Hemelvaartsdag' and h[date(2026, 5, 25)] == 'Tweede Pinksterdag'
    assert h[date(2026, 12, 25)] == 'Eerste Kerstdag' and h[date(2026, 1, 1)] == 'Nieuwjaarsdag'
    assert date(2026, 5, 5) not in h, 'Bevrijdingsdag alleen in lustrumjaren'
    assert feestdagen.holidays(2025)[date(2025, 5, 5)] == 'Bevrijdingsdag'
    assert feestdagen.name(date(2025, 4, 26)) == 'Koningsdag', '27 april 2025 is een zondag'
    assert feestdagen.name(date(2026, 4, 3)) is None, 'Goede Vrijdag telt niet mee'


def next_weekday_holiday():
    d = TODAY + timedelta(days=1)
    while not (feestdagen.name(d) and d.weekday() < 5):
        d += timedelta(days=1)
    return d


def test_feestdag_vervalt_maar_kan_als_extra_dag():
    fresh()
    setting('weekdays', '0,1,2,3,4')
    setting('skip_holidays', '1')
    hol = next_weekday_holiday()
    week = (A.monday(hol) - A.monday(TODAY)).days // 7
    with A.app.test_request_context():
        assert hol.isoformat() not in {d['iso'] for d in A.plan_for(hol)}
        assert not A.is_carpool_day(hol)
    bas, _ = login('Bas')
    assert post(bas, f'/attendance/{hol}', going='1').status_code == 400, 'geen carpooldag'
    page = text(bas.get(f'/?week={week}'))
    assert feestdagen.name(hol) + ': geen carpool' in page and f'holiday-card" id="day-{hol}"' in page
    # Toch naar kantoor: wordt een extra dag, met de naam van de feestdag erbij
    post(bas, '/extra-day', day=hol.isoformat())
    with A.app.test_request_context():
        day = next(d for d in A.plan_for(hol) if d['iso'] == hol.isoformat())
    assert day['extra'] and day['holiday'] == feestdagen.name(hol) and day['responses'] == {2: 1}
    page = text(bas.get(f'/?week={week}'))
    assert f'Extra dag ({feestdagen.name(hol)})' in page and f'Extra dag · {feestdagen.name(hol)}' in page
    assert f'holiday-card" id="day-{hol}"' not in page, 'geen feestdagkaartje meer, nu een gewone dag'
    # Feestdagen uitzetten: gewoon een vaste dag
    anna, _ = login('Anna')
    post(anna, '/settings', action='holidays')
    with A.app.test_request_context():
        assert not A.skip_holidays() and A.is_carpool_day(hol)
    post(anna, '/settings', action='holidays', skip_holidays='1')
    with A.app.test_request_context():
        assert A.skip_holidays()
    assert 'Feestdagen aangepast' in text(anna.get('/audit'))


def test_ritten_op_een_feestdag_blijven_staan():
    fresh()
    setting('skip_holidays', '1')
    add_ride('2026-04-06', 1, [2])          # Tweede Paasdag, maandag: toch gereden
    with A.app.test_request_context():
        assert '2026-04-06' in {d['iso'] for d in A.plan_for(date(2026, 4, 7))}
        assert A.stats().drives[1] == 1


# --- Tastbare besparing ----------------------------------------------------------------
def test_besparing_in_iets_tastbaars():
    lines = [t for _, t in A.tangible({'co2': 274, 'km': 2380, 'euros': 232})]
    assert lines == ['Zoveel CO₂ nemen 12 bomen in een jaar op', '2× naar Parijs en terug niet gereden',
                     'Goed voor 77 cappuccino’s']
    lines = [t for _, t in A.tangible({'co2': 16.1, 'km': 140, 'euros': 13.65})]
    assert lines == ['Zoveel CO₂ neemt een boom in 9 maanden op', '2× Amsterdam–Utrecht en terug niet gereden',
                     'Goed voor 4 cappuccino’s']
    assert A.tangible({'co2': 0, 'km': 0, 'euros': 0}) == []
    assert '1,2 keer rond de aarde' in A.tangible({'co2': 5000, 'km': 50000, 'euros': 4000})[1][1]
    fresh()
    c, _ = login('Bas')
    add_ride((TODAY - timedelta(days=3)).isoformat(), 2, [1, 3])
    assert 'cappuccino' in text(c.get('/'))


# --- Mijlpalen -----------------------------------------------------------------------
def test_mijlpalen_eerst_stil_daarna_melding():
    fresh()
    for i in range(9):
        add_ride((date(2025, 1, 6) + timedelta(weeks=i)).isoformat(), 1 + i % 3, [1 + (i + 1) % 3])
    with A.app.app_context():
        A.db().execute("INSERT INTO push_subscriptions(user_id,endpoint,p256dh,auth,created_at) "
                       "VALUES (2,'https://fcm.googleapis.com/x','p','a','nu')")
        A.db().commit()
        first = A.collect_notifications(datetime.now())
        assert not [m for _, m in first if m['tag'] == 'mijlpaal'], 'bestaande mijlpalen: geen melding'
        assert A.db().execute("SELECT announced FROM milestones WHERE key='km:1000'").fetchone()[0] == 1
    add_ride('2025-03-10', 3, [1])          # tiende rit
    with A.app.app_context():
        sent = A.collect_notifications(datetime.now())
        ms = [(uid, m) for uid, m in sent if m['tag'] == 'mijlpaal']
        assert ms == [(2, ms[0][1])] and ms[0][1]['title'] == '🎉 Mijlpaal: 10 ritten samen gereden'
        assert 'bomen' in ms[0][1]['body'] or 'boom' in ms[0][1]['body']
        assert not [m for _, m in A.collect_notifications(datetime.now() + timedelta(minutes=5)) if m['tag'] == 'mijlpaal']
    bas, _ = login('Bas')
    page = text(bas.get('/'))
    assert 'Mijlpalen bereikt' in page and '10 ritten samen gereden' in page and '1.000 km niet gereden' in page


def test_alleen_hoogste_mijlpaal_per_soort():
    assert A.best_milestones(['co2:100', 'km:1000', 'co2:250', 'ritten:10']) == ['ritten:10', 'co2:250', 'km:1000']
    assert A.milestone_text('euro:1000') == '€ 1.000 aan benzine bespaard'
    assert A.milestone_text('km:40075') == 'Samen één keer rond de aarde niet gereden'


def test_mijlpaal_na_rit_afronden_direct_in_beeld():
    fresh()
    with A.app.app_context():
        A.check_milestones()                 # stil beginnen
    for i in range(9):
        add_ride((date(2025, 1, 6) + timedelta(weeks=i)).isoformat(), 1, [2])
    bas, _ = login('Bas')
    last_thursday = TODAY - timedelta(days=(TODAY.weekday() - 3) % 7 or 7)
    for name in ('Anna', 'Bas'):
        c, _ = login(name)
    post(bas, f'/confirm/{last_thursday}', driver='1', passengers=['2'])
    assert '10 ritten samen gereden' in text(bas.get('/'))


# --- Weer ----------------------------------------------------------------------------
def test_weer_instellen_en_tonen():
    fresh()
    anna, _ = login('Anna')
    real = A.weer.geocode
    try:
        A.weer.geocode = lambda place: None
        post(anna, '/settings', action='weather', place='Nergenshuizen')
        with A.app.app_context():
            assert A.weather_place() is None

        def boom(place):
            raise OSError('geen internet')
        A.weer.geocode = boom
        r = post(anna, '/settings', action='weather', place='Utrecht')
        assert r.status_code == 302
        with A.app.app_context():
            assert A.weather_place() is None

        A.weer.geocode = lambda place: ('Utrecht', 52.0908, 5.1222)
        post(anna, '/settings', action='weather', place='  Utrecht ')
        with A.app.app_context():
            assert A.weather_place() == ('Utrecht', 52.0908, 5.1222)
    finally:
        A.weer.geocode = real
    hours = {f'{TODAY + timedelta(days=i)}T08:00': (61, 6.4, 70) for i in range(16)}
    A.weer._cache[(52.0908, 5.1222)] = (time.time(), hours)
    page = text(anna.get('/'))
    assert 'class="weather wx-rain"' in page and '6°' in page and 'lichte regen' in page and '70% kans op regen' in page
    assert 'Utrecht' in text(anna.get('/settings'))
    with A.app.app_context():
        w = A.weather_for(TODAY + timedelta(days=1))
        assert A.weather_short(w) == '🌦️ 6° · lichte regen · ☔ 70%'
        assert A.weather_for(TODAY + timedelta(days=40)) is None, 'te ver weg'
    post(anna, '/settings', action='weather', place='')
    assert 'class="weather' not in text(anna.get('/'))
    assert 'Plaats voor het weer gewijzigd' in text(anna.get('/audit'))


def test_weer_onbekende_code_en_geen_data():
    A.weer._cache[(1.0, 2.0)] = (time.time(), {f'{TODAY}T08:00': (42, 10.0, None), f'{TODAY}T09:00': (None, None, None)})
    w = A.weer.forecast(1.0, 2.0, TODAY)
    assert w['emoji'] == '🌡️' and w['temp'] == 10 and w['rain'] is None and w['kind'] == 'cloud'
    kinds = {c: A.weer.kind(c) for c in (0, 1, 2, 3, 45, 53, 61, 66, 73, 81, 86, 95, 99)}
    assert kinds == {0: 'sun', 1: 'sun', 2: 'partly', 3: 'cloud', 45: 'fog', 53: 'rain', 61: 'rain', 66: 'rain',
                     73: 'snow', 81: 'rain', 86: 'snow', 95: 'storm', 99: 'storm'}
    assert A.weer.forecast(1.0, 2.0, TODAY, hour=9) is None
    assert A.weer.forecast(1.0, 2.0, TODAY + timedelta(days=1)) is None


# --- Jaaroverzicht ---------------------------------------------------------------------
def year_rides():
    add_ride('2025-03-03', 1, [2, 3])
    add_ride('2025-03-06', 2, [1])
    add_ride('2025-03-10', 3, [1, 2])
    add_ride('2025-05-05', 1, [2])
    add_ride('2025-05-08', 1, [])            # alleen gereden: telt niet
    add_ride('2024-12-30', 2, [3])           # ander jaar


def test_jaaroverzicht_berekening():
    fresh()
    year_rides()
    with A.app.app_context():
        r = A.year_review(2025, 1)
        assert A.year_review(2023, 1) is None
    t = r['total']
    assert t['rides'] == 4 and t['km'] == 6 * 140 and round(t['euros'], 2) == 81.9 and round(t['co2'], 1) == 96.6
    assert r['driver'] == {'names': 'Anna', 'count': 2}
    assert r['rider'] == {'names': 'Bas', 'count': 3}
    assert r['loyal'] == {'names': 'Anna en Bas', 'count': 4}
    assert r['duo'] == {'names': 'Anna & Bas', 'count': 4}
    assert r['month'] == {'name': 'maart', 'count': 3} and r['streak'] == 2
    assert r['first'] == date(2025, 3, 3)
    assert r['me']['drives'] == 2 and r['me']['along'] == 2 and r['me']['buddy'] == 'Bas' and r['me']['buddy_count'] == 4
    assert [p['name'] for p in r['people']] == ['Anna', 'Bas', 'Chris']
    assert A.review_year(date(2027, 1, 15)) == 2026 and A.review_year(date(2026, 12, 7)) == 2026


def test_jaaroverzicht_pagina():
    fresh()
    year_rides()
    anon = A.app.test_client()
    assert anon.get('/jaaroverzicht').status_code == 302
    chris, _ = login('Chris')
    page = text(chris.get('/jaaroverzicht?jaar=2025'))
    assert 'Ons carpooljaar 2025' in page and 'Anna &amp; Bas' in page and 'Chauffeur van het jaar' in page
    assert '€ 82' in page and 'Jouw jaar, Chris' in page and 'data-share="🚗 Ons carpooljaar 2025: 4 ritten samen' in page
    assert '>2024<' in page and '>2025<' in page, 'jaren om uit te kiezen'
    for bad in ('abc', '1800', '99999999999'):
        assert chris.get(f'/jaaroverzicht?jaar={bad}').status_code == 200
    assert 'nog niet samen gereden' in text(chris.get('/jaaroverzicht?jaar=2023'))
    assert 'Jaaroverzicht' in text(chris.get('/')) or 'carpooljaar' in text(chris.get('/'))


def test_jaaroverzicht_rare_namen_worden_ge_escaped():
    fresh()
    with A.app.app_context():
        A.db().execute("UPDATE users SET name='<script>x</script>' WHERE id=3")
        A.db().commit()
    year_rides()
    anna, _ = login('Anna')
    page = text(anna.get('/jaaroverzicht?jaar=2025'))
    assert '<script>x</script>' not in page and '&lt;script&gt;' in page


if __name__ == '__main__':
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith('test_') and fn.__module__ == '__main__':
            try:
                fn()
                print('OK   ', name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print('FOUT ', name, '->', type(e).__name__, e)
    print(f'\n{failed} test(s) mislukt')
    sys.exit(1 if failed else 0)
