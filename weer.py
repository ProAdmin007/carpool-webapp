"""Weersverwachting via Open-Meteo (gratis, geen account of sleutel nodig).

De verwachting wordt op de achtergrond opgehaald en een uur bewaard, zodat een pagina
nooit hoeft te wachten. Lukt ophalen niet, dan toont de app gewoon geen weer.
"""
import json
import ssl
import threading
import time
import urllib.parse
import urllib.request
from datetime import date

import truststore

TLS = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
FORECAST_URL = 'https://api.open-meteo.com/v1/forecast'
GEOCODE_URL = 'https://geocoding-api.open-meteo.com/v1/search'
CACHE_SECONDS = 60 * 60
RETRY_SECONDS = 5 * 60          # na een mislukte poging niet meteen opnieuw
DEPART_HOUR = 8                 # weer rond vertrek: 's ochtends om 8 uur

# WMO-weercodes -> (emoji, omschrijving)
CODES = {
    0: ('☀️', 'zonnig'), 1: ('🌤️', 'vrijwel onbewolkt'), 2: ('⛅', 'half bewolkt'), 3: ('☁️', 'bewolkt'),
    45: ('🌫️', 'mist'), 48: ('🌫️', 'mist met rijp'),
    51: ('🌦️', 'lichte motregen'), 53: ('🌦️', 'motregen'), 55: ('🌧️', 'flinke motregen'),
    56: ('🧊', 'ijzel'), 57: ('🧊', 'ijzel'),
    61: ('🌦️', 'lichte regen'), 63: ('🌧️', 'regen'), 65: ('🌧️', 'zware regen'),
    66: ('🧊', 'ijzel'), 67: ('🧊', 'zware ijzel'),
    71: ('🌨️', 'lichte sneeuw'), 73: ('🌨️', 'sneeuw'), 75: ('❄️', 'zware sneeuw'), 77: ('🌨️', 'sneeuwkorrels'),
    80: ('🌦️', 'buien'), 81: ('🌧️', 'regenbuien'), 82: ('⛈️', 'zware buien'),
    85: ('🌨️', 'sneeuwbuien'), 86: ('❄️', 'zware sneeuwbuien'),
    95: ('⛈️', 'onweer'), 96: ('⛈️', 'onweer met hagel'), 99: ('⛈️', 'zwaar onweer met hagel'),
}

def kind(code):
    """Soort weer voor de animatie: sun, partly, cloud, fog, rain, snow of storm."""
    if code in (0, 1):
        return 'sun'
    if code == 2:
        return 'partly'
    if code == 3:
        return 'cloud'
    if code in (45, 48):
        return 'fog'
    if code in (71, 73, 75, 77, 85, 86):
        return 'snow'
    if code >= 95:
        return 'storm'
    if 51 <= code <= 82:
        return 'rain'
    return 'cloud'


GUST_WARN_KMH = 75     # windstoten vanaf hier: waarschuwen (ongeveer KNMI code geel)
FOG_WARN_M = 1000      # zicht onder 1 km bij mist


def warning(code, temp, gust=None, visibility=None):
    """Slecht weer voor onderweg: {'icon','title','tip'} of None. Op volgorde van gevaar."""
    wet = 51 <= code <= 67 or 80 <= code <= 82
    if code in (56, 57, 66, 67):
        return {'icon': '🧊', 'title': 'Kans op ijzel', 'tip': 'Wegen kunnen spiegelglad zijn.'}
    if code in (71, 73, 75, 77, 85, 86):
        return {'icon': '❄️', 'title': 'Sneeuw verwacht', 'tip': 'Reken op gladde wegen en drukte.'}
    if wet and temp is not None and temp <= 1:
        return {'icon': '⚠️', 'title': 'Kans op gladheid', 'tip': 'Neerslag rond het vriespunt: wegen kunnen glad zijn.'}
    if code >= 95:
        return {'icon': '⛈️', 'title': 'Onweer verwacht', 'tip': 'Kans op hagel en zware windstoten.'}
    if gust is not None and gust >= GUST_WARN_KMH:
        return {'icon': '💨', 'title': 'Harde wind', 'tip': f'Windstoten tot {round(gust)} km/u.'}
    if code in (45, 48) and (visibility is None or visibility < FOG_WARN_M):
        return {'icon': '🌫️', 'title': 'Mist', 'tip': 'Beperkt zicht onderweg.'}
    if code in (65, 82):
        return {'icon': '🌧️', 'title': 'Zware regen', 'tip': 'Kans op plassen op de weg en file.'}
    return None


