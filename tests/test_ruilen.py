"""Tests voor ruilen, vakantie in één keer, de stand per maand en de uitleg bij de keuze."""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rare_acties import A, FUT, PAST, TODAY, fresh, login, post, text  # noqa: E402
from test_jaaroverzicht import add_ride, setting  # noqa: E402

NAMED = [{'id': 1, 'name': 'Anna'}, {'id': 2, 'name': 'Bas'}, {'id': 3, 'name': 'Chris'}]


def going(name, day, value='1'):
    c, _ = login(name)
    assert post(c, f'/attendance/{day}', going=value).status_code == 302
    return c


def day_of(iso, until=None):
    with A.app.test_request_context():
        return next(d for d in A.plan_for(until or FUT + timedelta(days=7)) if d['iso'] == str(iso))


def subscribe(uid):
    with A.app.app_context():
        A.db().execute('INSERT INTO push_subscriptions(user_id,endpoint,p256dh,auth,created_at) VALUES (?,?,?,?,?)',
                       (uid, f'https://fcm.googleapis.com/test-{uid}', 'p', 'a', 'nu'))
        A.db().commit()


def collect():
    with A.app.app_context():
        return A.collect_notifications(datetime.now())


# --- Uitleg bij de keuze -------------------------------------------------------------
def test_uitleg_minst_vaak_gereden():
    L = A.Ledger(NAMED)
    L.drives = {1: 2, 2: 0, 3: 1}
    chosen, why = L.pick(NAMED, explain=True)
    assert chosen == 2 and why == ['Bas heeft het minst vaak gereden (Bas 0×, Chris 1×, Anna 2×).']
    assert L.pick(NAMED) == 2, 'zonder uitleg blijft pick gewoon een id teruggeven'


def test_uitleg_gelijkstand_en_vorige_rit():
    L = A.Ledger(NAMED)
    chosen, why = L.pick(NAMED[:2], explain=True)
    assert chosen == 1 and why == ['Anna en Bas hebben even vaak gereden (Anna 0×, Bas 0×). '
                                   'Dan rijdt wie het langst niet reed: Anna reed nog nooit.']
    L.add('2026-03-02', 1, [2])
    chosen, why = L.pick(NAMED[:2], explain=True)
    assert chosen == 2 and why == ['Anna reed de vorige rit en slaat deze over: nooit twee keer achter elkaar.',
                                   'Dus rijdt Bas.']
    L.add('2026-03-05', 2, [1])
    L.add('2026-03-09', 3, [1])
    chosen, why = L.pick(NAMED, explain=True)
    assert chosen == 1 and why[0].startswith('Chris reed de vorige rit')
    assert why[1] == ('Anna en Bas hebben even vaak gereden (Anna 1×, Bas 1×). '
                      'Dan rijdt wie het langst niet reed: Anna reed op 2 mrt.')


def test_uitleg_in_de_app():
    fresh()
    going('Anna', FUT)
    bas = going('Bas', FUT)
    page = text(bas.get('/'))
    assert 'Waarom Anna?' in page and 'hebben even vaak gereden' in page
    add_ride(PAST.isoformat(), 2, [1])            # Bas reed de vorige rit
    page = text(bas.get('/'))
    assert 'Waarom jij?' not in page and 'Bas reed de vorige rit en slaat deze over' in page


# --- Ruilen --------------------------------------------------------------------------
def test_ruilen_vragen_en_overnemen():
    fresh()
    anna = going('Anna', FUT)
    bas = going('Bas', FUT)
    chris = going('Chris', FUT)
    assert day_of(FUT)['driver'] == 1
    assert post(bas, f'/ruil/{FUT}/vragen').status_code == 403, 'alleen de chauffeur kan een ruil vragen'
    assert post(anna, f'/ruil/{FUT}/vragen').status_code == 302
    assert day_of(FUT)['swap'] == 1
    page = text(bas.get('/'))
    assert 'Anna zoekt iemand die maandag' in page and 'Ik neem het over' in page
    assert 'Je zoekt iemand die wil ruilen' in text(anna.get('/'))
    # wie niet gaat, kan niet overnemen
    going('Chris', FUT, '0')
    assert post(chris, f'/ruil/{FUT}/overnemen').status_code == 400
    assert post(anna, f'/ruil/{FUT}/overnemen').status_code == 302 and day_of(FUT)['driver'] == 1, 'niet van jezelf'
    # Bas neemt het over
    assert post(bas, f'/ruil/{FUT}/overnemen').status_code == 302
    d = day_of(FUT)
    assert d['driver'] == 2 and d['taken_from'] == 1 and d['why'] == ['Bas neemt deze rit over van Anna.'] and not d['swap']
    assert 'Bas neemt deze rit over van Anna.' in text(anna.get('/'))
    # tweede keer overnemen: er is geen verzoek meer
    assert post(chris, f'/ruil/{FUT}/overnemen').status_code == 302 and day_of(FUT)['driver'] == 2
    # eerlijk: de volgende keer is Bas niet aan de beurt
    thu = FUT + timedelta(days=3)
    for name in ('Anna', 'Bas'):
        going(name, thu)
    assert day_of(thu)['driver'] == 1, 'Anna rijdt de volgende keer, want Bas reed (virtueel) al'
    # gaat Bas toch niet, dan vervalt de overname
    going('Bas', FUT, '0')
    going('Chris', FUT, '1')
    assert day_of(FUT)['driver'] in (1, 3) and 'taken_from' not in day_of(FUT)
    log = text(anna.get('/audit'))
    assert 'Ruil gevraagd' in log and 'Rit overgenomen' in log


