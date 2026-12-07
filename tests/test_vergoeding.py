"""Tests voor de reiskostenvergoeding. De bedragen hier zijn verzonnen testwaarden, niet de echte regeling."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rare_acties import A, fresh, login, post, text  # noqa: E402
from test_jaaroverzicht import add_ride, setting  # noqa: E402

RULES = {'travel_rate': '0.20', 'travel_min_km': '5', 'travel_day_max': '8', 'travel_month_max': '160',
         'travel_max_days': '200', 'travel_home_km': '5'}


def rules_on():
    for k, v in RULES.items():
        setting(k, v)


def going(uid, iso, value=1):
    with A.app.app_context():
        A.db().execute('INSERT INTO attendance(user_id,ride_date,going) VALUES (?,?,?) '
                       'ON CONFLICT(user_id,ride_date) DO UPDATE SET going=excluded.going', (uid, iso, value))
        A.db().commit()


def test_uit_zonder_tarief():
    fresh()
    bas, _ = login('Bas')
    assert 'Jouw reiskostenvergoeding' not in text(bas.get('/')), 'geen link als het niet is ingesteld'
    assert 'nog niet ingesteld' in text(bas.get('/vergoeding'))


def test_vaste_vergoeding():
    with A.app.app_context():
        r = {k: float(v) for k, v in RULES.items()}
        f = A.fixed_allowance(r, 30, 1)            # 2 × 30 × 0,20 = 12, begrensd op 8 per dag
        assert f['per_day'] == 8 and round(f['per_month'], 2) == 32.00   # 160 naar rato 1/5
        assert round(A.fixed_allowance(r, 30, 5)['per_month'], 2) == 160.00
        f = A.fixed_allowance(r, 10, 2)            # 4 per dag × 20 dagen = 80, × 2/5
        assert f['per_day'] == 4 and round(f['per_month'], 2) == 32.00
        assert A.fixed_allowance(r, 4, 5) == {'per_day': 0, 'per_month': 0, 'below_min': True}


def test_eigen_gegevens_en_maandoverzicht():
    fresh()
    rules_on()
    bas, _ = login('Bas')
    assert 'Jouw reiskostenvergoeding' in text(bas.get('/'))
    assert post(bas, '/vergoeding', km='30', days=['0']).status_code == 302
    # maart 2026: ma 2 Bas rijdt, do 5 rijdt mee (extra), ma 9 thuis, do 12 eigen auto (extra)
    for iso in ('2026-03-02', '2026-03-05', '2026-03-12'):
        going(2, iso)
    going(2, '2026-03-09', 0)
    add_ride('2026-03-02', 2, [1])
    add_ride('2026-03-05', 1, [2])
    page = text(bas.get('/vergoeding?maand=2026-03'))
    assert 'maart 2026' in page and '€ 32,00' in page
    assert page.count('extra dag') >= 2 and '🚗 jij reed' in page and '🙋 meegereden' in page and '🚙 eigen auto' in page
    assert '€ 27,30' in page, 'benzine: 2 ritten zelf × € 13,65'
    assert '€ 40,95' in page, 'alleen rijden: 3 × € 13,65'
    assert '€ 4,70' in page, 'over van de vergoeding: 32,00 − 27,30'
    assert '55,0 km' in page and '110,0 km' in page, 'extra dagen: 2 × (60 − 5) km'
    assert '€ 16,00' in page, '55 km × 0,20 = 11 per dag, begrensd op 8 per dag'
    assert 'value="30"' in page, 'eigen afstand staat in het formulier'
    assert 'werkte je thuis' in page
    # anderen zien jouw gegevens niet
    anna, _ = login('Anna')
    page = text(anna.get('/vergoeding?maand=2026-03'))
    assert '30,0' not in page and 'extra dag' not in page
    log = text(anna.get('/audit'))
    assert 'reiskostenvergoeding aangepast' in log and '30' not in log.split('reiskostenvergoeding aangepast')[1][:80]


def test_rare_invoer():
    fresh()
    rules_on()
    bas, _ = login('Bas')
    for km, days in (('', ['0']), ('0', ['0']), ('abc', ['0']), ('900', ['0']), ('20', ['9']), ('20', ['x'])):
        post(bas, '/vergoeding', km=km, days=days)
    with A.app.app_context():
        assert A.db().execute('SELECT COUNT(*) FROM travel_profile').fetchone()[0] == 0
    for q in ('onzin', '2026-13', '2999-01', '-'):
        assert bas.get(f'/vergoeding?maand={q}').status_code == 200
    assert A.app.test_client().get('/vergoeding').status_code == 302, 'inloggen verplicht'


def test_instellingen():
    fresh()
    anna, _ = login('Anna')
    data = dict(RULES, action='travel')
    assert post(anna, '/settings', **data).status_code == 302
    with A.app.app_context():
        assert A.travel_rules()['travel_month_max'] == 160
    assert 'value="160"' in text(anna.get('/settings'))
    post(anna, '/settings', **dict(data, travel_rate='99'))       # buiten de grenzen
    with A.app.app_context():
        assert A.travel_rules()['travel_rate'] == 0.2
    post(anna, '/settings', **dict(data, travel_rate=''))          # leeg = uit
    with A.app.app_context():
        assert A.travel_rules() is None
    bas, _ = login('Bas')
    assert post(bas, '/settings', **data).status_code in (302, 403)
    with A.app.app_context():
        assert A.travel_rules() is None, 'alleen de beheerder'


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
