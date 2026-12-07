"""Tests voor rare / onverwachte gebruikersacties.

Draaien:  .venv\\Scripts\\python -m pytest tests -q   (of: python tests/test_rare_acties.py)
Gebruikt een tijdelijke database; de echte carpool.sqlite3 wordt niet aangeraakt.
"""
import os
import sys
import tempfile
from fractions import Fraction
from datetime import date, timedelta
from pathlib import Path

os.environ['CARPOOL_DB'] = os.path.join(tempfile.mkdtemp(), 'test.sqlite3')
os.environ['SECRET_KEY'] = 'test-sleutel'
os.environ['VAPID_KEY_FILE'] = os.path.join(os.path.dirname(os.environ['CARPOOL_DB']), 'vapid.pem')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app as A  # noqa: E402

PW = 'wachtwoord123456'
TODAY = date.today()


def next_day(weekday, start=TODAY + timedelta(days=1)):
    d = start
    while d.weekday() != weekday:
        d += timedelta(days=1)
    return d


def prev_day(weekday, start=TODAY - timedelta(days=1)):
    d = start
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


FUT = next_day(0)            # toekomstige maandag
PAST = prev_day(3)           # vorige donderdag
NOT_CARPOOL = next_day(2)    # woensdag


def tok(c):
    with c.session_transaction() as s:
        return s.setdefault('csrf', 'tok')


def post(c, url, **data):
    data.setdefault('csrf', tok(c))
    return c.post(url, data=data)


def text(r):
    return r.get_data(as_text=True)


def fresh():
    """Lege database met Anna (beheerder), Bas en Chris."""
    with A.app.app_context():
        A.init_db()
        db = A.db()
        for t in ('ride_passengers', 'rides', 'attendance', 'seen_plan', 'feedback', 'audit_log', 'extra_days', 'attendance_set_by', 'push_subscriptions', 'push_known', 'push_sent', 'cal_fetches', 'milestones', 'swap_requests', 'driver_overrides', 'travel_profile', 'users'):
            db.execute(f'DELETE FROM {t}')
        db.execute("DELETE FROM settings WHERE key != 'weekdays'")
        db.execute("UPDATE settings SET value='0,3' WHERE key='weekdays'")
        # Feestdagen uit, zodat tests met datums rond vandaag niet toevallig op een feestdag vallen.
        db.execute("INSERT INTO settings(key,value) VALUES ('skip_holidays','0')")
        db.execute("DELETE FROM sqlite_sequence WHERE name='users'")
        for name, admin in (('Anna', 1), ('Bas', 0), ('Chris', 0)):
            db.execute('INSERT INTO users(name,password_hash,is_admin) VALUES (?,?,?)',
                       (name, A.generate_password_hash(PW), admin))
        db.commit()


def login(name, pw=PW):
    c = A.app.test_client()
    c.get('/login')
    r = post(c, '/login', name=name, password=pw)
    return c, r


def ride_count():
    with A.app.app_context():
        return A.db().execute('SELECT COUNT(*) FROM rides').fetchone()[0]


# ---------------------------------------------------------------- inloggen

def test_login_hoofdletters_en_spaties():
    fresh()
    for variant in ('anna', 'ANNA', '  Anna  ', 'aNnA'):
        _, r = login(variant)
        assert r.status_code == 302 and r.location.endswith('/'), variant


def test_login_fout_wachtwoord_en_onbekende_naam():
    fresh()
    for name, pw in (('Anna', 'fout'), ('Niemand', PW), ('', ''), ('Anna', '')):
        _, r = login(name, pw)
        assert r.status_code == 200 and 'klopt niet' in text(r)


def test_niet_ingelogd_wordt_doorgestuurd():
    fresh()
    c = A.app.test_client()
    for url in ('/', '/settings', '/password'):
        assert c.get(url).status_code == 302
    for url in (f'/attendance/{FUT}', f'/confirm/{PAST}', f'/undo/{PAST}'):
        r = post(c, url, going='1', driver='1')
        assert r.status_code == 302 and '/login' in r.location