def test_ruilen_rare_gevallen():
    fresh()
    anna = going('Anna', FUT)
    bas, _ = login('Bas')
    assert post(anna, f'/ruil/{FUT}/vragen').status_code == 403, 'alleen: geen chauffeur, dus niets te ruilen'
    assert post(anna, f'/ruil/{PAST}/vragen').status_code == 400, 'verleden'
    assert post(anna, '/ruil/onzin/vragen').status_code in (400, 404)
    going('Bas', FUT)
    post(anna, f'/ruil/{FUT}/vragen')
    post(bas, f'/ruil/{FUT}/intrekken')
    assert day_of(FUT)['swap'] == 1, 'een ander kan het verzoek niet intrekken'
    post(anna, f'/ruil/{FUT}/intrekken')
    assert not day_of(FUT)['swap']
    assert 'Ruilverzoek ingetrokken' in text(anna.get('/audit'))


def test_ruil_geeft_meldingen():
    fresh()
    for uid in (1, 2, 3):
        subscribe(uid)
    anna = going('Anna', FUT)
    bas = going('Bas', FUT)
    going('Chris', FUT)
    collect()                                    # beginstand vastleggen
    post(anna, f'/ruil/{FUT}/vragen')
    sent = collect()
    asks = sorted(uid for uid, m in sent if m['title'].startswith('🔁 Anna zoekt iemand'))
    assert asks == [2, 3], 'iedereen die ook gaat, behalve Anna zelf'
    assert not [m for _, m in collect() if m['title'].startswith('🔁')], 'maar één keer'
    post(bas, f'/ruil/{FUT}/overnemen')
    to_anna = [m for uid, m in collect() if uid == 1]
    assert any('jij hoeft niet te rijden, nu rijdt Bas' in m['body'] for m in to_anna)


# --- Vakantie ------------------------------------------------------------------------
def test_vakantie_in_een_keer():
    fresh()
    bas = going('Bas', FUT)
    going('Anna', FUT)
    post(login('Anna')[0], f'/ruil/{FUT}/vragen')
    end = FUT + timedelta(days=17)
    r = post(bas, '/vakantie', **{'from': TODAY.isoformat(), 'to': end.isoformat()})
    assert r.status_code == 302
    with A.app.app_context():
        expected = [d['iso'] for d in A.plan_for(end) if TODAY <= d['date'] <= end and not d['done']]
        rows = dict(A.db().execute('SELECT ride_date, going FROM attendance WHERE user_id=2').fetchall())
    assert expected and all(rows.get(iso) == 0 for iso in expected)
    assert day_of(FUT)['responses'][2] == 0 and day_of(FUT)['driver'] is None
    page = text(bas.get('/'))
    assert f'afgemeld voor {len(expected)} carpooldagen' in page or f'afgemeld voor {len(expected)} carpooldag ' in page
    assert 'Afwezig voor een periode' in text(login('Anna')[0].get('/audit'))
    # per dag kun je nog Ja kiezen
    going('Bas', FUT)
    assert day_of(FUT)['responses'][2] == 1


def test_vakantie_rare_invoer():
    fresh()
    bas, _ = login('Bas')
    for frm, to in (('', ''), ('gisteren', ''), ((TODAY - timedelta(days=1)).isoformat(), TODAY.isoformat()),
                    (FUT.isoformat(), TODAY.isoformat()), (TODAY.isoformat(), (TODAY + timedelta(days=200)).isoformat()),
                    (TODAY.isoformat(), (TODAY + timedelta(days=400)).isoformat())):
        assert post(bas, '/vakantie', **{'from': frm, 'to': to}).status_code == 302
    with A.app.app_context():
        assert A.db().execute('SELECT COUNT(*) FROM attendance').fetchone()[0] == 0, 'foute invoer verandert niets'
    post(bas, '/vakantie', **{'from': FUT.isoformat()})          # één dag
    assert day_of(FUT)['responses'] == {2: 0}
    anon = A.app.test_client()
    assert anon.post('/vakantie', data={'from': FUT.isoformat()}).status_code in (302, 400)


# --- Stand per maand -----------------------------------------------------------------
def test_stand_per_maand():
    fresh()
    add_ride('2025-03-03', 1, [2])
    add_ride('2025-03-06', 2, [1])
    add_ride('2025-04-07', 1, [3])
    add_ride('2025-04-10', 3, [])                # alleen gereden: telt niet
    with A.app.app_context():
        m = A.monthly_stand(A.all_users())
    assert [x['label'] for x in m] == ['april 2025', 'maart 2025']
    assert m[0]['drives'] == {1: 1, 2: 0, 3: 0} and m[0]['rides'] == 1
    assert m[1]['drives'] == {1: 1, 2: 1, 3: 0} and m[1]['pct'] == {1: 100, 2: 100, 3: 0}
    setting('count_from', '2025-04-01')
    with A.app.app_context():
        assert [x['label'] for x in A.monthly_stand(A.all_users())] == ['april 2025']
    page = text(login('Bas')[0].get('/'))
    assert 'Gereden per maand' in page and 'april 2025' in page and 'maart 2025' not in page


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