_cache = {}        # (lat, lon) -> (opgehaald op, {'YYYY-MM-DDTHH:00': (code, temp, regenkans)})
_tried = {}        # (lat, lon) -> laatste poging
_lock = threading.Lock()


def _get(url, params, timeout=6):
    req = urllib.request.Request(url + '?' + urllib.parse.urlencode(params),
                                 headers={'User-Agent': 'Meerijden-carpoolapp'})
    with urllib.request.urlopen(req, timeout=timeout, context=TLS) as resp:
        return json.loads(resp.read().decode('utf-8'))


def geocode(place):
    """Zoek een plaats op: (naam, lat, lon) of None. Eerst in Nederland, dan wereldwijd."""
    for extra in ({'countryCode': 'NL'}, {}):
        data = _get(GEOCODE_URL, dict(name=place, count=1, language='nl', format='json', **extra))
        for r in data.get('results') or []:
            label = r['name'] + (f", {r['admin1']}" if r.get('admin1') and r['admin1'] != r['name'] else '')
            return label, round(float(r['latitude']), 4), round(float(r['longitude']), 4)
    return None


def _fetch(lat, lon):
    data = _get(FORECAST_URL, {'latitude': lat, 'longitude': lon, 'timezone': 'Europe/Amsterdam',
                               'hourly': 'weather_code,temperature_2m,precipitation_probability,wind_gusts_10m,visibility',
                               'forecast_days': 16})
    h = data['hourly']
    return {t: slot for t, *slot in zip(h['time'], h['weather_code'], h['temperature_2m'],
                                        h['precipitation_probability'], h['wind_gusts_10m'], h['visibility'])}


def _refresh(key):
    try:
        hours = _fetch(*key)
    except Exception:  # noqa: BLE001 - geen weer is geen ramp
        return
    with _lock:
        _cache[key] = (time.time(), hours)


def forecast(lat, lon, day, hour=DEPART_HOUR, wait=False):
    """Weer op `day` om `hour` uur: {'emoji','text','temp','rain'} of None.

    Haalt zo nodig op de achtergrond een nieuwe verwachting op (wait=True: meteen, voor de
    meldingen die toch al op de achtergrond draaien).
    """
    key = (lat, lon)
    now = time.time()
    with _lock:
        fetched, hours = _cache.get(key, (0, None))
        stale = now - fetched > CACHE_SECONDS and now - _tried.get(key, 0) > RETRY_SECONDS
        if stale:
            _tried[key] = now
    if stale:
        if wait:
            _refresh(key)
        else:
            threading.Thread(target=_refresh, args=(key,), daemon=True).start()
        with _lock:
            fetched, hours = _cache.get(key, (0, None))
    if not hours or not isinstance(day, date):
        return None
    slot = hours.get(f'{day.isoformat()}T{hour:02d}:00')
    if not slot or slot[0] is None or slot[1] is None:
        return None
    code, temp, rain = int(slot[0]), slot[1], slot[2]
    gust, visibility = (list(slot[3:5]) + [None, None])[:2]
    emoji, text = CODES.get(code, ('🌡️', 'weer onbekend'))
    return {'emoji': emoji, 'text': text, 'temp': round(temp), 'rain': rain, 'kind': kind(code),
            'gust': gust, 'warning': warning(code, temp, gust, visibility)}
