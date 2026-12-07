"""Kleine carpoolplanner voor een vertrouwde groep collega's."""
import hashlib
import json
import mimetypes
import os
import secrets
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from fractions import Fraction
from functools import wraps
from pathlib import Path
from urllib.parse import quote

from flask import (Flask, abort, flash, g, has_request_context, redirect, render_template, request,
                   send_from_directory, session, url_for)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.security import check_password_hash, generate_password_hash

import feestdagen
import push
import weer

ROOT = Path(__file__).resolve().parent
mimetypes.add_type('application/manifest+json', '.webmanifest')
mimetypes.add_type('image/svg+xml', '.svg')
DB_PATH = Path(os.environ.get('CARPOOL_DB', str(ROOT / 'carpool.sqlite3')))
app = Flask(__name__)


def load_secret_key():
    """Vaste sleutel, zodat iedereen ook na een herstart ingelogd blijft."""
    if os.environ.get('SECRET_KEY'):
        return os.environ['SECRET_KEY']
    key_file = Path(os.environ.get('SECRET_KEY_FILE', str(ROOT / 'secret_key.txt')))
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32), encoding='utf-8')
        try:
            key_file.chmod(0o600)  # alleen leesbaar voor de app zelf (Linux/Docker)
        except OSError:
            pass
    return key_file.read_text(encoding='utf-8').strip()


app.config.update(
    SECRET_KEY=load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', 'auto') == '1',
    # Praktisch 'voor altijd' ingelogd; de cookie wordt bij elk bezoek weer verlengd.
    PERMANENT_SESSION_LIFETIME=timedelta(days=3650),
    SESSION_REFRESH_EACH_REQUEST=True,
    MAX_CONTENT_LENGTH=16 * 1024,
)
WEEKDAYS = ['Maandag', 'Dinsdag', 'Woensdag', 'Donderdag', 'Vrijdag', 'Zaterdag', 'Zondag']
MONTHS = ['', 'januari', 'februari', 'maart', 'april', 'mei', 'juni', 'juli', 'augustus', 'september', 'oktober', 'november', 'december']


def db():
    if 'db' not in g:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys=ON')
        g.db.execute('PRAGMA journal_mode=WAL')
    return g.db


@app.teardown_appcontext
def close_db(_):
    conn = g.pop('db', None)
    if conn is not None:
        conn.close()


def init_db():
    db().executescript('''
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL UNIQUE,
          password_hash TEXT NOT NULL,
          is_admin INTEGER NOT NULL DEFAULT 0,
          must_change_password INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS attendance (
          user_id INTEGER NOT NULL REFERENCES users(id),
          ride_date TEXT NOT NULL,
          going INTEGER NOT NULL CHECK(going IN (0,1)),
          PRIMARY KEY (user_id, ride_date)
        );
        CREATE TABLE IF NOT EXISTS rides (
          ride_date TEXT PRIMARY KEY,
          driver_id INTEGER NOT NULL REFERENCES users(id),
          confirmed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ride_passengers (
          ride_date TEXT NOT NULL REFERENCES rides(ride_date) ON DELETE CASCADE,
          user_id INTEGER NOT NULL REFERENCES users(id),
          PRIMARY KEY (ride_date, user_id)
        );
        CREATE TABLE IF NOT EXISTS seen_plan (
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          ride_date TEXT NOT NULL,
          driver_id INTEGER,
          shown_at TEXT,
          PRIMARY KEY (user_id, ride_date)
        );
        CREATE TABLE IF NOT EXISTS feedback (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
          created_at TEXT NOT NULL,
          message TEXT NOT NULL,
          done INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS audit_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          at TEXT NOT NULL,
          user_id INTEGER,
          actor TEXT NOT NULL DEFAULT '',
          action TEXT NOT NULL,
          detail TEXT NOT NULL DEFAULT '',
          ip TEXT NOT NULL DEFAULT '',
          device TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS audit_log_at ON audit_log(at);
        CREATE TABLE IF NOT EXISTS push_subscriptions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          endpoint TEXT NOT NULL UNIQUE,
          p256dh TEXT NOT NULL,
          auth TEXT NOT NULL,
          device TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS push_known (
          user_id INTEGER NOT NULL,
          ride_date TEXT NOT NULL,
          driver_id INTEGER,
          PRIMARY KEY (user_id, ride_date)
        );
        CREATE TABLE IF NOT EXISTS push_sent (
          user_id INTEGER NOT NULL,
          kind TEXT NOT NULL,
          ride_date TEXT NOT NULL,
          sent_at TEXT NOT NULL,
          PRIMARY KEY (user_id, kind, ride_date)
        );
        CREATE TABLE IF NOT EXISTS extra_days (
          ride_date TEXT PRIMARY KEY,
          created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
          created_at TEXT NOT NULL
        );
        -- Aanwezigheid die een collega voor iemand heeft ingevuld (bijv. vergeten, of aangevinkt
        -- bij een extra dag) en die diegene nog niet zelf heeft bevestigd. Verdwijnt zodra
        -- diegene zelf Ja of Nee kiest.
        CREATE TABLE IF NOT EXISTS attendance_set_by (
          ride_date TEXT NOT NULL,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          set_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
          set_at TEXT NOT NULL,
          PRIMARY KEY (ride_date, user_id)
        );
        -- Wanneer welke agenda-app iemands agendalink voor het laatst ophaalde (ter controle).
        CREATE TABLE IF NOT EXISTS cal_fetches (
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          client TEXT NOT NULL,
          last_at TEXT NOT NULL,
          count INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY (user_id, client)
        );
        CREATE TABLE IF NOT EXISTS settings (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );
        -- Bereikte mijlpalen (bijv. 'co2:250'); announced = pushmelding is verstuurd.
        CREATE TABLE IF NOT EXISTS milestones (
          key TEXT PRIMARY KEY,
          reached_at TEXT NOT NULL,
          announced INTEGER NOT NULL DEFAULT 0
        );
        -- Chauffeur vraagt of iemand wil ruilen (één open verzoek per dag).
        CREATE TABLE IF NOT EXISTS swap_requests (
          ride_date TEXT PRIMARY KEY,
          requested_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          created_at TEXT NOT NULL
        );
        -- Rit overgenomen: deze collega rijdt die dag in plaats van wie gepland stond.
        CREATE TABLE IF NOT EXISTS driver_overrides (
          ride_date TEXT PRIMARY KEY,
          driver_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          took_from INTEGER REFERENCES users(id) ON DELETE SET NULL,
          created_at TEXT NOT NULL
        );
        -- Eigen gegevens voor de reiskostenvergoeding (alleen zichtbaar voor de collega zelf).
        CREATE TABLE IF NOT EXISTS travel_profile (
          user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
          km_one_way REAL NOT NULL,
          office_days TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        INSERT OR IGNORE INTO settings(key, value) VALUES ('weekdays', '0,3');
    ''')
    cols = {r['name'] for r in db().execute('PRAGMA table_info(seen_plan)')}
    if 'shown_at' not in cols:  # bestaande database bijwerken
        db().execute('ALTER TABLE seen_plan ADD COLUMN shown_at TEXT')
    if 'cal_token' not in {r['name'] for r in db().execute('PRAGMA table_info(users)')}:
        db().execute('ALTER TABLE users ADD COLUMN cal_token TEXT')
        db().execute('CREATE UNIQUE INDEX IF NOT EXISTS users_cal_token ON users(cal_token)')
    if db().execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='extra_day_guests'").fetchone():
        # Oude tabel (alleen extra dagen) overzetten naar de algemene tabel.
        db().execute('INSERT OR IGNORE INTO attendance_set_by(ride_date,user_id,set_by,set_at) '
                     'SELECT ride_date, user_id, added_by, ? FROM extra_day_guests',
                     (datetime.now().isoformat(timespec='seconds'),))
        db().execute('DROP TABLE extra_day_guests')
    db().commit()


# COOKIE_SECURE: 'auto' (standaard) = cookie alleen-https als de pagina via https is geopend
# (achter de reverse proxy), anders gewone cookie zodat inloggen via http ook werkt.
# '1' = altijd alleen-https, '0' = nooit.
COOKIE_MODE = os.environ.get('COOKIE_SECURE', 'auto')


class AutoSecureSessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        if COOKIE_MODE == 'auto':
            return request.is_secure
        return super().get_cookie_secure(app)


app.session_interface = AutoSecureSessionInterface()


def password_version(user):
    """Vingerafdruk van het wachtwoord: verandert het wachtwoord, dan vervallen oude sessies."""
    return hashlib.sha256(user['password_hash'].encode()).hexdigest()[:16]


def start_session(user):
    session.clear()
    session['user_id'] = user['id']
    session['pv'] = password_version(user)
    session.permanent = True


# --- Bescherming tegen wachtwoorden raden -----------------------------------------
MAX_FAILS_PER_NAME = 5      # per naam ...
MAX_FAILS_PER_IP = 30       # ... en per IP-adres
FAIL_WINDOW = 15 * 60       # binnen 15 minuten
_fails = {}
_fails_lock = threading.Lock()
DUMMY_HASH = generate_password_hash(secrets.token_hex(16))  # gelijke rekentijd bij onbekende naam


def _recent(key, now):
    stamps = [t for t in _fails.get(key, []) if now - t < FAIL_WINDOW]
    _fails[key] = stamps
    return stamps


def login_blocked(name, ip):
    now = time.monotonic()
    with _fails_lock:
        return (len(_recent('n:' + name.lower(), now)) >= MAX_FAILS_PER_NAME
                or len(_recent('ip:' + ip, now)) >= MAX_FAILS_PER_IP)


def register_fail(name, ip):
    now = time.monotonic()
    with _fails_lock:
        for key in ('n:' + name.lower(), 'ip:' + ip):
            _recent(key, now).append(now)


def clear_fails(name):
    with _fails_lock:
        _fails.pop('n:' + name.lower(), None)


@app.before_request
def before():
    init_db()
    g.csp_nonce = secrets.token_urlsafe(16)
    g.user = None
    if session.get('user_id'):
        g.user = db().execute('SELECT * FROM users WHERE id=?', (session['user_id'],)).fetchone()
        if g.user and 'pv' not in session:
            session['pv'] = password_version(g.user)   # bestaande sessies van voor deze controle
        if not g.user or session.get('pv') != password_version(g.user):
            session.clear()                           # account weg of wachtwoord gewijzigd
            g.user = None
        else:
            session.permanent = True
    if request.method == 'POST':
        if not session.get('csrf') or not secrets.compare_digest(request.form.get('csrf', ''), session['csrf']):
            # Meestal een oud tabblad of een pagina die lang open stond: gewoon opnieuw laten proberen.
            if app.config['SESSION_COOKIE_SECURE'] and not request.is_secure:
                abort(400, 'Deze app is ingesteld op alleen https (COOKIE_SECURE=1), maar je opent hem via '
                           'http. Open de app via het https-adres, of verwijder COOKIE_SECURE.')
            flash('Deze pagina was verouderd. Probeer het opnieuw.', 'error')
            if request.endpoint in ('login', 'setup'):
                return redirect(request.path)  # zelfde pagina, met melding
            return redirect(url_for('index') if g.user else url_for('login'))
    if g.user and g.user['must_change_password'] and request.endpoint not in ('change_password', 'logout', 'static'):
        return redirect(url_for('change_password'))


@app.context_processor
def shared():
    if 'csrf' not in session:
        session['csrf'] = secrets.token_urlsafe(32)
    insecure = app.config['SESSION_COOKIE_SECURE'] and not request.is_secure
    user = g.get('user')
    open_feedback = 0
    if user and user['is_admin']:
        open_feedback = db().execute('SELECT COUNT(*) FROM feedback WHERE done=0').fetchone()[0]
    return {'csrf': session['csrf'], 'me': user, 'weekdays': WEEKDAYS, 'https_needed': insecure,
            'csp_nonce': g.get('csp_nonce', ''), 'open_feedback': open_feedback}


@app.url_defaults
def static_version(endpoint, values):
    """Versie (wijzigingstijd) achter /static-links, zodat telefoons en Cloudflare na een update de nieuwe CSS/JS laden."""
    if endpoint == 'static' and 'filename' in values and 'v' not in values:
        try:
            values['v'] = int((Path(app.static_folder) / values['filename']).stat().st_mtime)
        except OSError:
            pass


FRACTION_GLYPHS = {Fraction(1, 2): '½', Fraction(1, 3): '⅓', Fraction(2, 3): '⅔', Fraction(1, 4): '¼',
                   Fraction(3, 4): '¾', Fraction(1, 5): '⅕', Fraction(2, 5): '⅖', Fraction(3, 5): '⅗',
                   Fraction(4, 5): '⅘', Fraction(1, 6): '⅙', Fraction(5, 6): '⅚'}


@app.template_filter('rides')
def format_rides(value, sign=False):
    """1⅔, ½, 0 of 2,4: ritten leesbaar tonen; met sign=True ook + of −."""
    value = Fraction(value)
    prefix = ('+' if value > 0 else '−' if value < 0 else '') if sign else ('−' if value < 0 else '')
    value = abs(value)
    whole, rest = divmod(value, 1)
    if not rest:
        return f'{prefix}{whole}'
    if rest in FRACTION_GLYPHS:
        return f"{prefix}{whole or ''}{FRACTION_GLYPHS[rest]}"
    return prefix + f'{float(value):.1f}'.replace('.', ',')


@app.template_filter('nl')
def format_number(value, decimals=0):
    """1.234 of 12,5: getallen op z'n Nederlands (punt voor duizendtallen, komma voor decimalen)."""
    text = f'{value:,.{decimals}f}'
    return text.replace(',', ' ').replace('.', ',').replace(' ', '.')


