"""Tests voor de waarschuwing bij slecht weer (melding en label in de app)."""
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rare_acties import A, fresh, login, post, text  # noqa: E402
from test_jaaroverzicht import setting  # noqa: E402
from test_ruilen import subscribe  # noqa: E402

import weer  # noqa: E402

LAT, LON = 52.0, 5.0
TOMORROW = date.today() + timedelta(days=1)
TODAY = date.today()


def set_weather(day, slot):
    """Zet een verwachting voor `day` om 8:00 in de cache, zodat er niets wordt opgehaald."""
    weer._cache[(LAT, LON)] = (time.time(), {f'{day.isoformat()}T08:00': slot})


def setup():
    fresh()
    setting('weekdays', '0,1,2,3,4,5,6')
    setting('weather_place', 'Testdorp')
    setting('weather_lat', str(LAT))
    setting('weather_lon', str(LON))
    for uid in (1, 2, 3):
        subscribe(uid)


def going(name, day):
    c, _ = login(name)
    assert post(c, f'/attendance/{day}', going='1').status_code == 302
    return c


def collect(at):
    with A.app.app_context():
        return [(uid, m) for uid, m in A.collect_notifications(at) if m['tag'].startswith('weer-')]


def at(day, hour, minute=0):
    return datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)


def test_warning_drempels():
    w = weer.warning
    assert w(66, -1)['title'] == 'Kans op ijzel'
    assert w(73, 0)['title'] == 'Sneeuw verwacht'
    assert w(61, 0.5)['title'] == 'Kans op gladheid'
    assert w(61, 4) is None, 'gewone regen is geen waarschuwing'
    assert w(95, 18)['title'] == 'Onweer verwacht'
    assert w(3, 12, gust=80)['title'] == 'Harde wind' and '80 km/u' in w(3, 12, gust=80)['tip']
    assert w(3, 12, gust=60) is None
    assert w(45, 5, visibility=300)['title'] == 'Mist'
    assert w(45, 5, visibility=4000) is None, 'nevel met goed zicht: niet waarschuwen'
    assert w(45, 5)['title'] == 'Mist', 'zicht onbekend: voor de zekerheid wel'
    assert w(65, 10)['title'] == 'Zware regen'
    assert w(0, 20, gust=20, visibility=30000) is None
    assert w(66, -1, gust=90)['title'] == 'Kans op ijzel', 'gevaarlijkste gaat voor'


def test_forecast_oude_cache_zonder_wind():
    set_weather(TOMORROW, (61, 0.0, 80))           # oud formaat: 3 waarden
    f = weer.forecast(LAT, LON, TOMORROW)
    assert f['warning']['title'] == 'Kans op gladheid' and f['gust'] is None
    set_weather(TOMORROW, (3, 10.0, 10, 85.0, 20000.0))
    assert weer.forecast(LAT, LON, TOMORROW)['warning']['title'] == 'Harde wind'


def test_melding_de_avond_ervoor():
    setup()
    set_weather(TOMORROW, (66, -1.0, 90, 20.0, 8000.0))
    going('Anna', TOMORROW)
    going('Bas', TOMORROW)
    assert not collect(at(TODAY, 18, 0)), 'pas vanaf 19:00'
    sent = collect(at(TODAY, 19, 30))
    assert sorted(uid for uid, _ in sent) == [1, 2], 'alleen wie gaat'
    by = dict(sent)
    assert by[1]['title'] == '🧊 Morgen: kans op ijzel'
    with A.app.app_context():
        driver = next(d for d in A.plan_for(TOMORROW) if d['date'] == TOMORROW)['driver']
    other = 3 - driver
    assert 'Jij rijdt' in by[driver]['body'] and 'spiegelglad' in by[driver]['body']
    assert 'rijdt. Sta op tijd klaar.' in by[other]['body']
    assert not collect(at(TODAY, 20, 0)), 'maar één keer'
    assert not collect(at(TOMORROW, 6, 30)), 'ook de ochtend zelf niet opnieuw'


def test_melding_s_ochtends_als_het_pas_dan_slechter_wordt():
    setup()
    going('Anna', TODAY)
    going('Bas', TODAY)
    set_weather(TODAY, (45, 4.0, 5, 10.0, 150.0))
    assert not collect(at(TODAY, 5, 30))
    sent = collect(at(TODAY, 6, 15))
    assert len(sent) == 2 and sent[0][1]['title'] == '🌫️ Vandaag: mist'
    assert not collect(at(TODAY, 7, 0))


def test_geen_melding_bij_mooi_weer_of_alleen():
    setup()
    set_weather(TOMORROW, (1, 12.0, 0, 15.0, 40000.0))
    going('Anna', TOMORROW)
    going('Bas', TOMORROW)
    assert not collect(at(TODAY, 19, 30))
    fresh_setup_alone()


def fresh_setup_alone():
    setup()
    set_weather(TOMORROW, (75, -3.0, 90, 20.0, 1000.0))
    going('Anna', TOMORROW)
    assert not collect(at(TODAY, 19, 30)), 'alleen: geen rit, geen melding'


def test_label_in_de_app():
    setup()
    set_weather(TODAY, (3, 9.0, 10, 88.0, 20000.0))   # de volgende rit is vandaag (alle dagen actief)
    going('Anna', TODAY)
    bas = going('Bas', TODAY)
    page = text(bas.get('/'))
    assert 'wx-warn' in page and 'Harde wind.' in page and 'Windstoten tot 88 km/u.' in page
    set_weather(TODAY, (3, 9.0, 10, 30.0, 20000.0))
    page = text(bas.get('/'))
    assert 'wx-warn' not in page and 'wx-alert' not in page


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