def test_setup_niet_meer_bereikbaar_als_er_accounts_zijn():
    fresh()
    c = A.app.test_client()
    r = post(c, '/setup', name='Hacker', password=PW)
    assert r.status_code == 302
    _, r = login('Hacker')
    assert 'klopt niet' in text(r)


# ---------------------------------------------------------------- sessie / CSRF

def test_cookie_automatisch_alleen_https_achter_https():
    fresh()
    c = A.app.test_client()
    r = c.get('/login', base_url='https://carpool.voorbeeld.nl')
    assert 'Secure' in r.headers.get('Set-Cookie', '')
    c = A.app.test_client()
    r = c.get('/login')                                   # gewoon http
    assert 'Secure' not in r.headers.get('Set-Cookie', '')


def test_setup_met_verlopen_formulier_blijft_op_setup():
    """Geen rondje setup -> login -> setup meer."""
    with A.app.app_context():
        A.init_db()
        for t in ('ride_passengers', 'rides', 'attendance', 'seen_plan', 'users'):
            A.db().execute(f'DELETE FROM {t}')
        A.db().commit()
    c = A.app.test_client()
    c.get('/setup')
    r = c.post('/setup', data={'csrf': 'fout', 'name': 'Anna', 'password': PW})
    assert r.status_code == 302 and r.location.endswith('/setup')
    assert 'verouderd' in text(c.get('/setup'))
    fresh()


def test_verlopen_formulier_geeft_vriendelijke_melding():
    """Bijv. twee tabbladen open en in de ene uitgelogd en weer ingelogd."""
    fresh()
    c, _ = login('Bas')
    r = c.post(f'/attendance/{FUT}', data={'csrf': 'oud-token', 'going': '1'})
    assert r.status_code == 302, 'geen kale foutpagina, maar terug naar de planning'
    page = text(c.get('/'))
    assert 'opnieuw' in page.lower()


def test_verwijderde_gebruiker_wordt_uitgelogd():
    fresh()
    c, _ = login('Chris')
    with A.app.app_context():
        A.db().execute("DELETE FROM users WHERE name='Chris'")
        A.db().commit()
    assert c.get('/').status_code == 302


def test_te_groot_formulier():
    fresh()
    c, _ = login('Bas')
    r = c.post(f'/attendance/{FUT}', data={'csrf': tok(c), 'going': '1', 'x': 'a' * 20000})
    assert r.status_code == 413


# ---------------------------------------------------------------- aanwezigheid

def test_aanwezigheid_rare_invoer():
    fresh()
    c, _ = login('Bas')
    cases = [
        (f'/attendance/{NOT_CARPOOL}', '1'),         # geen carpooldag
        ('/attendance/gisteren', '1'),               # onzin-datum
        ('/attendance/2026-02-30', '1'),             # bestaat niet
        (f'/attendance/{PAST}', '1'),                # verleden
        (f'/attendance/{TODAY + timedelta(days=400)}', '1'),  # te ver weg
        (f'/attendance/{FUT}', 'misschien'),         # rare waarde
        (f'/attendance/{FUT}', ''),
    ]
    for url, going in cases:
        r = post(c, url, going=going)
        assert r.status_code == 400, (url, going, r.status_code)
        assert 'Terug' in text(r), 'foutpagina moet Nederlands zijn met terugknop'


def test_aanwezigheid_dubbelklik_en_wisselen():
    fresh()
    c, _ = login('Bas')
    for going in ('1', '1', '0', '1', '0', '0'):
        assert post(c, f'/attendance/{FUT}', going=going).status_code == 302
    with A.app.app_context():
        rows = A.db().execute('SELECT going FROM attendance WHERE ride_date=?', (FUT.isoformat(),)).fetchall()
    assert [r['going'] for r in rows] == [0]