@app.template_filter('points')
def format_points(value, sign=True):
    """+1,5 / −0,75 / 0: punten met hooguit twee decimalen; sign=False laat de + weg."""
    value = Fraction(value)
    prefix = '+' if value > 0 and sign else '−' if value < 0 else ''
    text = f'{float(abs(value)):.2f}'.rstrip('0').rstrip('.')
    return prefix + text.replace('.', ',')


@app.after_request
def security_headers(resp):
    nonce = g.get('csp_nonce', '')
    resp.headers.setdefault('Content-Security-Policy',
                            "default-src 'self'; script-src 'self' 'nonce-%s'; style-src 'self'; "
                            "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; "
                            "base-uri 'none'; object-src 'none'" % nonce)
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    resp.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    if request.is_secure:
        resp.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
    if request.endpoint != 'static':
        resp.headers['Cache-Control'] = 'no-store'  # persoonlijke planning niet in caches bewaren
    return resp


def login_required(fn):
    @wraps(fn)
    def inner(*args, **kwargs):
        if not g.user:
            return redirect(url_for('login'))
        return fn(*args, **kwargs)
    return inner


def admin_required(fn):
    @wraps(fn)
    @login_required
    def inner(*args, **kwargs):
        if not g.user['is_admin']:
            abort(403)
        return fn(*args, **kwargs)
    return inner


def all_users():
    return db().execute('SELECT id, name FROM users ORDER BY id').fetchall()


def count_from():
    """Ritten vóór deze datum tellen niet mee in de stand (leeg = alles telt)."""
    row = db().execute("SELECT value FROM settings WHERE key='count_from'").fetchone()
    return row['value'] if row else ''


def enabled_days():
    row = db().execute("SELECT value FROM settings WHERE key='weekdays'").fetchone()
    return set(int(x) for x in row['value'].split(','))


def extra_days():
    """Losse extra carpooldagen die iemand heeft toegevoegd: {datum: id van wie hem toevoegde}."""
    return {r['ride_date']: r['created_by'] for r in db().execute('SELECT ride_date, created_by FROM extra_days')}


def skip_holidays():
    """Feestdagen overslaan (standaard aan; uit te zetten bij Instellingen)."""
    row = db().execute("SELECT value FROM settings WHERE key='skip_holidays'").fetchone()
    return not row or row['value'] != '0'


def holiday_off(d, active=None, skip=None):
    """Naam van de feestdag als een vaste carpooldag daardoor vervalt, anders None."""
    if d.weekday() not in (enabled_days() if active is None else active):
        return None
    if not (skip_holidays() if skip is None else skip):
        return None
    return feestdagen.name(d)


def is_carpool_day(d):
    return (d.weekday() in enabled_days() and not holiday_off(d)) or d.isoformat() in extra_days()


def fmt(d):
    return f'{WEEKDAYS[d.weekday()]} {d.day} {MONTHS[d.month]}'


def monday(d):
    return d - timedelta(days=d.weekday())


def short(d):
    return f'{d.day} {MONTHS[d.month][:3] if d.month != 3 else "mrt"}'   # Nederlandse afkorting: mrt


def ride_history():
    """Alle bevestigde ritten: {datum: {'driver': id, 'passengers': [ids]}}."""
    rides = {r['ride_date']: {'driver': r['driver_id'], 'passengers': []}
             for r in db().execute('SELECT ride_date, driver_id FROM rides')}
    for p in db().execute('SELECT ride_date, user_id FROM ride_passengers ORDER BY user_id'):
        if p['ride_date'] in rides:
            rides[p['ride_date']]['passengers'].append(p['user_id'])
    return rides


class Ledger:
    """Om de beurt: van wie er die dag gaat, rijdt degene die het minst vaak heeft gereden,
    maar nooit twee keer achter elkaar (wie de vorige rit reed, slaat de volgende over als
    er iemand anders meegaat). Hoeveel mensen er meegaan maakt niet uit, en wie niet meegaat
    of niet rijdt, daar gebeurt niets mee. Bij gelijkstand rijdt wie het langst niet reed.
    Gevolg: iedereen rijdt ongeveer even vaak, dus wie minder vaak meegaat, rijdt van die
    keren naar verhouding vaker. Dat is zichtbaar in de stand (`driven_pct`).
    """

    def __init__(self, users):
        self.drives = {u['id']: 0 for u in users}
        self.rides_along = {u['id']: 0 for u in users}
        self.last = {u['id']: '0000-00-00' for u in users}
        self.prev_driver = None   # chauffeur van de vorige rit (met minstens één meerijder)

    def note_driver(self, driver, passengers):
        """Onthoud wie de vorige rit reed; alleen gereden telt niet als carpoolrit."""
        if any(p != driver for p in passengers):
            self.prev_driver = driver

    @property
    def went(self):
        """Hoe vaak iemand mee was (als chauffeur of als meerijder)."""
        return {u: self.drives[u] + self.rides_along[u] for u in self.drives}

    @property
    def driven_pct(self):
        """Van de keren dat iemand mee was: hoe vaak reed hij zelf, in procenten."""
        return {u: round(100 * self.drives[u] / n) if n else None for u, n in self.went.items()}

    def add(self, iso, driver, passengers):
        self.note_driver(driver, passengers)
        passengers = [p for p in passengers if p != driver and p in self.drives]
        if not passengers or driver not in self.drives:
            return   # alleen gereden is geen carpoolrit: telt niet mee
        self.drives[driver] += 1
        self.last[driver] = iso
        for p in passengers:
            self.rides_along[p] += 1

    def pick(self, present, explain=False):
        # Nooit twee keer achter elkaar: wie de vorige rit reed, valt af als er een ander is.
        candidates = [u for u in present if u['id'] != self.prev_driver] or present
        # Minst vaak gereden eerst; bij gelijkstand wie het langst niet reed.
        chosen = min(candidates, key=lambda u: (self.drives[u['id']], self.last[u['id']], u['id']))['id']
        return (chosen, self.why(present, candidates, chosen)) if explain else chosen

    def why(self, present, candidates, chosen):
        """Waarom deze chauffeur? Een paar korte zinnen voor in de app."""
        name = {u['id']: u['name'] for u in present}
        cands = [u['id'] for u in candidates]
        lines = []
        if self.prev_driver in name and self.prev_driver not in cands:
            lines.append(f'{name[self.prev_driver]} reed de vorige rit en slaat deze over: nooit twee keer achter elkaar.')
        if len(cands) == 1:
            lines.append(f'Dus rijdt {name[chosen]}.')
            return lines
        counts = ', '.join(f'{name[u]} {self.drives[u]}×' for u in sorted(cands, key=lambda u: (self.drives[u], name[u])))
        tied = [u for u in cands if self.drives[u] == self.drives[chosen]]
        if len(tied) == 1:
            lines.append(f'{name[chosen]} heeft het minst vaak gereden ({counts}).')
        else:
            last = self.last[chosen]
            when = f'op {short(date.fromisoformat(last))}' if last != '0000-00-00' else 'nog nooit'
            others = ' en '.join(name[u] for u in tied if u != chosen)
            lines.append(f'{name[chosen]} en {others} hebben even vaak gereden ({counts}). '
                         f'Dan rijdt wie het langst niet reed: {name[chosen]} reed {when}.')
        return lines


def plan_for(end):
    """Plan alle carpooldagen t/m `end`.

    Bevestigde ritten zijn definitief en tellen mee in de stand. Vandaag en toekomstige
    dagen worden virtueel ingepland (met alle aanwezigen als meerijders), zodat niet
    telkens dezelfde persoon wordt gekozen. Verleden dagen zonder bevestiging tellen niet mee.
    """
    users = all_users()
    by_id = {u['id']: u for u in users}
    rides = ride_history()
    attendance = defaultdict(dict)
    for a in db().execute('SELECT user_id, ride_date, going FROM attendance'):
        attendance[a['ride_date']][a['user_id']] = a['going']
    ledger = Ledger(users)
    since = count_from()
    today = date.today()
    active = enabled_days()
    extra = extra_days()
    skip = skip_holidays()
    set_by = defaultdict(dict)   # datum -> {collega: (door wie, wanneer)}, door een ander ingevuld
    for r in db().execute('SELECT ride_date, user_id, set_by, set_at FROM attendance_set_by'):
        set_by[r['ride_date']][r['user_id']] = (r['set_by'], r['set_at'])
    swaps = {r['ride_date']: r['requested_by'] for r in db().execute('SELECT ride_date, requested_by FROM swap_requests')}
    overrides = {r['ride_date']: (r['driver_id'], r['took_from'])
                 for r in db().execute('SELECT ride_date, driver_id, took_from FROM driver_overrides')}
    first = min([date.fromisoformat(d) for d in rides] + [monday(today) - timedelta(weeks=1)])
    days = []
    d = first
    while d <= end:
        iso = d.isoformat()
        ride = rides.get(iso)
        regular = d.weekday() in active and not holiday_off(d, active, skip)
        if ride or regular or iso in extra:
            present = [u for u in users if attendance[iso].get(u['id']) == 1]
            info = {'date': d, 'iso': iso, 'label': fmt(d), 'present': present,
                    'holiday': feestdagen.name(d),
                    'extra': iso in extra and not regular, 'extra_by': extra.get(iso),
                    'set_by': set_by.get(iso, {}), 'responses': attendance[iso], 'done': ride is not None,
                    'past': d < today, 'today': d == today,
                    'can_confirm': d <= today and not ride}
            if ride:
                info['driver'] = ride['driver']
                info['passengers'] = [by_id[p] for p in ride['passengers'] if p in by_id]
                if iso >= since:
                    ledger.add(iso, ride['driver'], ride['passengers'])
                else:
                    # Telt niet mee voor de stand, maar wel voor 'wie reed het langst geleden'
                    # en 'wie reed de vorige rit'.
                    ledger.note_driver(ride['driver'], ride['passengers'])
                    if ride['driver'] in ledger.last:
                        ledger.last[ride['driver']] = iso
            else:
                # Gaat er maar één persoon, dan is er geen carpool: geen chauffeur, telt niet mee.
                info['solo'] = len(present) == 1
                info['driver'], info['why'] = ledger.pick(present, explain=True) if len(present) > 1 else (None, [])
                # Overgenomen via een ruil (zolang die collega nog gaat): die rijdt. De stand blijft
                # eerlijk, want wie overneemt heeft daarna een rit meer en is later minder vaak aan de beurt.
                taker, took_from = overrides.get(iso, (None, None))
                if info['driver'] is not None and taker in {u['id'] for u in present} and taker != info['driver']:
                    giver = took_from if took_from in by_id else info['driver']
                    info['driver'], info['taken_from'] = taker, giver
                    info['why'] = [f"{by_id[taker]['name']} neemt deze rit over van {by_id[giver]['name']}."]
                info['swap'] = swaps.get(iso) if swaps.get(iso) == info['driver'] else None
                info['passengers'] = [u for u in present if u['id'] != info['driver']] if info['driver'] else []
                if info['driver'] is not None and d >= today:
                    ledger.add(iso, info['driver'], [u['id'] for u in info['passengers']])
            days.append(info)
        d += timedelta(days=1)
    return days


def monthly_stand(users):
    """Hoe vaak iedereen per maand reed (alleen ritten die meetellen): nieuwste maand bovenaan."""
    since = count_from()
    ids = {u['id'] for u in users}
    months = defaultdict(lambda: {'drives': Counter(), 'rides': 0})
    for iso, ride in ride_history().items():
        if iso >= since and ride['driver'] in ids and any(p != ride['driver'] for p in ride['passengers']):
            m = months[iso[:7]]
            m['drives'][ride['driver']] += 1
            m['rides'] += 1
    top = max([n for m in months.values() for n in m['drives'].values()] or [1])
    this_year = date.today().year
    out = []
    for key in sorted(months, reverse=True):
        y, mo = int(key[:4]), int(key[5:])
        label = MONTHS[mo] + ('' if y == this_year else f' {y}')
        out.append({'key': key, 'label': label, 'rides': months[key]['rides'],
                    'drives': {u['id']: months[key]['drives'][u['id']] for u in users},
                    'pct': {u['id']: round(100 * months[key]['drives'][u['id']] / top) for u in users}})
    return out


def stats():
    ledger = Ledger(all_users())
    since = count_from()
    for iso, ride in sorted(ride_history().items()):
        if iso >= since:
            ledger.add(iso, ride['driver'], ride['passengers'])
    return ledger


# --- Besparing ---------------------------------------------------------------------
# Elke meerijder laat zijn eigen auto thuis: dat scheelt één rit heen en terug.
CO2_PER_LITER = 2.3   # kg CO2 per liter benzine (directe uitstoot)
DEFAULT_KM_PER_RIDE = 140
DEFAULT_KM_PER_LITER = 20
DEFAULT_FUEL_PRICE = 1.95   # euro per liter benzine (Euro 95), aan te passen bij Instellingen


def setting_number(key, default):
    row = db().execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    try:
        return float(row['value']) if row else default
    except ValueError:
        return default


def savings(ledger):
    """Bespaarde kilometers, liters benzine, euro's en kg CO2: per persoon (keren meegereden) en in totaal."""
    km = setting_number('km_per_ride', DEFAULT_KM_PER_RIDE)
    per_liter = setting_number('km_per_liter', DEFAULT_KM_PER_LITER)
    price = setting_number('fuel_price', DEFAULT_FUEL_PRICE)
    if km <= 0 or per_liter <= 0:
        return None

    def calc(rides):
        liters = rides * km / per_liter
        return {'rides': rides, 'km': rides * km, 'liters': liters, 'co2': liters * CO2_PER_LITER,
                'euros': liters * price}
    per_user = {u: calc(n) for u, n in ledger.rides_along.items()}
    return {'per_user': per_user, 'total': calc(sum(ledger.rides_along.values())),
            'km_per_ride': km, 'km_per_liter': per_liter, 'fuel_price': price}