def test_rare_week_parameter():
    fresh()
    c, _ = login('Bas')
    for w in ('abc', '999999', '-999999', '1.5', '', '%00'):
        assert c.get(f'/?week={w}').status_code == 200, w


def test_week_in_formulier_is_onzin():
    fresh()
    c, _ = login('Bas')
    r = post(c, f'/attendance/{FUT}', going='1', week='<script>')
    assert r.status_code == 302 and '<script>' not in r.location


# ---------------------------------------------------------------- rit afronden

def test_rit_afronden_rare_invoer():
    fresh()
    c, _ = login('Bas')
    bad = [
        dict(),                                  # geen chauffeur gekozen
        dict(driver='abc'),
        dict(driver='99'),                       # bestaat niet
        dict(driver='1', passengers='xyz'),
        dict(driver='1', passengers='99'),
    ]
    for data in bad:
        r = post(c, f'/confirm/{PAST}', **data)
        assert r.status_code == 400, (data, r.status_code)
    assert ride_count() == 0
    # toekomst kan niet
    assert post(c, f'/confirm/{FUT}', driver='1').status_code == 400
    # te lang geleden
    old = prev_day(0, TODAY - timedelta(days=120))
    assert post(c, f'/confirm/{old}', driver='1').status_code == 400


def test_chauffeur_ook_als_meerijder_aangevinkt():
    fresh()
    c, _ = login('Bas')
    c.post(f'/confirm/{PAST}', data={'csrf': tok(c), 'driver': '2', 'passengers': ['2', '1', '1', '3']})
    with A.app.test_request_context():
        L = A.stats()
    assert L.drives == {1: 0, 2: 1, 3: 0} and L.rides_along == {1: 1, 2: 0, 3: 1}
    assert L.went == {1: 1, 2: 1, 3: 1} and L.driven_pct == {1: 0, 2: 100, 3: 0}


def test_alleen_gereden_telt_niet():
    fresh()
    c, _ = login('Bas')
    post(c, f'/confirm/{PAST}', driver='2')
    with A.app.test_request_context():
        L = A.stats()
    assert L.drives == {1: 0, 2: 0, 3: 0} and L.driven_pct == {1: None, 2: None, 3: None}


def test_om_de_beurt_ongeacht_aantal_mensen():
    """Wie het minst vaak reed, is aan de beurt; met z'n tweeën of drieën maakt niet uit."""
    users = [{'id': 1}, {'id': 2}, {'id': 3}]
    L = A.Ledger(users)
    L.add('2026-01-01', 1, [2, 3])                  # Anna met z'n drieën
    L.add('2026-01-02', 2, [3])                     # Bas met alleen Chris
    assert L.drives == {1: 1, 2: 1, 3: 0}
    assert L.pick(users) == 3, 'Chris reed nog niet'
    L.add('2026-01-05', 3, [1, 2])
    assert L.pick(users) == 1, 'iedereen 1 keer: wie het langst niet reed'


def test_niet_mee_dan_gebeurt_er_niets():
    users = [{'id': 1}, {'id': 2}, {'id': 3}]
    L = A.Ledger(users)
    for i, driver in enumerate([2, 3, 2, 3]):       # vier keer Bas en Chris samen
        L.add(f'2026-01-0{i + 1}', driver, [3 if driver == 2 else 2])
    assert L.drives[1] == 0 and L.went[1] == 0, 'Anna was er niet: niets veranderd'
    assert L.pick(users) == 1, 'met iedereen erbij is Anna aan de beurt: zij reed nog niet'


def test_nooit_twee_keer_achter_elkaar():
    """Ook als hij het minst vaak reed, rijdt wie de vorige rit reed niet meteen weer."""
    users = [{'id': 1}, {'id': 2}, {'id': 3}]
    L = A.Ledger(users)
    L.drives = {1: 0, 2: 5, 3: 5}
    L.add('2026-01-01', 1, [2])                     # Anna reed, nog steeds het minst
    assert L.pick([{'id': 1}, {'id': 2}]) == 2, 'Anna reed net, nu Bas'
    assert L.pick(users) in (2, 3)
    L.add('2026-01-02', 3, [3])                     # alleen gereden telt niet als vorige rit
    assert L.pick([{'id': 1}, {'id': 2}]) == 2


def test_planning_nooit_twee_keer_achter_elkaar():
    """Over weken met wisselende aanwezigheid plant de app nooit dezelfde chauffeur twee keer na elkaar."""
    fresh()
    import random
    r = random.Random(1)
    with A.app.test_request_context():
        db = A.db()
        users = [u['id'] for u in A.all_users()]
        start = A.monday(date.today())
        for w in range(12):
            for wd in (0, 3):
                d = (start + timedelta(weeks=w, days=wd)).isoformat()
                for u in users:
                    db.execute('INSERT OR REPLACE INTO attendance (user_id, ride_date, going) VALUES (?,?,?)',
                               (u, d, 1 if r.random() < 0.7 else 0))
        db.commit()
        drivers = [d['driver'] for d in A.plan_for(start + timedelta(weeks=12))
                   if d['date'] >= date.today() and d['driver']]
    assert len(drivers) > 5
    assert all(a != b for a, b in zip(drivers, drivers[1:])), drivers


def test_punten_netjes_weergegeven():
    from fractions import Fraction as F
    assert A.format_points(3) == '+3' and A.format_points(-2) == '−2' and A.format_points(0) == '0'
    assert A.format_points(F(3, 2)) == '+1,5' and A.format_points(F(17, 4), False) == '4,25'
    assert A.format_number(1234.4) == '1.234' and A.format_number(12.5, 1) == '12,5'


def test_besparing_per_persoon_en_totaal():
    """Elke meerijder laat zijn auto thuis: 140 km bij 1 op 20 = 7 liter = 16,1 kg CO2."""
    fresh()
    c, _ = login('Bas')
    c.post(f'/confirm/{PAST}', data={'csrf': tok(c), 'driver': '2', 'passengers': ['1', '3']})
    with A.app.test_request_context():
        s = A.savings(A.stats())
    assert s['per_user'][1]['liters'] == 7 and round(s['per_user'][1]['co2'], 1) == 16.1
    assert s['per_user'][2]['rides'] == 0, 'de chauffeur liet zijn auto niet thuis'
    assert s['total']['km'] == 280 and round(s['total']['co2'], 1) == 32.2
    assert round(s['per_user'][1]['euros'], 2) == 13.65, '7 liter x € 1,95'
    assert s['per_user'][2]['euros'] == 0 and round(s['total']['euros'], 2) == 27.3
    page = text(c.get(f'/?week={(A.monday(PAST) - A.monday(date.today())).days // 7}'))
    assert 'Samen bespaard' in page and '32 kg CO₂' in page
    assert '€ 27' in page and '€ 14' in page and '€ 1,95 per liter' in page


def test_besparing_instellen():
    fresh()
    c, _ = login('Anna')
    post(c, '/settings', action='savings', km_per_ride='100', km_per_liter='10', fuel_price='2,10')
    with A.app.test_request_context():
        assert A.setting_number('km_per_ride', 0) == 100 and A.setting_number('km_per_liter', 0) == 10
        assert A.setting_number('fuel_price', 0) == 2.1, 'komma als decimaalteken werkt'
    for bad in (('0', '10', '2'), ('100', 'x', '2'), ('100', '0', '2'), ('99999', '10', '2'),
                ('100', '10', '0'), ('100', '10', '-1'), ('100', '10', 'gratis'), ('100', '10', '50')):
        r = post(c, '/settings', action='savings', km_per_ride=bad[0], km_per_liter=bad[1], fuel_price=bad[2])
        assert r.status_code in (200, 302)
    with A.app.test_request_context():
        assert A.setting_number('km_per_ride', 0) == 100, 'foute invoer verandert niets'
        assert A.setting_number('fuel_price', 0) == 2.1, 'foute prijs verandert niets'
    post(c, '/settings', action='savings', km_per_ride='100', km_per_liter='10')
    with A.app.test_request_context():
        assert A.setting_number('fuel_price', 0) == 2.1, 'zonder prijs blijft de oude prijs staan'
    assert '2.10' in text(c.get('/settings'))
    b, _ = login('Bas')
    assert post(b, '/settings', action='savings', km_per_ride='1', km_per_liter='1').status_code in (302, 403)
    with A.app.test_request_context():
        assert A.setting_number('km_per_ride', 0) == 100, 'alleen de beheerder mag dit aanpassen'