# --- Reiskostenvergoeding ------------------------------------------------------------
# De regels van de werkgever (bedragen, drempels) staan alleen in de database en worden
# door de beheerder bij Instellingen ingevuld; ze staan bewust niet in de code. Zonder
# tarief staat dit onderdeel uit. Eigen afstand en kantoordagen ziet alleen de collega zelf.
TRAVEL_FIELDS = (   # sleutel, omschrijving, minimum, maximum
    ('travel_rate', 'Vergoeding per kilometer (€)', 0.01, 5),
    ('travel_min_km', 'Vanaf een enkele reis van (km)', 0, 500),
    ('travel_day_max', 'Maximaal per dag (€)', 0, 500),
    ('travel_month_max', 'Maximaal per maand bij 5 dagen (€)', 0, 10000),
    ('travel_max_days', 'Maximaal aantal reisdagen per jaar', 0, 366),
    ('travel_home_km', 'Aftrek per extra kantoordag (km)', 0, 500),
)


def travel_rules():
    """De ingestelde regeling als dict, of None als er geen tarief is ingesteld (onderdeel uit)."""
    rules = {key: setting_number(key, 0) for key, *_ in TRAVEL_FIELDS}
    return rules if rules['travel_rate'] > 0 else None


def travel_profile(user_id):
    """Eigen enkele reisafstand en vaste kantoordagen, of None."""
    row = db().execute('SELECT km_one_way, office_days FROM travel_profile WHERE user_id=?', (user_id,)).fetchone()
    if not row:
        return None
    return {'km': row['km_one_way'],
            'days': sorted(int(x) for x in row['office_days'].split(',') if x != '')}


def fixed_allowance(rules, km, days_per_week):
    """Vaste vergoeding per maand (indicatie): per dag 2 × km × tarief, begrensd per dag en per
    maand, en naar rato van het aantal kantoordagen per week (5 = volledig)."""
    if km < rules['travel_min_km'] or days_per_week <= 0:
        return {'per_day': 0, 'per_month': 0, 'below_min': km < rules['travel_min_km']}
    per_day = 2 * km * rules['travel_rate']
    if rules['travel_day_max']:
        per_day = min(per_day, rules['travel_day_max'])
    if rules['travel_day_max'] and rules['travel_month_max']:
        days_per_month = rules['travel_month_max'] / rules['travel_day_max']   # zo is het maximum opgebouwd
    else:
        days_per_month = (rules['travel_max_days'] or 52 * 5) / 12
    full = per_day * days_per_month
    if rules['travel_month_max']:
        full = min(full, rules['travel_month_max'])
    share = min(days_per_week, 5) / 5
    return {'per_day': per_day, 'per_month': full * share, 'below_min': False}


def travel_month(user_id, year, month, rules, profile):
    """Wat de app weet van jouw reisdagen in een maand: rol per dag, brandstof, extra dagen."""
    first = date(year, month, 1)
    last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    end = min(last, date.today())
    rides = ride_history()
    fuel_per_ride = (setting_number('km_per_ride', DEFAULT_KM_PER_RIDE)
                     / max(setting_number('km_per_liter', DEFAULT_KM_PER_LITER), 1)
                     * setting_number('fuel_price', DEFAULT_FUEL_PRICE))
    going = {r['ride_date']: r['going'] for r in db().execute(
        'SELECT ride_date, going FROM attendance WHERE user_id=? AND ride_date BETWEEN ? AND ?',
        (user_id, first.isoformat(), end.isoformat()))}
    office = set(profile['days']) if profile else set()
    extra_km = max(0.0, 2 * profile['km'] - rules['travel_home_km']) if profile else 0.0
    days, home = [], []
    for iso in sorted(going):
        d = date.fromisoformat(iso)
        if not going[iso]:
            if d.weekday() in office:
                home.append(d)   # vaste kantoordag toch thuis: incidenteel
            continue
        ride = rides.get(iso)
        role = ('driver' if ride and ride['driver'] == user_id else
                'passenger' if ride and user_id in ride['passengers'] else 'own')
        extra = d.weekday() not in office
        days.append({'date': d, 'label': fmt(d), 'role': role, 'extra': extra,
                     'fuel': 0.0 if role == 'passenger' else fuel_per_ride})
    extras = [x for x in days if x['extra']]
    fuel = sum(x['fuel'] for x in days)
    return {'label': f'{MONTHS[month]} {year}', 'first': first, 'days': days, 'home': home,
            'fuel': fuel, 'fuel_alone': fuel_per_ride * len(days), 'fuel_per_ride': fuel_per_ride,
            'extras': extras, 'extra_km_per_day': extra_km, 'extra_km': extra_km * len(extras),
            'extra_euros': len(extras) * (min(extra_km * rules['travel_rate'], rules['travel_day_max'])
                                          if rules['travel_day_max'] else extra_km * rules['travel_rate']),
            'driver': sum(x['role'] == 'driver' for x in days),
            'passenger': sum(x['role'] == 'passenger' for x in days)}


def travel_days_in_year(user_id, year):
    """Reisdagen die de app kent (je ging die dag), voor het maximum per jaar."""
    return db().execute("SELECT COUNT(*) FROM attendance WHERE user_id=? AND going=1 AND ride_date BETWEEN ? AND ?",
                        (user_id, f'{year}-01-01', min(f'{year}-12-31', date.today().isoformat()))).fetchone()[0]


@app.route('/vergoeding', methods=['GET', 'POST'])
@login_required
def travel_page():
    rules = travel_rules()
    me = g.user['id']
    if request.method == 'POST':
        try:
            km = float(request.form.get('km', '').replace(',', '.'))
            chosen = sorted({int(x) for x in request.form.getlist('days')})
            if not 0 < km <= 500 or any(not 0 <= x <= 6 for x in chosen):
                raise ValueError
        except ValueError:
            flash('Vul je enkele reisafstand in (1 tot 500 km) en kies je vaste kantoordagen.', 'error')
            return redirect(url_for('travel_page'))
        db().execute('INSERT INTO travel_profile(user_id, km_one_way, office_days, updated_at) VALUES (?,?,?,?) '
                     'ON CONFLICT(user_id) DO UPDATE SET km_one_way=excluded.km_one_way, '
                     'office_days=excluded.office_days, updated_at=excluded.updated_at',
                     (me, km, ','.join(map(str, chosen)), datetime.now().isoformat(timespec='seconds')))
        db().commit()
        audit('travel_profile')          # zonder afstand: het auditlog is voor iedereen zichtbaar
        flash('Je gegevens voor de reiskostenvergoeding zijn opgeslagen.', 'success')
        return redirect(url_for('travel_page'))
    if not rules:
        return render_template('vergoeding.html', rules=None)
    today = date.today()
    try:
        year, month = map(int, request.args.get('maand', '').split('-'))
        date(year, month, 1)
    except ValueError:
        year, month = today.year, today.month
    if (year, month) > (today.year, today.month):
        year, month = today.year, today.month
    profile = travel_profile(me)
    fixed = fixed_allowance(rules, profile['km'], len([d for d in profile['days'] if d < 5])) if profile else None
    m = travel_month(me, year, month, rules, profile)
    prev = (m['first'] - timedelta(days=1)).strftime('%Y-%m')
    nxt = (m['first'] + timedelta(days=32)).strftime('%Y-%m') if (year, month) < (today.year, today.month) else None
    return render_template('vergoeding.html', rules=rules, profile=profile, fixed=fixed, m=m,
                           prev=prev, nxt=nxt, year_days=travel_days_in_year(me, year), year=year)


TREE_KG_PER_YEAR = 22   # kg CO2 die een volwassen boom per jaar opneemt (gangbare schatting)
COFFEE_EUR = 3.0        # een cappuccino
ROUND_EARTH_KM = 40075
PARIS_RETURN_KM = 1000  # Amsterdam - Parijs en terug
UTRECHT_RETURN_KM = 90  # Amsterdam - Utrecht en terug


def tangible(total):
    """Bespaarde CO2, kilometers en euro's in iets wat je je kunt voorstellen: [(emoji, tekst)]."""
    out = []
    trees = total['co2'] / TREE_KG_PER_YEAR
    if trees >= 1.5:
        out.append(('🌳', f'Zoveel CO₂ nemen {round(trees)} bomen in een jaar op'))
    elif total['co2'] > 0:
        months = max(1, round(12 * trees))
        out.append(('🌳', f"Zoveel CO₂ neemt een boom in {months} {'maand' if months == 1 else 'maanden'} op"))
    km = total['km']
    if km >= ROUND_EARTH_KM:
        out.append(('🌍', f'{format_number(km / ROUND_EARTH_KM, 1)} keer rond de aarde niet gereden'))
    elif km >= PARIS_RETURN_KM:
        out.append(('🗼', f'{round(km / PARIS_RETURN_KM)}× naar Parijs en terug niet gereden'))
    elif km > 0:
        out.append(('🚗', f'{max(1, round(km / UTRECHT_RETURN_KM))}× Amsterdam–Utrecht en terug niet gereden'))
    cups = int(total['euros'] // COFFEE_EUR)
    if cups >= 1:
        out.append(('☕', f"Goed voor {cups} {'cappuccino' if cups == 1 else 'cappuccino’s'}"))
    return out


# --- Mijlpalen ---------------------------------------------------------------------
MILESTONES = (   # (soort, drempels)
    ('ritten', (10, 25, 50, 75, 100, 150, 200, 250, 300, 400, 500, 750, 1000)),
    ('co2', (100, 250, 500, 750, 1000, 1500, 2000, 2500, 5000, 10000)),
    ('euro', (100, 250, 500, 750, 1000, 1500, 2000, 2500, 5000, 10000)),
    ('km', (1000, 2500, 5000, 7500, 10000, 15000, 20000, 25000, 30000, ROUND_EARTH_KM, 50000, 75000, 100000)),
)
MILESTONE_VISIBLE = timedelta(days=7)


def milestone_text(key):
    kind, n = key.split(':')
    n = int(n)
    if kind == 'ritten':
        return f'{n} ritten samen gereden'
    if kind == 'co2':
        return f'{format_number(n)} kg CO₂ bespaard'
    if kind == 'euro':
        return f'€ {format_number(n)} aan benzine bespaard'
    if n == ROUND_EARTH_KM:
        return 'Samen één keer rond de aarde niet gereden'
    return f'{format_number(n)} km niet gereden'


def best_milestones(keys):
    """Per soort alleen de hoogste: 'co2:250' verdringt 'co2:100'."""
    best = {}
    for key in keys:
        kind, n = key.split(':')
        if kind not in best or int(n) > int(best[kind].split(':')[1]):
            best[kind] = key
    order = [k for k, _ in MILESTONES]
    return sorted(best.values(), key=lambda k: order.index(k.split(':')[0]))


def check_milestones(now=None):
    """Leg nieuw bereikte mijlpalen vast. De allereerste keer stil (zonder pushmelding)."""
    now = now or datetime.now()
    ledger = stats()
    saved = savings(ledger)
    total = saved['total'] if saved else {'co2': 0, 'euros': 0, 'km': 0}
    values = {'ritten': sum(ledger.drives.values()), 'co2': total['co2'], 'euro': total['euros'], 'km': total['km']}
    have = {r['key'] for r in db().execute('SELECT key FROM milestones')}
    seeded = db().execute("SELECT 1 FROM settings WHERE key='milestones_seeded'").fetchone() is not None
    new = [f'{kind}:{n}' for kind, steps in MILESTONES for n in steps
           if values[kind] >= n and f'{kind}:{n}' not in have]
    for key in new:
        db().execute('INSERT OR IGNORE INTO milestones(key,reached_at,announced) VALUES (?,?,?)',
                     (key, now.isoformat(timespec='seconds'), 0 if seeded else 1))
    if not seeded:
        db().execute("INSERT OR IGNORE INTO settings(key,value) VALUES ('milestones_seeded','1')")
    db().commit()
    return new


def recent_milestones(now=None):
    """Mijlpalen van de afgelopen week voor de banner op de startpagina."""
    since = ((now or datetime.now()) - MILESTONE_VISIBLE).isoformat(timespec='seconds')
    keys = [r['key'] for r in db().execute('SELECT key FROM milestones WHERE reached_at>=?', (since,))]
    return [{'key': k, 'text': milestone_text(k)} for k in best_milestones(keys)]


# --- Weer ---------------------------------------------------------------------------
def weather_place():
    """(naam, lat, lon) van kantoor, of None als er geen plaats is ingesteld."""
    rows = {r['key']: r['value'] for r in db().execute(
        "SELECT key, value FROM settings WHERE key IN ('weather_place','weather_lat','weather_lon')")}
    try:
        return rows['weather_place'], float(rows['weather_lat']), float(rows['weather_lon'])
    except (KeyError, ValueError):
        return None


def weather_for(d, wait=False):
    """Weer rond vertrek op dag d (alleen de komende twee weken), of None."""
    place = weather_place()
    today = date.today()
    if not place or not today <= d <= today + timedelta(days=15):
        return None
    w = weer.forecast(place[1], place[2], d, wait=wait)
    return dict(w, place=place[0]) if w else None


def weather_short(w):
    """'🌧️ 6° · regen · ☔ 70%': kort, voor de kaart en de melding."""
    text = f"{w['emoji']} {w['temp']}° · {w['text']}"
    if w.get('rain') is not None and w['rain'] >= 30:
        text += f" · ☔ {w['rain']}%"
    return text


# --- Jaaroverzicht -------------------------------------------------------------------
def review_year(today=None):
    """In januari kijk je terug op vorig jaar, de rest van het jaar op dit jaar."""
    today = today or date.today()
    return today.year - 1 if today.month == 1 else today.year


def names_of(ids, names):
    ids = [names[i] for i in ids]
    return ids[0] if len(ids) == 1 else ', '.join(ids[:-1]) + ' en ' + ids[-1]


def year_review(year, me_id):
    """Alles voor het jaaroverzicht van één jaar, of None als er dat jaar niet samen is gereden."""
    users = all_users()
    names = {u['id']: u['name'] for u in users}
    km = setting_number('km_per_ride', DEFAULT_KM_PER_RIDE)
    per_liter = setting_number('km_per_liter', DEFAULT_KM_PER_LITER) or 1
    price = setting_number('fuel_price', DEFAULT_FUEL_PRICE)
    together = []   # (datum, chauffeur, [meerijders])
    for iso, r in sorted(ride_history().items()):
        passengers = [p for p in r['passengers'] if p != r['driver'] and p in names]
        if iso.startswith(f'{year}-') and passengers and r['driver'] in names:
            together.append((date.fromisoformat(iso), r['driver'], passengers))
    if not together:
        return None

    def money(trips):
        liters = trips * km / per_liter
        return {'km': trips * km, 'liters': liters, 'co2': liters * CO2_PER_LITER, 'euros': liters * price}

    drives = Counter(drv for _, drv, _ in together)
    along = Counter(p for _, _, ps in together for p in ps)
    total = dict(money(sum(along.values())), rides=len(together))
    people = sorted(({'id': u, 'name': n, 'drives': drives[u], 'along': along[u],
                      'went': drives[u] + along[u], **money(along[u])} for u, n in names.items()
                     if drives[u] + along[u]), key=lambda p: (-p['went'], p['name']))

    def winners(counter):
        top = max(counter.values())
        return {'names': names_of(sorted(u for u, n in counter.items() if n == top), names), 'count': top}
    pairs = Counter()
    for _, drv, ps in together:
        car = sorted({drv, *ps})
        pairs.update((a, b) for i, a in enumerate(car) for b in car[i + 1:])
    duo = pairs.most_common(1)[0]
    months = Counter(d.month for d, _, _ in together)
    busiest = max(months.items(), key=lambda m: (m[1], -m[0]))
    weeks = sorted({monday(d) for d, _, _ in together})
    streak = best = 1
    for a, b in zip(weeks, weeks[1:]):
        streak = streak + 1 if (b - a).days == 7 else 1
        best = max(best, streak)
    went = Counter({p['id']: p['went'] for p in people})

    me = next((p for p in people if p['id'] == me_id), None)
    if me:
        mine = Counter({(b if a == me_id else a): n for (a, b), n in pairs.items() if me_id in (a, b)})
        if mine:
            buddy, n = max(mine.items(), key=lambda m: (m[1], -m[0]))
            me = dict(me, buddy=names[buddy], buddy_count=n)
    return {'year': year, 'total': total, 'people': people, 'me': me, 'tangible': tangible(total),
            'driver': winners(drives), 'rider': winners(along) if along else None, 'loyal': winners(went),
            'duo': {'names': f'{names[duo[0][0]]} & {names[duo[0][1]]}', 'count': duo[1]},
            'month': {'name': MONTHS[busiest[0]], 'count': busiest[1]}, 'streak': best,
            'first': together[0][0], 'km_per_ride': km}


def clean_name(raw):
    return ' '.join(raw.split())  # spaties aan begin/eind en dubbele spaties weg


def find_user(name):
    return db().execute('SELECT * FROM users WHERE name=? COLLATE NOCASE', (clean_name(name),)).fetchone()


# --- Auditlog ---------------------------------------------------------------------
AUDIT_KEEP_DAYS = 365
AUDIT_ACTIONS = {   # actie: (categorie, omschrijving)
    'login': ('Inloggen', 'Ingelogd'),
    'login_failed': ('Inloggen', 'Inloggen mislukt'),
    'login_blocked': ('Inloggen', 'Geblokkeerd na te veel pogingen'),
    'logout': ('Inloggen', 'Uitgelogd'),
    'setup': ('Account', 'Beheerder aangemaakt'),
    'password_change': ('Account', 'Eigen wachtwoord gewijzigd'),
    'calendar_renew': ('Account', 'Nieuwe agendalink gemaakt'),
    'server_reset': ('Account', 'Wachtwoord gereset via de server'),
    'attendance': ('Aanwezigheid', 'Aanwezigheid doorgegeven'),
    'attendance_other': ('Aanwezigheid', 'Aanwezigheid van collega aangepast'),
    'ride_confirm': ('Ritten', 'Rit afgerond'),
    'ride_undo': ('Ritten', 'Rit ongedaan gemaakt'),
    'no_ride': ('Ritten', 'Niet gereden'),
    'extra_day_add': ('Ritten', 'Extra dag toegevoegd'),
    'extra_day_remove': ('Ritten', 'Extra dag verwijderd'),
    'swap_ask': ('Ritten', 'Ruil gevraagd'),
    'swap_cancel': ('Ritten', 'Ruilverzoek ingetrokken'),
    'swap_take': ('Ritten', 'Rit overgenomen'),
    'vacation': ('Aanwezigheid', 'Afwezig voor een periode'),
    'settings_days': ('Instellingen', 'Carpooldagen gewijzigd'),
    'settings_count_from': ('Instellingen', 'Startdatum telling gewijzigd'),
    'settings_savings': ('Instellingen', 'Afstand, verbruik en benzineprijs gewijzigd'),
    'settings_holidays': ('Instellingen', 'Feestdagen aangepast'),
    'settings_weather': ('Instellingen', 'Plaats voor het weer gewijzigd'),
    'settings_travel': ('Instellingen', 'Reiskostenvergoeding ingesteld'),
    'travel_profile': ('Account', 'Gegevens voor de reiskostenvergoeding aangepast'),
    'user_add': ('Instellingen', 'Collega toegevoegd'),
    'password_reset': ('Instellingen', 'Wachtwoord van collega gereset'),
    'feedback_sent': ('Feedback', 'Feedback verstuurd'),
    'feedback_done': ('Feedback', 'Feedback afgehandeld'),
    'feedback_open': ('Feedback', 'Feedback heropend'),
    'push_on': ('Account', 'Meldingen aangezet'),
    'push_off': ('Account', 'Meldingen uitgezet'),
}
AUDIT_CATEGORIES = sorted({c for c, _ in AUDIT_ACTIONS.values()})


def client_device():
    ua = request.headers.get('User-Agent', '').lower()
    for key, label in (('iphone', 'iPhone'), ('ipad', 'iPad'), ('android', 'Android'), ('windows', 'Windows'),
                       ('mac os', 'Mac'), ('cros', 'Chromebook'), ('linux', 'Linux')):
        if key in ua:
            return label
    return 'onbekend'


def audit(action, detail='', user=None):
    """Leg een actie vast in het auditlog (en ruim regels ouder dan een jaar op)."""
    if user is None and has_request_context():
        user = g.get('user')
    if has_request_context():
        # Achter Cloudflare staat het echte IP-adres in CF-Connecting-IP; anders het adres van de verbinding.
        ip = request.headers.get('CF-Connecting-IP') or request.remote_addr or ''
        device = client_device()
    else:
        ip, device = '', 'server'
    now = datetime.now()
    db().execute('INSERT INTO audit_log(at,user_id,actor,action,detail,ip,device) VALUES (?,?,?,?,?,?,?)',
                 (now.isoformat(timespec='seconds'), user['id'] if user else None, user['name'] if user else '',
                  action, detail[:500], ip[:64], device))
    db().execute('DELETE FROM audit_log WHERE at<?',
                 ((now - timedelta(days=AUDIT_KEEP_DAYS)).isoformat(timespec='seconds'),))
    db().commit()
    push_wakeup(user['id'] if user else None)   # planning kan veranderd zijn: meldingen nalopen


ERRORS = {400: 'Dat ging niet goed', 403: 'Dit mag je niet doen', 404: 'Pagina niet gevonden',
          413: 'Dat formulier was te groot', 500: 'Er ging iets mis'}


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(413)
@app.errorhandler(500)
def error_page(e):
    code = getattr(e, 'code', 500)
    detail = getattr(e, 'description', '') if code in (400, 403) else ''
    if detail and detail.startswith(('The browser', 'You don')):  # standaard Engelse teksten
        detail = ''
    return render_template('error.html', title=ERRORS.get(code, 'Er ging iets mis'), detail=detail), code


@app.route('/favicon.ico')
def favicon():
    return send_from_directory(app.static_folder, 'favicon.ico', mimetype='image/vnd.microsoft.icon',
                               max_age=7 * 24 * 3600)


@app.route('/setup', methods=['GET', 'POST'])
def setup():
    if db().execute('SELECT COUNT(*) FROM users').fetchone()[0]:
        return redirect(url_for('login'))
    if request.method == 'POST':
        name = clean_name(request.form.get('name', ''))
        pw = request.form.get('password', '')
        if not 2 <= len(name) <= 60 or len(pw) < 12:
            flash('Gebruik een naam van 2 tot 60 tekens en een wachtwoord van minimaal 12 tekens.', 'error')
        else:
            db().execute('INSERT INTO users(name, password_hash, is_admin) VALUES (?, ?, 1)',
                         (name, generate_password_hash(pw)))
            db().commit()
            audit('setup', name, user=find_user(name))
            flash('Beheerder aangemaakt. Log nu in.', 'success')
            return redirect(url_for('login'))
    return render_template('setup.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if not db().execute('SELECT COUNT(*) FROM users').fetchone()[0]:
        return redirect(url_for('setup'))
    if g.user:
        return redirect(url_for('index'))
    if request.method == 'POST':
        pw = request.form.get('password', '')
        name = clean_name(request.form.get('name', ''))
        ip = request.remote_addr or '?'
        if login_blocked(name, ip):
            audit('login_blocked', f'Naam: "{name[:60]}"')
            flash('Te veel mislukte pogingen. Wacht een kwartier en probeer het dan opnieuw.', 'error')
            return render_template('login.html'), 429
        user = find_user(name)  # hoofdletters en spaties maken niet uit
        ok = check_password_hash(user['password_hash'] if user else DUMMY_HASH, pw)
        if user and ok:
            clear_fails(name)
            start_session(user)
            audit('login', user=user)
            return redirect(url_for('index'))
        register_fail(name, ip)
        audit('login_failed', f'Naam: "{name[:60]}"' + ('' if user else ' (bestaat niet)'))
        flash('Naam of wachtwoord klopt niet.', 'error')
    return render_template('login.html')


@app.post('/logout')
def logout():
    if g.user:
        audit('logout')
    session.clear()
    return redirect(url_for('login'))


@app.route('/')
@login_required
def index():
    today = date.today()
    week_offset = request.args.get('week', '0')
    try:
        offset = max(-52, min(52, int(week_offset)))
    except ValueError:
        offset = 0
    start = monday(today) + timedelta(weeks=offset)
    end = start + timedelta(days=13)  # twee weken overzicht, zodat je een week vooruit ziet
    horizon = today + timedelta(weeks=4)
    plan = plan_for(max(end, horizon))
    changes = plan_changes(plan, today, horizon)
    changed = {c['day']['iso'] for c in changes}
    display = [dict(d, changed=d['iso'] in changed) for d in plan if start <= d['date'] <= end]
    # Vaste dagen die vervallen door een feestdag: als klein kaartje laten zien.
    shown = {d['iso'] for d in display}
    active, skip = enabled_days(), skip_holidays()
    for i in range((end - start).days + 1):
        d = start + timedelta(days=i)
        name = holiday_off(d, active, skip)
        if name and d.isoformat() not in shown:
            display.append({'date': d, 'iso': d.isoformat(), 'label': fmt(d), 'holiday_only': True,
                            'holiday': name, 'past': d < today})
    display.sort(key=lambda d: d['iso'])
    coming = [d for d in plan if d['date'] >= today and not d['done']]
    users = all_users()
    me = g.user['id']
    # Dagen waarop een collega jouw aanwezigheid heeft ingevuld en je dat nog niet zelf bevestigde.
    set_for_me = [d for d in coming if me in d['set_by']]
    # Nieuwe extra dagen van een ander waarop jij nog niet hebt gereageerd.
    extra_invites = [d for d in coming if d['extra'] and d['extra_by'] != me and me not in d['responses']]
    # Een collega zoekt een ruil op een dag waarop jij ook gaat.
    swap_asks = [d for d in coming if d.get('swap') and d['swap'] != me and me in {u['id'] for u in d['present']}]
    ledger = stats()
    saved = savings(ledger)
    next_ride = coming[0] if coming else None
    travel_on = travel_rules() is not None
    return render_template('index.html', days=display, users=users, extra_invites=extra_invites,
                           swap_asks=swap_asks, monthly=monthly_stand(users), travel_on=travel_on,
                           set_for_me=set_for_me,
                           upcoming_extra=[d for d in coming if d['extra']],
                           max_extra=(today + timedelta(days=365)).isoformat(),
                           names={u['id']: u['name'] for u in users}, ledger=ledger,
                           saved=saved, tangible=tangible(saved['total']) if saved else [],
                           weather=weather_for(next_ride['date']) if next_ride else None,
                           milestones=recent_milestones(), review_year=review_year(today),
                           since=date.fromisoformat(count_from()) if count_from() else None,
                           offset=offset, week_start=start, week_end=end,
                           active=enabled_days(), today=today, short=short,
                           changes=changes, forgotten=forgotten_rides(plan, today),
                           next_ride=next_ride, coming=coming[1:5], week_of=lambda d: (monday(d) - monday(today)).days // 7)


CHANGE_VISIBLE = timedelta(hours=24)


def plan_changes(plan, today, horizon):
    """Welke geplande chauffeurs wijken af van wat deze gebruiker als laatste 'normale' stand zag?

    Per dag bewaren we de chauffeur die de gebruiker kende (driver_id). Wijkt de planning
    daarvan af, dan tonen we 'Gewijzigd' tot maximaal 24 uur na de eerste keer tonen; daarna
    wordt de nieuwe chauffeur de normale stand. Gaat het terug naar de oude chauffeur, dan
    verdwijnt de melding meteen.
    """
    uid = g.user['id']
    now = datetime.now()
    seen = {r['ride_date']: r for r in db().execute(
        'SELECT ride_date, driver_id, shown_at FROM seen_plan WHERE user_id=?', (uid,))}
    changes = []
    for d in plan:
        if d['done'] or not today <= d['date'] <= horizon:
            continue
        row = seen.get(d['iso'])
        known, shown_at = (row['driver_id'], row['shown_at']) if row else (None, None)
        if row is None or known is None or known == d['driver']:
            # Nieuw, eerder nog niemand gepland, of (weer) gelijk aan de bekende stand.
            new_known, new_shown = d['driver'], None
        elif shown_at and now - datetime.fromisoformat(shown_at) > CHANGE_VISIBLE:
            new_known, new_shown = d['driver'], None      # lang genoeg getoond: nieuwe stand
        else:
            changes.append({'day': d, 'was': known, 'now': d['driver']})
            new_known, new_shown = known, shown_at or now.isoformat(timespec='seconds')
        db().execute('INSERT INTO seen_plan(user_id,ride_date,driver_id,shown_at) VALUES (?,?,?,?) '
                     'ON CONFLICT(user_id,ride_date) DO UPDATE SET driver_id=excluded.driver_id, '
                     'shown_at=excluded.shown_at', (uid, d['iso'], new_known, new_shown))
    db().execute('DELETE FROM seen_plan WHERE user_id=? AND ride_date<?', (uid, today.isoformat()))
    db().commit()
    return changes


def forgotten_rides(plan, today):
    """Voorbije carpooldagen (minstens twee mensen) waarvan nog niet is ingevuld wie reed."""
    since = count_from()
    oldest = today - timedelta(days=90)
    return [d for d in plan if d['past'] and not d['done'] and len(d['present']) > 1
            and d['iso'] >= since and d['date'] >= oldest]


def parse_day(raw):
    try:
        return date.fromisoformat(raw)
    except (ValueError, TypeError):
        abort(400)


def valid_day(raw):
    d = parse_day(raw)
    if not is_carpool_day(d):
        abort(400, 'Dit is geen ingestelde carpooldag.')
    if not date.today() - timedelta(days=90) <= d <= date.today() + timedelta(days=365):
        abort(400, 'Datum buiten het toegestane bereik.')
    return d


@app.post('/attendance/<ride_date>')
@login_required
def set_attendance(ride_date):
    d = valid_day(ride_date)
    if d < date.today():
        abort(400, 'Je kunt je aanwezigheid uit het verleden niet wijzigen.')
    if db().execute('SELECT 1 FROM rides WHERE ride_date=?', (ride_date,)).fetchone():
        abort(400, 'De rit is al bevestigd.')
    going = request.form.get('going')
    if going not in ('0', '1'):
        abort(400)
    # Standaard voor jezelf; met 'user' voor een collega die het vergeten is.
    names = {u['id']: u['name'] for u in all_users()}
    try:
        who = int(request.form.get('user') or g.user['id'])
    except ValueError:
        abort(400)
    if who not in names:
        abort(400)
    db().execute('INSERT INTO attendance(user_id,ride_date,going) VALUES (?,?,?) '
                 'ON CONFLICT(user_id,ride_date) DO UPDATE SET going=excluded.going',
                 (who, ride_date, int(going)))
    status = 'gaat' if going == '1' else 'gaat niet'
    if who == g.user['id']:
        # Zelf gekozen: niet langer 'ingevuld door een collega'.
        db().execute('DELETE FROM attendance_set_by WHERE ride_date=? AND user_id=?', (ride_date, who))
        db().commit()
        audit('attendance', f'{fmt(d)}: {status}')
        flash('Je aanwezigheid is bijgewerkt.', 'success')
    else:
        db().execute('INSERT OR REPLACE INTO attendance_set_by(ride_date,user_id,set_by,set_at) VALUES (?,?,?,?)',
                     (ride_date, who, g.user['id'], datetime.now().isoformat(timespec='seconds')))
        db().commit()
        audit('attendance_other', f'{fmt(d)}: {names[who]} {status}')
        flash(f"{names[who]} staat nu op \"{status}\" voor {fmt(d).lower()}. {names[who]} krijgt een melding.", 'success')
    return back_to(ride_date)


def back_to(ride_date):
    if request.form.get('from') == 'top':   # knop bovenaan de pagina: blijf bovenaan
        return redirect(url_for('index'))
    return redirect(url_for('index', week=request.form.get('week', 0)) + f'#day-{ride_date}')


@app.post('/confirm/<ride_date>')
@login_required
def confirm(ride_date):
    d = valid_day(ride_date)
    if d > date.today():
        abort(400, 'Een toekomstige rit kun je nog niet afronden.')
    if db().execute('SELECT 1 FROM rides WHERE ride_date=?', (ride_date,)).fetchone():
        flash('Deze rit is al afgerond.', 'error')
        return back_to(ride_date)
    ids = {u['id'] for u in all_users()}
    try:
        driver = int(request.form.get('driver', ''))
        passengers = {int(p) for p in request.form.getlist('passengers')}
    except ValueError:
        abort(400)
    if driver not in ids or not passengers <= ids:
        abort(400)
    passengers.discard(driver)
    try:
        db().execute('INSERT INTO rides(ride_date,driver_id,confirmed_at) VALUES (?,?,?)',
                     (ride_date, driver, datetime.now().isoformat(timespec='seconds')))
    except sqlite3.IntegrityError:
        # Iemand anders was op hetzelfde moment net iets eerder.
        db().rollback()
        flash('Deze rit is net al door iemand anders afgerond.', 'error')
        return back_to(ride_date)
    db().executemany('INSERT INTO ride_passengers(ride_date,user_id) VALUES (?,?)',
                     [(ride_date, p) for p in sorted(passengers)])
    # Houd de aanwezigheid in lijn met wat er echt gebeurde.
    for uid in ids:
        db().execute('INSERT INTO attendance(user_id,ride_date,going) VALUES (?,?,?) '
                     'ON CONFLICT(user_id,ride_date) DO UPDATE SET going=excluded.going',
                     (uid, ride_date, int(uid == driver or uid in passengers)))
    db().commit()
    names = {u['id']: u['name'] for u in all_users()}
    audit('ride_confirm', f"{fmt(d)}: {names[driver]} reed, mee: "
                          + (', '.join(names[p] for p in sorted(passengers)) or 'niemand'))
    check_milestones()
    flash('Rit opgeslagen! De planning voor de volgende dagen is bijgewerkt.', 'success')
    return back_to(ride_date)


@app.post('/no-ride/<ride_date>')
@login_required
def no_ride(ride_date):
    """Er is die dag niet gereden: iedereen op 'niet gegaan', dan verdwijnt de herinnering."""
    d = valid_day(ride_date)
    if d >= date.today():
        abort(400, 'Dit kan alleen voor een dag die al voorbij is.')
    for u in all_users():
        db().execute('INSERT INTO attendance(user_id,ride_date,going) VALUES (?,?,0) '
                     'ON CONFLICT(user_id,ride_date) DO UPDATE SET going=0', (u['id'], ride_date))
    db().commit()
    audit('no_ride', fmt(d))
    flash(f'Opgeslagen: op {fmt(d).lower()} is niet gereden.', 'success')
    return back_to(ride_date)


MAX_EXTRA_DAYS = 30   # hoeveel toekomstige extra dagen er tegelijk mogen zijn (tegen per ongeluk spammen)


@app.post('/extra-day')
@login_required
def add_extra_day():
    """Iedereen kan een losse extra carpooldag toevoegen; wie hem toevoegt gaat zelf mee.

    Collega's die je aanvinkt (`with`) staan meteen op 'gaat mee'; zij krijgen een melding
    en kunnen zelf nog Nee kiezen.
    """
    raw = request.form.get('day', '')
    names = {u['id']: u['name'] for u in all_users()}
    try:
        guests = {int(x) for x in request.form.getlist('with')}
    except ValueError:
        abort(400)
    if not guests <= names.keys():
        abort(400)
    guests.discard(g.user['id'])
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        flash('Kies een datum.', 'error')
        return redirect(url_for('index') + '#extra-day')
    today = date.today()
    if not today <= d <= today + timedelta(days=365):
        flash('Kies een datum vanaf vandaag en binnen een jaar.', 'error')
        return redirect(url_for('index') + '#extra-day')
    week = (monday(d) - monday(today)).days // 7
    if is_carpool_day(d):
        flash(f'{fmt(d)} is al een carpooldag.', 'success')
        return redirect(url_for('index', week=week) + f'#day-{d.isoformat()}')
    if db().execute('SELECT COUNT(*) FROM extra_days WHERE ride_date>=?', (today.isoformat(),)).fetchone()[0] >= MAX_EXTRA_DAYS:
        flash('Er staan al heel veel extra dagen gepland. Haal er eerst een paar weg.', 'error')
        return redirect(url_for('index') + '#extra-day')
    db().execute('INSERT OR IGNORE INTO extra_days(ride_date,created_by,created_at) VALUES (?,?,?)',
                 (d.isoformat(), g.user['id'], datetime.now().isoformat(timespec='seconds')))
    db().execute('INSERT INTO attendance(user_id,ride_date,going) VALUES (?,?,1) '
                 'ON CONFLICT(user_id,ride_date) DO UPDATE SET going=1', (g.user['id'], d.isoformat()))
    for uid in sorted(guests):
        db().execute('INSERT INTO attendance(user_id,ride_date,going) VALUES (?,?,1) '
                     'ON CONFLICT(user_id,ride_date) DO UPDATE SET going=1', (uid, d.isoformat()))
        db().execute('INSERT OR REPLACE INTO attendance_set_by(ride_date,user_id,set_by,set_at) VALUES (?,?,?,?)',
                     (d.isoformat(), uid, g.user['id'], datetime.now().isoformat(timespec='seconds')))
    db().commit()
    with_names = [names[u] for u in sorted(guests)]
    audit('extra_day_add', fmt(d) + (f", met {', '.join(with_names)}" if with_names else ''))
    if with_names:
        who = ' en '.join([', '.join(with_names[:-1]), with_names[-1]] if len(with_names) > 1 else with_names)
        flash(f'{fmt(d)} is toegevoegd: jij en {who} gaan mee. Zij krijgen een melding en kunnen nog Nee kiezen.', 'success')
    else:
        flash(f'{fmt(d)} is toegevoegd en jij gaat mee. Je collega\'s zien een melding.', 'success')
    return redirect(url_for('index', week=week) + f'#day-{d.isoformat()}')


@app.post('/extra-day/<ride_date>/remove')
@login_required
def remove_extra_day(ride_date):
    """Extra dag weghalen: kan zolang er nog niemand anders 'ja' heeft gezegd (beheerder altijd)."""
    d = parse_day(ride_date)
    if not db().execute('SELECT 1 FROM extra_days WHERE ride_date=?', (ride_date,)).fetchone():
        flash('Deze extra dag bestaat niet (meer).', 'error')
        return redirect(url_for('index'))
    if d < date.today() or db().execute('SELECT 1 FROM rides WHERE ride_date=?', (ride_date,)).fetchone():
        abort(400, 'Een extra dag die al voorbij of afgerond is, kun je niet meer verwijderen.')
    # Alleen collega's die zelf 'ja' zeiden houden de dag vast; door een ander aangemeld telt niet.
    others = db().execute('SELECT COUNT(*) FROM attendance a WHERE a.ride_date=? AND a.going=1 AND a.user_id!=? '
                          'AND NOT EXISTS (SELECT 1 FROM attendance_set_by x WHERE x.ride_date=a.ride_date '
                          'AND x.user_id=a.user_id)', (ride_date, g.user['id'])).fetchone()[0]
    if others and not g.user['is_admin']:
        flash('Er gaan al collega\'s mee, dus de dag blijft staan. Kun je zelf niet? Kies dan "Nee".', 'error')
        return back_to(ride_date)
    for table in ('extra_days', 'attendance_set_by', 'attendance', 'seen_plan'):
        db().execute(f'DELETE FROM {table} WHERE ride_date=?', (ride_date,))  # nosec B608 - vaste tabelnamen
    db().commit()
    audit('extra_day_remove', fmt(d))
    flash(f'{fmt(d)} is verwijderd.', 'success')
    return redirect(url_for('index', week=request.form.get('week', 0)))


MAX_VACATION_DAYS = 120


@app.post('/vakantie')
@login_required
def vacation():
    """In één keer afmelden voor alle carpooldagen in een periode (vakantie, cursus, ziek)."""
    today = date.today()
    try:
        start = date.fromisoformat(request.form.get('from', ''))
        end = date.fromisoformat(request.form.get('to', '') or request.form.get('from', ''))
    except ValueError:
        flash('Kies een begin- en einddatum.', 'error')
        return redirect(url_for('index') + '#vakantie')
    if start < today or end < start or end > today + timedelta(days=365) or (end - start).days >= MAX_VACATION_DAYS:
        flash(f'Kies een periode vanaf vandaag, binnen een jaar en korter dan {MAX_VACATION_DAYS} dagen.', 'error')
        return redirect(url_for('index') + '#vakantie')
    me = g.user['id']
    days = [d for d in plan_for(end) if start <= d['date'] <= end and not d['done']]
    for d in days:
        db().execute('INSERT INTO attendance(user_id,ride_date,going) VALUES (?,?,0) '
                     'ON CONFLICT(user_id,ride_date) DO UPDATE SET going=0', (me, d['iso']))
        db().execute('DELETE FROM attendance_set_by WHERE ride_date=? AND user_id=?', (d['iso'], me))
        db().execute('DELETE FROM swap_requests WHERE ride_date=? AND requested_by=?', (d['iso'], me))
        db().execute('DELETE FROM driver_overrides WHERE ride_date=? AND driver_id=?', (d['iso'], me))
    db().commit()
    period = fmt(start) if start == end else f'{fmt(start)} t/m {fmt(end).lower()}'
    audit('vacation', f"{period}: {len(days)} {'dag' if len(days) == 1 else 'dagen'}")
    if days:
        flash(f"Je bent afgemeld voor {len(days)} {'carpooldag' if len(days) == 1 else 'carpooldagen'} "
              f"({period.lower()}). Per dag kun je altijd nog Ja kiezen.", 'success')
    else:
        flash(f'Er vallen geen carpooldagen in {period.lower()}.', 'success')
    week = (monday(start) - monday(today)).days // 7
    return redirect(url_for('index', week=week))


def swap_day(ride_date):
    """De geplande dag voor een ruil: alleen vandaag of later en nog niet afgerond."""
    d = valid_day(ride_date)
    if d < date.today():
        abort(400, 'Een rit uit het verleden kun je niet meer ruilen.')
    day = next((x for x in plan_for(d) if x['iso'] == ride_date), None)
    if not day or day['done']:
        abort(400, 'Deze rit is al afgerond.')
    return d, day


@app.post('/ruil/<ride_date>/vragen')
@login_required
def swap_ask(ride_date):
    d, day = swap_day(ride_date)
    if day['driver'] != g.user['id']:
        abort(403, 'Alleen wie gepland staat als chauffeur kan een ruil vragen.')
    if not day['passengers']:
        abort(400, 'Er rijdt niemand mee, dus er valt niets te ruilen.')
    db().execute('INSERT OR REPLACE INTO swap_requests(ride_date,requested_by,created_at) VALUES (?,?,?)',
                 (ride_date, g.user['id'], datetime.now().isoformat(timespec='seconds')))
    db().commit()
    audit('swap_ask', fmt(d))
    flash(f'Je collega\'s zien dat je iemand zoekt die {fmt(d).lower()} rijdt (en krijgen een melding).', 'success')
    return back_to(ride_date)


@app.post('/ruil/<ride_date>/intrekken')
@login_required
def swap_cancel(ride_date):
    d = valid_day(ride_date)
    row = db().execute('SELECT requested_by FROM swap_requests WHERE ride_date=?', (ride_date,)).fetchone()
    if row and (row['requested_by'] == g.user['id'] or g.user['is_admin']):
        db().execute('DELETE FROM swap_requests WHERE ride_date=?', (ride_date,))
        db().commit()
        audit('swap_cancel', fmt(d))
        flash('Ruilverzoek ingetrokken.', 'success')
    return back_to(ride_date)


@app.post('/ruil/<ride_date>/overnemen')
@login_required
def swap_take(ride_date):
    d, day = swap_day(ride_date)
    me = g.user['id']
    if not day.get('swap') or day['swap'] == me:
        flash('Er is (niet meer) iemand die voor deze dag een ruil zoekt.', 'error')
        return back_to(ride_date)
    if me not in {u['id'] for u in day['present']}:
        abort(400, 'Zet jezelf eerst op "Ik ga" om deze rit over te nemen.')
    giver = day['swap']
    db().execute('INSERT OR REPLACE INTO driver_overrides(ride_date,driver_id,took_from,created_at) VALUES (?,?,?,?)',
                 (ride_date, me, giver, datetime.now().isoformat(timespec='seconds')))
    db().execute('DELETE FROM swap_requests WHERE ride_date=?', (ride_date,))
    db().commit()
    name = {u['id']: u['name'] for u in all_users()}.get(giver, 'je collega')
    audit('swap_take', f'{fmt(d)}: van {name}')
    flash(f'Jij rijdt nu op {fmt(d).lower()} in plaats van {name}. {name} krijgt een melding. '
          'Later ben je daardoor een keer minder vaak aan de beurt.', 'success')
    return back_to(ride_date)


@app.post('/undo/<ride_date>')
@login_required
def undo(ride_date):
    d = parse_day(ride_date)
    old = db().execute('SELECT u.name FROM rides r LEFT JOIN users u ON u.id=r.driver_id WHERE r.ride_date=?',
                       (ride_date,)).fetchone()
    db().execute('DELETE FROM ride_passengers WHERE ride_date=?', (ride_date,))
    removed = db().execute('DELETE FROM rides WHERE ride_date=?', (ride_date,)).rowcount
    db().commit()
    if removed:
        audit('ride_undo', f"{fmt(d)} (chauffeur was {old['name'] if old and old['name'] else '?'})")
        flash('De rit is ongedaan gemaakt. Je kunt hem opnieuw invullen.', 'success')
    else:
        flash('Deze rit was al ongedaan gemaakt.', 'error')
    return back_to(ride_date)


@app.route('/settings', methods=['GET', 'POST'])
@admin_required
def settings():
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'days':
            chosen = request.form.getlist('days')
            if not chosen or any(s not in [str(i) for i in range(7)] for s in chosen):
                flash('Kies minimaal één geldige dag.', 'error')
            else:
                db().execute("UPDATE settings SET value=? WHERE key='weekdays'",
                             (','.join(sorted(set(chosen))),))
                db().commit()
                audit('settings_days', ', '.join(WEEKDAYS[int(i)] for i in sorted(set(chosen))))
                flash('Carpooldagen aangepast.', 'success')
        elif action == 'count_from':
            raw = request.form.get('count_from', '').strip()
            try:
                if raw:
                    date.fromisoformat(raw)
            except ValueError:
                flash('Dat is geen geldige datum.', 'error')
                return redirect(url_for('settings'))
            db().execute("INSERT INTO settings(key,value) VALUES ('count_from',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (raw,))
            db().commit()
            audit('settings_count_from', fmt(date.fromisoformat(raw)) if raw else 'leeg: alle ritten tellen mee')
            flash('Startdatum voor de telling opgeslagen.' if raw else 'Alle ritten tellen weer mee.', 'success')
        elif action == 'savings':
            try:
                km = float(request.form.get('km_per_ride', '').replace(',', '.'))
                per_liter = float(request.form.get('km_per_liter', '').replace(',', '.'))
                raw_price = request.form.get('fuel_price', '').strip().replace(',', '.')
                price = float(raw_price) if raw_price else setting_number('fuel_price', DEFAULT_FUEL_PRICE)
                if not (0 < km <= 2000 and 1 <= per_liter <= 100 and 0 < price <= 10):
                    raise ValueError
            except ValueError:
                flash('Vul een afstand (1 tot 2000 km), een verbruik (1 op 1 tot 1 op 100) '
                      'en een benzineprijs (tot € 10 per liter) in.', 'error')
                return redirect(url_for('settings'))
            for key, value in (('km_per_ride', km), ('km_per_liter', per_liter), ('fuel_price', price)):
                db().execute("INSERT INTO settings(key,value) VALUES (?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, f'{value:g}'))
            db().commit()
            audit('settings_savings', f'{km:g} km per rit, 1 op {per_liter:g}, € {format_number(price, 2)} per liter')
            flash('Gegevens voor de besparing opgeslagen.', 'success')
        elif action == 'holidays':
            on = request.form.get('skip_holidays') == '1'
            db().execute("INSERT INTO settings(key,value) VALUES ('skip_holidays',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ('1' if on else '0',))
            db().commit()
            audit('settings_holidays', 'feestdagen overslaan' if on else 'feestdagen gewoon carpoolen')
            flash('Feestdagen worden overgeslagen.' if on else 'Op feestdagen wordt gewoon gecarpoold.', 'success')
        elif action == 'weather':
            place = ' '.join(request.form.get('place', '').split())[:80]
            if not place:
                db().execute("DELETE FROM settings WHERE key IN ('weather_place','weather_lat','weather_lon')")
                db().commit()
                audit('settings_weather', 'uit')
                flash('Het weer wordt niet meer getoond.', 'success')
                return redirect(url_for('settings'))
            try:
                found = weer.geocode(place)
            except Exception:  # noqa: BLE001 - weerdienst niet bereikbaar
                flash('De weerdienst is nu niet bereikbaar. Probeer het straks nog eens.', 'error')
                return redirect(url_for('settings'))
            if not found:
                flash(f'Plaats "{place}" niet gevonden. Probeer een grotere plaats in de buurt.', 'error')
                return redirect(url_for('settings'))
            label, lat, lon = found
            for key, value in (('weather_place', label), ('weather_lat', str(lat)), ('weather_lon', str(lon))):
                db().execute("INSERT INTO settings(key,value) VALUES (?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            db().commit()
            audit('settings_weather', label)
            flash(f'Het weer voor {label} staat nu bij de volgende rit.', 'success')
        elif action == 'travel':
            values = {}
            try:
                for key, _label, low, high in TRAVEL_FIELDS:
                    raw = request.form.get(key, '').strip().replace(',', '.')
                    if key == 'travel_rate' and not raw:
                        values = None          # leeg tarief: onderdeel uit
                        break
                    value = float(raw or 0)
                    if not low <= value <= high:
                        raise ValueError
                    values[key] = value
            except ValueError:
                flash('Controleer de bedragen en aantallen van de reiskostenvergoeding.', 'error')
                return redirect(url_for('settings'))
            if values is None:
                db().execute("DELETE FROM settings WHERE key LIKE 'travel_%'")
                audit('settings_travel', 'uit')
                flash('De reiskostenvergoeding staat uit.', 'success')
            else:
                for key, value in values.items():
                    db().execute("INSERT INTO settings(key,value) VALUES (?,?) "
                                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, f'{value:g}'))
                audit('settings_travel', 'aan')
                flash('De reiskostenvergoeding is opgeslagen.', 'success')
            db().commit()
        elif action == 'add_user':
            name = clean_name(request.form.get('name', ''))
            pw = request.form.get('password', '')
            if not 2 <= len(name) <= 60 or len(pw) < 12:
                flash('Naam 2 tot 60 tekens, tijdelijk wachtwoord minimaal 12 tekens.', 'error')
            elif find_user(name):
                flash('Deze naam bestaat al.', 'error')
            else:
                try:
                    db().execute('INSERT INTO users(name,password_hash,must_change_password) VALUES (?,?,1)',
                                 (name, generate_password_hash(pw)))
                    db().commit()
                    audit('user_add', name)
                    flash(f'Account voor {name} gemaakt. Deel de inloggegevens persoonlijk.', 'success')
                except sqlite3.IntegrityError:
                    flash('Deze naam bestaat al.', 'error')
        elif action in ('feedback_done', 'feedback_open'):
            changed = db().execute('UPDATE feedback SET done=? WHERE id=?',
                                   (int(action == 'feedback_done'), request.form.get('feedback_id', ''))).rowcount
            db().commit()
            if changed:
                audit(action, f"bericht #{request.form.get('feedback_id', '')}")
            return redirect(url_for('settings') + '#feedback')
        elif action == 'reset_password':
            user = db().execute('SELECT name FROM users WHERE id=?',
                                (request.form.get('user_id', ''),)).fetchone()
            pw = request.form.get('password', '')
            if not user or len(pw) < 12:
                flash('Kies een collega en een tijdelijk wachtwoord van minimaal 12 tekens.', 'error')
            else:
                db().execute('UPDATE users SET password_hash=?, must_change_password=1 WHERE id=?',
                             (generate_password_hash(pw), request.form['user_id']))
                db().commit()
                audit('password_reset', user['name'])
                flash(f'Tijdelijk wachtwoord voor {user["name"]} ingesteld.', 'success')
        return redirect(url_for('settings'))
    feedback = db().execute(
        'SELECT f.*, u.name FROM feedback f LEFT JOIN users u ON u.id=f.user_id '
        'ORDER BY f.done, f.id DESC LIMIT 50').fetchall()
    return render_template('settings.html', active=enabled_days(), users=all_users(),
                           count_from=count_from(), today=date.today(), feedback=feedback,
                           km_per_ride=f"{setting_number('km_per_ride', DEFAULT_KM_PER_RIDE):g}",
                           km_per_liter=f"{setting_number('km_per_liter', DEFAULT_KM_PER_LITER):g}",
                           fuel_price=f"{setting_number('fuel_price', DEFAULT_FUEL_PRICE):.2f}",
                           skip_holidays=skip_holidays(), weather_place=(weather_place() or ('',))[0],
                           next_holidays=upcoming_holidays(), travel_fields=TRAVEL_FIELDS,
                           travel={key: f'{setting_number(key, 0):g}' if travel_rules() else '' for key, *_ in TRAVEL_FIELDS},
                           fmt_dt=lambda v: datetime.fromisoformat(v).strftime('%d-%m-%Y %H:%M'))


def upcoming_holidays(today=None, count=4):
    """Eerstvolgende feestdagen op een vaste carpooldag (voor de uitleg bij Instellingen)."""
    today = today or date.today()
    active = enabled_days()
    days = sorted((d, n) for y in (today.year, today.year + 1) for d, n in feestdagen.holidays(y).items()
                  if d >= today and d.weekday() in active)
    return [{'label': fmt(d), 'name': n} for d, n in days[:count]]


@app.route('/jaaroverzicht')
@login_required
def year_page():
    default = review_year()
    try:
        year = int(request.args.get('jaar', default))
    except ValueError:
        year = default
    if not 2000 <= year <= 2100:
        year = default
    years = sorted({int(iso[:4]) for iso in ride_history()} | {default}, reverse=True)
    review = year_review(year, g.user['id'])
    share = ''
    if review:
        t = review['total']
        share = (f"🚗 Ons carpooljaar {year}: {t['rides']} ritten samen, {format_number(t['km'])} km, "
                 f"€ {format_number(t['euros'])} en {format_number(t['co2'])} kg CO₂ bespaard! 🌱")
    return render_template('jaaroverzicht.html', review=review, year=year, years=years, share=share,
                           short=short)


# --- Agenda-abonnement (iCalendar) -----------------------------------------------
CAL_PAST = timedelta(days=60)     # zoveel terug staat in de agenda
CAL_FUTURE = timedelta(weeks=8)   # en zoveel vooruit


def ical_escape(text):
    return (text.replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,')
            .replace('\n', '\\n'))


def ical_fold(line):
    """Regels langer dan 75 bytes vouwen, zoals de iCalendar-standaard (RFC 5545) vraagt."""
    out, cur = [], ''
    for ch in line:
        if len((cur + ch).encode('utf-8')) > (75 if not out else 74):
            out.append(cur)
            cur = ch
        else:
            cur += ch
    out.append(cur)
    return '\r\n '.join(out)


def calendar_token(user, renew=False):
    token = user['cal_token']
    if renew or not token:
        token = secrets.token_urlsafe(24)
        db().execute('UPDATE users SET cal_token=? WHERE id=?', (token, user['id']))
        db().commit()
    return token


def calendar_feed(user):
    today = date.today()
    names = {u['id']: u['name'] for u in all_users()}
    me = user['id']
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    host = request.host.split(':')[0]
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Meerijden//Carpool//NL', 'CALSCALE:GREGORIAN',
             'METHOD:PUBLISH', 'X-WR-CALNAME:Carpool', 'X-WR-TIMEZONE:Europe/Amsterdam',
             'REFRESH-INTERVAL;VALUE=DURATION:PT12H', 'X-PUBLISHED-TTL:PT12H']
    for d in plan_for(today + CAL_FUTURE):
        if d['date'] < today - CAL_PAST:
            continue
        passengers = [u['id'] for u in d['passengers']]
        if d['done']:
            if me != d['driver'] and me not in passengers:
                continue
            summary = '✓ Jij reed' if d['driver'] == me else f"✓ {names.get(d['driver'], '?')} reed (jij reed mee)"
            others = [names[p] for p in passengers if p != me and p in names]
        else:
            if d['responses'].get(me) != 1 or d.get('solo'):
                continue      # alleen dagen waarop je gaat en er echt gecarpoold wordt
            if d['driver'] == me:
                summary = '🚗 Jij rijdt'
            elif d['driver']:
                summary = f"🚗 {names[d['driver']]} rijdt (jij rijdt mee)"
            else:
                summary = '🚗 Carpool'
            others = [u['name'] for u in d['present'] if u['id'] != me]
        desc = []
        others = [o for o in others if o != names.get(d['driver'])]
        if others:
            desc.append(('Je neemt mee: ' if d['driver'] == me else 'Ook mee: ') + ', '.join(others))
        if not d['done']:
            desc.append('Gepland; dit kan nog veranderen als iemand zijn aanwezigheid aanpast.')
        desc.append(url_for('index', _external=True))
        end = d['date'] + timedelta(days=1)
        lines += ['BEGIN:VEVENT', f"UID:carpool-{d['iso']}-{me}@{host}", f'DTSTAMP:{stamp}',
                  f"DTSTART;VALUE=DATE:{d['date']:%Y%m%d}", f'DTEND;VALUE=DATE:{end:%Y%m%d}',
                  f'SUMMARY:{ical_escape(summary)}', f"DESCRIPTION:{ical_escape(chr(10).join(desc))}",
                  f"URL:{url_for('index', _external=True)}", 'TRANSP:TRANSPARENT',
                  'STATUS:CONFIRMED' if d['done'] else 'STATUS:TENTATIVE', 'END:VEVENT']
    lines.append('END:VCALENDAR')
    return '\r\n'.join(ical_fold(line) for line in lines) + '\r\n'


CAL_CLIENTS = (  # (stukje uit de User-Agent, naam) - de eerste die past wint
    ('google', 'Google Agenda'), ('outlook', 'Outlook'), ('microsoft', 'Outlook'), ('exchange', 'Outlook'),
    ('icsx', 'ICSx⁵'), ('dataaccessd', 'iPhone-agenda'), ('ios/', 'iPhone-agenda'),
    ('calendaragent', 'Mac-agenda'), ('macos', 'Mac-agenda'), ('thunderbird', 'Thunderbird'),
    ('mozilla', 'Browser'), ('curl', 'Test (curl)'))


def calendar_client():
    ua = request.headers.get('User-Agent', '').lower()
    return next((name for key, name in CAL_CLIENTS if key in ua), 'Andere agenda-app')


def ago(when, now=None):
    """'vandaag 08:14', 'gisteren 21:03' of 'za 7 nov 10:00'."""
    now = now or datetime.now()
    days = (now.date() - when.date()).days
    day = 'vandaag' if days == 0 else 'gisteren' if days == 1 else f'{WEEKDAYS[when.weekday()][:2].lower()} {short(when.date())}'
    return f'{day} {when:%H:%M}'


@app.route('/agenda/<token>.ics')
def calendar_ics(token):
    """Openbare (geheime) link voor agenda-apps; die kunnen niet inloggen."""
    if len(token) < 20:
        abort(404)
    user = db().execute('SELECT * FROM users WHERE cal_token=?', (token,)).fetchone()
    if not user:
        abort(404)
    g.user = user
    db().execute('INSERT INTO cal_fetches(user_id,client,last_at) VALUES (?,?,?) '
                 'ON CONFLICT(user_id,client) DO UPDATE SET last_at=excluded.last_at, count=count+1',
                 (user['id'], calendar_client(), datetime.now().isoformat(timespec='seconds')))
    db().commit()
    resp = app.response_class(calendar_feed(user), mimetype='text/calendar')
    resp.headers['Content-Disposition'] = 'inline; filename="carpool.ics"'
    return resp


@app.route('/agenda', methods=['GET', 'POST'])
@login_required
def calendar_page():
    renew = request.method == 'POST' and request.form.get('action') == 'renew'
    token = calendar_token(g.user, renew=renew)
    if renew:
        db().execute('DELETE FROM cal_fetches WHERE user_id=?', (g.user['id'],))   # telt opnieuw voor de nieuwe link
        db().commit()
        audit('calendar_renew')
        flash('Nieuwe agendalink gemaakt. De oude link werkt niet meer.', 'success')
        return redirect(url_for('calendar_page'))
    https_url = url_for('calendar_ics', token=token, _external=True)
    webcal_url = 'webcal://' + https_url.split('://', 1)[1]
    add_from_web = '/calendar/0/addfromweb?name=Carpool&url=' + quote(https_url, safe='')
    fetches = [{'client': r['client'], 'when': ago(datetime.fromisoformat(r['last_at'])), 'count': r['count']}
               for r in db().execute('SELECT * FROM cal_fetches WHERE user_id=? ORDER BY last_at DESC', (g.user['id'],))]
    return render_template('agenda.html', https_url=https_url, webcal_url=webcal_url, fetches=fetches,
                           google_url='https://calendar.google.com/calendar/r?cid=' + quote(https_url, safe=''),
                           outlook_url='https://outlook.live.com' + add_from_web,
                           outlook_work_url='https://outlook.office.com' + add_from_web)


FEEDBACK_MAX_LEN = 2000
FEEDBACK_PER_DAY = 10


@app.route('/feedback', methods=['GET', 'POST'])
@login_required
def feedback():
    if request.method == 'POST':
        message = request.form.get('message', '').strip()
        since = (datetime.now() - timedelta(days=1)).isoformat(timespec='seconds')
        recent = db().execute('SELECT COUNT(*) FROM feedback WHERE user_id=? AND created_at>?',
                              (g.user['id'], since)).fetchone()[0]
        if len(message) < 3:
            flash('Schrijf even wat je kwijt wilt.', 'error')
        elif len(message) > FEEDBACK_MAX_LEN:
            flash(f'Je bericht is te lang (maximaal {FEEDBACK_MAX_LEN} tekens).', 'error')
        elif recent >= FEEDBACK_PER_DAY:
            flash('Je hebt vandaag al veel feedback gestuurd. Probeer het morgen nog eens.', 'error')
        else:
            db().execute('INSERT INTO feedback(user_id, created_at, message) VALUES (?,?,?)',
                         (g.user['id'], datetime.now().isoformat(timespec='seconds'), message))
            db().commit()
            audit('feedback_sent', message[:80] + ('…' if len(message) > 80 else ''))
            flash('Bedankt voor je feedback! De beheerder krijgt hem te zien.', 'success')
            return redirect(url_for('index'))
        return render_template('feedback.html', message=message, max_len=FEEDBACK_MAX_LEN)
    return render_template('feedback.html', message='', max_len=FEEDBACK_MAX_LEN)


AUDIT_PAGE_SIZE = 100


@app.route('/audit')
@admin_required
def audit_page():
    where, args = [], []
    who = request.args.get('wie', '')
    cat = request.args.get('soort', '')
    if who == 'anoniem':
        where.append('user_id IS NULL')
    elif who.isdigit():
        where.append('user_id=?'); args.append(int(who))
    if cat in AUDIT_CATEGORIES:
        acts = [a for a, (c, _) in AUDIT_ACTIONS.items() if c == cat]
        where.append('action IN (%s)' % ','.join('?' * len(acts))); args += acts
    before = request.args.get('voor', '')
    if before.isdigit():
        where.append('id<?'); args.append(int(before))
    # Alleen vaste stukjes SQL; alle gebruikersinvoer gaat via ?-parameters.
    sql = 'SELECT * FROM audit_log' + (' WHERE ' + ' AND '.join(where) if where else '')  # nosec B608
    rows = db().execute(sql + ' ORDER BY id DESC LIMIT ?', args + [AUDIT_PAGE_SIZE + 1]).fetchall()
    more = len(rows) > AUDIT_PAGE_SIZE
    rows = rows[:AUDIT_PAGE_SIZE]
    return render_template('audit.html', rows=rows, more=more, who=who, cat=cat, users=all_users(),
                           categories=AUDIT_CATEGORIES, actions=AUDIT_ACTIONS, keep_days=AUDIT_KEEP_DAYS,
                           fmt_dt=lambda v: datetime.fromisoformat(v).strftime('%d-%m-%Y %H:%M'),
                           next_url=url_for('audit_page', wie=who or None, soort=cat or None,
                                            voor=rows[-1]['id']) if more else None)


@app.route('/password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        old = request.form.get('old', '')
        new = request.form.get('new', '')
        if not check_password_hash(g.user['password_hash'], old):
            flash('Huidige wachtwoord is onjuist.', 'error')
        elif len(new) < 12:
            flash('Nieuw wachtwoord moet minimaal 12 tekens lang zijn.', 'error')
        else:
            db().execute('UPDATE users SET password_hash=?, must_change_password=0 WHERE id=?',
                         (generate_password_hash(new), g.user['id']))
            db().commit()
            # Andere apparaten worden uitgelogd; dit apparaat blijft ingelogd.
            start_session(db().execute('SELECT * FROM users WHERE id=?', (g.user['id'],)).fetchone())
            audit('password_change')
            flash('Wachtwoord gewijzigd.', 'success')
            return redirect(url_for('index'))
    return render_template('password.html')


# --- Meldingen (Web Push) ------------------------------------------------------------
# Wanneer krijg je een melding?
#  - planning gewijzigd: jij moet nu rijden of hoeft niet meer (komende 8 dagen)
#  - een collega heeft jou aan- of afgemeld voor een dag
#  - een collega voegt een extra dag toe en jij hebt nog niet gereageerd
#  - de avond ervoor (vanaf 19:00): wie er morgen rijdt, of de vraag of je morgen gaat
#  - na de rit (vanaf 17:30): de vraag wie er gereden heeft, als dat nog niet is ingevuld
VAPID_KEY_FILE = Path(os.environ.get('VAPID_KEY_FILE', str(ROOT / 'vapid_private.pem')))
PUSH_CONTACT = os.environ.get('PUSH_CONTACT', 'https://github.com/ProAdmin007/carpool-webapp')
PUSH_HORIZON = timedelta(days=8)
PUSH_HOSTS = ('fcm.googleapis.com', '.googleapis.com', '.mozilla.com', '.push.apple.com', '.notify.windows.com')
_vapid = None
_vapid_lock = threading.Lock()
_push_event = threading.Event()
_push_actors = set()
_push_actors_lock = threading.Lock()


def vapid_key():
    global _vapid
    with _vapid_lock:
        if _vapid is None:
            VAPID_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
            _vapid = push.load_vapid_key(VAPID_KEY_FILE)
        return _vapid


def push_wakeup(actor_id=None):
    """Seintje aan de achtergrondtaak dat er iets is veranderd (wie het deed, krijgt daar zelf geen melding van)."""
    if actor_id:
        with _push_actors_lock:
            _push_actors.add(actor_id)
    _push_event.set()


def valid_push_endpoint(endpoint):
    from urllib.parse import urlsplit
    parts = urlsplit(endpoint or '')
    host = (parts.hostname or '').lower()
    return (parts.scheme == 'https' and len(endpoint) <= 1000
            and any(host == h.lstrip('.') or host.endswith(h if h.startswith('.') else '.' + h) for h in PUSH_HOSTS))


def deliver(user_id, message):
    """Stuur een melding naar alle apparaten van deze gebruiker; ruim verlopen abonnementen op."""
    subs = db().execute('SELECT * FROM push_subscriptions WHERE user_id=?', (user_id,)).fetchall()
    sent = 0
    for s in subs:
        try:
            status = push.send(dict(s), message, vapid_key(), PUSH_CONTACT)
        except Exception as e:  # noqa: BLE001 - één kapot abonnement mag de rest niet tegenhouden
            app.logger.warning('Melding versturen mislukt: %s', e)
            continue
        if status in (404, 410):
            db().execute('DELETE FROM push_subscriptions WHERE id=?', (s['id'],))
        elif 200 <= status < 300:
            sent += 1
        else:
            app.logger.warning('Push-server gaf status %s', status)
    db().commit()
    return sent


def day_short(d):
    return f'{WEEKDAYS[d.weekday()][:2]} {short(d)}'


def collect_notifications(now, actors=()):
    """Bepaal welke meldingen er nu verstuurd moeten worden: [(user_id, bericht), ...].

    Houdt in push_known/push_sent bij wat al gemeld is, zodat niemand dubbel een melding krijgt.
    """
    today = now.date()
    check_milestones(now)
    fresh = [r['key'] for r in db().execute('SELECT key FROM milestones WHERE announced=0 ORDER BY reached_at')]
    if fresh:
        db().execute('UPDATE milestones SET announced=1 WHERE announced=0')
        db().commit()
    subscribed = [r['user_id'] for r in db().execute('SELECT DISTINCT user_id FROM push_subscriptions')]
    if not subscribed:
        return []
    names = {u['id']: u['name'] for u in all_users()}
    plan = plan_for(today + PUSH_HORIZON)
    by_iso = {d['iso']: d for d in plan}
    sent_keys = {(r['user_id'], r['kind'], r['ride_date']) for r in db().execute('SELECT * FROM push_sent')}
    out = []
    if fresh:   # 0. Nieuwe mijlpaal: iedereen een feestelijke melding
        best = best_milestones(fresh)
        title = '🎉 Mijlpaal: ' + milestone_text(best[0]) if len(best) == 1 else '🎉 Nieuwe mijlpalen!'
        lines = [milestone_text(k) for k in best] if len(best) > 1 else []
        saved = savings(stats())
        lines += [t for _, t in tangible(saved['total'])[:1]] if saved else []
        out += [(uid, {'title': title, 'body': '\n'.join(lines) or 'Goed bezig samen!', 'url': '/', 'tag': 'mijlpaal'})
                for uid in subscribed]

    def mark(uid, kind, iso):
        db().execute('INSERT OR IGNORE INTO push_sent(user_id,kind,ride_date,sent_at) VALUES (?,?,?,?)',
                     (uid, kind, iso, now.isoformat(timespec='seconds')))
        sent_keys.add((uid, kind, iso))

    # 1. Planning gewijzigd voor jou
    known = {(r['user_id'], r['ride_date']): r['driver_id'] for r in db().execute('SELECT * FROM push_known')}
    upcoming = [d for d in plan if not d['done'] and today <= d['date'] <= today + PUSH_HORIZON]
    for uid in subscribed:
        lines = []
        for d in upcoming:
            key, new = (uid, d['iso']), d['driver']
            old = known.get(key, 'onbekend')
            if old != 'onbekend' and old != new and uid not in actors and uid in (old, new):
                if new == uid:
                    lines.append(f"{day_short(d['date'])}: jij rijdt nu" + (f' (eerst {names[old]})' if old in names else ''))
                elif new:
                    lines.append(f"{day_short(d['date'])}: jij hoeft niet te rijden, nu rijdt {names.get(new, '?')}")
                else:
                    lines.append(f"{day_short(d['date'])}: jij hoeft niet te rijden" + (' (geen carpool)' if d.get('solo') else ''))
            db().execute('INSERT INTO push_known(user_id,ride_date,driver_id) VALUES (?,?,?) '
                         'ON CONFLICT(user_id,ride_date) DO UPDATE SET driver_id=excluded.driver_id', (uid, d['iso'], new))
        if lines:
            out.append((uid, {'title': '🚗 Planning gewijzigd', 'body': '\n'.join(lines), 'url': '/', 'tag': 'planning'}))

    # 2. Een collega heeft jouw aanwezigheid ingevuld (vergeten, of aangevinkt bij een extra dag).
    #    Per keer dat het wordt aangepast één melding (set_at zit in de sleutel).
    for d in upcoming:
        for uid, (by_id, at) in d['set_by'].items():
            kind = f'door:{at}'
            if uid not in subscribed or (uid, kind, d['iso']) in sent_keys:
                continue
            by = names.get(by_id, 'Een collega')
            if d['responses'].get(uid) == 1:
                body = ('Jij staat gepland als chauffeur. ' if d['driver'] == uid else '') + 'Kun je niet? Tik om Nee te kiezen.'
                msg = {'title': f"＋ {by} heeft je aangemeld voor {d['label'].lower()}", 'body': body}
            else:
                msg = {'title': f"{by} heeft je afgemeld voor {d['label'].lower()}", 'body': 'Ga je toch? Tik om het aan te passen.'}
            out.append((uid, dict(msg, url=f"/#day-{d['iso']}", tag=f"door-{d['iso']}")))
            mark(uid, kind, d['iso'])

    # 3. Uitnodiging voor een extra dag waarop je nog niets hebt ingevuld
    for d in upcoming:
        if not d['extra']:
            continue
        for uid in subscribed:
            if (uid, 'uitnodiging', d['iso']) in sent_keys or d['extra_by'] == uid or uid in d['responses']:
                continue
            msg = {'title': f"＋ {names.get(d['extra_by'], 'Een collega')} wil ook op {d['label'].lower()} carpoolen",
                   'body': 'Ga je mee? Tik om het in te vullen.'}
            out.append((uid, dict(msg, url=f"/#day-{d['iso']}", tag=f"extra-{d['iso']}")))
            mark(uid, 'uitnodiging', d['iso'])

    # 3b. Een collega zoekt iemand die wil ruilen (iedereen die die dag ook gaat)
    swap_at = {r['ride_date']: r['created_at'] for r in db().execute('SELECT ride_date, created_at FROM swap_requests')}
    for d in upcoming:
        asker = d.get('swap')
        if not asker:
            continue
        kind = f"ruil:{swap_at.get(d['iso'], '')}"
        for u in d['present']:
            if u['id'] == asker or u['id'] not in subscribed or (u['id'], kind, d['iso']) in sent_keys:
                continue
            out.append((u['id'], {'title': f"🔁 {names.get(asker, 'Een collega')} zoekt iemand die {d['label'].lower()} rijdt",
                                  'body': 'Kun jij? Tik om de rit over te nemen.', 'url': f"/#day-{d['iso']}",
                                  'tag': f"ruil-{d['iso']}"}))
            mark(u['id'], kind, d['iso'])

    # 4. De avond ervoor: wie rijdt er morgen?
    tomorrow = by_iso.get((today + timedelta(days=1)).isoformat())
    if tomorrow and not tomorrow['done'] and dt_time(19, 0) <= now.time() < dt_time(23, 0):
        weather_tomorrow = None
        if any((uid, 'morgen', tomorrow['iso']) not in sent_keys for uid in subscribed):
            weather_tomorrow = weather_for(tomorrow['date'], wait=True)
        for uid in subscribed:
            if (uid, 'morgen', tomorrow['iso']) in sent_keys:
                continue
            going = tomorrow['responses'].get(uid)
            others = [u['name'] for u in tomorrow['present'] if u['id'] not in (uid, tomorrow['driver'])]
            if going == 1 and tomorrow['driver'] == uid:
                msg = {'title': '🚗 Morgen rijd jij', 'body': ('Mee: ' + ', '.join(others)) if others else 'Niemand rijdt mee.'}
            elif going == 1 and tomorrow['driver']:
                msg = {'title': f"🚗 Morgen rijdt {names.get(tomorrow['driver'], '?')}",
                       'body': 'Jij rijdt mee.' + (' Ook mee: ' + ', '.join(others) + '.' if others else '')}
            elif going is None:
                msg = {'title': 'Ga je morgen naar kantoor?', 'body': 'Vul het even in, dan weet iedereen wie er rijdt.'}
            else:
                continue        # gaat niet, of alleen: geen melding (kan later op de avond nog veranderen)
            if weather_tomorrow:
                msg['body'] += '\n' + weather_short(weather_tomorrow)
            out.append((uid, dict(msg, url=f"/#day-{tomorrow['iso']}", tag=f"morgen-{tomorrow['iso']}")))
            mark(uid, 'morgen', tomorrow['iso'])

    # 5. Na de rit: wie reed er vandaag?
    ride = by_iso.get(today.isoformat())
    if ride and not ride['done'] and len(ride['present']) > 1 and dt_time(17, 30) <= now.time() < dt_time(22, 0):
        for u in ride['present']:
            if u['id'] in subscribed and (u['id'], 'afronden', ride['iso']) not in sent_keys:
                out.append((u['id'], {'title': 'Wie reed er vandaag?', 'body': 'Tik om de rit af te ronden, dan klopt de planning.',
                                      'url': f"/#day-{ride['iso']}", 'tag': f"afronden-{ride['iso']}"}))
                mark(u['id'], 'afronden', ride['iso'])

    # 6. Waarschuwing bij slecht weer: de avond ervoor, of 's ochtends als het pas dan slechter wordt.
    #    Hooguit één keer per rit, alleen voor wie er gaat.
    if dt_time(19, 0) <= now.time() < dt_time(23, 0):
        warn_day, when = tomorrow, 'Morgen'
    elif dt_time(6, 0) <= now.time() < dt_time(7, 30):
        warn_day, when = by_iso.get(today.isoformat()), 'Vandaag'
    else:
        warn_day = None
    if warn_day and not warn_day['done'] and warn_day['driver'] and len(warn_day['present']) > 1:
        todo = [u for u in warn_day['present'] if u['id'] in subscribed and (u['id'], 'weer', warn_day['iso']) not in sent_keys]
        w = weather_for(warn_day['date'], wait=True) if todo else None
        if w and w['warning']:
            alert, driver = w['warning'], warn_day['driver']
            for u in todo:
                personal = ('Jij rijdt: vertrek op tijd en rijd voorzichtig.' if u['id'] == driver
                            else f"{names.get(driver, 'De chauffeur')} rijdt. Sta op tijd klaar.")
                out.append((u['id'], {'title': f"{alert['icon']} {when}: {alert['title'].lower()}",
                                      'body': f"{weather_short(w)} rond 8:00. {alert['tip']}\n{personal}",
                                      'url': f"/#day-{warn_day['iso']}", 'tag': f"weer-{warn_day['iso']}"}))
                mark(u['id'], 'weer', warn_day['iso'])

    db().execute('DELETE FROM push_known WHERE ride_date<?', (today.isoformat(),))
    db().execute('DELETE FROM push_sent WHERE ride_date<?', ((today - timedelta(days=30)).isoformat(),))
    db().commit()
    return out


def run_notifications(now=None):
    with _push_actors_lock:
        actors = set(_push_actors)
        _push_actors.clear()
    for uid, message in collect_notifications(now or datetime.now(), actors):
        deliver(uid, message)


def start_push_worker(interval=60):
    """Achtergrondtaak: elke minuut (en direct na een wijziging) kijken of er meldingen weg moeten."""
    def loop():
        while True:
            _push_event.wait(interval)
            _push_event.clear()
            time.sleep(2)      # even wachten zodat meerdere snelle wijzigingen samen één melding geven
            try:
                with app.app_context():
                    run_notifications()
            except Exception:  # noqa: BLE001 - de taak moet blijven draaien
                app.logger.exception('Meldingen nalopen mislukt')
    threading.Thread(target=loop, name='meldingen', daemon=True).start()


@app.route('/sw.js')
def service_worker():
    resp = send_from_directory(app.static_folder, 'sw.js', mimetype='text/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp


@app.route('/meldingen')
@login_required
def notifications_page():
    count = db().execute('SELECT COUNT(*) FROM push_subscriptions WHERE user_id=?', (g.user['id'],)).fetchone()[0]
    return render_template('meldingen.html', vapid_public=push.b64u(push.raw_public(vapid_key())), devices=count)


@app.post('/meldingen/aan')
@login_required
def notifications_on():
    try:
        sub = json.loads(request.form.get('subscription', ''))
        endpoint, keys = sub['endpoint'], sub['keys']
        p256dh, auth = keys['p256dh'], keys['auth']
        if not (isinstance(endpoint, str) and valid_push_endpoint(endpoint)):
            raise ValueError('onbekende push-dienst')
        if len(push.b64u_decode(p256dh)) != 65 or len(push.b64u_decode(auth)) < 16:
            raise ValueError('ongeldige sleutels')
    except (ValueError, KeyError, TypeError, AttributeError):
        return {'ok': False, 'error': 'Dit abonnement kan niet worden opgeslagen.'}, 400
    db().execute('INSERT INTO push_subscriptions(user_id,endpoint,p256dh,auth,device,created_at) VALUES (?,?,?,?,?,?) '
                 'ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id, p256dh=excluded.p256dh, auth=excluded.auth',
                 (g.user['id'], endpoint, p256dh, auth, client_device(), datetime.now().isoformat(timespec='seconds')))
    # Startpunt: de huidige planning is 'bekend', zodat je niet meteen een stapel meldingen krijgt.
    for d in plan_for(date.today() + PUSH_HORIZON):
        if not d['done'] and d['date'] >= date.today():
            db().execute('INSERT OR IGNORE INTO push_known(user_id,ride_date,driver_id) VALUES (?,?,?)',
                         (g.user['id'], d['iso'], d['driver']))
    db().commit()
    audit('push_on', client_device())
    return {'ok': True}


@app.post('/meldingen/uit')
@login_required
def notifications_off():
    db().execute('DELETE FROM push_subscriptions WHERE user_id=? AND endpoint=?',
                 (g.user['id'], request.form.get('endpoint', '')))
    db().commit()
    audit('push_off', client_device())
    return {'ok': True}


@app.post('/meldingen/test')
@login_required
def notifications_test():
    sent = deliver(g.user['id'], {'title': '🔔 Het werkt!', 'body': 'Je krijgt nu meldingen van Meerijden.', 'url': '/',
                                  'tag': 'test'})
    return {'ok': bool(sent), 'sent': sent}


if __name__ == '__main__':
    app.run(host=os.environ.get('HOST', '127.0.0.1'), port=int(os.environ.get('PORT', '5000')),
            debug=False)