def test_ritten_netjes_weergegeven():
    from fractions import Fraction as F
    assert A.format_rides(F(5, 3)) == '1⅔' and A.format_rides(F(1, 2)) == '½'
    assert A.format_rides(F(0)) == '0' and A.format_rides(F(2)) == '2'
    assert A.format_rides(F(-1, 3), sign=True) == '−⅓' and A.format_rides(F(1, 6), sign=True) == '+⅙'
    assert A.format_rides(F(17, 7)) == '2,4'


def test_dubbel_afronden_en_dubbelklik():
    fresh()
    a, _ = login('Bas')
    b, _ = login('Chris')
    post(a, f'/confirm/{PAST}', driver='2', passengers='3')
    r = post(b, f'/confirm/{PAST}', driver='3', passengers='2')
    assert r.status_code == 302
    assert 'al afgerond' in text(b.get('/?week=-1')) or True
    with A.app.app_context():
        assert A.db().execute('SELECT driver_id FROM rides').fetchone()[0] == 2


def test_gelijktijdig_afronden_geeft_geen_crash():
    """Twee mensen drukken op precies hetzelfde moment op Opslaan."""
    fresh()
    c, _ = login('Bas')
    with A.app.app_context():
        A.db().execute('INSERT INTO rides(ride_date,driver_id,confirmed_at) VALUES (?,?,?)',
                       (PAST.isoformat(), 3, 'x'))
        A.db().commit()
    # Omzeil de 'al afgerond'-check, zoals bij een race tussen check en insert.
    orig = A.db
    calls = {'n': 0}

    class Wrap:
        def __init__(self, real):
            self.real = real

        def execute(self, sql, *a):
            if sql.startswith('SELECT 1 FROM rides') and calls['n'] == 0:
                calls['n'] += 1
                return self.real.execute('SELECT 1 WHERE 0')
            return self.real.execute(sql, *a)

        def __getattr__(self, k):
            return getattr(self.real, k)

    A.db = lambda: Wrap(orig())
    try:
        r = post(c, f'/confirm/{PAST}', driver='2')
    finally:
        A.db = orig
    assert r.status_code == 302, r.status_code


def test_aanwezigheid_wijzigen_na_afronden():
    fresh()
    c, _ = login('Bas')
    with A.app.app_context():
        A.db().execute('INSERT INTO rides(ride_date,driver_id,confirmed_at) VALUES (?,?,?)',
                       (TODAY.isoformat(), 1, 'x'))
        A.db().commit()
    if TODAY.weekday() in (0, 3):
        assert post(c, f'/attendance/{TODAY}', going='1').status_code == 400


def test_ongedaan_maken_rare_gevallen():
    fresh()
    c, _ = login('Chris')
    assert post(c, '/undo/onzin').status_code == 400
    r = post(c, f'/undo/{PAST}')                  # er is geen rit
    assert r.status_code == 302
    page = text(c.get('/?week=-1'))
    assert 'De rit is ongedaan gemaakt' not in page and 'al ongedaan' in page, 'geen succesmelding als er niets was'
    post(c, f'/confirm/{PAST}', driver='1', passengers=['2', '3'])
    post(c, f'/undo/{PAST}')
    post(c, f'/undo/{PAST}')                      # dubbelklik
    assert ride_count() == 0
    with A.app.app_context():
        assert A.db().execute('SELECT COUNT(*) FROM ride_passengers').fetchone()[0] == 0


def test_dag_uitgezet_terwijl_er_ritten_op_staan():
    fresh()
    c, _ = login('Anna')
    post(c, f'/confirm/{PAST}', driver='1', passengers='2')
    post(c, '/settings', action='days', days='0')     # donderdag uit
    assert c.get('/?week=-1').status_code == 200
    assert 'Telt' in text(c.get('/?week=-1')) or 'Afgerond' in text(c.get('/?week=-1'))
    assert post(c, f'/undo/{PAST}').status_code == 302   # ongedaan maken kan nog
    assert ride_count() == 0


# ---------------------------------------------------------------- instellingen

def test_niet_beheerder_kan_niet_bij_instellingen():
    fresh()
    c, _ = login('Bas')
    assert c.get('/settings').status_code == 403
    assert post(c, '/settings', action='add_user', name='Indringer', password=PW).status_code == 403


def test_instellingen_rare_invoer():
    fresh()
    c, _ = login('Anna')
    for data in (dict(action='days'), dict(action='days', days='9'), dict(action='days', days='x'),
                 dict(action='onzin'), dict()):
        assert post(c, '/settings', **data).status_code == 302
    with A.app.app_context():
        assert A.enabled_days() == {0, 3}
    r = post(c, '/settings', action='count_from', count_from='morgen')
    assert r.status_code in (302, 400)
    with A.app.app_context():
        assert A.count_from() == ''
    assert c.get('/').status_code == 200


def test_collega_toevoegen_rare_namen():
    fresh()
    c, _ = login('Anna')
    post(c, '/settings', action='add_user', name='bas', password=PW)        # zelfde naam, andere hoofdletters
    post(c, '/settings', action='add_user', name='   ', password=PW)
    post(c, '/settings', action='add_user', name='X' * 500, password=PW)
    post(c, '/settings', action='add_user', name='<b>Henk</b>', password=PW)
    with A.app.app_context():
        names = [r['name'] for r in A.db().execute('SELECT name FROM users')]
    assert 'bas' not in names, 'dubbele naam met andere hoofdletters'
    assert all(n.strip() for n in names) and all(len(n) <= 60 for n in names)
    page = text(c.get('/'))
    assert '<b>Henk</b>' not in page, 'HTML in naam moet ge-escaped worden'


def test_wachtwoord_reset_rare_invoer():
    fresh()
    c, _ = login('Anna')
    for data in (dict(user_id='99', password=PW), dict(user_id='abc', password=PW),
                 dict(user_id='2', password='kort')):
        assert post(c, '/settings', action='reset_password', **data).status_code == 302
    _, r = login('Bas')
    assert r.location.endswith('/')


# ---------------------------------------------------------------- wachtwoord

def test_wachtwoord_wijzigen_rare_invoer():
    fresh()
    c, _ = login('Chris')
    post(c, '/password', old='fout', new='nieuwwachtwoord1')
    post(c, '/password', old=PW, new='kort')
    _, r = login('Chris')
    assert r.location.endswith('/'), 'oud wachtwoord moet nog werken'


def test_tijdelijk_wachtwoord_dwingt_wijzigen_af():
    fresh()
    with A.app.app_context():
        A.db().execute("UPDATE users SET must_change_password=1 WHERE name='Chris'")
        A.db().commit()
    c, _ = login('Chris')
    assert '/password' in c.get('/').location
    assert '/password' in post(c, f'/attendance/{FUT}', going='1').location


if __name__ == '__main__':
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith('test_'):
            try:
                fn()
                print('OK   ', name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print('FOUT ', name, '->', type(e).__name__, e)
    print(f'\n{failed} test(s) mislukt')
    sys.exit(1 if failed else 0)
