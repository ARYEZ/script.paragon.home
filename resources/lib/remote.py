# -*- coding: utf-8 -*-
"""
Paragon Home
Creator: Aryez
Year: 2026
Part of: Paragon TV Project

The web remote: one page and a JSON API, served on the LAN by the background
service, so a phone can run the scenes and sequences this box already knows.

Shaped after Kore and Yatse, pointed at the lights rather than at playback.
The verbs are the ones default.py already answers to -- scene, sequence, on,
off, toggle, brightness, colour, temperature, refresh, sync -- because a
second vocabulary for the same actions is a second thing to keep in step.

Three things are worth knowing before changing anything here.

**No handler ever touches the session.** A request arrives on one of the
server's own threads; all it does is put a job on a queue and wait. The
service loop takes the job off and performs it on the thread that owns
ParagonHome. That is the same discipline the player callbacks already follow
-- record what happened, let the loop do the talking -- and it is what stops
a phone tapping "All off" while the loop is halfway through a sequence step
from being two threads in the scene engine at once. It costs up to half a
second of queue latency, which is the tick interval, and buys a session that
is still single-threaded.

**The queue is drained inside sequence pauses too.** service.py's `_pause`
calls `_tick` every half second while a sequence waits, so a remote stays
answerable during an hour-long pause rather than going dark until it ends.

**Enabled is never accidentally open.** The server refuses to start without a
PIN rather than serving to anyone who can reach the port. See `Gate` for what
the PIN is worth and what backs it up.
"""

import collections
import json
import os
import socket
import threading
import time

import xbmc
import xbmcvfs

import addon_utils as utils
import netwatch
import scenes as scene_lib
import sequences as sequence_lib
import reracks as rerack_lib
import speeddial as dial_lib
import tv
from compat import (BaseHTTPRequestHandler, HTTPServer, Request,
                    ThreadingMixIn, same_secret, to_bytes, to_text, urlopen)
from devices import (CAP_BRIGHTNESS, CAP_COLOR, CAP_COLOR_TEMP, CAP_COMMANDS,
                     CAP_LOCK, CAP_PLAYBACK, CAP_POSITION, CAP_POWER, CAP_STATE,
                     CAP_UNLOCK, DRIVER_LABELS, describe_free)

# Where the API token is kept. Not in settings.xml: it is not something anyone
# types, and Kodi rewrites settings.xml on exit -- which is exactly the race
# the README warns about when copying a profile between boxes.
REMOTE_FILE = 'remote.json'

DEFAULT_PORT = 8778

PIN_LENGTH = 6
TOKEN_BYTES = 24

# How long a phone stays signed in. Long, because the failure mode of a short
# session is being asked for a PIN while standing in a dark room.
SESSION_SECONDS = 30 * 24 * 60 * 60

# What backs the PIN up. Six digits is a million guesses, which a script on the
# LAN would walk in minutes unopposed -- so wrong guesses cost time, doubling
# each round. Five is high enough that fat fingers on a phone keypad never
# reach it.
MAX_ATTEMPTS = 5
LOCKOUT_SECONDS = 60
LOCKOUT_CAP = 900

# A request body should be a few hundred bytes. Anything past this is either a
# mistake or someone seeing how much memory the service will hold for them.
MAX_BODY = 64 * 1024

# How many jobs may be waiting at once. The loop drains the whole queue every
# tick, so this only ever fills if the loop is deep in a sequence step -- and
# then a bounded queue is the point: it refuses new work rather than piling up
# a hundred "all off" jobs to run when the step finishes.
QUEUE_LIMIT = 32

# How long a handler waits for the loop to finish a job before answering
# without one. Generous: a cloud round trip to a Govee light can take a
# second, and a discovery sweep several.
RESULT_TIMEOUT = 20.0

# How stale the snapshot may be before the loop rebuilds it. It is only names
# and capabilities out of memory, but there is no reason to build it twice a
# second when nothing has changed.
SNAPSHOT_SECONDS = 2.0

# Set by the page's own fetch calls on every API request. A browser will not
# put a custom header on a cross-origin request without asking permission
# first, and nothing here ever grants it -- so a page on another origin cannot
# reach this API even from a phone that is signed in. That is the whole CSRF
# defence, and it is why it is required on login as well.
GUARD_HEADER = 'X-Paragon-Remote'
TOKEN_HEADER = 'X-Paragon-Token'
COOKIE_NAME = 'paragon_remote'

# Actions the remote accepts, and whether the phone waits for the answer.
# Sequences and discovery are not waited on: a sequence can hold an hour of
# pauses, and the phone wants to know it started, not sit there until it ends.
# 'unlock' routes to Hub.unlock, which refuses unless this box is allowed to
# open doors. Listing it here does not grant it -- the gate is one method deep
# and every caller in the add-on arrives at the same one.
IMMEDIATE = ('on', 'off', 'toggle', 'brightness', 'color', 'temp', 'scene',
             'command', 'position', 'states', 'cancel_sequence', 'lock',
             'unlock', 'pause', 'resume', 'volume', 'beacons',
             'skip_run', 'unskip_run', 'stop_all', 'let_go', 'power_note')
# A dial press can be anything a step can be, including a sequence with an hour
# of pauses in it, so it waits like one rather than being answered inline.
# A satellite copying from its master reads five files over SSH, each with its
# own timeout, so a master that is off can take longer than a handler is
# willing to wait. Discovery is the same shape.
BACKGROUND = ('sequence', 'refresh', 'sync', 'dial')

# The television half. Every one of these hands its work to Kodi and returns
# -- executeJSONRPC is the call Kodi's own web server makes from its own
# request threads, and executebuiltin queues onto the application thread by
# definition -- so they touch nothing of this session and run on the
# request's own thread rather than waiting for the loop's next turn.
#
# That is not a nicety. The loop turns once a second, and a direction key
# that answers a second later is a key that gets pressed twice; measured at
# 950ms on the queue against 2ms here.
TV_DIRECT = ('tv.press', 'tv.channel', 'tv.channelup', 'tv.channeldown',
             'tv.seek', 'tv.text')
# Starting the television builds a window and is pressed once; a maintenance
# job runs for minutes. Neither is worth taking off the loop.
TV_QUEUED = ('tv.launch', 'tv.task')
TV_ACTIONS = TV_DIRECT + TV_QUEUED

ACTIONS = IMMEDIATE + BACKGROUND + TV_ACTIONS

# Everything the page loads from disk, as a table of whole routes rather than
# a directory to look in. The path is never built from what the URL asked for:
# joining a caller's string onto a path is how "/font/../../tuya_keys.json"
# becomes a way to read the Tuya keys, and everything above resources/ is this
# user's credentials.
#
# The typeface is Saira Condensed under the SIL Open Font License (see
# resources/fonts/OFL.txt), shipped rather than fetched from a font host: this
# is a media player on a LAN, and a remote that needs the internet to look
# right is a remote that looks wrong when the internet is down.
STATIC_FILES = {
    '/font/paragon-medium.woff2': (
        ('resources', 'fonts', 'paragon-medium.woff2'), 'font/woff2'),
    '/font/paragon-bold.woff2': (
        ('resources', 'fonts', 'paragon-bold.woff2'), 'font/woff2'),
    # The add-on's own icon, which is also what a tablet puts on its home
    # screen when the page is added to it.
    '/icon.png': (('icon.png',), 'image/png'),
}

# A year. These only change when the add-on is updated.
STATIC_CACHE = 'public, max-age=31536000, immutable'

# What has to be true of a device before the page draws a row for it: there
# has to be something the row could offer. A blaster has no power, brightness
# or colour, but it does have the codes it has been taught, and those are as
# much a thing to press as an on switch is.
ACTIONABLE = frozenset([CAP_POWER, CAP_BRIGHTNESS, CAP_COLOR, CAP_COLOR_TEMP,
                        CAP_COMMANDS, CAP_POSITION, CAP_LOCK, CAP_PLAYBACK])

# The two actions that only read. Polled -- the Beacons tab asks every few
# seconds while it is open -- so they are not written to the log, where a
# line every three seconds would bury the one that says who ran a sequence.
READS = ('states', 'beacons')

# A satellite telling the master what it switched (ParagonHome.note_power).
# One per light switched on that box, so not logged either: the record it
# writes is the log of it.
QUIET = READS + ('power_note',)

# How long a satellite waits on its master to take a power note.
NOTE_TIMEOUT = 5

# The page reads every device when it is opened, so a lamp that was already
# on shows as on without anybody pressing anything. Opening it twice in a
# minute -- a phone put down and picked up, a tab flicked away and back --
# reuses the first read: a cloud light is a request to Govee or SwitchBot
# each time, and those are rationed. "Read the lights" always reads.
OPENED_FRESH = 60


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

def generate_pin(length=PIN_LENGTH):
    """A PIN nobody chose, so there is no default to forget to change.

    Drawn from os.urandom rather than `random`, and bytes at or above 250 are
    thrown away instead of folded in: 256 does not divide by 10, so taking
    every byte modulo 10 would make 0 to 5 slightly likelier than 6 to 9. It
    matters very little at six digits and costs one comparison to do properly.
    """
    digits = []
    while len(digits) < length:
        for byte in bytearray(os.urandom(length * 2)):
            if byte < 250:
                digits.append(str(byte % 10))
                if len(digits) == length:
                    break
    return ''.join(digits)


def generate_token(size=TOKEN_BYTES):
    """A long random token, hex encoded.

    Built a byte at a time because `str.encode('hex')` and `bytes.hex()` are
    each available on exactly one of the two Python versions this runs on.
    """
    return ''.join('%02x' % byte for byte in bytearray(os.urandom(size)))


def ensure_pin():
    """The configured PIN, inventing and saving one the first time."""
    pin = (utils.get_setting('remote_pin', '') or '').strip()
    if pin:
        return pin
    pin = generate_pin()
    utils.set_setting('remote_pin', pin)
    utils.log('Web remote: generated a new PIN')
    return pin


def ensure_token():
    """The API token, inventing and saving one the first time."""
    stored = utils.read_json(REMOTE_FILE, default={}) or {}
    token = stored.get('token')
    if token:
        return token
    token = generate_token()
    stored['token'] = token
    utils.write_json(REMOTE_FILE, stored)
    utils.log('Web remote: generated a new API token')
    return token


# ---------------------------------------------------------------------------
# Telling somebody where to point their phone
# ---------------------------------------------------------------------------

def local_address():
    """This box's address on the LAN, best effort, or an empty string.

    Kodi is asked first because it already knows, and it answers with the
    address of the interface actually carrying the network rather than
    whatever the hostname happens to resolve to. The fallback is for builds
    where it answers with the loopback address, which is true and useless.
    """
    try:
        address = to_text(xbmc.getIPAddress() or '')
    except Exception:
        address = ''
    if address and not address.startswith('127.'):
        return address
    try:
        found = socket.gethostbyname(socket.gethostname())
    except Exception:
        return ''
    return '' if found.startswith('127.') else found


def describe(port=None, pin=None, address=None):
    """What to tell somebody who wants to use the remote from a phone.

    Typing an address into a phone is the whole friction of this feature, so
    this is a dialog rather than a line in the log.
    """
    port = port or utils.get_int('remote_port', DEFAULT_PORT)
    if pin is None:
        pin = (utils.get_setting('remote_pin', '') or '').strip()
    if address is None:
        address = local_address()

    lines = []
    if not utils.get_bool('remote_enabled', False):
        lines.append('The web remote is switched off. Turn it on above, '
                     'then restart Kodi or wait a moment for the service '
                     'to pick it up.')
        lines.append('')

    if address:
        lines.append('http://%s:%d' % (address, port))
    else:
        lines.append('Port %d on this box, on whatever address it has.'
                     % port)
    lines.append('')
    lines.append('PIN: %s' % (pin or 'made when the remote first starts'))
    lines.append('')
    lines.append('Anything on your network that knows the PIN can control '
                 'the lights, so treat it as you would the wi-fi password. '
                 'The API token for scripts is in %s.' % REMOTE_FILE)
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Who gets in
# ---------------------------------------------------------------------------

class Gate(object):
    """The PIN, the token, and what happens to whoever keeps guessing.

    A six-digit PIN is only as good as what stands behind it, and what stands
    behind this one is the lockout: five wrong answers from an address and it
    stops answering that address for a minute, then two, then four, up to a
    quarter of an hour. Unopposed, a million guesses is a few minutes of
    scripting; at this rate it is months.

    Two ways in, one credential. A browser posts the PIN and gets a session
    token back in a cookie, so it signs in once. Anything that is not a
    browser -- curl, a keymap, another add-on -- sends the API token straight
    up in a header and skips the login. The session token expires; the API
    token does not, and changing the PIN clears the sessions but leaves it
    alone.
    """

    def __init__(self, pin, token, session_seconds=SESSION_SECONDS):
        self.pin = pin or ''
        self.token = token or ''
        self.session_seconds = session_seconds
        self._sessions = {}
        self._failures = {}
        self._lock = threading.Lock()

    # -- lockout -----------------------------------------------------------

    def locked_for(self, address, now=None):
        """Seconds this address must wait before guessing again."""
        moment = now or time.time()
        with self._lock:
            record = self._failures.get(address)
            if not record:
                return 0
            remaining = record['until'] - moment
        return int(remaining) + 1 if remaining > 0 else 0

    def _record_failure(self, address, now):
        record = self._failures.setdefault(
            address, {'count': 0, 'until': 0.0, 'rounds': 0})
        record['count'] += 1
        if record['count'] >= MAX_ATTEMPTS:
            record['rounds'] += 1
            record['count'] = 0
            wait = min(LOCKOUT_SECONDS * (2 ** (record['rounds'] - 1)),
                       LOCKOUT_CAP)
            record['until'] = now + wait
            utils.log('Web remote: %s locked out for %ds after %d wrong PINs'
                      % (address, wait, MAX_ATTEMPTS))

    # -- signing in --------------------------------------------------------

    def login(self, pin, address, now=None):
        """Trade a PIN for a session token. Returns the token, or None."""
        moment = now or time.time()
        if self.locked_for(address, moment):
            return None

        if not self.pin or not same_secret(pin, self.pin):
            with self._lock:
                self._record_failure(address, moment)
            utils.log('Web remote: wrong PIN from %s' % address)
            return None

        token = generate_token()
        with self._lock:
            self._failures.pop(address, None)
            self._sessions[token] = moment + self.session_seconds
        utils.log('Web remote: %s signed in' % address)
        return token

    def accepts(self, token, now=None):
        """Whether `token` is a live session or the API token."""
        if not token:
            return False
        # The API token first: it is the one a caller that never logs in uses,
        # and it does not expire.
        if self.token and same_secret(token, self.token):
            return True
        moment = now or time.time()
        with self._lock:
            self._prune(moment)
            expiry = self._sessions.get(token)
        return bool(expiry and expiry > moment)

    def forget(self, token):
        """Sign one session out. The API token cannot be signed out."""
        with self._lock:
            return self._sessions.pop(token, None) is not None

    def _prune(self, now):
        for token in list(self._sessions):
            if self._sessions[token] <= now:
                del self._sessions[token]


# ---------------------------------------------------------------------------
# Work waiting for the service loop
# ---------------------------------------------------------------------------

class Job(object):
    """One action, on its way to the loop and back.

    `address` is the phone it came from, carried along so the loop can say
    who asked when it writes the action to the log. A sequence that ran at
    a quarter to three is a question, and "the remote" was not an answer.
    """

    def __init__(self, action, params, address=''):
        self.action = action
        self.params = params
        self.address = address or ''
        self.done = threading.Event()
        self.result = None

    def finish(self, result):
        self.result = result
        self.done.set()

    def wait(self, timeout):
        """Wait for the loop to run this. True if it did."""
        return self.done.wait(timeout)


class Commands(object):
    """The queue between the server's threads and the service loop.

    A deque rather than the standard queue module, which moved between the two
    Python versions and would need a shim of its own for one method.
    """

    def __init__(self, limit=QUEUE_LIMIT):
        self.limit = limit
        self.closed = False
        self._jobs = collections.deque()
        self._lock = threading.Lock()

    def submit(self, action, params, address=''):
        """Queue an action. Returns the Job, or None if it will not be run."""
        job = Job(action, params, address)
        with self._lock:
            if self.closed or len(self._jobs) >= self.limit:
                return None
            self._jobs.append(job)
        return job

    def take(self):
        with self._lock:
            if not self._jobs:
                return None
            return self._jobs.popleft()

    def pending(self):
        with self._lock:
            return len(self._jobs)

    def close(self):
        """Take no more work. Anything already queued still gets an answer."""
        with self._lock:
            self.closed = True

    def abandon(self, message='The service stopped before this ran'):
        """Answer everything still waiting, so no handler blocks on it."""
        while True:
            job = self.take()
            if job is None:
                return
            job.finish({'ok': False, 'message': message})


# ---------------------------------------------------------------------------
# Doing the work
# ---------------------------------------------------------------------------

def _perform_tv(what, params):
    """Run one television action. Returns the same shape as everything else.

    Kept apart from the lights entirely: this half talks to Paragon TV
    through Kodi and never touches the session, which is what lets most of it
    run on the request's own thread.
    """
    if not tv.installed():
        return {'ok': False, 'message': 'Paragon TV is not installed'}

    if what == 'launch':
        ok, message = tv.start_paragon_tv()
    elif what == 'channel':
        ok, message = tv.tune(params.get('number') or params.get('value'))
    elif what == 'channelup':
        if tv.current_channel() is None:
            return {'ok': False, 'message': 'Paragon TV is not running'}
        ok, message = tv.channel_up()
    elif what == 'channeldown':
        if tv.current_channel() is None:
            return {'ok': False, 'message': 'Paragon TV is not running'}
        ok, message = tv.channel_down()
    elif what == 'press':
        ok, message = tv.press(to_text(params.get('button') or ''))
    elif what == 'seek':
        ok, message = tv.seek(params.get('percent'))
    elif what == 'text':
        ok, message = tv.send_text(to_text(params.get('text') or ''),
                                   params.get('done', True))
    elif what == 'task':
        ok, message = tv.run_task(to_text(params.get('name') or ''))
    else:
        return {'ok': False, 'message': 'Unknown television action'}
    return {'ok': ok, 'message': message}


def describe_job(action, params, app=None):
    """What a phone asked for, in a few words, for the log.

    Built from the handful of fields an action reads and nothing else. The
    payload is whatever the page sent, and a log line is not the place to
    find out what that was. A target the page sent as a device id is said
    by the device's name, when the session is there to ask.
    """
    if action in QUIET:
        return None
    params = params or {}
    name = to_text(params.get('name') or params.get('value') or '')
    target = to_text(params.get('target') or '')
    if target and app is not None:
        device = app.device_by_id(target)
        if device is not None:
            target = device.name
    quoted = '"%s"' % name if name else ''
    if action in ('sequence', 'scene', 'cancel_sequence', 'skip_run',
                  'unskip_run'):
        return '%s %s' % (action.replace('_', ' '), quoted)
    if action == 'dial':
        return 'speed dial %s' % to_text(params.get('slot') or '?')
    if action == 'command':
        return 'command %s on %s' % (quoted, '"%s"' % target if target
                                     else 'everything')
    if action in ('on', 'off', 'toggle', 'brightness', 'color', 'temp',
                  'position', 'lock', 'unlock', 'pause', 'resume', 'volume'):
        value = to_text(params.get('value') or '')
        where = '"%s"' % target if target else 'everything'
        if value:
            return '%s %s on %s' % (action, value, where)
        return '%s %s' % (action, where)
    return action


def _one_device(app, target):
    """The single device a target names, by id or by name, or None."""
    device = app.device_by_id(target)
    if device is not None:
        return device
    found = app.resolve_targets(target)
    if found and len(found) == 1:
        return found[0]
    return None


def send_power_notes(master_ip, notes, port=None, opener=None):
    """Hand a satellite's power commands to its master's web remote.

    The way a satellite's speed dial already reaches the master: the API
    token in a header, copied down in remote.json, and no PIN. Raises on
    failure; the caller is a thread of its own and logs why. `opener` is
    urlopen, or a test's stand-in.
    """
    host = (master_ip or '').strip()
    if not host:
        raise ValueError('no master address is set')
    token = ensure_token()
    if not token:
        raise ValueError('there is no token for the master')
    port = port or utils.get_int('remote_port', DEFAULT_PORT)
    body = json.dumps({'action': 'power_note', 'notes': list(notes)})
    request = Request('http://%s:%d/api/action' % (host, int(port)),
                      data=to_bytes(body))
    request.add_header(TOKEN_HEADER, token)
    request.add_header('Content-Type', 'application/json')
    answer = (opener or urlopen)(request, timeout=NOTE_TIMEOUT)
    try:
        return answer.getcode()
    finally:
        answer.close()


def perform(app, action, params, sleep_func=None, on_step=None):
    """Run one action against the live session. Returns a result dict.

    Only ever called on the service loop's thread. Every branch answers with
    the same shape -- ok, and something a person could read -- because the
    page shows the message either way and a silent failure on a phone is
    indistinguishable from a light that is simply out of reach.
    """
    params = params or {}

    if action.startswith('tv.'):
        return _perform_tv(action[3:], params)

    def outcome(result, message):
        done, errors = result
        if done:
            return {'ok': True, 'message': message}
        if errors:
            return {'ok': False, 'message': errors[0]}
        return {'ok': False,
                'message': 'Nothing to control. Run a device refresh.'}

    if action not in ACTIONS:
        return {'ok': False, 'message': 'Unknown action "%s"' % action}

    targets = None
    if action in ('on', 'off', 'toggle', 'brightness', 'color', 'temp',
                  'command', 'position'):
        targets = app.resolve_targets(params.get('target'))
        if targets == []:
            return {'ok': False,
                    'message': 'Nothing called "%s"' % params.get('target')}

    if action == 'on':
        return outcome(app.power_all(True, targets), 'On')
    if action == 'off':
        return outcome(app.power_all(False, targets), 'Off')
    if action == 'toggle':
        return outcome(app.toggle_all(targets), 'Toggled')

    if action == 'brightness':
        value = utils.clamp_int(params.get('value'), 1, 100)
        if value is None:
            return {'ok': False, 'message': 'Brightness needs a number 1-100'}
        return outcome(app.brightness_all(value, targets),
                       'Brightness %d%%' % value)

    if action == 'color':
        rgb = app.resolve_color(params.get('value'))
        if rgb is None:
            return {'ok': False,
                    'message': 'Colour needs a hex code or a saved name'}
        return outcome(app.color_all(rgb, targets), 'Colour set')

    if action == 'temp':
        value = utils.clamp_int(params.get('value'), 1500, 12000)
        if value is None:
            return {'ok': False, 'message': 'Temperature needs a number'}
        return outcome(app.color_temp_all(value, targets), '%dK' % value)

    if action == 'position':
        value = utils.clamp_int(params.get('value'), 0, 100)
        if value is None:
            return {'ok': False, 'message': 'Position needs a number 0-100'}
        if targets is None:
            # Unlike brightness there is no useful "everything": the only
            # devices with a position are the blinds, and a phone asking for
            # 50% without saying what should not shut the whole flat.
            return {'ok': False, 'message': 'That needs a blind to move'}
        return outcome(app.position_all(value, targets), '%d%%' % value)

    if action == 'command':
        name = params.get('name') or params.get('value') or ''
        if not name:
            return {'ok': False,
                    'message': 'That needs the name of a learned command'}
        if targets is None:
            # "All" is meaningless here. A learned code belongs to the blaster
            # that learned it, and firing every code in the house that happens
            # to be called "Power" is not something to do by accident.
            return {'ok': False,
                    'message': 'That needs the blaster to send it from'}

        done, errors = app.send_command_all(name, targets)
        if done:
            return {'ok': True, 'message': name}
        if errors:
            return {'ok': False, 'message': errors[0]}
        return {'ok': False, 'message': 'Nothing there sends commands'}

    if action == 'scene':
        name = params.get('name') or params.get('value') or ''
        if app.scene_by_name(name) is None:
            return {'ok': False, 'message': 'No scene called "%s"' % name}
        applied = app.apply_scene_by_name(name, announce=False)
        return {'ok': bool(applied),
                'message': name if applied else '%s reached nothing' % name}

    if action == 'sequence':
        name = params.get('name') or params.get('value') or ''
        # "Bedtime" is tonight's Bedtime -- Bedtime Alpha on an Alpha
        # evening. Everything after this is about the one that runs.
        sequence = app.sequence_for_today(name)
        if sequence is None:
            family = app.sequence_family(name)
            if family is not None:
                return {'ok': False, 'message': 'No %s for %s' % (
                    family['base'],
                    app.family_rerack(family['base']) or 'today')}
            return {'ok': False, 'message': 'No sequence called "%s"' % name}
        name = sequence['name']
        if app.pending_for(name) is not None:
            # Already part way through, waiting out a long pause. Starting it
            # again would repeat its opening steps and leave one tail owed to
            # two openings.
            return {'ok': False, 'message': '%s is already running' % name}
        # Called rather than run_sequence_by_name so the service's own pause
        # helper can be handed down: a step that waits then keeps the loop
        # ticking, which is what leaves the remote answerable while it runs.
        # Announce off -- a notification belongs on the television in front of
        # whoever pressed the button, and this one was pressed elsewhere.
        ran = app.run_sequence(sequence, announce=False,
                               sleep_func=sleep_func, on_step=on_step,
                               defer=True)
        waiting = app.pending_for(name)
        if waiting is not None:
            return {'ok': True,
                    'message': '%s: waiting %s' % (
                        name,
                        sequence_lib.describe_wait(max(0, waiting['at'] - time.time())))}
        return {'ok': bool(ran),
                'message': name if ran else '%s had nothing to do' % name}

    if action == 'lock':
        device = app.device_by_id(params.get('target'))
        if device is None:
            return {'ok': False, 'message': 'No such device'}
        if CAP_LOCK not in app.controller.capabilities(device):
            return {'ok': False, 'message': '%s is not a lock' % device.name}
        app.controller.lock(device)
        return {'ok': True, 'message': '%s locked' % device.name}

    if action == 'unlock':
        device = app.device_by_id(params.get('target'))
        if device is None:
            return {'ok': False, 'message': 'No such device'}
        if CAP_UNLOCK not in app.controller.capabilities(device):
            return {'ok': False,
                    'message': '%s cannot be unlocked' % device.name}
        # No check of allow_unlock here on purpose: Hub.unlock raises with the
        # reason, and a second copy of the rule is a second thing to keep true.
        app.controller.unlock(device)
        return {'ok': True, 'message': '%s UNLOCKED' % device.name}

    if action in ('pause', 'resume', 'volume'):
        device = _one_device(app, params.get('target'))
        if device is None:
            return {'ok': False, 'message': 'That needs the beacon it is for'}
        if CAP_PLAYBACK not in app.controller.capabilities(device):
            return {'ok': False,
                    'message': '%s does not play anything' % device.name}
        if action == 'pause':
            app.controller.pause(device)
            answer = {'ok': True, 'message': '%s paused' % device.name}
        elif action == 'resume':
            app.controller.resume(device)
            answer = {'ok': True, 'message': '%s playing' % device.name}
        else:
            try:
                volume = int(round(float(params.get('value'))))
            except (TypeError, ValueError):
                return {'ok': False,
                        'message': 'That needs a volume, 0 to 100'}
            settled = app.controller.set_volume(device, volume)
            answer = {'ok': True,
                      'message': '%s at %d%%' % (device.name, settled)}
        # Read the beacon back. The snapshot the page redraws from still holds
        # the last poll's reading, and a reading outranks what we told it -- so
        # without this the slider snapped back to the old volume, and Pause
        # kept saying Pause, until the next poll happened to land. A beacon
        # that does not answer leaves the snapshot as it was rather than
        # blanking the card.
        after = app.controller.get_states([device])
        if after.get(device.device_id) is not None:
            answer['states_update'] = after
        return answer

    if action == 'beacons':
        # The player half of the state read, on its own: the Beacons tab
        # polls it while open, and asking every light in the house for a
        # progress bar would be the wrong price for one.
        beacons = [device for device in app.enabled_devices
                   if CAP_PLAYBACK in app.controller.capabilities(device)]
        states = app.controller.get_states(beacons) if beacons else {}
        return {'ok': True, 'message': 'Read %d beacon(s)' % len(states),
                'states_update': states}

    if action == 'power_note':
        # From a satellite (send_power_notes): what it switched, so the
        # master's network watch does not take a lamp the bedroom box turned
        # off for one that should be on.
        notes = params.get('notes')
        if not isinstance(notes, list):
            return {'ok': False, 'message': 'That needs the notes'}
        taken = 0
        for note in notes[:200]:
            if not isinstance(note, dict):
                continue
            by = to_text(note.get('by') or '')[:80]
            if app.take_power_note(to_text(note.get('target') or ''),
                                   note.get('power'), by) is not None:
                taken += 1
        return {'ok': True, 'message': 'Noted %d' % taken}

    if action == 'dial':
        try:
            number = int(params.get('slot'))
        except (TypeError, ValueError):
            return {'ok': False, 'message': 'No such speed dial'}
        slots = app.dial
        if number < 1 or number > len(slots):
            return {'ok': False, 'message': 'No such speed dial'}
        slot = slots[number - 1]
        if not dial_lib.is_filled(slot):
            return {'ok': False, 'message': 'Speed dial %d is empty' % number}
        label = app.dial_label(slot)
        ran = app.run_dial_slot(number, announce=False,
                                sleep_func=sleep_func, on_step=on_step)
        return {'ok': bool(ran),
                'message': label if ran else '%s did nothing' % label}

    if action == 'cancel_sequence':
        name = params.get('name') or params.get('value') or ''
        if app.cancel_pending(name):
            return {'ok': True, 'message': '%s stopped' % name}
        return {'ok': False, 'message': '%s is not waiting' % name}

    if action in ('stop_all', 'let_go'):
        # Not behind "Allow sequences from the remote": that keeps a pocket
        # from starting things, and this only ever stops them.
        if app.satellite_mode:
            return {'ok': False,
                    'message': 'Stop it on the master box, which runs the '
                               'schedule'}
        if action == 'stop_all':
            until = app.emergency_stop()
            return {'ok': True, 'message': 'Stopped. Nothing runs by itself '
                                           'until %s' % _clock(
                                               until.strftime('%H:%M'))}
        if app.let_go():
            return {'ok': True, 'message': 'Running by itself again'}
        return {'ok': True, 'message': 'Nothing was stopped'}

    if action in ('skip_run', 'unskip_run'):
        # The key, not the name: "Rising" can run twice in a day, and the one
        # skipped has to be the one the phone was showing.
        key = to_text(params.get('key') or '')
        if app.satellite_mode:
            return {'ok': False,
                    'message': 'Runs are skipped on the master box, which '
                               'keeps the schedule'}
        today = sequence_lib.now().date()
        if action == 'skip_run':
            run = app.skip_run(key)
            if run is None:
                return {'ok': False,
                        'message': 'That run has already happened or moved '
                                   '- pull to refresh'}
            return {'ok': True, 'message': '%s will not run at %s' % (
                run['sequence'], _clock_day(run['at'], run['when'].date(),
                                            today))}
        entry = app.unskip_run(key)
        if entry is None:
            return {'ok': False, 'message': 'That run was not being skipped'}
        return {'ok': True, 'message': '%s will run at %s after all' % (
            entry['sequence'], _clock(entry['at']))}

    if action == 'refresh':
        found, warnings = app.refresh_devices()
        if warnings and not found:
            return {'ok': False, 'message': warnings[0]}
        return {'ok': True, 'message': 'Found %d device(s)' % len(found)}

    if action == 'sync':
        if not app.satellite_mode:
            return {'ok': False, 'message': 'This box is not a satellite'}
        copied, problems = app.sync_from_master()
        if not copied:
            return {'ok': False,
                    'message': problems[0] if problems
                    else 'Nothing copied from the master'}
        return {'ok': True, 'message': 'Copied %d file(s)' % len(copied)}

    if action == 'states':
        # The expensive one: a round trip per device, or per driver where a
        # driver can sweep. Only ever run because somebody pulled to refresh.
        readable = [device for device in app.enabled_devices
                    if CAP_STATE in app.controller.capabilities(device)]
        states = app.controller.get_states(readable) if readable else {}
        return {'ok': True, 'message': 'Read %d device(s)' % len(states),
                'states': states}

    return {'ok': False, 'message': 'Unknown action "%s"' % action}


# ---------------------------------------------------------------------------
# What the page is shown
# ---------------------------------------------------------------------------

def _hex(rgb):
    values = list(rgb or [255, 255, 255])[:3]
    while len(values) < 3:
        values.append(0)
    return '%02X%02X%02X' % tuple(max(0, min(255, int(v))) for v in values)


def _device_entry(app, device, state):
    caps = app.controller.capabilities(device)
    entry = {
        'id': device.device_id,
        'name': device.name,
        'driver': device.driver,
        'model': device.model,
        'light': scene_lib.is_a_light(device, app.controller),
        'caps': sorted(caps),
        # The codes this one has been taught, which for a blaster is the whole
        # of what it can be asked to do.
        'commands': (sorted(app.controller.commands(device))
                     if CAP_COMMANDS in caps else []),
        'power': None,
        'brightness': None,
        'position': None,
        'lock': None,
        'door': None,
        # The player half, for a beacon: what it is playing and how far in,
        # its volume, and whether pause and volume will work on it (mpv or
        # not). 'elapsed' rather than 'position', which is a blind's.
        'playing': None,
        'paused': False,
        'elapsed': None,
        'duration': None,
        'volume': None,
        'controls': False,
        'queued': [],
        # Room left on the Pi for clips, as a sentence, and where it is --
        # so the card says both without anybody reaching for SSH.
        'free': None,
        'ip': (device.ip or None) if CAP_PLAYBACK in caps else None,
        # Which of its clips are songs, so the card can keep them apart from
        # the phrases.
        'songs': (sorted(app.controller.songs(device))
                  if CAP_PLAYBACK in caps else []),
        # Where these numbers came from: 'read' is what the device said when it
        # was last asked, 'told' is what we last set it to and never heard back
        # about, absent is nothing known at all. The page says which, because a
        # number with no provenance shown is a number read as fact.
        'from': None,
    }
    if state:
        entry['power'] = state.get('power')
        entry['brightness'] = state.get('brightness')
        entry['position'] = state.get('position')
        entry['lock'] = state.get('lock')
        entry['door'] = state.get('door')
        entry['from'] = 'read'
        if 'playing' in state:
            for key in ('playing', 'paused', 'elapsed', 'duration', 'volume',
                        'controls', 'queued'):
                entry[key] = state.get(key, entry[key])
            if state.get('free') is not None:
                entry['free'] = describe_free(state['free'])
            return entry
        if any(entry[key] is not None
               for key in ('power', 'brightness', 'position', 'lock')):
            return entry

    # Nothing was read, or what was read said nothing useful. What we last told
    # it is better than a made-up number and much better than a blank card --
    # but it is labelled, because it is what we said rather than what it is.
    told = getattr(app.controller, 'last_told', None) or {}
    remembered = told.get(device.device_id)
    if not remembered:
        return entry
    for key in ('power', 'brightness', 'position', 'lock', 'volume'):
        if entry.get(key) is None and remembered.get(key) is not None:
            entry[key] = remembered[key]
            entry['from'] = 'told'
    if entry['from'] == 'told':
        entry['told_at'] = remembered.get('at')
    return entry


def _driver_label(app, driver_id):
    driver = app.controller.driver(driver_id)
    return getattr(driver, 'DRIVER_LABEL', None) \
        or DRIVER_LABELS.get(driver_id) or driver_id.title()


def _clock(at_time):
    """'07:00' as it is said: 7:00 am. Only ever handed a time this add-on
    wrote, in that shape."""
    hour, minute = [int(part) for part in at_time.split(':')]
    return '%d:%02d %s' % ((hour % 12) or 12, minute,
                           'am' if hour < 12 else 'pm')


def _clock_day(at_time, day, today):
    return '%s %s' % (_clock(at_time),
                      'today' if day == today else 'tomorrow')


def _next_run(upcoming, names, today):
    """The first of these sequences' upcoming runs, said for the tile, or
    None if the schedule has nothing for them before the end of tomorrow."""
    wanted = set(name.strip().lower() for name in names if name)
    for run in upcoming:
        if run['sequence'].strip().lower() not in wanted:
            continue
        when = _clock_day(run['at'], run['when'].date(), today)
        where = ' (%s)' % run['rerack'] if run['rerack'] else ''
        if run['skipped']:
            text = 'Skipping %s%s' % (when, where)
            offer = "Don't skip - run at %s" % when
            ask = 'Run %s at %s after all?' % (run['sequence'], when)
        else:
            text = 'Runs %s%s' % (when, where)
            offer = 'Skip next run - %s' % when
            ask = 'Skip %s at %s? %s' % (
                run['sequence'], when,
                'The rest of the %s rerack still runs.' % run['rerack']
                if run['rerack'] else 'Its later runs still happen.')
        return {'key': run['key'], 'sequence': run['sequence'],
                'skipped': bool(run['skipped']), 'text': text,
                'offer': offer, 'ask': ask}
    return None


def _held_until(app):
    if app.satellite_mode:
        return ''
    until = app.held_until()
    return _clock(until.strftime('%H:%M')) if until is not None else ''


def _upcoming(app):
    """The schedule's next two days, or nothing if it cannot be read -- a
    tile without its next run is better than a phone with no tiles."""
    try:
        moment = sequence_lib.now()
        return app.upcoming_runs(moment), moment.date()
    except Exception as exc:
        utils.log('Could not work out the upcoming runs: %s' % exc)
        return [], None


def _sequence_tile(app, sequence, now, upcoming=None, today=None):
    name = sequence.get('name', '')
    next_run = _next_run(upcoming or [], [name], today)
    schedule = sequence_lib.describe_schedule(sequence)
    # "Only when you run it" was true of the sequence's own clock and wrong
    # beside a rerack that runs it at seven, or a door that runs it.
    door = sequence.get('door')
    if not sequence_lib.scheduled(sequence) and door:
        lock = app.device_by_id(door['device'])
        schedule = sequence_lib.describe_door(
            door, lock.name if lock is not None else 'a missing lock')
    elif not sequence_lib.scheduled(sequence) and upcoming:
        reracks = [run['rerack'] for run in upcoming
                   if run['sequence'] == name and run['rerack']]
        if reracks:
            schedule = 'in the %s rerack' % reracks[0]
    return {'name': name,
            # The one a press runs, which is the tile's own name unless the
            # tile stands for a family -- see _sequence_tiles.
            'runs': name,
            'note': '',
            'schedule': schedule,
            'steps': len(sequence_lib.filled_steps(sequence)),
            # What became of it last time. The phone is usually the only
            # place a scheduled run is ever seen from.
            'last': sequence_lib.describe_run(app.last_run(name), now),
            'failed': (app.last_run(name) or {}).get(sequence_lib.FAILED) or 0,
            # Seconds still to wait if it is part way through a long pause,
            # 0 if it is not. The page shows the wait and offers to stop it,
            # because a sequence waiting is a sequence that has done half of
            # what it was asked and left a plug on.
            'waiting': _waiting_for(app, name, now),
            # When the schedule next runs it by itself, and whether that run
            # is to be skipped. Held, the tile offers to skip it.
            'next': next_run}


def _sequence_tiles(app, now):
    """One tile per sequence -- except a family, "Bedtime Alpha", "Bedtime
    Omega" and "Bedtime Delta", which is one "Bedtime" tile where the first of
    them stood. It says which version tonight is, and what that one did last;
    a press sends "Bedtime", and the box picks, so a page left open since the
    afternoon still runs the right one after midnight."""
    families = rerack_lib.variant_groups(app.sequences)
    upcoming, today = _upcoming(app)
    tiles, placed = [], set()
    for sequence in app.sequences:
        base, preset = rerack_lib.split_variant(sequence.get('name', ''))
        key = (preset and base.lower()) or \
            (sequence.get('name', '').strip().lower())
        family = families.get(key)
        if family is None:
            tiles.append(_sequence_tile(app, sequence, now, upcoming, today))
            continue
        if key in placed:
            continue
        placed.add(key)
        runs = app.sequence_for_today(family['base'])
        if runs is None:
            tile = {'name': family['base'], 'runs': '', 'schedule': '',
                    'steps': 0, 'last': '', 'failed': 0, 'waiting': 0,
                    'note': 'Nothing for %s' % (
                        app.family_rerack(family['base']) or 'today')}
        else:
            tile = _sequence_tile(app, runs, now)
            tile['name'] = family['base']
            # Bedtime from 8 pm is tomorrow's, and "Tonight" would read wrong
            # beside it; "Next" is right on either side of midnight.
            tile['note'] = '%s: %s' % ('Next' if rerack_lib.looks_ahead(
                family['base']) else 'Tonight',
                                       runs['name'])
        # Any version the schedule runs, not only the one a press would: a
        # rerack phase names "Rising Delta" itself, whatever tonight is.
        tile['next'] = _next_run(
            upcoming, list(family['variants'].values()) + [family['plain']],
            today)
        tiles.append(tile)
    return tiles


def _waiting_for(app, name, now):
    """Seconds left on a sequence's long pause, or 0 if it is not in one."""
    try:
        entry = app.pending_for(name)
    except Exception:
        return 0
    if entry is None:
        return 0
    return max(0, int(round(entry['at'] - now)))


def snapshot(app, states=None, allow_sequences=True):
    """Everything the page draws itself from, built on the loop's thread.

    Names, capabilities and saved lists only -- all of it already in memory.
    The one thing that costs a network round trip, what each light is doing
    right now, is not here: it arrives through the `states` action when
    somebody asks for it, and is passed back in.
    """
    states = states or {}
    now = time.time()
    devices = []
    counts = collections.OrderedDict()
    for device in app.enabled_devices:
        if not ACTIONABLE & app.controller.capabilities(device):
            continue
        devices.append(_device_entry(app, device,
                                     states.get(device.device_id)))
        counts[device.driver] = counts.get(device.driver, 0) + 1

    return {
        'ready': True,
        'name': utils.ADDON_NAME,
        'version': utils.ADDON_VERSION,
        'updated': time.time(),
        'satellite': {
            'mode': app.satellite_mode,
            'master': app.master_ip if app.satellite_mode else '',
        },
        'allow_sequences': bool(allow_sequences),
        # When the emergency stop lets go, as it is said, or '' if it is not
        # holding anything. Never on a satellite, which has nothing to stop.
        'held_until': _held_until(app),
        # So the page can leave the button off rather than show one that always
        # answers with a refusal.
        'allow_unlock': bool(getattr(app.controller, 'allow_unlock', False)),
        'confirm_unlock': bool(getattr(app.controller, 'confirm_unlock',
                                       False)),
        'drivers': [{'id': driver, 'label': _driver_label(app, driver),
                     'count': counts[driver]} for driver in counts],
        'devices': devices,
        'scenes': [{'name': scene.get('name', '')} for scene in app.scenes],
        'sequences': _sequence_tiles(app, now),
        # Numbered, so an empty slot keeps its place: the thing a thumb knows
        # is third stays third when the second is cleared.
        'dial': [{'slot': number, 'label': app.dial_label(slot)}
                 for number, slot in dial_lib.filled(app.dial)],
        'palette': [{'name': entry.get('name', ''),
                     'hex': _hex(entry.get('color'))}
                    for entry in app.palette],
        # The television half. Its own key, because it is its own add-on and
        # this box may well not have it.
        'tv': tv.snapshot(),
        # The network watch's last round and its history, or None -- on a
        # satellite, with the watch off, or before its first round. Read
        # from what the watch's thread wrote (netwatch.view), and only again
        # when that changed: this is rebuilt every two seconds.
        'network': _network(app),
    }


def _network(app):
    try:
        return netwatch.view(satellite=app.satellite_mode)
    except Exception as exc:
        utils.log('Web remote: could not read the network watch: %s' % exc)
        return None


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    """One request. Reads headers, writes JSON, and touches nothing else.

    Deliberately has no reference to the session. Everything it wants either
    came off the last snapshot or goes on the queue -- see the module
    docstring for why that matters.

    No properties on this class on purpose: Python 2's request handlers are
    old-style classes, where descriptors do not behave, and a property that
    works on the test runner and not on the device is the worst of both.
    """

    protocol_version = 'HTTP/1.1'
    server_version = 'ParagonHome'
    sys_version = ''
    # Drop a connection a phone left open when it locked its screen, rather
    # than holding a thread for it. Keep-alive is still worth having: the page
    # makes two requests per tap.
    timeout = 15

    # -- plumbing ----------------------------------------------------------

    def log_message(self, fmt, *args):
        """Kodi's log, not stderr -- there is no console behind a service."""
        try:
            utils.debug('Web remote: %s' % (fmt % args))
        except Exception:
            pass

    def address_string(self):
        """The caller's address, without asking DNS who they are.

        Python 2's handler resolves the client address for its log line, which
        on a home LAN with no reverse records means every request waits on a
        lookup that was never going to answer.
        """
        return self.client_address[0]

    def _header(self, name, default=''):
        return self.headers.get(name, default) or default

    def _token(self):
        """The credential this request carries, header first then cookie."""
        header = self._header(TOKEN_HEADER).strip()
        if header:
            return header
        for chunk in self._header('Cookie').split(';'):
            name, _sep, value = chunk.strip().partition('=')
            if name == COOKIE_NAME:
                return value.strip()
        return ''

    def _body(self):
        """The request body as a dict. None if it is not one."""
        try:
            length = int(self._header('Content-Length', '0') or 0)
        except ValueError:
            return None
        if length <= 0:
            return {}
        if length > MAX_BODY:
            return None
        try:
            payload = json.loads(to_text(self.rfile.read(length)))
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    # -- answering ---------------------------------------------------------

    def _send(self, status, body, content_type, extra=None, cache=None):
        body = to_bytes(body)
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        # Nothing here is worth caching by default, and a cached /api/state is
        # a page showing lights that are no longer on. The font is the
        # exception, and says so for itself.
        self.send_header('Cache-Control', cache or 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        # The page loads nothing from anywhere else, so nothing may leak the
        # address of this box to anywhere else either.
        self.send_header('Referrer-Policy', 'no-referrer')
        for name, value in (extra or []):
            self.send_header(name, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _send_json(self, status, payload, extra=None):
        self._send(status, json.dumps(payload),
                   'application/json; charset=utf-8', extra)

    def _send_tv_art(self):
        """The artwork for whatever Paragon TV is playing.

        Takes no argument, deliberately: the page cannot name a file. It
        serves whatever the television currently says is on, and the ?k= the
        page hangs on the address is ignored -- it is there so a new show
        fetches a new picture rather than the browser reusing the old one.
        """
        path = tv.now_art()
        if not path:
            return self._send_json(404, {'ok': False, 'message': 'No artwork'})
        content_type = tv.ART_TYPES.get(os.path.splitext(path)[1].lower())
        if content_type is None:
            return self._send_json(404, {'ok': False, 'message': 'No artwork'})
        return self._send_picture(path, content_type, tv.ART_MAX_BYTES)

    def _send_tv_logo(self):
        """A channel's logo, named by channel number.

        The caller says which channel, not which file. The number is looked
        up in Paragon TV's configured channels and the name that comes back
        is turned into a path here, so the set of files this can ever serve
        is the set of logos belonging to channels that exist.
        """
        query = self.path.split('?', 1)[1] if '?' in self.path else ''
        number = 0
        for pair in query.split('&'):
            key, _, value = pair.partition('=')
            if key == 'c':
                try:
                    number = int(value)
                except ValueError:
                    number = 0
                break

        name = ''
        for entry in tv.channels():
            if entry['number'] == number:
                name = entry['name']
                break
        path = tv.channel_logo(name) if name else ''
        if not path:
            return self._send_json(404, {'ok': False, 'message': 'No logo'})
        return self._send_picture(path, 'image/png', tv.LOGO_MAX_BYTES)

    def _send_picture(self, path, content_type, limit):
        """Hand over one picture, through Kodi's filesystem.

        Through the VFS rather than open(): Paragon TV's paths may name a
        file on a share, and Python cannot open smb://.
        """
        try:
            handle = xbmcvfs.File(path)
            try:
                reader = getattr(handle, 'readBytes', None) or handle.read
                data = bytes(bytearray(reader(limit + 1)))
            finally:
                handle.close()
        except Exception as exc:
            utils.log('Web remote: cannot read %s: %s'
                      % (path, exc))
            return self._send_json(404, {'ok': False, 'message': 'Not there'})
        if not data or len(data) > limit:
            return self._send_json(404, {'ok': False, 'message': 'Not there'})
        return self._send(200, data, content_type, cache=STATIC_CACHE)

    def _send_static(self, route):
        """Serve one of the files the page loads. Whole-route match only."""
        parts, content_type = STATIC_FILES[route]
        try:
            handle = open(os.path.join(utils.ADDON_PATH, *parts), 'rb')
            try:
                data = handle.read()
            finally:
                handle.close()
        except (OSError, IOError) as exc:
            # The page names a fallback for each of these, so a missing file
            # is a plainer remote rather than a broken one.
            utils.debug('Web remote: cannot read %s: %s' % (route, exc))
            return self._send_json(404, {'ok': False, 'message': 'Missing'})
        return self._send(200, data, content_type, cache=STATIC_CACHE)

    def _send_manifest(self):
        """The web app manifest, so a tablet can launch this without a browser
        wrapped around it.

        Served without a session: a browser fetches it before anyone has
        signed in, and it says nothing the login page does not already show.
        """
        body = json.dumps({
            'name': utils.ADDON_NAME,
            'short_name': 'Paragon',
            'description': 'Lights, scenes and sequences on your network',
            'start_url': '/',
            'scope': '/',
            # fullscreen first, standalone as the fallback for a browser that
            # will not give up its own chrome entirely.
            'display': 'fullscreen',
            'display_override': ['fullscreen', 'standalone'],
            'background_color': '#0a0a0b',
            'theme_color': '#0a0a0b',
            'icons': [{'src': '/icon.png', 'sizes': '512x512',
                       'type': 'image/png', 'purpose': 'any maskable'}],
        })
        return self._send(200, body, 'application/manifest+json')

    def _send_page(self):
        self._send(200, PAGE, 'text/html; charset=utf-8', [
            # The page is one file that references nothing outside itself.
            # Saying so means a browser refuses anything that later tries to.
            ('Content-Security-Policy',
             "default-src 'none'; style-src 'unsafe-inline'; "
             "script-src 'unsafe-inline'; connect-src 'self'; "
             "font-src 'self'; img-src 'self' data:; "
             "manifest-src 'self'; form-action 'none'; "
             "frame-ancestors 'none'"),
        ])

    # -- the two checks a cross-origin page cannot pass --------------------

    def _custom_header(self):
        """Whether this request carries a header only our own code sets.

        A browser will not put a custom header on a cross-origin request
        without first asking permission, and nothing here ever grants it. So
        one custom header -- either the page's guard or an API token -- is
        enough to say this did not come from a page on another origin. That is
        the CSRF defence, and it is why login is behind it too.
        """
        return bool(self._header(GUARD_HEADER).strip()
                    or self._header(TOKEN_HEADER).strip())

    def _same_origin(self):
        origin = self._header('Origin').strip()
        if not origin:
            return True
        return origin.split('//')[-1] == self._header('Host').strip()

    def _allowed(self, needs_session=True, needs_header=True):
        """Gatekeeping for the routes behind the PIN. Answers if refused.

        `needs_header` is off for things a browser fetches on the page's
        behalf rather than through its own code -- a picture, in practice. A
        background image or an img cannot carry a custom header, so demanding
        one there refuses the page's own request. The header guards requests
        that change something; fetching a still does not.
        """
        if needs_header and not self._custom_header():
            self._send_json(403, {'ok': False,
                                  'message': 'Missing %s' % GUARD_HEADER})
            return False
        if not self._same_origin():
            self._send_json(403, {'ok': False, 'message': 'Origin mismatch'})
            return False
        if needs_session and not self.server.remote.gate.accepts(self._token()):
            self._send_json(401, {'ok': False, 'message': 'Sign in first'})
            return False
        return True

    # -- routes ------------------------------------------------------------

    def do_GET(self):
        self._route(self._get)

    def do_POST(self):
        self._route(self._post)

    def _route(self, handler):
        """Run a route, and answer with a 500 rather than dropping the socket.

        A handler that raises would otherwise close the connection with no
        status at all, which a phone shows as "could not connect" -- pointing
        at the network rather than at the traceback that is actually in the
        Kodi log.
        """
        try:
            handler(self.path.split('?', 1)[0])
        except Exception as exc:
            utils.log('Web remote: request failed: %s' % exc, xbmc.LOGERROR)
            try:
                self._send_json(500, {'ok': False, 'message': str(exc)})
            except Exception:
                pass

    def _get(self, path):
        if path in ('/', '/index.html'):
            return self._send_page()
        if path == '/favicon.ico':
            # An empty answer rather than a 404 on every single page load.
            return self._send(204, '', 'image/x-icon')
        if path in STATIC_FILES:
            return self._send_static(path)
        if path == '/manifest.webmanifest':
            return self._send_manifest()
        if path in ('/tv/art', '/tv/logo'):
            # Signed in, but no custom header: a browser fetching a picture
            # for the page cannot carry one.
            if not self._allowed(needs_header=False):
                return None
            if not tv.installed():
                return self._send_json(404, {'ok': False,
                                             'message': 'No Paragon TV'})
            if path == '/tv/art':
                return self._send_tv_art()
            return self._send_tv_logo()
        if path == '/api/state':
            if not self._allowed():
                return None
            return self._send_json(200, self.server.remote.current_snapshot())
        return self._send_json(404, {'ok': False, 'message': 'No such route'})

    def _post(self, path):
        if path == '/api/login':
            return self._login()
        if path == '/api/logout':
            return self._logout()
        if path == '/api/action':
            if not self._allowed():
                return None
            return self._action()
        return self._send_json(404, {'ok': False, 'message': 'No such route'})

    def _login(self):
        if not self._allowed(needs_session=False):
            return None
        payload = self._body()
        if payload is None:
            return self._send_json(400, {'ok': False,
                                         'message': 'Malformed request'})

        gate = self.server.remote.gate
        address = self.client_address[0]
        waiting = gate.locked_for(address)
        if waiting:
            return self._send_json(429, {
                'ok': False, 'locked': waiting,
                'message': 'Too many wrong PINs. Try again in %d seconds.'
                           % waiting})

        token = gate.login(to_text(payload.get('pin') or ''), address)
        if not token:
            waiting = gate.locked_for(address)
            message = ('Too many wrong PINs. Try again in %d seconds.'
                       % waiting) if waiting else 'That is not the PIN'
            return self._send_json(401, {'ok': False, 'locked': waiting,
                                         'message': message})

        cookie = ('%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d'
                  % (COOKIE_NAME, token, gate.session_seconds))
        return self._send_json(200, {'ok': True, 'message': 'Signed in'},
                               [('Set-Cookie', cookie)])

    def _logout(self):
        if not self._allowed(needs_session=False):
            return None
        self.server.remote.gate.forget(self._token())
        expired = ('%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0'
                   % COOKIE_NAME)
        return self._send_json(200, {'ok': True, 'message': 'Signed out'},
                               [('Set-Cookie', expired)])

    def _action(self):
        payload = self._body()
        if payload is None:
            return self._send_json(400, {'ok': False,
                                         'message': 'Malformed request'})

        remote = self.server.remote
        action = to_text(payload.get('action') or '').strip().lower()
        if action not in ACTIONS:
            return self._send_json(400, {'ok': False,
                                         'message': 'Unknown action "%s"'
                                                    % action})
        if (action in ('sequence', 'cancel_sequence', 'skip_run',
                       'unskip_run')
                and not remote.allow_sequences):
            return self._send_json(403, {
                'ok': False,
                'message': 'Sequences are switched off for the remote'})

        if action in TV_DIRECT:
            # Straight through -- see TV_DIRECT for why this is safe, and for
            # what the queue was costing.
            try:
                answer = _perform_tv(action[3:], payload)
            except Exception as exc:
                log('Web remote: %s failed: %s' % (action, exc), xbmc.LOGERROR)
                answer = {'ok': False, 'message': str(exc)}
            return self._send_json(200, answer)

        job = remote.commands.submit(action, payload, self.client_address[0])
        if job is None:
            return self._send_json(503, {
                'ok': False, 'message': 'The service is busy. Try again.'})

        if action in BACKGROUND:
            # A sequence can hold an hour of pauses and a discovery sweep
            # takes seconds. Say it started; the snapshot will show what came
            # of it.
            return self._send_json(202, {'ok': True, 'queued': True,
                                         'message': 'Started'})

        if not job.wait(RESULT_TIMEOUT):
            return self._send_json(504, {
                'ok': False,
                'message': 'The service did not answer in time'})

        # An unreachable light is not an HTTP failure: the request was fine
        # and the answer is "no". 200 with ok=false, so the page shows the
        # reason rather than a status code.
        return self._send_json(200, job.result or
                               {'ok': False, 'message': 'No answer'})


class _NoSender(object):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _sender(app, label):
    """app.sent_by(label), or nothing for a stand-in session without it."""
    sent_by = getattr(app, 'sent_by', None)
    if sent_by is None:
        return _NoSender()
    return sent_by(label, generic=True, fresh=True)


class _Server(ThreadingMixIn, HTTPServer):
    """A thread per request, none of which outlive Kodi."""

    daemon_threads = True
    # A Kodi restart otherwise lands on the port still in TIME_WAIT from the
    # last run and the remote silently fails to come back.
    allow_reuse_address = True
    remote = None


class RemoteServer(object):
    """The web remote, from the service's point of view.

    Three calls: `start`, `pump` on every tick, `stop` on the way out.
    """

    def __init__(self, port=DEFAULT_PORT, gate=None, allow_sequences=True,
                 address=''):
        self.port = int(port or DEFAULT_PORT)
        # Empty means every interface, which is the point of the thing: the
        # phone is not on this box.
        self.address = address or ''
        self.gate = gate
        self.allow_sequences = bool(allow_sequences)
        self.commands = Commands()
        self._server = None
        self._thread = None
        self._snapshot = {'ready': False, 'message': 'Starting up'}
        self._snapshot_at = 0.0
        self._states = {}
        self._states_at = 0.0
        self._lock = threading.Lock()
        # Whether a sequence is running right now, set by whoever started it.
        # Only ever touched on the service loop's thread -- both the scheduler
        # and `pump` run there -- so it needs no lock. See `pump`.
        self.sequence_running = False

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        """Begin listening. Returns True if it did.

        Refuses without a PIN rather than serving to anyone who can reach the
        port: switching the remote on must never be the same thing as opening
        the house to the network by accident.
        """
        if self._server is not None:
            return True
        if self.gate is None or not self.gate.pin:
            utils.log('Web remote: refusing to start without a PIN',
                      xbmc.LOGERROR)
            return False

        try:
            server = _Server((self.address, self.port), _Handler)
        except Exception as exc:
            # Almost always the port already being in use -- a second Kodi, or
            # the last one still shutting down. Logged and left alone: the
            # lights keep working without a remote.
            utils.log('Web remote: cannot listen on port %d: %s'
                      % (self.port, exc), xbmc.LOGERROR)
            return False

        server.remote = self
        self._server = server
        self._thread = threading.Thread(target=self._serve)
        self._thread.daemon = True
        self._thread.start()
        utils.log('Web remote: listening on port %d' % self.port)
        return True

    def _serve(self):
        try:
            self._server.serve_forever(poll_interval=0.5)
        except Exception as exc:  # pragma: no cover - shutdown races
            utils.debug('Web remote: serve loop ended: %s' % exc)

    def stop(self):
        server, self._server = self._server, None
        if server is None:
            return
        # Refuse new work first, then answer whatever is already waiting.
        # Otherwise a handler blocked on a job the loop will never run sits
        # there until its timeout, holding the connection open.
        self.commands.close()
        self.commands.abandon()
        try:
            server.shutdown()
            server.server_close()
        except Exception as exc:  # pragma: no cover - shutdown races
            utils.debug('Web remote: shutdown said %s' % exc)
        self._thread = None
        utils.log('Web remote: stopped')

    def running(self):
        return self._server is not None

    # -- what the page reads -----------------------------------------------

    def take_reading(self, states):
        """Keep what some devices said when something else asked them.

        The service's ten-minute sweep of the LAN lights, handed over rather
        than thrown away. Laid over what is known of the rest, like the
        beacons' poll. A device that said nothing keeps what it said last:
        a WiFi bulb misses a status request now and then without having gone
        anywhere, and blanking its card every time would be worse than a
        reading ten minutes old. Not counted as reading the house -- it is
        the LAN devices only -- so opening the remote still reads the rest.
        Only ever called on the loop's thread; the next pump redraws.
        """
        heard = dict((device_id, state) for device_id, state
                     in (states or {}).items() if state is not None)
        if not heard:
            return 0
        with self._lock:
            merged = dict(self._states)
            merged.update(heard)
            self._states = merged
        return len(heard)

    def current_snapshot(self):
        with self._lock:
            return self._snapshot

    def refresh(self, app):
        """Rebuild the snapshot. Only ever called on the loop's thread."""
        with self._lock:
            states = dict(self._states)
        try:
            fresh = snapshot(app, states=states,
                             allow_sequences=self.allow_sequences)
        except Exception as exc:
            utils.log('Web remote: could not build the snapshot: %s' % exc,
                      xbmc.LOGERROR)
            return False
        with self._lock:
            self._snapshot = fresh
            self._snapshot_at = time.time()
        return True

    # -- the loop's half of the queue --------------------------------------

    def pump(self, app, sleep_func=None, on_step=None, now=None):
        """Run everything the phone asked for. Returns how many jobs ran.

        Called from the service tick, which means it is also called from
        inside a sequence pause -- so the remote answers during an hour-long
        wait rather than going quiet until it ends. That re-entrancy is the
        point and is safe, because it is the same thread either way; the one
        thing it must not allow is a second sequence starting inside the
        first one's pause, which is what `sequence_running` is for.
        """
        moment = now or time.time()
        ran = 0
        while True:
            job = self.commands.take()
            if job is None:
                break

            if job.action == 'sequence' and self.sequence_running:
                # The rule the scheduler already follows: one sequence at a
                # time. This runs inside the first one's pause, so without
                # this the phone could start a second sequence that
                # interleaved its steps with the one already going.
                job.finish({'ok': False,
                            'message': 'A sequence is already running'})
                ran += 1
                continue

            if (job.action == 'states' and (job.params or {}).get('opened')
                    and moment - self._states_at < OPENED_FRESH):
                job.finish({'ok': True, 'fresh': True,
                            'message': 'Read %d seconds ago'
                                       % int(moment - self._states_at)})
                ran += 1
                continue

            # Before it runs, so a run that hangs is still on record, and
            # with who asked: what a phone did is otherwise invisible in
            # the log, and a sequence at a quarter to three is a question.
            asked = describe_job(job.action, job.params, app)
            if asked:
                utils.log('Web remote: %s asked for %s'
                          % (job.address or 'a phone', asked))

            claimed = job.action == 'sequence'
            if claimed:
                self.sequence_running = True
            try:
                # Whatever this switches was switched by the phone -- or by
                # the sequence or scene it ran, which say so inside. Fresh,
                # not nested: this runs inside a sequence's pause as well,
                # and the phone pressed then is not that sequence.
                with _sender(app, 'the speed dial' if job.action == 'dial'
                             else 'the phone'):
                    result = perform(app, job.action, job.params,
                                     sleep_func=sleep_func, on_step=on_step)
            except Exception as exc:
                # A failing light must never take the service down, and must
                # never leave the phone waiting for an answer that is not
                # coming.
                utils.log('Web remote: %s failed: %s' % (job.action, exc),
                          xbmc.LOGERROR)
                result = {'ok': False, 'message': str(exc)}
            finally:
                if claimed:
                    self.sequence_running = False

            states = result.pop('states', None)
            if states is not None:
                with self._lock:
                    self._states = states
                    self._states_at = moment
            # A read of some devices, laid over what is known of the rest:
            # the beacons' poll must not blank every light on the Home tab.
            update = result.pop('states_update', None)
            if update:
                with self._lock:
                    merged = dict(self._states)
                    merged.update(update)
                    self._states = merged
            job.finish(result)
            ran += 1

        if ran or moment - self._snapshot_at >= SNAPSHOT_SECONDS:
            self.refresh(app)
        return ran


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------
#
# One file, start to finish: no stylesheet to fetch, no framework, no font,
# no icon. Partly because there is nothing to serve them from -- this is a
# service thread in a media player, not a web host -- and partly because a
# page that loads nothing from anywhere else cannot leak the address of this
# box to anywhere else either, which is the whole reason for the strict policy
# header that goes out with it.
#
# Everything the page draws comes from /api/state, so nothing about the house
# is baked in here and a new device needs no change to this string. Names go
# in through textContent rather than innerHTML: a light is called whatever the
# Govee app says it is called, and one called `<img onerror=...>` should be a
# silly name rather than a way into the page.

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="referrer" content="no-referrer">
<meta name="theme-color" content="#0a0a0b">
<!-- Added to a tablet's home screen, these launch it without a browser
     wrapped around it. iOS reads the apple- ones and honours them over plain
     HTTP; Android reads the manifest. -->
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Paragon Home">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon.png">
<link rel="apple-touch-icon" href="/icon.png">
<title>Paragon Home</title>
<style>
/* The typeface ships with the add-on and is served from this box, so the page
   looks right on a LAN with no way out to the internet. */
@font-face {
  font-family: 'Paragon';
  font-weight: 500;
  font-style: normal;
  font-display: swap;
  src: url('/font/paragon-medium.woff2') format('woff2');
}
@font-face {
  font-family: 'Paragon';
  font-weight: 700;
  font-style: normal;
  font-display: swap;
  src: url('/font/paragon-bold.woff2') format('woff2');
}

:root {
  --bg: #0a0a0b;
  --card: #161619;
  --card-2: #1c1c21;
  --line: #2a2a30;
  --line-lit: #3a3a44;
  --orange: #ff5b1a;
  --orange-lit: #ff7f36;
  --red: #e01b24;
  /* The channel you are watching, in the colours Paragon TV's own selection
     wears. Sampled straight out of its ptvButtonFocus.png, which runs crimson
     pink at the left through red to orange at the right, and lifted a little
     because that texture is shown at full brightness on a television and
     these sit on a dark page. Used only by the television half. */
  --live-1: #ec0844;
  --live-2: #e0362c;
  --live-3: #ff6f1e;
  --live: linear-gradient(100deg,
      var(--live-1) 0%, var(--live-2) 45%, var(--live-3) 100%);
  --live-ink: #ff5c86;
  --text: #f2f2f4;
  --muted: #8b8b93;
  --dim: #5f5f68;
  /* Secondary text sitting on the ember band. --dim is fine against the page
     but only reaches 2.5:1 against the warm part of a card, which is under
     the 3:1 floor for text you are meant to be able to read -- and the
     schedule under a sequence name is exactly what gets read from across a
     room. */
  --sub: #a2938f;
  --hot: linear-gradient(100deg, #ff6a1f 0%, #e0202a 100%);
  /* The wash every panel carries: dark in the top-left corner, warming
     through an ember band around two thirds across, cooling again at the far
     edge. A flat diagonal rather than a glow, because a radial bloom is sized
     against the element it sits in -- so the small device cards looked right
     and the tall ones turned into a brown smear.

     Opaque stops rather than a tint over a base colour: a translucent orange
     over near-black grey desaturates into mud, where naming the colours
     outright keeps the ember an ember. */
  --wash: linear-gradient(118deg,
      #16141a 0%, #1d1519 32%, #3f1b1a 66%, #2c1619 85%, #17131b 100%);
  --display: 'Paragon', 'Saira Condensed', 'Oswald', 'Roboto Condensed',
             'Arial Narrow', sans-serif;
  --body: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
}

* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
/* An explicit display beats the hidden attribute, and several rules below set
   one -- so this has to win, or a hidden block shows up empty. */
[hidden] { display: none !important; }

body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--body);
  font-size: 15px;
  line-height: 1.45;
  min-height: 100vh;
}

/* The slashes. Bold diagonals in the gutters, faint behind the content, which
   is what the rest of the Paragon apps look like. Pure gradient: an image
   would be another thing to serve and another thing to get wrong. */
body::before {
  content: '';
  position: fixed;
  inset: -25% -15%;
  z-index: -2;
  background: repeating-linear-gradient(114deg,
      transparent 0 44px,
      rgba(224, 26, 36, .60) 44px 58px,
      transparent 58px 74px,
      rgba(255, 91, 26, .34) 74px 81px,
      transparent 81px 148px,
      rgba(150, 18, 24, .55) 148px 170px,
      transparent 170px 214px,
      rgba(255, 60, 30, .18) 214px 220px,
      transparent 220px 300px);
  -webkit-mask-image: linear-gradient(90deg, #000 0%, rgba(0,0,0,.14) 30%,
                                      rgba(0,0,0,.14) 70%, #000 100%);
  mask-image: linear-gradient(90deg, #000 0%, rgba(0,0,0,.14) 30%,
                              rgba(0,0,0,.14) 70%, #000 100%);
}
/* Darkens the slashes towards the bottom so a long page does not turn into
   wallpaper, and keeps text over them readable. */
body::after {
  content: '';
  position: fixed;
  inset: 0;
  z-index: -1;
  background: linear-gradient(180deg, rgba(10,10,11,.30) 0%,
                              rgba(10,10,11,.72) 55%, rgba(10,10,11,.88) 100%);
}

/* -- type ---------------------------------------------------------------- */

h1, h2, .display, button, .label, .tag {
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  letter-spacing: 1.4px;
}

h1 { font-size: 26px; margin: 0; letter-spacing: 1.6px; }
h2 { font-size: 14px; margin: 0; color: var(--text); letter-spacing: 2px; }

.label {
  font-size: 11px;
  color: var(--muted);
  letter-spacing: 1.6px;
  font-weight: 700;
}

.stat {
  font-family: var(--display);
  font-weight: 700;
  font-size: 34px;
  line-height: 1;
  color: var(--orange);
  letter-spacing: .5px;
}
.stat .unit { font-size: 16px; color: var(--muted); margin-left: 2px; }

/* -- chrome -------------------------------------------------------------- */

.bar {
  position: sticky;
  top: 0;
  z-index: 10;
  background: rgba(9, 9, 10, .93);
  border-bottom: 1px solid var(--line);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  padding: 12px 16px calc(12px + env(safe-area-inset-top)) 16px;
  padding-top: max(12px, env(safe-area-inset-top));
}
.bar::after {
  content: '';
  display: block;
  height: 2px;
  background: var(--hot);
  margin: 12px -16px -13px -16px;
}
.bar-in {
  max-width: 1680px;
  margin: 0 auto;
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}
.bar-in .status { flex: 1 1 200px; margin: 0; }
/* On a phone the bar has no room for a status beside the wordmark, so it
   takes a line of its own -- and gives that line back when it has nothing to
   say, rather than leaving the header two rows tall over an empty strip. */
@media (max-width: 859px) {
  .bar-in .status { order: 3; flex: 1 1 100%; }
}
.status:empty { min-height: 0; margin: 0; padding: 0; border-left: 0; }
.barside { display: flex; align-items: center; gap: 10px; margin-left: auto; }

/* PARAGON HOME, with the slash mark the rest of the family carries. */
.mark { display: flex; align-items: center; gap: 9px; min-width: 0; }
.slashes {
  width: 20px; height: 22px; flex: none;
  background: repeating-linear-gradient(114deg,
      var(--orange) 0 3px, transparent 3px 7px);
}
.wordmark { white-space: nowrap; }
.wordmark .b { color: var(--orange); }

/* The deck. A phone gets one column and scrolls; a 16:9 tablet gets the
   width it actually has and each column scrolls on its own, so the panel on
   the wall never moves under the finger that is reaching for it. */
.wrap {
  /* width before max-width, and both before the auto margins. On a wide
     screen this sits inside a flex column, and an auto margin stops a flex
     item stretching -- so without the explicit width it shrinks to fit its
     contents. It has never shown here because a houseful of devices makes
     wide enough content to fill the screen anyway; a house with three would
     have found the page stranded in a ribbon down the middle. */
  width: 100%;
  max-width: 680px;
  margin: 0 auto;
  padding: 14px 16px calc(30px + env(safe-area-inset-bottom));
}
.deck { display: grid; grid-template-columns: 1fr; gap: 14px; }
.pane { min-width: 0; }
.pane > section:first-child { margin-top: 0; }

.meta {
  display: flex; align-items: center; gap: 8px;
  flex-wrap: wrap; margin: 14px 0 2px;
}
.tag {
  font-size: 10px; letter-spacing: 1.4px; color: var(--dim);
}
.badge {
  display: inline-block;
  font-family: var(--display);
  text-transform: uppercase;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 1.4px;
  color: var(--orange);
  border: 1px solid rgba(255, 91, 26, .45);
  background: rgba(255, 91, 26, .08);
  border-radius: 2px;
  padding: 3px 8px;
}

/* -- sections ------------------------------------------------------------ */

section { margin-top: 26px; }
.head { display: flex; align-items: center; gap: 10px; margin-bottom: 11px; }
.head .nick {
  width: 12px; height: 14px; flex: none;
  background: repeating-linear-gradient(114deg,
      var(--orange) 0 3px, transparent 3px 6px);
}
/* A section heading is a button as well as a heading, so it needs every one
   of the button rules above taken back off it. */
button.head {
  width: 100%;
  background: none;
  border: 0;
  border-radius: 0;
  padding: 0;
  min-height: 0;
  text-align: left;
  cursor: pointer;
}
button.head:active { background: none; border-color: transparent; }
.head .caret {
  width: 8px; height: 8px; flex: none;
  margin: -3px 2px 0 2px;
  border-right: 2px solid var(--muted);
  border-bottom: 2px solid var(--muted);
  transform: rotate(45deg);
  transition: transform .15s ease;
}
button.head[aria-expanded="true"] .caret {
  transform: rotate(-135deg);
  margin-top: 3px;
}
.head .rule { flex: 1; height: 1px; background: var(--line); }
/* Beside the heading rather than out at the far end of the rule: at the end
   of a column that scrolls, the scrollbar was slicing it in half. */
.head .count {
  font-family: var(--display); font-size: 11px; font-weight: 700;
  letter-spacing: 1.4px; color: var(--dim); margin-left: -4px;
}

/* -- surfaces ------------------------------------------------------------ */

.card {
  position: relative;
  background-color: var(--card);
  background-image: var(--wash);
  border: 1px solid var(--line);
  border-radius: 3px;
  padding: 14px;
}
/* The bright top edge every panel in the Paragon apps wears. */
.card::before {
  content: '';
  position: absolute;
  left: -1px; right: -1px; top: -1px;
  height: 2px;
  background: var(--hot);
  border-radius: 3px 3px 0 0;
}
.card.plain::before { display: none; }
/* A device that reports itself on is filled with the gradient the Start
   Paragon TV button wears, so on and off are told apart across a room rather
   than by an edge two pixels tall. The edge goes, because the whole card is
   the signal.

   Everything on it inverts to the near-black the lit channel card uses, for
   the reason measured there: white is 2.9:1 on the orange end, under the
   floor, where this is 7.2:1 and still 4.9:1 at the red. The readout and the
   slider were orange, which on this ground is nothing at all. Its buttons
   keep their own dark fill and need nothing. */
.card.dev.lit { background-image: var(--hot); }
.card.dev.lit::before { display: none; }
.card.dev.lit,
.card.dev.lit .label,
.card.dev.lit .state.on,
.card.dev.lit .stat,
.card.dev.lit .stat .unit,
.card.dev.lit .stat .told,
.card.dev.lit .empty { color: #1c0a04; }
.card.dev.lit input[type=range] { accent-color: #1c0a04; }

.grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 9px; }
.stack { display: flex; flex-direction: column; gap: 9px; }
.row { display: flex; gap: 9px; }
.row > * { flex: 1; }

/* -- controls ------------------------------------------------------------ */

button {
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  font-size: 14px;
  letter-spacing: 1.5px;
  color: var(--text);
  background: var(--card-2);
  border: 1px solid var(--line);
  border-radius: 3px;
  padding: 13px 14px;
  min-height: 46px;
  cursor: pointer;
  text-align: center;
  transition: border-color .12s, background .12s;
}
button:active { border-color: var(--orange); background: #24242a; }
button.hot {
  background: var(--hot);
  border-color: transparent;
  color: #fff;
}
button.hot:active { filter: brightness(1.14); }
button.ghost {
  background: none;
  border-color: var(--line);
  color: var(--muted);
  font-size: 12px;
  min-height: 38px;
  padding: 9px 12px;
}
button.wide { width: 100%; }

/* The speed dial: one key per row, full width, at every size.

   Two columns fitted more on a screen and made every label wrap -- "Sequence:
   All Blinds Open" came out over two lines in half the width available. A row
   gives the name the whole width, so it reads in one line at a glance, which
   is the entire job of a speed dial.

   The number sits to the left of the name rather than above it, kept in a
   fixed column so the names line up with each other down the page. It is there
   because the position is the thing worth learning -- a slot's number never
   moves. */
/* -- the network --------------------------------------------------------- */

.netcheck { color: var(--muted); font-size: 12px; margin: 0 0 10px; }
.netrow .nethead {
  display: flex; justify-content: space-between; align-items: baseline;
  gap: 10px;
}
.netrow .name { font-weight: 600; min-width: 0; overflow-wrap: anywhere; }
.netrow .netstate {
  flex: none; font-family: var(--display); font-weight: 700;
  font-size: 12px; letter-spacing: 1.4px; text-transform: uppercase;
  color: var(--muted);
}
.netrow.up .netstate { color: var(--text); }
.netrow.missed .netstate { color: var(--orange); }
.netrow.down { border-color: var(--red); }
.netrow.down .netstate { color: var(--red); }
.netrow .nettext { color: var(--sub); font-size: 13px; margin-top: 4px;
                   overflow-wrap: anywhere; }
.netrow .where { color: var(--dim); font-size: 12px; letter-spacing: 1px;
                 margin-top: 3px; }
.nethistory .netline {
  font-size: 13px; color: var(--sub); padding: 7px 0;
  border-bottom: 1px solid var(--line); overflow-wrap: anywhere;
}
.netnone { color: var(--muted); font-size: 13px; margin: 0; }

/* -- beacons ------------------------------------------------------------- */

.beacon .now { margin-top: 4px; }
.beacon .now.on { color: var(--orange); }
.beacon .meter {
  height: 4px; border-radius: 2px; background: var(--line);
  margin: 14px 0 6px;
  overflow: hidden;
}
.beacon .meter > span {
  display: block; height: 4px; width: 0; background: var(--hot);
  border-radius: 2px;
}
.beacon .times {
  display: flex; justify-content: space-between;
  font-size: 12px; color: var(--muted);
  margin-bottom: 12px;
}
.beacon .clips { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 12px; }
.beacon .clips button { flex: 0 1 auto; }
/* The songs start on a line of their own under a heading, rather than
   running on from the last phrase. The heading is a button that folds them,
   with the same caret the section headings wear. */
.beacon .clips .songs {
  flex-basis: 100%; margin: 8px 0 0; padding: 0; min-height: 0;
  background: none; border: 0; text-align: left; cursor: pointer;
  display: flex; align-items: center; gap: 8px;
}
.beacon .clips .songs .count { color: var(--dim); }
.beacon .clips .songs .caret {
  width: 7px; height: 7px; margin-top: -3px;
  border-right: 2px solid var(--muted); border-bottom: 2px solid var(--muted);
  transform: rotate(45deg); transition: transform .15s ease;
}
.beacon .clips .songs[aria-expanded="true"] .caret {
  transform: rotate(-135deg); margin-top: 3px;
}
.beacon .clips .shelf { display: flex; flex-wrap: wrap; gap: 9px;
                        flex-basis: 100%; }
.beacon .clips button.playing { border-color: var(--orange); color: var(--orange); }
.beacon .where { color: var(--sub); font-size: 12px; letter-spacing: 1px;
                 margin-top: 3px; }
.beacon .noctl { color: var(--muted); font-size: 12px; margin: 10px 0 0; }

.dialgrid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
}
.dialkey {
  display: flex;
  flex-direction: row;
  align-items: center;
  gap: 14px;
  min-height: 66px;
  padding: 12px 16px;
  text-align: left;
  background-color: var(--card);
  background-image: var(--wash);
  overflow: hidden;
}
.dialkey:active { background-color: #1d1d22; }
.dialnum {
  flex: 0 0 auto;
  min-width: 14px;
  font-family: var(--display);
  font-size: 14px;
  font-weight: 700;
  letter-spacing: 1.4px;
  color: var(--orange);
}
.diallabel {
  flex: 1 1 auto;
  min-width: 0;
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  font-size: 17px;
  letter-spacing: 1.2px;
  line-height: 1.2;
  color: var(--text);
}

/* A scene or sequence: a panel you press, with the same lit top edge. */
button.tile {
  position: relative;
  text-align: left;
  padding: 15px 14px 14px;
  background-color: var(--card);
  background-image: var(--wash);
  overflow: hidden;
}
button.tile:active { background-color: #1d1d22; }
button.tile::before {
  content: '';
  position: absolute;
  left: 0; top: 0; right: 0;
  height: 2px;
  background: var(--hot);
  opacity: .85;
}
button.tile .sub {
  display: block;
  font-size: 10px;
  font-weight: 500;
  letter-spacing: 1.3px;
  color: var(--sub);
  margin-top: 5px;
}
/* A sequence part way through a long pause: the same filled ember the live
   channel wears in the television half. The two mean the same thing -- this
   is the one that is going right now -- so they are drawn the same way, and
   the lit edge is dropped because the whole tile is the signal. The wait is
   spelled out underneath rather than left to the colour alone.

   Ink inverted to the same near-black the lit channel card uses. Measured on
   this gradient rather than assumed: white is 2.9:1 at the orange end, under
   the floor even for large text, where #1c0a04 is 6.7:1. At the red end the
   two swap, 4.8:1 against 4.0:1 -- so the sub line is short of 4.5:1 where the
   gradient is reddest. Nothing fixes that by ink alone: pure black only
   reaches 4.4:1 there. Left as it is so this reads as one thing with the lit
   channel card, which makes exactly the same trade, and because the wait is
   also written in the menus and logged. */
/* A deadbolt. Given its own edge so a door does not read as another lamp in
   the list, and a jammed bolt takes the red the page already uses for a
   failure, because that is what it is. */
.card.dev.bolt::before { background: var(--orange); opacity: .9; }
.card.dev.jammed::before { background: #ff5f5f; opacity: 1; }
.card.dev.jammed .state { color: #ff5f5f; }
.lockbtn { font-weight: 700; }
/* Not styled as a warning -- it is a thing you meant to press -- but set apart
   from Lock so the two are not two identical buttons a letter apart. */
.unlockbtn { font-weight: 700; border-color: var(--live-ink); }

/* The marker on a number we set rather than read. Quiet enough not to compete
   with the number, present enough to stop it reading as measured fact. */
.stat .told {
  font-family: var(--display);
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 1.2px;
  text-transform: uppercase;
  color: var(--dim);
  margin-left: 5px;
  vertical-align: 2px;
}

/* Its last run had a failure in it. The edge only -- the tile is still a
   button you press, not an error message. */
button.tile.lastfailed::before { background: #ff5f5f; opacity: 1; }
button.tile.lastfailed .sub { color: #ff5f5f; }

/* When the schedule next runs a sequence by itself, under what it did last.
   Struck through while that run is to be skipped, so a glance says it will
   not happen without reading the word. */
button.tile .next {
  display: block;
  font-size: 10px;
  font-weight: 500;
  letter-spacing: 1.3px;
  color: var(--orange-lit);
  margin-top: 3px;
}
button.tile .next.skipping { color: var(--sub); text-decoration: line-through; }
/* Held for its menu, a tile must not select its text or open the phone's own
   long-press menu instead. */
button.tile { -webkit-user-select: none; user-select: none;
              -webkit-touch-callout: none; }

/* The emergency stop. Red and full width, above everything on the Home tab
   and outside the sections, so folding one can never hide it. Held, it goes
   amber and says until when, and a tap lets go. */
button.stopall {
  display: block;
  width: 100%;
  margin: 0 0 14px;
  padding: 13px 14px;
  background: #b3121b;
  color: #fff;
  border: 1px solid #e01b24;
  border-radius: 10px;
  letter-spacing: 2px;
}
button.stopall.held { background: #3a2a0c; border-color: #f0a020;
                      color: #f6c35a; }

/* The menu a held tile opens: one offer and a way out, over a dimmed page. */
.veil {
  position: fixed;
  inset: 0;
  z-index: 20;
  background: rgba(10, 10, 11, .72);
  display: flex;
  align-items: flex-end;
  justify-content: center;
  padding: 16px;
}
.sheet {
  width: 100%;
  max-width: 440px;
  background-color: var(--card);
  background-image: var(--wash);
  border: 1px solid var(--line-lit);
  border-radius: 14px;
  padding: 18px 16px 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.sheet .sub { color: var(--sub); font-size: 12px; margin: 0 0 4px; }
.sheet button { width: 100%; }

button.tile.waiting { background-image: var(--hot); }
button.tile.waiting::before { display: none; }
button.tile.waiting,
button.tile.waiting .sub { color: #1c0a04; }

input[type=password] {
  width: 100%;
  font-family: var(--display);
  font-size: 24px;
  font-weight: 700;
  line-height: 1.1;
  letter-spacing: 10px;
  text-align: center;
  text-indent: 10px;
  color: var(--text);
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 3px;
  padding: 12px;
  margin: 7px 0 14px;
}
input[type=password]:focus { outline: none; border-color: var(--orange); }

input[type=range] {
  width: 100%;
  accent-color: var(--orange);
  height: 34px;
  background: none;
}
input[type=color] {
  width: 44px; height: 40px; flex: none;
  padding: 0;
  background: var(--card-2);
  border: 1px solid var(--line);
  border-radius: 3px;
  cursor: pointer;
}
input[type=color]::-webkit-color-swatch-wrapper { padding: 4px; }
input[type=color]::-webkit-color-swatch { border: none; border-radius: 2px; }
input[type=color]::-moz-color-swatch { border: none; border-radius: 2px; }

.swatches { display: flex; flex-wrap: wrap; gap: 9px; }
.swatch {
  width: 40px; height: 40px; min-height: 0;
  padding: 0; flex: none;
  border-radius: 50%;
  border: 2px solid rgba(255, 255, 255, .14);
}
.swatch:active { border-color: var(--text); }

/* -- devices ------------------------------------------------------------- */

.dev { margin-bottom: 9px; }
.dev .name {
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  font-size: 16px;
  letter-spacing: 1.2px;
}
.dev .state { margin-top: 2px; }
.dev .state.on { color: var(--orange); }
.dev .controls { display: flex; gap: 8px; margin-top: 12px; }
.dev .controls button { flex: 1; font-size: 12px; padding: 10px 8px;
                        min-height: 40px; }
.dev .dim { display: flex; align-items: center; gap: 12px; margin-top: 4px; }
.dev .dim .stat { font-size: 22px; min-width: 54px; }
/* The codes a blaster has been taught. A grid rather than a row: there can be
   a handful or there can be thirty, and they are named whatever the remote
   they were learned from calls them. */
.dev .codes {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(104px, 1fr));
  gap: 8px;
  margin-top: 12px;
}
.dev .codes button {
  font-size: 12px; min-height: 42px; padding: 10px 8px;
  letter-spacing: 1.1px;
}
/* --sub, not --dim: this line sits on the warm part of a card like the
   schedule under a sequence does, and --dim does not clear 3:1 there. */
.dev .empty { margin-top: 10px; color: var(--sub); }

/* -- status -------------------------------------------------------------- */

.status {
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  font-size: 11px;
  letter-spacing: 1.6px;
  color: var(--muted);
  min-height: 18px;
  margin: 14px 0 0;
  padding-left: 10px;
  border-left: 2px solid var(--line);
}
/* Working and whatever came of it are one colour: the page's orange. They are
   never on screen together -- "Working" is replaced by the result -- so one
   colour reads as one action carrying through rather than two unrelated
   states, and it is the orange the rest of the remote is built from.

   Failure stays red, and stays far enough away to be read as a different
   answer: dE76 31.9 from this orange, where anything over about 10 is plainly
   a different colour. Measured because the two share a red channel at full,
   and eyeballing hex is how a warning ends up looking like a success. Both
   clear the contrast floor on the bar -- orange 6.4:1, red 6.7:1. */
.status.good,
.status.busy { color: var(--orange); border-left-color: var(--orange); }
.status.bad { color: #ff5f5f; border-left-color: #ff5f5f; }

footer {
  display: flex; gap: 9px; flex-wrap: wrap;
  margin-top: 22px; padding-top: 16px;
  border-top: 1px solid var(--line);
}
footer button { flex: 1 1 auto; }

/* -- signing in ---------------------------------------------------------- */

#login { max-width: 380px; margin: 0 auto; padding: 16vh 20px 40px; }
#login .mark { justify-content: center; margin-bottom: 22px; }
#login .slashes { width: 26px; height: 30px; }
#login h1 { font-size: 30px; }
#login .lede {
  text-align: center; color: var(--muted); font-size: 13px; margin: 0;
}
#login .status { text-align: left; margin-top: 14px; }

/* Two columns once there is room for them, three on a 1080p panel. minmax(0)
   on every track: a grid column defaults to min-content, and one long device
   name would otherwise push the whole column wider than its share. */
@media (min-width: 860px) {
  .wrap { max-width: 1680px; padding-left: 22px; padding-right: 22px; }
  .deck { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 20px; }
}
/* Three panes do not divide into two columns: left to itself the devices
   pane drops to a second row and leaves half the screen empty. So the tall
   pane -- scenes and sequences -- takes the left column outright and the
   other two stack down the right. */
@media (min-width: 860px) and (max-width: 1179px) {
  .pane:nth-child(1) { grid-row: 1 / span 2; }
}
@media (min-width: 1180px) {
  .deck {
    grid-template-columns: minmax(0, 1.12fr) minmax(0, .92fr) minmax(0, 1.1fr);
  }
}

/* Wide and short is a wall panel, not a document: the header stays put, the
   columns take the rest of the height, and each one scrolls inside itself.
   `hidden` still wins over these display rules -- that is what the
   !important on [hidden] near the top is for. */
@media (min-width: 860px) and (max-width: 1179px) and (min-height: 460px) {
  .deck { grid-template-rows: minmax(0, 1fr) minmax(0, 1fr); }
}

@media (min-width: 860px) and (min-height: 460px) {
  html, body { height: 100vh; overflow: hidden; }
  html, body { height: 100dvh; }
  #remote { display: flex; flex-direction: column; height: 100%; }
  .wrap { flex: 1; min-height: 0; display: flex; flex-direction: column;
          padding-bottom: 18px; }
  /* The tab panels have to carry the height down.
     .wrap is a flex column whose child takes the rest of the screen, and the
     deck used to be that child. Putting a panel in between broke the chain:
     `flex: 1` on the deck means nothing when its parent is a plain block, so
     the deck grew to the height of its contents, the pane's overflow-y never
     had a smaller box to scroll inside, and body's `overflow: hidden` simply
     cut off everything past the fold. Eighty-five channels, ten of them
     reachable.

     `display: flex` here is safe against `hidden`: the `[hidden]` rule near
     the top of this sheet is !important precisely so a display rule cannot
     un-hide something. */
  #homePanel, #tvPanel, #dialPanel, #beaconsPanel {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
  }
  .deck { flex: 1; min-height: 0; }
  /* The dial has no deck to take the rest of the height -- one column of
     full-width keys is the whole panel, and halving it into a two-column
     deck would make each key a quarter of a wall panel wide. So its pane
     takes the height directly. Without this the keys past the fold are
     unreachable on a short window: ten rows is taller than the two before
     it were, and body is overflow: hidden here. */
  #dialPanel > .pane, #beaconsPanel > .pane { flex: 1; min-height: 0; }
  .pane {
    overflow-y: auto;
    overscroll-behavior: contain;
    /* Clear of the scrollbar: the device count sits at the right end of a
       section heading and was being sliced in half by it. */
    padding-right: 14px;
    scrollbar-width: thin;
    scrollbar-color: var(--line-lit) transparent;
  }
  .pane::-webkit-scrollbar { width: 8px; }
  .pane::-webkit-scrollbar-thumb {
    background: var(--line-lit); border-radius: 4px;
  }
  .pane::-webkit-scrollbar-track { background: transparent; }
  .pane { display: flex; flex-direction: column; }
  /* Anchored to the bottom of its column, so the middle one reads as a
     finished panel rather than as content that ran out. */
  footer { margin-top: auto; }
}

/* Given real height, the scenes and sequences stretch to use it. A wall panel
   wants large targets, and six scenes clustered at the top of a column with
   four hundred pixels of nothing under them looks like a page that failed to
   load the rest of itself. Past a certain number they stop growing -- the
   tile keeps its minimum and the column scrolls instead. */
@media (min-width: 1180px) and (min-height: 620px) {
  #scenesBlock, #sequencesBlock {
    display: flex; flex-direction: column; min-height: 0;
  }
  /* The scenes take the height they need at a good size, and the sequences
     take whatever is left. Splitting the slack between both blocks instead
     opened a gap in the middle of the column, because a grid row will not
     grow past its cap however much room is going spare. */
  /* Both blocks take the height their contents want, and what is left over
     collects at the bottom of the column. Handing the slack to one of them
     instead only works while it is the lower of the two: a stretchy block on
     top pushes the other one down the screen and opens a gap in the middle.

     Both are sized against the height of the panel rather than fixed. At 1080
     they want to be generous; at 720 the same sizes would push the scenes off
     the bottom of the screen entirely. The plain value first is what a
     browser without clamp() falls back to. */
  #sequencesBlock, #scenesBlock { flex: 0 0 auto; }
  #sequences button { height: 150px; }
  #sequences button { height: clamp(96px, 15vh, 150px); }
  #scenes { grid-auto-rows: 150px; }
  #scenes { grid-auto-rows: clamp(86px, 13.5vh, 150px); }
}

/* Read from across the room, and tapped standing up. */
@media (min-width: 1180px) {
  body { font-size: 16px; }
  h1 { font-size: 30px; }
  h2 { font-size: 16px; }
  .slashes { width: 24px; height: 26px; }
  button { font-size: 16px; min-height: 54px; }
  button.tile { padding: 19px 17px; font-size: 19px; min-height: 86px; }
  button.tile .sub { font-size: 11px; margin-top: 7px; }
  /* Wider tiles so six scenes fill a column rather than huddling at the top
     of it, and so the label has room at arm's length. */
  .grid { grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); }
  .dev .name { font-size: 19px; }
  .dev .controls button { font-size: 14px; min-height: 46px; }
  .stat { font-size: 40px; }
  .swatch { width: 46px; height: 46px; }
  .label { font-size: 12px; }
}

@media (min-width: 560px) {
  .grid { grid-template-columns: repeat(auto-fill, minmax(148px, 1fr)); }
}

/* -- the two halves ------------------------------------------------------ */

/* Tabs rather than one long page: the lights and the television each want a
   screenful, and stacked they would mean scrolling past one to reach the
   other on the very panel that is meant to answer at a glance. */
.tabs { display: flex; gap: 6px; margin-left: 18px; }
.tabs button {
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  font-size: 12px;
  letter-spacing: 1.6px;
  color: var(--muted);
  background: none;
  border: 0;
  border-bottom: 2px solid transparent;
  border-radius: 0;
  padding: 6px 12px;
  min-height: 0;
  cursor: pointer;
}
.tabs button.on { color: var(--text); border-bottom-color: var(--orange); }
/* Five of them do not fit a phone in one line at that size: they wrap, a
   little tighter, rather than pushing the page sideways. */
@media (max-width: 559px) {
  .tabs { flex-wrap: wrap; gap: 2px; margin-left: 0; min-width: 0; }
  .tabs button { padding: 6px 8px; letter-spacing: 1px; }
}
/* Something is down: the tab says so in red, whichever tab is showing. */
.tabs button.alert { color: var(--red); }

/* -- where the two halves differ ---------------------------------------- */

/* `lit` means two things on this page, and they are not the same thing.
   On the lights it means a device reports itself on, and it is filled with
   the Start Paragon TV button's gradient. On the television it means the channel you are
   watching, and it wears the ember Paragon TV draws behind its own
   selection. Scoped to the panel rather than renamed, because within each
   half the word is right.

   Everything below is taken from Paragon TV's own remote unchanged, and only
   narrowed to #tvPanel. */
#tvPanel .card.lit { background-image: var(--hot); }
#tvPanel .card.lit::before { display: none; }

/* Everything on that card sits on a bright ground, so the ink inverts.
   Measured rather than assumed: white on the orange end of this gradient is
   2.9:1, under the floor even for large text, while this near-black is 7.2:1
   there and still 4.9:1 at the red end. */
#tvPanel .card.lit,
#tvPanel .card.lit .num,
#tvPanel .card.lit .who .name,
#tvPanel .card.lit .who .sub { color: #1c0a04; }

/* A logo is a picture and cannot be re-inked, and most of these wordmarks
   are white. The light behind them that makes a dark mark readable on a dark
   card becomes a shadow here, doing the same job the other way up. */
#tvPanel .card.lit .logo {
  filter: drop-shadow(0 1px 1px rgba(28, 10, 4, .65))
          drop-shadow(0 0 4px rgba(28, 10, 4, .45));
}

/* Two columns, not the lights' three: what is on wants width, because its
   height follows it. */
@media (min-width: 860px) {
  #tvPanel .deck { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
}

/* -- what is on ---------------------------------------------------------- */

/* The size you can read from a sofa, in the selection colours the television
   itself uses. Big enough that the gradient across it actually reads as one,
   which is the whole reason the number rather than the label carries it. */
.onair { text-align: center; padding: 24px 16px; }

/* The show's own artwork, behind the card rather than above it: a landscape
   still is decoration, and the channel number is the thing being read. Held
   down by a wash so white text stays white text over whatever the picture
   happens to be -- some of it is bright. */
.onair { position: relative; overflow: hidden; }
.onair .art {
  position: absolute;
  inset: 0;
  background-size: cover;
  background-position: center;
  opacity: .62;
  z-index: 0;
}
.onair .art::after {
  content: '';
  position: absolute;
  inset: 0;
  /* Weighted to the bottom, where the writing is, rather than spread evenly.
     An even wash has to be dark everywhere to survive the brightest still,
     which costs the picture exactly what showing it was for. This leaves the
     top of the frame nearly clear and puts the darkness under the text.

     It is measured against a daylight still, not a moody one: the same text
     over a sunlit lawn came out at 1.0:1 -- not hard to read, invisible. */
  background: linear-gradient(180deg, rgba(10,10,11,.12) 0%,
                              rgba(10,10,11,.38) 42%,
                              rgba(10,10,11,.80) 74%,
                              rgba(10,10,11,.93) 100%);
}
/* And the writing carries its own edge, because no scrim can be told what is
   behind it. The number has its own drop-shadow already -- and needs one
   rather than a text-shadow, see below. */
.onair.hasart .name, .onair.hasart .show {
  text-shadow: 0 1px 2px rgba(0, 0, 0, .95), 0 2px 10px rgba(0, 0, 0, .8);
}
.onair.hasart .show { color: #ddd2ce; }
.onair > *:not(.art) { position: relative; z-index: 1; }
/* A card with a picture behind it needs its own floor: the wash on .card is
   built for text, not for a still. */
.onair.hasart { background-image: none; background-color: #0d0c0e; }

/* Once there is room for it, the card takes the shape of the thing inside it.
   The artwork covers the card, and the card was as tall as its four lines of
   text -- about three and a half to one -- so a sixteen by nine still had a
   third of its height cut away, top and bottom. Give the card the still's own
   shape and the crop has nothing left to remove.

   Only where there is width to spend. On a phone the card is the full width
   of the screen and sixteen by nine would push everything below it off the
   bottom; that layout is right as it is. And only when there is a picture --
   an empty card held open to sixteen by nine is a hole. */
@media (min-width: 860px) {
  .onair.hasart {
    aspect-ratio: 16 / 9;
    display: flex;
    flex-direction: column;
    /* Sat at the foot of the frame, not across the middle of it. A still is
       usually composed around its centre -- that is where the faces are --
       and it is also where a scrim does the most damage. Both problems go
       away by moving the writing down to the edge. */
    justify-content: flex-end;
  }
}
.onair .num {
  font-family: var(--display);
  font-weight: 700;
  font-size: 82px;
  line-height: .9;
  color: var(--live-3);
  letter-spacing: 1px;
  /* Lifted off the artwork behind it. Three passes: a tight dark edge so the
     numeral has an outline against a busy still, and two softer ones for the
     drop.

     drop-shadow rather than text-shadow, and that is not a preference. A
     text shadow is painted above the element's background and below the
     text -- and with background-clip on the text, the gradient *is* that
     background, so the shadow lands on top of it and dulls the colour inside
     the numeral. drop-shadow works on what the element actually rendered, so
     the gradient stays as bright as it was. Rendered both to be sure. */
  /* Two tight passes rather than one: drop-shadow has no spread, so a
     thicker outline is made by stacking. The number sits over the brightest
     part of a channel tile -- these are posters, and they are meant to be
     loud -- where it measured 2:1 against the picture behind it. */
  filter: drop-shadow(0 0 3px rgba(0, 0, 0, .95))
          drop-shadow(0 1px 2px rgba(0, 0, 0, .95))
          drop-shadow(0 4px 8px rgba(0, 0, 0, .85))
          drop-shadow(0 10px 22px rgba(0, 0, 0, .6));
}
/* The gradient painted through the numeral itself. Guarded, and with a flat
   colour set above it, so a browser without background-clip on text shows an
   orange number rather than an invisible one.

   inline-block matters: a gradient is painted across the element's box, and
   this number's box was the full width of the card. One digit in the middle
   of seven hundred pixels samples a slice barely wider than the glyph, so it
   came out flat. Shrunk to the digit, the gradient spans the digit. */
@supports ((-webkit-background-clip: text) or (background-clip: text)) {
  .onair .num {
    display: inline-block;
    background-image: var(--live);
    -webkit-background-clip: text;
    background-clip: text;
    color: transparent;
  }
}
.onair .name {
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  font-size: 19px;
  letter-spacing: 1.6px;
  margin-top: 10px;
}
.onair .show { color: var(--sub); font-size: 14px; margin-top: 10px; }
.onair.off .num { color: var(--dim); font-size: 40px; letter-spacing: 3px; }
.onair.off .name { color: var(--muted); }
/* The bar is also the scrubber, so it needs to be something a thumb can hit.
   The bar itself stays four pixels; the padding around it is the target, and
   `content-box` keeps that padding from being drawn as bar. */
.progress {
  height: 4px; border-radius: 2px; background: var(--line);
  margin-top: 18px;
  position: relative;
  padding: 14px 0;
  background-clip: content-box;
  box-sizing: content-box;
  cursor: pointer;
  /* Or a drag along the bar scrolls the page instead of scrubbing. */
  touch-action: none;
}
.progress > span {
  display: block; height: 4px; background: var(--hot);
  border-radius: 2px;
}
/* The handle. Only while there is something to scrub. */
.progress .grip {
  position: absolute;
  top: 50%;
  width: 14px; height: 14px;
  margin: -7px 0 0 -7px;
  border-radius: 50%;
  background: var(--text);
  box-shadow: 0 1px 4px rgba(0, 0, 0, .7);
  pointer-events: none;
}
.progress.scrubbing .grip { transform: scale(1.35); }
.progress.scrubbing > span { background: var(--live); }

/* -- the remote ---------------------------------------------------------- */

.pad { padding: 12px 12px 8px; }
.pad > * + * { margin-top: 7px; }

/* The cross. Named areas rather than nth-child sums, so the shape is legible
   here and a key can be moved without renumbering the ones after it. */
.dpad {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  grid-template-areas:
    '.    up    .'
    'left ok    right'
    '.    down  .';
  gap: 8px;
  max-width: 330px;
  margin: 0 auto;
}
.dpad .up { grid-area: up; }
.dpad .left { grid-area: left; }
.dpad .ok { grid-area: ok; }
.dpad .right { grid-area: right; }
.dpad .down { grid-area: down; }

.keys { display: grid; gap: 8px; }
.keys.two { grid-template-columns: repeat(2, 1fr); }
.keys.three { grid-template-columns: repeat(3, 1fr); }
.keys.four { grid-template-columns: repeat(4, 1fr); }
.keys.six { grid-template-columns: repeat(6, 1fr); }
/* The field takes the room; Send takes what it needs. */
.typeRow { display: flex; gap: 8px; }
.typeRow input {
  flex: 1 1 auto;
  min-width: 0;
  font-family: var(--body);
  font-size: 16px;
  padding: 0 12px;
  min-height: 46px;
  color: var(--text);
  background: var(--bg);
  border: 1px solid var(--line-lit);
  border-radius: 3px;
}
.typeRow input:focus {
  outline: none;
  border-color: var(--orange);
}
.typeRow button { flex: 0 0 auto; padding-left: 22px; padding-right: 22px; }

/* Whole words rather than glyphs, so they get room to be read -- but three
   across, because nine of them in twos is five rows and the panel only has
   room for three. */
.keys.jobs { grid-template-columns: repeat(3, 1fr); }
.keys.jobs button.key { font-size: 12px; min-height: 44px; }
/* The one that takes the box away with it. Not shouting -- just not the same
   as the six beside it. */
.keys.jobs button.key.grave { border-color: rgba(224, 27, 36, .55); }
/* Dimmed while the television is on: there, and plainly not for now. */
.keys.jobs button.key.waits { opacity: .38; cursor: not-allowed; }

/* Sized for a thumb on a wall panel, not a mouse -- and no larger, because
   the whole remote has to sit under the artwork without either of them being
   pushed off the bottom of a 1080-high panel. */
button.key {
  min-height: 46px;
  padding: 8px 5px;
  font-size: 12px;
  letter-spacing: .8px;
}
.dpad button.key { min-height: 54px; font-size: 17px; }
.dpad .ok { font-size: 15px; }
/* Pressed state matters more here than anywhere else on the page: these are
   the buttons someone taps twenty times in a row, and without an answer they
   tap again thinking it missed. */
button.key:active { background: var(--card-2); border-color: var(--orange); }
/* The keys that do something when held. A phone would otherwise take a long
   touch for text to select or a page to scroll, and cancel the hold. */
.dpad button.key, button.key[data-press="volumeup"],
button.key[data-press="volumedown"] {
  touch-action: none;
  -webkit-touch-callout: none;
  -webkit-user-select: none;
  user-select: none;
}
.hint {
  margin: 0;
  font-size: 10px;
  line-height: 1.4;
  letter-spacing: .6px;
  color: var(--dim);
  text-align: center;
}
button.key.lit { border-color: var(--orange); color: var(--orange); }
/* Quiet under On now while the television is at the quiet level, Louder
   while it is at the normal one: lit the way the channel you are watching
   is, the same fill and the same near-black ink on it. Its own class rather
   than `lit`, which a press flashes on and off -- a press would otherwise
   put the light out until the next read. */
#tv_tuneRow button.on {
  background: var(--hot);
  border-color: transparent;
  color: #1c0a04;
}

/* -- the channel list ---------------------------------------------------- */

/* A channel: the number leading, what is on it beside, and the one that is
   on wearing the selection colours Paragon TV uses for the same thing. */
button.chan {
  display: flex; align-items: center; gap: 12px;
  padding: 12px 14px; width: 100%; text-align: left;
  letter-spacing: normal; min-height: 0;
}
/* Centred rather than on the baseline: a logo's baseline is its bottom edge,
   so baselines put the number level with the foot of the logo on the rows
   that have one and level with the name on the rows that do not. */
.chan { display: flex; align-items: center; gap: 12px; padding: 12px 14px; }
.chan .num {
  font-family: var(--display);
  font-weight: 700;
  font-size: 22px;
  color: var(--orange);
  min-width: 42px;
  letter-spacing: .5px;
}
/* No colour of its own: on the ember card the number is white like the rest
   of that row, and it is the card that says which channel is on. */
.chan .who { min-width: 0; }
.chan .who .name {
  font-family: var(--display);
  text-transform: uppercase;
  font-weight: 700;
  font-size: 15px;
  letter-spacing: 1.1px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.chan .who .sub {
  font-family: var(--display);
  text-transform: uppercase;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 1.3px;
  color: var(--sub);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chan .who { flex: 1; }

/* The channel's own logo where its name would be, the way the EPG shows it.
   These are wordmarks on transparent with a good deal of empty space around
   them, so the box is taller than the text it ends up drawing. Left-aligned
   on its own line so a wide wordmark and a narrow one still start in the
   same place as the names of the channels that have no logo at all. */
.chan .logo {
  display: block;
  height: 34px;
  width: auto;
  max-width: 100%;
  object-fit: contain;
  object-position: left center;
  /* Most of these wordmarks are white, but a few are nearly black -- Paragon
     TV shows them on its own dark grid and they are hard to read there too.
     A faint light behind the mark rescues those without touching the white
     ones, which have nothing darker than themselves to stand out against. */
  filter: drop-shadow(0 0 1px rgba(255, 255, 255, .5))
          drop-shadow(0 0 4px rgba(255, 255, 255, .22));
}
</style>
</head>
<body>

<div id="login" hidden>
  <div class="mark">
    <span class="slashes"></span>
    <h1 class="wordmark">Paragon <span class="b">Home</span></h1>
  </div>
  <p class="lede">Settings &rarr; Remote on the Kodi box has the PIN.</p>
  <p class="label" style="margin:26px 0 0">Enter PIN</p>
  <input id="pin" type="password" inputmode="numeric" autocomplete="one-time-code" maxlength="12">
  <button id="signin" class="hot wide">Sign in</button>
  <p class="status" id="loginerror"></p>
</div>

<div id="remote" hidden>
  <div class="bar">
    <div class="bar-in">
      <div class="mark">
        <span class="slashes"></span>
        <h1 class="wordmark">Paragon <span class="b">Home</span></h1>
      </div>
      <div class="tabs" id="tabs" hidden>
        <button data-tab="home" class="on">Home</button>
        <button data-tab="dial" id="dialTab" hidden>Dial</button>
        <button data-tab="beacons" id="beaconsTab" hidden>Beacons</button>
        <button data-tab="network" id="networkTab" hidden>Network</button>
        <button data-tab="tv" id="tvTab" hidden>TV</button>
      </div>
      <p class="status" id="status"></p>
      <div class="barside">
        <span class="tag" id="version"></span>
        <span class="badge" id="badge" hidden></span>
        <button class="ghost" id="fullscreen" hidden>Full screen</button>
        <button class="ghost" id="signout">Sign out</button>
      </div>
    </div>
  </div>

  <div class="wrap">
   <div id="homePanel">
   <button id="stopAll" class="stopall" hidden>Stop all sequences</button>
   <div class="deck">

    <div class="pane">
    <section id="sequencesBlock" hidden>
      <button class="head" id="sequencesHead" aria-expanded="true">
        <span class="nick"></span><h2>Sequences</h2><span class="rule"></span><span class="caret"></span>
      </button>
      <div class="stack" id="sequences"></div>
    </section>

    <section id="scenesBlock" hidden>
      <button class="head" id="scenesHead" aria-expanded="true">
        <span class="nick"></span><h2>Scenes</h2><span class="rule"></span><span class="caret"></span>
      </button>
      <div class="grid" id="scenes"></div>
    </section>
    </div>

    <div class="pane">
    <section id="allBlock" hidden>
      <button class="head" id="allHead" aria-expanded="true">
        <span class="nick"></span><h2>All lights</h2><span class="rule"></span><span class="caret"></span>
      </button>
      <div class="card" id="allBody">
        <div class="row">
          <button data-act="on">On</button>
          <button data-act="off">Off</button>
          <button data-act="toggle">Toggle</button>
        </div>
        <p class="label" style="margin:16px 0 0">Brightness</p>
        <div class="dev dim">
          <span class="stat" id="allBrightValue">60<span class="unit">%</span></span>
          <input type="range" id="allBright" min="1" max="100" value="60" aria-label="Brightness">
        </div>
        <p class="label" style="margin:10px 0 9px">Colour</p>
        <div class="swatches" id="palette"></div>
        <p class="label" style="margin:16px 0 9px">White</p>
        <div class="row">
          <button data-temp="2700">Warm</button>
          <button data-temp="4000">Neutral</button>
          <button data-temp="5600">Cool</button>
        </div>
      </div>
    </section>

    <footer>
      <button class="ghost" id="reread">Read the lights</button>
      <button class="ghost" id="rediscover">Search for devices</button>
    </footer>
    </div>

    <div class="pane" id="devices"></div>

   </div>
   </div>

   <!-- The speed dial, on its own tab. Only there once a slot is filled.
        The .pane is not decoration: on a wall panel the page itself does not
        scroll, so whatever holds the keys has to be the thing that does. -->
   <div id="dialPanel" hidden>
    <div class="pane">
    <section>
      <h2 class="eyebrow">Speed dial</h2>
      <div class="dialgrid" id="dial"></div>
    </section>
    </div>
   </div>

   <!-- The beacons, on their own tab: one card per Raspberry Pi with a
        speaker on it, with what it is playing, pause, stop, volume and its
        clips. Only there once a search has found one. -->
   <div id="beaconsPanel" hidden>
    <div class="pane">
    <section>
      <h2 class="eyebrow">Beacons</h2>
      <div class="stack" id="beacons"></div>
    </section>
    </div>
   </div>

   <!-- The network watch: everything the master asks once a minute, inside
        out, how each is, and what dropped and for how long. Only on the
        master, once the watch has had its first round. -->
   <div id="networkPanel" hidden>
    <div class="pane">
    <section>
      <h2 class="eyebrow">Network</h2>
      <p class="netcheck" id="netChecked"></p>
      <div class="stack" id="netList"></div>
    </section>
    <section>
      <h2 class="eyebrow">History</h2>
      <div class="nethistory" id="netHistory"></div>
      <p class="netnone" id="netNoHistory" hidden>Nothing has dropped.</p>
    </section>
    </div>
   </div>

   <!-- The television, on its own tab. Only there when Paragon TV is
        installed on this box; a house with lights and no television never
        sees it. -->
   <div id="tvPanel" hidden>
   <div class="deck">
    <div class="pane">
    <!-- Only while the television has a box open waiting to be typed into.
         There is nowhere for the text to go otherwise. -->
    <section id="tv_typing" hidden>
      <div class="head">
        <span class="nick"></span><h2>Type on the TV</h2>
        <span class="rule"></span>
        <span class="tag" id="tv_typingKind"></span>
      </div>
      <div class="card pad">
        <form class="typeRow" id="tv_typeForm">
          <input id="tv_typeField" type="text" autocomplete="off"
                 autocapitalize="off" autocorrect="off" spellcheck="false"
                 placeholder="Type here, then Send">
          <button class="key hot" id="tv_typeSend" type="submit">Send</button>
        </form>
      </div>
    </section>

    <section>
      <button class="head" id="tv_onairHead" aria-expanded="true">
        <span class="nick"></span><h2>On now</h2><span class="rule"></span><span class="caret"></span>
      </button>
      <div id="tv_onairBody">
      <div class="card onair" id="tv_onair">
        <div class="art" id="tv_onairArt" hidden></div>
        <div class="num" id="tv_onairNum">--</div>
        <div class="name" id="tv_onairName">Checking</div>
        <div class="show" id="tv_onairShow"></div>
        <div class="progress" id="tv_onairBar" hidden><span></span><i class="grip"></i></div>
      </div>
      <div id="tv_launchRow" hidden style="margin-top:10px">
        <button class="hot wide" id="tv_launch">Start Paragon TV</button>
      </div>
      <!-- The two volume levels, one way each. data-press, so they are
           wired with every other key on the remote. -->
      <div class="row" id="tv_tuneRow" hidden style="margin-top:10px">
        <button data-press="quiet" id="tv_quietKey">Quiet</button>
        <button data-press="louder" id="tv_louderKey">Louder</button>
      </div>
      </div>
    </section>

    <section id="tv_controls">
      <button class="head" id="tv_remoteHead" aria-expanded="true">
        <span class="nick"></span><h2>Remote</h2>
        <span class="rule"></span>
        <span class="tag" id="tv_volNow"></span><span class="caret"></span>
      </button>

      <div class="card pad" id="tv_remoteBody">
        <!-- The cross, laid out as it sits under a thumb rather than in
             source order: the middle row is left, OK, right. -->
        <div class="dpad">
          <button class="key up" data-press="up" aria-label="Up">&#9650;</button>
          <button class="key left" data-press="left" aria-label="Left">&#9664;</button>
          <button class="key ok" data-press="select">OK</button>
          <button class="key right" data-press="right" aria-label="Right">&#9654;</button>
          <button class="key down" data-press="down" aria-label="Down">&#9660;</button>
        </div>

        <div class="keys six">
          <button class="key" data-press="back">Back</button>
          <button class="key" data-press="home">Home</button>
          <button class="key" data-press="info">Info</button>
          <button class="key" data-press="context">Menu</button>
          <button class="key" data-press="osd">OSD</button>
          <button class="key" data-press="codec">Stats</button>
        </div>

        <div class="keys six">
          <button class="key" data-press="previous" aria-label="Previous">&#9198;</button>
          <button class="key" data-press="rewind" aria-label="Rewind">&#9194;</button>
          <button class="key hot" data-press="playpause" id="tv_playKey"
                  aria-label="Play or pause">&#9654;&#65038;</button>
          <button class="key" data-press="stop" aria-label="Stop">&#9632;</button>
          <button class="key" data-press="forward" aria-label="Fast forward">&#9193;</button>
          <button class="key" data-press="next" aria-label="Next">&#9197;</button>
        </div>

        <div class="keys three">
          <button class="key" data-press="mute" id="tv_muteKey">Quiet</button>
          <button class="key" data-press="volumedown" aria-label="Volume down">&minus;</button>
          <button class="key" data-press="volumeup" aria-label="Volume up">+</button>
        </div>

        <!-- Said out loud, because a keyboard that works and says nothing is
             a keyboard nobody tries. -->
        <p class="hint">Hold OK for the menu &middot; hold an arrow or
          &plusmn; to repeat &middot; Keyboard: arrows, Enter, Backspace
          &middot; space plays &middot; PgUp/PgDn changes channel &middot;
          H I C O T &middot; M and &plusmn;</p>

      </div>
    </section>

    <!-- Most of these only with the television off: they rewrite the files
         the channels are built from and re-read the library underneath them,
         which is not something to do to a channel that is playing. Those are
         dimmed while it is on; Reload skin and Reboot are not. -->
    <section id="tv_jobs" hidden>
      <button class="head" id="tv_jobsHead" aria-expanded="true">
        <span class="nick"></span><h2>Maintenance</h2>
        <span class="rule"></span>
        <span class="tag" id="tv_jobsTag"></span><span class="caret"></span>
      </button>
      <div class="card pad" id="tv_jobsBody">
        <p class="hint" id="tv_jobsWait" hidden>Stop Paragon TV to rename
          files or update the library. Reload skin and Reboot work now.</p>
        <div class="keys jobs" id="tv_jobList"></div>
        <p class="hint">These run on the Kodi box and take a few minutes.
          Watch the television for what they are doing.</p>
      </div>
    </section>
    </div>

    <div class="pane">
    <section>
      <button class="head" id="tv_channelsHead" aria-expanded="true">
        <span class="nick"></span><h2>Channels</h2>
        <span class="count" id="tv_channelCount"></span>
        <span class="rule"></span><span class="caret"></span>
      </button>
      <div id="tv_channelsBody">
      <div class="stack" id="tv_channels"></div>
      <p class="label" id="tv_noChannels" hidden
         style="margin-top:12px">No channels configured yet</p>
      </div>
    </section>
    </div>
   </div>
   </div>
  </div>
</div>

<script>
var state = null;
var busy = false;

/* -- full screen ---------------------------------------------------------
   A page cannot put itself into full screen when it loads. Every browser
   requires a gesture first, or any site could take over the display of
   anything that visited it -- so the closest to launching full screen is to
   remember that this panel wants it, and take the first touch as the gesture.

   Kept in this browser's own storage rather than in a Kodi setting: it is a
   property of the tablet on the wall, not of the house. The phone that
   occasionally opens the same address should not inherit it. */
var FULLSCREEN_KEY = 'paragon.fullscreen';

/* How many devices a driver may have before its section starts closed. Below
   this it costs nothing to show them; above it, one long section buries every
   other one under it. Whatever you then open or close is remembered, and like
   the full screen preference it lives in this browser rather than in a Kodi
   setting -- it is how this panel is arranged, not how the house is. */
var COLLAPSE_ABOVE = 6;
var SECTION_KEY = 'paragon.section.';
/* A beacon with more songs than this shows them folded until opened. */
var SONGS_OPEN_UP_TO = 12;

function sectionOpen(driver) {
  try {
    var saved = localStorage.getItem(SECTION_KEY + driver.id);
    if (saved !== null) { return saved === '1'; }
  } catch (error) { /* storage off; fall through to the default */ }
  return driver.count <= COLLAPSE_ABOVE;
}

/* The Home and TV tabs' own sections fold the way a driver's does, and are
   remembered the same way. Open unless this phone has said otherwise: these
   are what the tab is for, and a first visit should show them. Only the
   contents are hidden -- the section itself is still shown or not by whether
   there is anything in it, and folding must not fight that. Keyed apart from
   the drivers so a driver called "scenes" could never share one. */
var FOLDS = [['sequencesHead', 'sequences'], ['scenesHead', 'scenes'],
             ['allHead', 'allBody'],
             // The television's, the same way. Not "Type on the TV": it is
             // only there while the television is waiting for words, and
             // folded it would hide the one thing that needs doing.
             ['tv_onairHead', 'tv_onairBody'], ['tv_remoteHead', 'tv_remoteBody'],
             ['tv_jobsHead', 'tv_jobsBody'], ['tv_channelsHead', 'tv_channelsBody']];

function foldSections() {
  FOLDS.forEach(function (pair) {
    var head = document.getElementById(pair[0]);
    var body = document.getElementById(pair[1]);
    var key = 'home.' + pair[1];
    var open = true;
    try {
      open = localStorage.getItem(SECTION_KEY + key) !== '0';
    } catch (error) { /* storage off; open */ }
    body.hidden = !open;
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    head.addEventListener('click', function () {
      var opening = body.hidden;
      body.hidden = !opening;
      head.setAttribute('aria-expanded', opening ? 'true' : 'false');
      rememberSection(key, opening);
    });
  });
}

function rememberSection(id, open) {
  try {
    localStorage.setItem(SECTION_KEY + id, open ? '1' : '0');
  } catch (error) { /* nothing to be done about it */ }
}

function fullscreenAvailable() {
  var el = document.documentElement;
  return !!(el.requestFullscreen || el.webkitRequestFullscreen);
}

function inFullscreen() {
  return !!(document.fullscreenElement || document.webkitFullscreenElement);
}

function wantsFullscreen() {
  try {
    return localStorage.getItem(FULLSCREEN_KEY) === '1';
  } catch (error) {
    // Private browsing, or storage switched off. The button still works for
    // this visit; it just will not be remembered for the next one.
    return false;
  }
}

function rememberFullscreen(on) {
  try {
    localStorage.setItem(FULLSCREEN_KEY, on ? '1' : '0');
  } catch (error) { /* nothing to be done about it */ }
}

function enterFullscreen() {
  var el = document.documentElement;
  var ask = el.requestFullscreen || el.webkitRequestFullscreen;
  if (!ask) { return; }
  try {
    var pending = ask.call(el);
    // Rejects when the browser did not count this as a gesture. That is a
    // refusal rather than a fault, and an uncaught rejection would land in
    // the console as though something had broken.
    if (pending && pending['catch']) { pending['catch'](function () {}); }
  } catch (error) { /* same */ }
}

function leaveFullscreen() {
  var drop = document.exitFullscreen || document.webkitExitFullscreen;
  if (!drop) { return; }
  try {
    var pending = drop.call(document);
    if (pending && pending['catch']) { pending['catch'](function () {}); }
  } catch (error) { /* same */ }
}

function paintFullscreenButton() {
  var node = document.getElementById('fullscreen');
  node.hidden = !fullscreenAvailable();
  node.textContent = inFullscreen() ? 'Exit full screen' : 'Full screen';
}

/* Takes the next touch anywhere as the gesture, once, so a panel that has
   asked for full screen returns to it the moment somebody reaches for it.
   Listening on the way down and never cancelling, so that same touch still
   lands on whatever button it was aimed at. */
function armFullscreen() {
  if (!wantsFullscreen() || !fullscreenAvailable() || inFullscreen()) {
    return;
  }
  var once = function () {
    document.removeEventListener('pointerdown', once, true);
    if (wantsFullscreen() && !inFullscreen()) { enterFullscreen(); }
  };
  document.addEventListener('pointerdown', once, true);
}

function el(tag, className, text) {
  var node = document.createElement(tag);
  if (className) { node.className = className; }
  if (text !== undefined && text !== null) { node.textContent = text; }
  return node;
}

function api(path, method, body) {
  var init = {
    method: method || 'GET',
    credentials: 'same-origin',
    headers: {'X-Paragon-Remote': '1'}
  };
  if (body) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  return fetch(path, init).then(function (response) {
    return response.json().then(function (data) {
      data.status = response.status;
      return data;
    }, function () {
      return {status: response.status, ok: false, message: 'Unreadable answer'};
    });
  }, function () {
    return {status: 0, ok: false, message: 'The Kodi box did not answer'};
  });
}

function say(text, kind) {
  var node = document.getElementById('status');
  node.textContent = text || '';
  node.className = 'status' + (kind ? ' ' + kind : '');
}

function showLogin() {
  document.getElementById('remote').hidden = true;
  document.getElementById('login').hidden = false;
  document.getElementById('pin').focus();
}

function signIn() {
  var field = document.getElementById('pin');
  var error = document.getElementById('loginerror');
  error.textContent = '';
  api('/api/login', 'POST', {pin: field.value}).then(function (data) {
    if (data.ok) {
      field.value = '';
      load();
    } else {
      error.textContent = data.message || 'That is not the PIN';
      error.className = 'status bad';
      field.value = '';
    }
  });
}

function act(action, extra) {
  if (busy) { return; }
  busy = true;
  var body = {action: action};
  for (var key in (extra || {})) { body[key] = extra[key]; }
  say('Working', 'busy');
  api('/api/action', 'POST', body).then(function (data) {
    busy = false;
    if (data.status === 401) { showLogin(); return; }
    say(data.message || '', data.ok ? 'good' : 'bad');
    // Ask what it looks like now, once the loop has had its tick.
    setTimeout(load, 600);
  });
}

function load() {
  return api('/api/state').then(function (data) {
    if (data.status === 401) { showLogin(); return; }
    if (data.status !== 200) {
      // Both screens start hidden, so an error has to land somewhere the
      // phone can see it -- otherwise this is a black page and no reason.
      showLogin();
      if (data.status !== 401) {
        var problem = document.getElementById('loginerror');
        problem.textContent = data.message || 'No answer from the Kodi box';
        problem.className = 'status bad';
      }
      return;
    }
    if (!data.ready) { setTimeout(load, 800); return; }
    var opening = !state;
    state = data;
    document.getElementById('login').hidden = true;
    document.getElementById('remote').hidden = false;
    render();
    // The first draw is from whatever the box already knew; this fills in
    // what the devices say now.
    if (opening) { readOnOpen(); }
  });
}

function tile(label, sub, handler) {
  var node = el('button', 'tile');
  node.appendChild(el('span', null, label));
  if (sub) { node.appendChild(el('span', 'sub', sub)); }
  node.addEventListener('click', handler);
  return node;
}

/* Say where a number came from. A reading is the device's own answer and
   needs no qualifier. "Told" is what we last set it to and never heard back
   about -- true of every blind and bulb until somebody pulls to refresh -- and
   showing that as though the device had said it is how a made-up 60% came to
   look like a fact. Nothing is marked when nothing is known: the readout
   already says "--". */
function markSource(node, source, when) {
  if (source !== 'told') { return; }
  var note = el('span', 'told', ' set');
  if (when) {
    var at = new Date(when * 1000);
    note.title = 'What Paragon Home last set, at '
      + at.toLocaleTimeString() + '. The device has not been asked since.';
  } else {
    note.title = 'What Paragon Home last set. The device has not been asked '
      + 'since.';
  }
  node.appendChild(note);
}

function renderScenes() {
  var box = document.getElementById('scenes');
  box.textContent = '';
  (state.scenes || []).forEach(function (scene) {
    box.appendChild(tile(scene.name, null, function () {
      act('scene', {name: scene.name});
    }));
  });
  document.getElementById('scenesBlock').hidden = !(state.scenes || []).length;
}

/* A wait said the way the add-on says it, so the phone and the television
   agree on what is left. */
function saidWait(seconds) {
  seconds = Math.max(0, Math.round(seconds));
  if (seconds < 60) { return seconds + ' second' + (seconds === 1 ? '' : 's'); }
  var minutes = Math.floor(seconds / 60), rest = seconds % 60;
  if (rest) { return minutes + ' min ' + rest + ' sec'; }
  return minutes + ' minute' + (minutes === 1 ? '' : 's');
}

function renderSequences() {
  var box = document.getElementById('sequences');
  box.textContent = '';
  var list = state.allow_sequences ? (state.sequences || []) : [];
  list.forEach(function (sequence) {
    var waiting = sequence.waiting || 0;
    /* A sequence in the middle of a long pause says what it is waiting on and
       stops on a press instead of starting again -- pressing it twice must not
       leave one tail owed to two openings. It takes the lit ember the live
       channel wears, because it means the same thing. */
    /* What it did last time, where there is one -- a scheduled run at seven in
       the morning is usually seen from here or nowhere. The schedule is what
       it will do and matters less than what it did. */
    // A family's tile says which version tonight is, ahead of the rest.
    var said = sequence.last ||
      (sequence.steps + ' step(s) - ' + sequence.schedule);
    var sub = waiting
      ? 'Waiting ' + saidWait(waiting) + ' - press to stop'
      : (sequence.note
         ? sequence.note + (sequence.runs ? ' - ' + said : '')
         : said);
    var node = tile(sequence.name, sub, function () {
      // The lift after a hold that opened the menu is not also a press.
      if (node.held) { node.held = false; return; }
      // A family with no version for tonight: say so here. Sent, it would
      // be answered "Started" and then quietly do nothing.
      if (!waiting && !sequence.runs) { say(sequence.note, 'bad'); return; }
      // Stopping names the one that is waiting; starting names the tile, and
      // the box decides which version that is at the moment it is pressed.
      act(waiting ? 'cancel_sequence' : 'sequence',
          {name: waiting ? (sequence.runs || sequence.name) : sequence.name});
    });
    if (sequence.next) {
      node.appendChild(el('span', sequence.next.skipped ? 'next skipping'
                                                       : 'next',
                          sequence.next.text));
      wireHold(node, function () { offerRun(sequence); });
    }
    if (waiting) { node.classList.add('waiting'); }
    if (sequence.failed) { node.classList.add('lastfailed'); }
    box.appendChild(node);
  });
  document.getElementById('sequencesBlock').hidden = !list.length;
}

/* The emergency stop. Asked first, because it drops waiting sequences and a
   tap meant for a tile next to it should not cost a coffee half made. */
function renderStop() {
  var button = document.getElementById('stopAll');
  var held = state.held_until || '';
  var master = !(state.satellite && state.satellite.mode);
  button.hidden = !master;
  button.className = held ? 'stopall held' : 'stopall';
  button.textContent = held ? 'Stopped until ' + held + ' - tap to resume'
                            : 'Stop all sequences';
  button.onclick = function () {
    if (held) {
      if (window.confirm('Let sequences run by themselves again now?')) {
        act('let_go', {});
      }
      return;
    }
    if (window.confirm('Stop everything? Running sequences stop, waiting '
                       + 'ones are dropped, beacons go quiet, and nothing '
                       + 'runs by itself for 15 minutes.')) {
      act('stop_all', {});
    }
  };
}

/* Held for HOLD_FOR, a sequence tile opens a menu instead of running. A tap
   is still a press; a finger that moves off, or starts a scroll, is neither.
   The click that follows the hold is marked on the tile for its own handler
   to drop, rather than stopped here, so there is one click listener and no
   question of which of two runs first. */
var HOLD_FOR = 600;
var sheet = null;

function wireHold(node, onHold) {
  var timer = null;
  function drop() { clearTimeout(timer); timer = null; }
  holding.push(drop);
  node.addEventListener('pointerdown', function (event) {
    if (event.button) { return; }
    drop();
    node.held = false;
    timer = setTimeout(function () {
      timer = null;
      node.held = true;
      onHold();
    }, HOLD_FOR);
  });
  node.addEventListener('pointerup', drop);
  node.addEventListener('pointerleave', drop);
  node.addEventListener('pointercancel', drop);
  node.addEventListener('contextmenu', function (event) {
    event.preventDefault();
  });
}

/* The one thing a held sequence offers: skip its next scheduled run, or, if
   that is already to be skipped, run it after all. Then asked again, because
   a skipped 7 am is found out at 7 am. */
function offerRun(sequence) {
  var next = sequence.next;
  if (!next) { return; }
  closeSheet();
  var veil = el('div', 'veil');
  var card = el('div', 'sheet');
  card.appendChild(el('h2', null, sequence.name));
  card.appendChild(el('p', 'sub', next.text));
  /* The finger that held the tile is still down when this opens, and on a
     touchscreen its lift is a click on whatever is under it now: the veil,
     which would close this at once, or the offer itself. So nothing here
     answers until a press has started on it. A click from the keyboard has
     no press before it and says so with a detail of 0. */
  var armed = false;
  function meant(event) { return armed || (event && event.detail === 0); }
  veil.addEventListener('pointerdown', function () { armed = true; });
  var offer = el('button', 'tile', next.offer);
  offer.addEventListener('click', function (event) {
    if (!meant(event)) { return; }
    closeSheet();
    if (!window.confirm(next.ask)) { return; }
    act(next.skipped ? 'unskip_run' : 'skip_run',
        {name: next.sequence, key: next.key});
  });
  var cancel = el('button', 'tile', 'Cancel');
  cancel.addEventListener('click', function (event) {
    if (meant(event)) { closeSheet(); }
  });
  card.appendChild(offer);
  card.appendChild(cancel);
  veil.appendChild(card);
  veil.addEventListener('click', function (event) {
    if (meant(event) && event.target === veil) { closeSheet(); }
  });
  document.body.appendChild(veil);
  sheet = veil;
}

function closeSheet() {
  if (sheet && sheet.parentNode) { sheet.parentNode.removeChild(sheet); }
  sheet = null;
}

function renderPalette() {
  var box = document.getElementById('palette');
  box.textContent = '';
  (state.palette || []).forEach(function (colour) {
    var node = el('button', 'swatch');
    node.style.background = '#' + colour.hex;
    node.title = colour.name;
    node.setAttribute('aria-label', colour.name);
    node.addEventListener('click', function () {
      act('color', {value: colour.hex});
    });
    box.appendChild(node);
  });
}

function describe(device) {
  /* A deadbolt, which has neither power nor codes. Jammed is said as itself
     rather than folded into unlocked: a bolt that fouled the strike plate has
     not locked, and the difference is whether you go to bed or go and look. */
  if ((device.caps || []).indexOf('lock') >= 0) {
    var bolt = device.lock;
    if (!bolt) { return device.model || 'Lock'; }
    var door = device.door ? ', door ' + device.door : '';
    if (bolt === 'jammed') { return 'JAMMED' + door; }
    return (bolt === 'locked' ? 'Locked' : 'Unlocked') + door;
  }
  // A blaster has no power to report; what it has is however many codes it
  // has been taught.
  if ((device.caps || []).indexOf('power') < 0) {
    var learned = (device.commands || []).length;
    return learned ? learned + ' code(s)' : (device.model || 'Infrared');
  }
  if (!device.power) { return device.model || 'Ready'; }
  if (device.power !== 'on') { return 'Off'; }
  return device.brightness ? 'On at ' + device.brightness + '%' : 'On';
}

function deviceCard(device) {
  var card = el('div', 'card dev' + (device.power === 'on' ? ' lit' : ''));
  card.appendChild(el('div', 'name', device.name));
  var state_line = el('div', 'label state', describe(device));
  if (device.power === 'on') { state_line.className = 'label state on'; }
  card.appendChild(state_line);

  var caps = device.caps || [];
  if (caps.indexOf('lock') >= 0) { card.classList.add('bolt'); }
  if (device.lock === 'jammed') { card.classList.add('jammed'); }
  var controls = el('div', 'controls');

  /* One button, and no counterpart. There is no unlock action to ask for --
     not withheld from the page, absent from the add-on. */
  if (caps.indexOf('lock') >= 0) {
    var bolting = el('button', 'lockbtn', 'Lock');
    bolting.addEventListener('click', function () {
      act('lock', {target: device.id});
    });
    controls.appendChild(bolting);
  }

  /* Only where the box will take one. Absent rather than present and refusing:
     a button that says no every time is a button people learn to press twice.

     It asks first only where the box has been told to. The permission to
     unlock at all is already deliberate, so a prompt on every press is a
     keystroke rather than a decision. When it does ask it says what it is
     about to do rather than which word is on it -- "Lock" and "Unlock" are a
     letter apart on a phone held at arm's length. */
  if (caps.indexOf('unlock') >= 0 && state.allow_unlock) {
    var opening = el('button', 'unlockbtn', 'Unlock');
    opening.addEventListener('click', function () {
      if (state.confirm_unlock
          && !window.confirm('Open ' + device.name
                             + '?\\n\\nThis withdraws the bolt.')) {
        return;
      }
      act('unlock', {target: device.id});
    });
    controls.appendChild(opening);
  }

  if (caps.indexOf('power') >= 0) {
    // A blind is switched by the same two verbs, but "On" is not what a
    // blind does. Toggle is left off it: toggling reads the power state
    // first, and a cover reports a position instead, so the fallback would
    // be a guess dressed up as a button.
    var isCover = caps.indexOf('position') >= 0;
    var pairs = isCover
      ? [['on', 'Open'], ['off', 'Close']]
      : [['on', 'On'], ['off', 'Off'], ['toggle', 'Toggle']];
    pairs.forEach(function (pair) {
      var node = el('button', null, pair[1]);
      node.addEventListener('click', function () {
        act(pair[0], {target: device.id});
      });
      controls.appendChild(node);
    });
  }

  if (caps.indexOf('color') >= 0) {
    var picker = el('input');
    picker.type = 'color';
    // The first speed-dial colour rather than white: the well shows whatever
    // it is set to, and a white block reads as a gap in the card.
    picker.value = '#' + (((state.palette || [])[0] || {}).hex || 'FFB46B');
    picker.setAttribute('aria-label', device.name + ' colour');
    picker.addEventListener('change', function () {
      act('color', {target: device.id, value: picker.value.replace('#', '')});
    });
    controls.appendChild(picker);
  }

  card.appendChild(controls);

  if (caps.indexOf('brightness') >= 0) {
    /* Unknown is shown as unknown. It used to sit at 60 whatever the bulb was
       doing, which is a number nobody chose being read across the room as the
       brightness -- and it never moved, because state is only read when you
       pull to refresh. The slider still has to stand somewhere; the readout is
       what says whether that somewhere means anything. */
    var known = device.brightness !== null && device.brightness !== undefined;
    var start = known ? device.brightness : 60;
    var dim = el('div', 'dim');
    var readout = el('span', 'stat');
    readout.appendChild(document.createTextNode(known ? String(start) : '--'));
    readout.appendChild(el('span', 'unit', known ? '%' : ''));
    markSource(readout, known && device.from, device.told_at);

    var slider = el('input');
    slider.type = 'range';
    slider.min = 1;
    slider.max = 100;
    slider.value = start;
    slider.setAttribute('aria-label', device.name + ' brightness');
    slider.addEventListener('input', function () {
      readout.firstChild.nodeValue = slider.value;
    });
    // On change rather than input: a dragged slider fires input continuously,
    // and every one of those would be a packet at a bulb.
    slider.addEventListener('change', function () {
      act('brightness', {target: device.id, value: slider.value});
    });

    dim.appendChild(readout);
    dim.appendChild(slider);
    card.appendChild(dim);
  }

  if (caps.indexOf('position') >= 0) {
    /* Same as brightness: it used to read 50 on every blind in the house. */
    var placed = device.position !== null && device.position !== undefined;
    var where = placed ? device.position : 50;
    var openness = el('div', 'dim');
    var mark = el('span', 'stat');
    mark.appendChild(document.createTextNode(placed ? String(where) : '--'));
    mark.appendChild(el('span', 'unit', placed ? '%' : ''));
    markSource(mark, placed && device.from, device.told_at);

    var travel = el('input');
    travel.type = 'range';
    travel.min = 0;
    travel.max = 100;
    // Even numbers only: a Blind Tilt rejects an odd position outright, so a
    // slider that can land on 51 would show a number the blind never took.
    travel.step = 2;
    travel.value = where;
    travel.setAttribute('aria-label', device.name + ' position');
    travel.addEventListener('input', function () {
      mark.firstChild.nodeValue = travel.value;
    });
    // On change, not input: a dragged slider fires input continuously and
    // every one of those would be a signed request out to SwitchBot.
    travel.addEventListener('change', function () {
      act('position', {target: device.id, value: travel.value});
    });

    openness.appendChild(mark);
    openness.appendChild(travel);
    card.appendChild(openness);
  }

  if (caps.indexOf('commands') >= 0) {
    if ((device.commands || []).length) {
      var codes = el('div', 'codes');
      device.commands.forEach(function (name) {
        var node = el('button', null, name);
        node.addEventListener('click', function () {
          act('command', {target: device.id, name: name});
        });
        codes.appendChild(node);
      });
      card.appendChild(codes);
    } else {
      // Listed with nothing to press rather than left out: knowing the
      // blaster is found and reachable is most of what you wanted to know,
      // and learning a code is a job for the box it is plugged into.
      card.appendChild(el('p', 'label empty',
                          'No codes learned yet - teach it in Kodi'));
    }
  }

  return card;
}

function renderDevices() {
  var box = document.getElementById('devices');
  box.textContent = '';
  (state.drivers || []).forEach(function (driver) {
    var mine = (state.devices || []).filter(function (device) {
      return device.driver === driver.id;
    });
    if (!mine.length) { return; }

    var open = sectionOpen(driver);
    var section = el('section');

    var head = el('button', 'head');
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    head.appendChild(el('span', 'nick'));
    head.appendChild(el('h2', null, driver.label));
    head.appendChild(el('span', 'count', String(driver.count)));
    head.appendChild(el('span', 'rule'));
    head.appendChild(el('span', 'caret'));

    var body = el('div');
    body.hidden = !open;
    mine.forEach(function (device) { body.appendChild(deviceCard(device)); });

    head.addEventListener('click', function () {
      var opening = body.hidden;
      body.hidden = !opening;
      head.setAttribute('aria-expanded', opening ? 'true' : 'false');
      rememberSection(driver.id, opening);
    });

    section.appendChild(head);
    section.appendChild(body);
    box.appendChild(section);
  });
  document.getElementById('allBlock').hidden = !(state.devices || []).length;
}

/* ------------------------------------------------------------------ *
 * The television.
 *
 * Lifted out of Paragon TV's own remote, which is where all of this was
 * written. It reads state.tv rather than the top of the state, its actions
 * carry a tv. prefix so the server can tell the two halves apart, and its
 * elements are prefixed so nothing collides with the lights -- and is
 * otherwise the same code, doing the same thing.
 * ------------------------------------------------------------------ */

function tvState() {
  return state.tv || {};
}

var armed = null;


var scrubAt = null;
var scrubHold = null;


var pressSettle = null;


var lastKeyAt = 0;


var CHANNEL_KEYS = {PageUp: 'channelup', PageDown: 'channeldown'};


var KEYMAP = {
  ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left', ArrowRight: 'right',
  Enter: 'select',
  Backspace: 'back',
  h: 'home', i: 'info', c: 'context', o: 'osd', t: 'codec',
  ' ': 'playpause', k: 'playpause',
  s: 'stop', x: 'stop',
  n: 'next', p: 'previous',
  f: 'forward', r: 'rewind',
  m: 'mute', '+': 'volumeup', '=': 'volumeup',
  '-': 'volumedown', _: 'volumedown'
};

/* Channel keys are the television's own, so they are not in KEYMAP -- they
   are actions rather than buttons. */
var CHANNEL_KEYS = {PageUp: 'channelup', PageDown: 'channeldown'};


/* -- drawing -------------------------------------------------------------- */

function clock(seconds) {
  seconds = Math.max(0, Math.floor(seconds || 0));
  var mins = Math.floor(seconds / 60);
  var secs = seconds % 60;
  if (mins < 60) { return mins + ':' + (secs < 10 ? '0' : '') + secs; }
  var hours = Math.floor(mins / 60);
  mins = mins % 60;
  return hours + ':' + (mins < 10 ? '0' : '') + mins;
}

function renderArt() {
  var art = document.getElementById('tv_onairArt');
  var card = document.getElementById('tv_onair');
  var key = tvState().running && tvState().art ? (tvState().art_key || '1') : '';

  if (!key) {
    art.hidden = true;
    art.style.backgroundImage = '';
    art.dataset.key = '';
    card.classList.remove('hasart');
    return;
  }
  // Only when it has actually changed. The page asks for news every few
  // seconds and a still does not need fetching every few seconds.
  if (art.dataset.key !== key) {
    art.dataset.key = key;
    // Double quotes inside, so nothing needs escaping: this string is
    // inside a Python literal, and a backslash here would be eaten before
    // the browser ever saw it.
    art.style.backgroundImage =
      'url("/tv/art?k=' + encodeURIComponent(key) + '")';
  }
  art.hidden = false;
  card.classList.add('hasart');
}

function renderOnAir() {
  var card = document.getElementById('tv_onair');
  var num = document.getElementById('tv_onairNum');
  var name = document.getElementById('tv_onairName');
  var show = document.getElementById('tv_onairShow');
  var bar = document.getElementById('tv_onairBar');

  renderArt();

  if (!tvState().running) {
    card.className = 'card onair off';
    num.textContent = 'OFF';
    name.textContent = 'Paragon TV is not running';
    show.textContent = '';
    bar.hidden = true;
    document.getElementById('tv_launchRow').hidden = false;
    document.getElementById('tv_tuneRow').hidden = true;
    return;
  }

  card.className = 'card onair';
  if (tvState().art) { card.classList.add('hasart'); }
  num.textContent = String(tvState().channel);
  name.textContent = tvState().channel_name || ('Channel ' + tvState().channel);
  document.getElementById('tv_launchRow').hidden = true;
  document.getElementById('tv_tuneRow').hidden = false;

  var now = tvState().now || {};
  if (now.playing && now.title) {
    show.textContent = now.title;
  } else if (now.playing) {
    show.textContent = 'Playing';
  } else {
    show.textContent = 'Nothing playing';
  }

  if (now.playing && now.total > 0) {
    bar.hidden = false;
    var at = Math.min(100, (now.elapsed / now.total) * 100);
    // A poll every five seconds must not yank the bar out from under a
    // finger, nor snap it back to a stale position in the moment between
    // letting go and Kodi being asked. scrubAt holds the local answer until
    // the box has caught up.
    if (scrubAt !== null) { at = scrubAt; }
    setBar(at);
    var left = now.total - now.elapsed;
    if (scrubAt !== null) { left = now.total * (1 - scrubAt / 100); }
    show.textContent += '  -  ' + clock(left) + ' left';
  } else {
    bar.hidden = true;
  }
}

function setBar(percent) {
  var bar = document.getElementById('tv_onairBar');
  percent = Math.max(0, Math.min(100, percent));
  bar.firstChild.style.width = percent + '%';
  bar.querySelector('.grip').style.left = percent + '%';
}

function scrubPercent(event) {
  var bar = document.getElementById('tv_onairBar');
  var box = bar.getBoundingClientRect();
  if (!box.width) { return 0; }
  return Math.max(0, Math.min(100,
    ((event.clientX - box.left) / box.width) * 100));
}

function wireScrubber() {
  var bar = document.getElementById('tv_onairBar');

  bar.addEventListener('pointerdown', function (event) {
    if (bar.hidden) { return; }
    // Captured, so the drag keeps working past the ends of the bar and off
    // the edge of the card -- which is where a finger ends up when somebody
    // means "the very start".
    bar.setPointerCapture(event.pointerId);
    bar.classList.add('scrubbing');
    if (scrubHold) { clearTimeout(scrubHold); scrubHold = null; }
    scrubAt = scrubPercent(event);
    setBar(scrubAt);
    event.preventDefault();
  });

  bar.addEventListener('pointermove', function (event) {
    if (!bar.classList.contains('scrubbing')) { return; }
    scrubAt = scrubPercent(event);
    setBar(scrubAt);
  });

  function release(event) {
    if (!bar.classList.contains('scrubbing')) { return; }
    bar.classList.remove('scrubbing');
    var to = scrubPercent(event);
    scrubAt = to;
    setBar(to);
    api('/api/action', 'POST', {action: 'tv.seek', percent: to})
      .then(function (data) {
        if (data.status === 401) { showLogin(); return; }
        if (!data.ok && data.message) { say(data.message, 'bad'); }
        // Hold the shown position until the box has had time to move and be
        // asked again. Two seconds covers a poll at five with a read at one.
        load();
        scrubHold = setTimeout(function () {
          scrubAt = null;
          scrubHold = null;
          load();
        }, 2000);
      });
  }

  bar.addEventListener('pointerup', release);
  bar.addEventListener('pointercancel', function () {
    // The gesture was taken away rather than finished -- a system swipe, a
    // call arriving. Put the bar back rather than seeking somewhere nobody
    // chose.
    bar.classList.remove('scrubbing');
    scrubAt = null;
    render();
  });
}

function tvKeyPressed(event) {
  // Never while somebody is typing. The PIN field is the whole reason: a
  // six-digit PIN typed into a page that reads every keystroke as a remote
  // press would be six presses and no sign-in.
  var target = event.target || {};
  var tag = (target.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || target.isContentEditable) {
    return;
  }
  // Nor before signing in, nor with a modifier -- ctrl+R is a page reload and
  // has no business being a rewind.
  if (document.getElementById('remote').hidden) { return; }
  if (event.ctrlKey || event.metaKey || event.altKey) { return; }

  var button = KEYMAP[event.key];
  var channel = CHANNEL_KEYS[event.key];
  if (!button && !channel) { return; }

  // Held down, a key repeats about thirty times a second. A remote repeats
  // too, which is wanted -- but not that fast, and not one request per
  // repeat. This is roughly the rate a real remote walks a menu at.
  var now = Date.now();
  if (event.repeat && now - lastKeyAt < 120) { event.preventDefault(); return; }
  lastKeyAt = now;

  // The arrows scroll the page and space scrolls it a screenful. Neither is
  // wanted once they mean something else.
  event.preventDefault();

  var name = button || channel;
  // Light the button on screen, so a keyboard press looks like what it is.
  var onScreen = document.querySelector('[data-press="' + name + '"]');
  if (button) {
    press(button, onScreen);
  } else {
    act('tv.' + channel, {});
  }
}

/* Every key on the remote, wired once. The button names its own action in
   data-press, so adding a key is markup rather than another listener. */
function wireKeys() {
  var keys = document.querySelectorAll('[data-press]');
  Array.prototype.forEach.call(keys, function (key) {
    var name = key.getAttribute('data-press');
    if (HOLD_REPEATS[name]) {
      wireRepeat(key, name);
    } else if (name === 'select') {
      wireLongPress(key, name, HOLD_OK_SENDS);
    } else {
      key.addEventListener('click', function () { press(name, key); });
    }
  });
  // Nothing keeps repeating once the page is out of sight.
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) { stopHolding(); }
  });
}

/* Held down, like a physical remote.

   The arrows and the volume repeat while held: one press as the finger
   lands, then after a moment a stream of them at the rate a held keyboard
   arrow sends -- the same walk down a menu a real remote gives. Lifting the
   finger, sliding off the key, the page going out of sight or HOLD_LIMIT all
   stop it: a key that kept pressing because a lift went missing would walk
   the guide on its own.

   OK held for LONG_PRESS sends what a held OK sends on a physical remote:
   the context menu action, which Paragon TV reads as a long press. A short
   tap is still OK, sent on the lift; a finger that slides off first sends
   nothing, like a real button.

   The click that follows a touch is the same press, already sent, and is
   swallowed. A click with no touch before it -- a keyboard's Enter or space
   on a focused key -- is still a press. */
var HOLD_REPEATS = {up: 1, down: 1, left: 1, right: 1,
                    volumeup: 1, volumedown: 1};
var HOLD_OK_SENDS = 'context';
var REPEAT_AFTER = 400;
var REPEAT_EVERY = 125;
var HOLD_LIMIT = 20000;
var LONG_PRESS = 500;
var holding = [];

function stopHolding() {
  holding.forEach(function (stop) { stop(); });
}

function wireRepeat(key, name) {
  var wait = null, tick = null, limit = null, swallow = false;
  function stop() {
    clearTimeout(wait); clearInterval(tick); clearTimeout(limit);
    wait = tick = limit = null;
  }
  holding.push(stop);
  key.addEventListener('pointerdown', function (event) {
    if (event.button) { return; }  // the main button or a touch only
    stop();
    swallow = true;
    press(name, key);
    wait = setTimeout(function () {
      tick = setInterval(function () { press(name, key); }, REPEAT_EVERY);
    }, REPEAT_AFTER);
    limit = setTimeout(stop, HOLD_LIMIT);
  });
  key.addEventListener('pointerup', stop);
  key.addEventListener('pointerleave', stop);
  key.addEventListener('pointercancel', function () { stop(); swallow = false; });
  key.addEventListener('click', function () {
    if (swallow) { swallow = false; return; }
    press(name, key);
  });
  key.addEventListener('contextmenu', function (event) {
    event.preventDefault();
  });
}

function wireLongPress(key, name, held) {
  var timer = null, swallow = false;
  function drop() { clearTimeout(timer); timer = null; }
  holding.push(drop);
  key.addEventListener('pointerdown', function (event) {
    if (event.button) { return; }
    drop();
    swallow = true;
    timer = setTimeout(function () {
      timer = null;
      press(held, key);
    }, LONG_PRESS);
  });
  key.addEventListener('pointerup', function () {
    // Still waiting: it was a tap.
    if (timer) { drop(); press(name, key); }
  });
  key.addEventListener('pointerleave', drop);
  key.addEventListener('pointercancel', function () { drop(); swallow = false; });
  key.addEventListener('click', function () {
    if (swallow) { swallow = false; return; }
    press(name, key);
  });
  key.addEventListener('contextmenu', function (event) {
    event.preventDefault();
  });
}

function press(button, key) {
  // Deliberately not act(). That one takes the busy lock, announces itself and
  // reloads a second and a half later -- right for starting the television,
  // wrong for a key someone presses eight times getting down a menu. Every
  // press goes, in the order it was made, and none of them is announced.
  if (key) {
    // Lit on the way out. A key that answers nothing gets pressed again, and
    // twice down the guide is not what was meant.
    key.classList.add('lit');
    setTimeout(function () { key.classList.remove('lit'); }, 160);
  }
  api('/api/action', 'POST', {action: 'tv.press', button: button})
    .then(function (data) {
      if (data.status === 401) { showLogin(); return; }
      // Only failures speak, and only real ones -- "nothing is playing" from
      // a stop button is worth saying; a toast per press is not.
      if (!data.ok && data.message) { say(data.message, 'bad'); }
      // One read after the run of presses stops, rather than one per press:
      // the volume and the play glyph need to catch up, and eight presses in
      // two seconds do not need eight round trips to say so.
      if (pressSettle) { clearTimeout(pressSettle); }
      pressSettle = setTimeout(load, 350);
    });
}

function renderControls() {
  var player = tvState().player || {};

  var play = document.getElementById('tv_playKey');
  // The glyph says what the button will do next, not what is happening now.
  play.innerHTML = (player.playing && !player.paused) ? '&#10074;&#10074;'
                                                      : '&#9654;&#65038;';

  // Lit when the volume is down at the quiet level, not when Kodi is muted:
  // this button sets a level you can talk over rather than silencing the
  // room. Kodi's own mute can still be on -- from its own remote -- and the
  // readout says so, because a silent television with the button unlit
  // would otherwise look broken.
  var mute = document.getElementById('tv_muteKey');
  mute.classList.toggle('lit', !!player.quiet);
  mute.textContent = player.quiet ? 'Louder' : 'Quiet';
  // The one-way Quiet under On now is lit the same way: it is where the
  // volume is, not what was last pressed.
  document.getElementById('tv_quietKey').classList.toggle('on', !!player.quiet);
  document.getElementById('tv_louderKey').classList.toggle('on', !!player.normal);

  var volume = document.getElementById('tv_volNow');
  volume.textContent = (player.volume === null ||
                        player.volume === undefined)
    ? '' : (player.muted ? 'MUTED' : 'VOL ' + player.volume);
}

/* Typing into a box on the television.

   The section is there only while Kodi has a keyboard or a number pad up.
   The state says which, so a number pad gets a numeric field and a tablet
   raises a number pad of its own rather than a full keyboard. */
function renderTyping() {
  var section = document.getElementById('tv_typing');
  var field = document.getElementById('tv_typeField');
  var input = tvState().input || {};
  var was = !section.hidden;

  section.hidden = !input.open;
  document.getElementById('tv_typingKind').textContent =
    input.kind === 'numeric' ? 'NUMBER PAD' : (input.kind ? 'KEYBOARD' : '');

  if (!input.open) {
    // Closed on the television -- by an OK from this page, or by somebody
    // walking over and pressing a button. Either way the box is gone and
    // what was half-typed has nowhere to go.
    if (was) { field.value = ''; }
    return;
  }

  field.inputMode = input.kind === 'numeric' ? 'numeric' : 'text';

  // Focus on the way in only. Doing it on every poll would fight anyone
  // typing, and on a tablet would raise the on-screen keyboard again after
  // it had been dismissed.
  if (!was) {
    field.value = '';
    try { field.focus(); } catch (ignored) {}
    // The column may be scrolled down to the remote. The field is at the top
    // of it, and a field you have to go looking for is worse than no field.
    try {
      section.parentNode.scrollTop = 0;
    } catch (ignored) {}
  }
}

function sendTyped() {
  var field = document.getElementById('tv_typeField');
  var text = field.value;
  if (!text) { return; }
  api('/api/action', 'POST', {action: 'tv.text', text: text, done: true})
    .then(function (data) {
      if (data.status === 401) { showLogin(); return; }
      if (!data.ok) {
        say(data.message || 'Could not send that', 'bad');
        return;
      }
      field.value = '';
      say('Sent', 'good');
      // Sending closes the box, so read back promptly and let the section go.
      load();
    });
}

function renderJobs() {
  var section = document.getElementById('tv_jobs');
  // Always there where Paragon TV is, so it never looks lost. With the
  // television on, the jobs that rewrite its files or re-read the library
  // under it are dimmed and say why; a skin reload and a reboot are not. The
  // server refuses the dimmed ones as well -- a page left open since this
  // morning does not know the box has been switched on since.
  section.hidden = !tvState().ready;
  if (section.hidden) { return; }
  var running = !!tvState().running;
  document.getElementById('tv_jobsTag').textContent =
    running ? 'SOME NEED THE TV OFF' : '';
  document.getElementById('tv_jobsWait').hidden = !running;

  var box = document.getElementById('tv_jobList');
  var tasks = tvState().tasks || [];
  // Rebuilt only when the list, or whether the television is on, changes.
  // Redrawing nine buttons under a finger every five seconds would be a way
  // to lose a press.
  var signature = running + '|' + tasks.map(function (t) {
    return t.name; }).join(',');
  if (box.dataset.signature === signature) { return; }
  box.dataset.signature = signature;

  box.textContent = '';
  tasks.forEach(function (task) {
    var button = el('button', 'key', task.label);
    if (task.confirm) { button.classList.add('grave'); }
    if (running && !task.any_time) {
      button.disabled = true;
      button.classList.add('waits');
    }
    button.dataset.label = task.label;
    button.addEventListener('click', function () {
      if (task.confirm && button.dataset.armed !== '1') {
        // Asked twice. This one is the whole machine, and a wall tablet is a
        // thing people brush past on their way through a room.
        armJob(button);
        return;
      }
      runJob(task.name, button);
    });
    box.appendChild(button);
  });
}

function armJob(button) {
  disarmJob();
  armed = button;
  button.dataset.armed = '1';
  button.classList.add('lit');
  button.textContent = 'Tap again to confirm';
  // Forgets itself. An armed button left armed is the accident it was meant
  // to prevent, only slower.
  button.dataset.timer = setTimeout(disarmJob, 5000);
}

function disarmJob() {
  if (!armed) { return; }
  clearTimeout(Number(armed.dataset.timer));
  armed.dataset.armed = '';
  armed.classList.remove('lit');
  armed.textContent = armed.dataset.label;
  armed = null;
}

function runJob(name, button) {
  disarmJob();
  if (button) {
    button.classList.add('lit');
    button.disabled = true;
  }
  api('/api/action', 'POST', {action: 'tv.task', name: name})
    .then(function (data) {
      if (data.status === 401) { showLogin(); return; }
      say(data.message || '', data.ok ? 'good' : 'bad');
      // Held for a moment rather than freed at once: these take minutes and
      // report on the television, so the only thing the remote can usefully
      // prevent is the same job being started three times in a row.
      setTimeout(function () {
        if (button) {
          button.classList.remove('lit');
          button.disabled = false;
        }
      }, 4000);
      load();
    });
}

function renderChannels() {
  var box = document.getElementById('tv_channels');
  var list = tvState().channels || [];

  // Rebuilt only when something in it changed. Eighty-five rows torn down and
  // built again every poll is real work, it throws away the scroll position,
  // and a row replaced under a finger is a tap that lands on nothing -- so
  // this is what let the poll be quick enough for the typing box to appear
  // when somebody opens one on the television.
  var signature = tvState().channel + '|' + tvState().running + '|' + list.map(
    function (c) {
      return [c.number, c.name, c.logo, c.showing, c.episode,
              Math.round((c.duration - c.elapsed) / 30)].join('~');
    }).join(',');
  if (box.dataset.signature === signature) { return; }
  box.dataset.signature = signature;

  box.textContent = '';

  list.forEach(function (channel) {
    var live = tvState().running && channel.number === tvState().channel;
    var card = el('button', 'card chan' + (live ? ' lit live' : ''));
    card.appendChild(el('div', 'num', String(channel.number)));

    var who = el('div', 'who');
    if (channel.logo) {
      // The logo says which channel this is, so the name would be saying it
      // twice -- but it is still the alt text, and still what appears if the
      // picture does not arrive.
      var logo = document.createElement('img');
      logo.className = 'logo';
      logo.alt = channel.name;
      logo.loading = 'lazy';
      logo.src = '/tv/logo?c=' + encodeURIComponent(channel.number);
      logo.addEventListener('error', function () {
        var name = el('div', 'name', channel.name);
        if (logo.parentNode) { logo.parentNode.replaceChild(name, logo); }
      });
      who.appendChild(logo);
    } else {
      who.appendChild(el('div', 'name', channel.name));
    }

    // What is on it, when the Overlay has said. A channel with nothing
    // against it is one the television has not tuned since it started --
    // saying nothing is better than saying the wrong programme.
    var sub = '';
    if (channel.showing) {
      sub = channel.showing;
      if (channel.episode) { sub += ' - ' + channel.episode; }
      if (channel.duration > 0) {
        sub += '  (' + clock(channel.duration - channel.elapsed) + ' left)';
      }
    } else if (live) {
      sub = 'On now';
    } else if (!channel.named) {
      // The name comes out of the channel's own type, and a type this build
      // has not been taught reads as no name at all rather than a wrong one.
      sub = 'Unnamed channel type';
    }
    if (sub) { who.appendChild(el('div', 'sub', sub)); }

    card.appendChild(who);
    card.addEventListener('click', function () {
      if (!tvState().running) {
        say('Paragon TV is not running', 'bad');
        return;
      }
      act('tv.channel', {number: channel.number});
    });
    box.appendChild(card);
  });

  document.getElementById('tv_channelCount').textContent =
    list.length ? String(list.length) : '';
  document.getElementById('tv_noChannels').hidden = !!list.length;
}

/* Which half is showing. Kept in this browser's storage beside the full
   screen choice, and for the same reason: the tablet on the wall is
   probably a television remote and the phone in a pocket probably is not. */
function showTab(which) {
  /* A remembered tab whose panel has since gone -- the dial emptied, the
     television uninstalled -- would leave every panel hidden and the page
     blank. Fall back to the one that is always there.

     Only once there is a snapshot to ask. This runs at load as well, before
     anything has been fetched, and `state` is null until the first one
     arrives -- reading it then is a TypeError, and a TypeError here stops the
     whole script and blanks the page it was meant to protect. The render pass
     calls this again with the answer. */
  if (state) {
    if (which === 'dial' && !(state.dial || []).length) { which = 'home'; }
    if (which === 'beacons' && !beaconList().length) { which = 'home'; }
    if (which === 'network' && !networkState()) { which = 'home'; }
    if (which === 'tv' && !tvState().installed) { which = 'home'; }
  }
  var tabs = document.querySelectorAll('#tabs button');
  Array.prototype.forEach.call(tabs, function (button) {
    button.classList.toggle('on', button.getAttribute('data-tab') === which);
  });
  document.getElementById('homePanel').hidden = which !== 'home';
  document.getElementById('dialPanel').hidden = which !== 'dial';
  document.getElementById('beaconsPanel').hidden = which !== 'beacons';
  document.getElementById('networkPanel').hidden = which !== 'network';
  document.getElementById('tvPanel').hidden = which !== 'tv';
  try { localStorage.setItem('paragon.tab', which); } catch (ignored) {}
}

/* The network watch's last round, or null: a satellite, the watch switched
   off, or no round yet. */
function networkState() {
  return (state && state.network) || null;
}

/* Rebuilt whole on every snapshot: there is nothing on it to hold a thumb,
   and it changes once a minute. */
function renderNetwork() {
  var net = networkState();
  var tab = document.getElementById('networkTab');
  tab.hidden = !net;
  if (!net) { return; }
  var down = net.down || 0;
  tab.textContent = down ? 'Network (' + down + ')' : 'Network';
  tab.classList.toggle('alert', down > 0);
  document.getElementById('netChecked').textContent = net.checked || '';
  var list = document.getElementById('netList');
  list.textContent = '';
  (net.items || []).forEach(function (item) {
    var row = el('div', 'card netrow ' + (item.state || 'unknown'));
    var head = el('div', 'nethead');
    head.appendChild(el('span', 'name', item.name));
    head.appendChild(el('span', 'netstate', item.word || ''));
    row.appendChild(head);
    row.appendChild(el('div', 'nettext', item.text || ''));
    if (item.address) { row.appendChild(el('div', 'where', item.address)); }
    list.appendChild(row);
  });
  var lines = net.history || [];
  var history = document.getElementById('netHistory');
  history.textContent = '';
  lines.forEach(function (line) {
    history.appendChild(el('div', 'netline', line));
  });
  document.getElementById('netNoHistory').hidden = !!lines.length;
}

function beaconList() {
  if (!state) { return []; }
  return (state.devices || []).filter(function (device) {
    return (device.caps || []).indexOf('playback') >= 0;
  });
}

/* One card per beacon, kept between polls and updated in place: rebuilding
   the cards every three seconds would take a volume slider out from under
   the thumb dragging it. */
var beaconCards = {};

function beaconCard(device) {
  var parts = {};
  var card = el('div', 'card beacon');
  card.appendChild(el('div', 'name', device.name));
  // Where it is and how much room is left on it, so neither needs SSH.
  parts.where = el('div', 'where', '');
  card.appendChild(parts.where);
  parts.now = el('div', 'label now', '');
  card.appendChild(parts.now);

  parts.meter = el('div', 'meter');
  parts.fill = el('span');
  parts.meter.appendChild(parts.fill);
  card.appendChild(parts.meter);
  parts.times = el('div', 'times');
  parts.at = el('span', null, '');
  parts.length = el('span', null, '');
  parts.times.appendChild(parts.at);
  parts.times.appendChild(parts.length);
  card.appendChild(parts.times);

  var row = el('div', 'row');
  parts.pause = el('button', null, 'Pause');
  parts.pause.addEventListener('click', function () {
    act(parts.paused ? 'resume' : 'pause', {target: device.id});
  });
  row.appendChild(parts.pause);
  var stop = el('button', null, 'Stop');
  stop.addEventListener('click', function () {
    act('command', {target: device.id, name: 'Stop'});
  });
  row.appendChild(stop);
  card.appendChild(row);

  parts.dim = el('div', 'dim');
  parts.readout = el('span', 'stat');
  parts.readout.appendChild(document.createTextNode('--'));
  parts.readout.appendChild(el('span', 'unit', ''));
  parts.slider = el('input');
  parts.slider.type = 'range';
  parts.slider.min = 0;
  parts.slider.max = 100;
  parts.slider.value = 100;
  parts.slider.setAttribute('aria-label', device.name + ' volume');
  parts.dragging = false;
  parts.slider.addEventListener('pointerdown', function () { parts.dragging = true; });
  parts.slider.addEventListener('touchstart', function () { parts.dragging = true; });
  parts.slider.addEventListener('input', function () {
    parts.readout.firstChild.nodeValue = parts.slider.value;
  });
  // On change, not input: every input event would be a request at the Pi.
  parts.slider.addEventListener('change', function () {
    parts.dragging = false;
    act('volume', {target: device.id, value: parts.slider.value});
  });
  parts.dim.appendChild(parts.readout);
  parts.dim.appendChild(parts.slider);
  card.appendChild(parts.dim);

  parts.noctl = el('p', 'noctl', 'Play and stop only on this one - install mpv on the Pi for pause and volume');
  card.appendChild(parts.noctl);

  parts.clips = el('div', 'clips');
  parts.clipsKey = null;
  card.appendChild(parts.clips);

  parts.card = card;
  return parts;
}

function paintBeacon(parts, device) {
  var playing = device.playing || null;
  var paused = !!device.paused;
  parts.paused = paused;
  // The free space only comes from a Pi running the newer script; the
  // address is known either way.
  var where = [device.ip, device.free ? device.free + ' free' : '']
    .filter(function (part) { return !!part; }).join(' - ');
  parts.where.textContent = where;
  parts.where.hidden = !where;
  // What is waiting its turn, counted rather than listed: the card has a
  // line for it, not a page.
  var waiting = (device.queued || []).length;
  parts.now.textContent = (playing
    ? (paused ? 'Paused - ' : 'Playing - ') + playing
    : 'Silent') + (waiting ? ', ' + waiting + ' to come' : '');
  parts.now.className = 'label now' + (playing && !paused ? ' on' : '');

  var known = playing && device.duration;
  var elapsed = device.elapsed || 0;
  parts.fill.style.width = known
    ? Math.max(0, Math.min(100, (elapsed / device.duration) * 100)) + '%'
    : '0%';
  parts.at.textContent = playing ? clock(elapsed) : '';
  parts.length.textContent = known ? clock(device.duration) : '';

  var controls = !!device.controls;
  parts.pause.textContent = paused ? 'Resume' : 'Pause';
  parts.pause.hidden = !controls;
  parts.dim.hidden = !controls;
  parts.noctl.hidden = controls;
  if (controls && !parts.dragging) {
    var volume = device.volume;
    var has = volume !== null && volume !== undefined;
    parts.readout.firstChild.nodeValue = has ? String(volume) : '--';
    parts.readout.children[0].textContent = has ? '%' : '';
    if (has) { parts.slider.value = volume; }
  }

  // The clip list only when it changed: a file dropped on the Pi shows up
  // after the next search, and nothing else about it moves.
  // The phrases first, then the songs under a heading of their own with
  // Random song leading them -- a beacon's own verb, like Stop, and the Pi
  // picks which.
  var names = (device.commands || []).filter(function (name) {
    return name !== 'Stop';
  });
  var songs = device.songs || [];
  var phrases = names.filter(function (name) {
    return name !== 'Random song' && songs.indexOf(name) < 0;
  });
  var tunes = (names.indexOf('Random song') >= 0 ? ['Random song'] : [])
    .concat(names.filter(function (name) { return songs.indexOf(name) >= 0; }));
  var key = JSON.stringify([phrases, tunes]);
  if (key !== parts.clipsKey) {
    parts.clipsKey = key;
    parts.clips.textContent = '';
    parts.buttons = {};
    var button = function (name, box) {
      var node = el('button', name === 'Random song' ? 'shuffle' : null, name);
      node.addEventListener('click', function () {
        act('command', {target: device.id, name: name});
      });
      parts.buttons[name] = node;
      box.appendChild(node);
    };
    phrases.forEach(function (name) { button(name, parts.clips); });
    if (tunes.length) {
      // The heading folds the songs away: a library is hundreds of them,
      // and a card of five hundred buttons buries everything under it.
      // Random song stays out, beside the heading -- it is the one most
      // pressed. Remembered per beacon; a long list starts folded.
      var listed = tunes.filter(function (name) {
        return name !== 'Random song'; });
      var head = el('button', 'label songs');
      head.appendChild(el('span', null, 'Songs'));
      head.appendChild(el('span', 'count', String(listed.length)));
      head.appendChild(el('span', 'caret'));
      parts.clips.appendChild(head);
      if (tunes[0] === 'Random song') { button('Random song', parts.clips); }
      var shelf = el('div', 'shelf');
      listed.forEach(function (name) { button(name, shelf); });
      parts.clips.appendChild(shelf);
      var fold = 'songs.' + device.id;
      var open = listed.length <= SONGS_OPEN_UP_TO;
      try {
        var saved = localStorage.getItem(SECTION_KEY + fold);
        if (saved !== null) { open = saved === '1'; }
      } catch (error) { /* storage off; the default stands */ }
      shelf.hidden = !open;
      head.setAttribute('aria-expanded', open ? 'true' : 'false');
      head.addEventListener('click', function () {
        var opening = shelf.hidden;
        shelf.hidden = !opening;
        head.setAttribute('aria-expanded', opening ? 'true' : 'false');
        rememberSection(fold, opening);
      });
    }
    if (!names.length) {
      parts.clips.appendChild(el('p', 'label empty',
                                 'No clips yet - drop audio files in its folder on the Pi'));
    }
  }
  for (var name in (parts.buttons || {})) {
    parts.buttons[name].className = [name === 'Random song' ? 'shuffle' : '',
                                     name === playing ? 'playing' : '']
      .filter(function (word) { return !!word; }).join(' ');
  }
}

function renderBeacons() {
  var beacons = beaconList();
  var box = document.getElementById('beacons');
  var seen = {};
  beacons.forEach(function (device) {
    seen[device.id] = true;
    var parts = beaconCards[device.id];
    if (!parts) {
      parts = beaconCards[device.id] = beaconCard(device);
      box.appendChild(parts.card);
    }
    paintBeacon(parts, device);
  });
  for (var id in beaconCards) {
    if (!seen[id]) {
      box.removeChild(beaconCards[id].card);
      delete beaconCards[id];
    }
  }
  document.getElementById('beaconsTab').hidden = !beacons.length;
}

/* Read the house when the remote is opened, and again when it comes back to
   the front, so a lamp that was already on is shown on rather than waiting
   for somebody to switch it. Quiet: no "Working", and it does not hold the
   buttons, because nobody pressed anything. The box skips it if it read
   everything in the last minute. */
function readOnOpen() {
  return api('/api/action', 'POST', {action: 'states', opened: true})
    .then(function (data) {
      if (data.status === 401) { showLogin(); return; }
      if (data.ok && !data.fresh) { return load(); }
    });
}

function pollBeacons() {
  // A read, not an action: no "Working", no busy, no log line on the box.
  return api('/api/action', 'POST', {action: 'beacons'}).then(function (data) {
    if (data.status === 401) { showLogin(); return; }
    return load();
  });
}

function renderDial() {
  var slots = state.dial || [];
  var box = document.getElementById('dial');
  box.textContent = '';
  slots.forEach(function (entry) {
    var node = el('button', 'dialkey');
    node.appendChild(el('span', 'dialnum', String(entry.slot)));
    node.appendChild(el('span', 'diallabel', entry.label));
    node.addEventListener('click', function () {
      act('dial', {slot: entry.slot});
    });
    box.appendChild(node);
  });
  document.getElementById('dialTab').hidden = !slots.length;
}

function wantedTab() {
  try { return localStorage.getItem('paragon.tab') || 'home'; }
  catch (ignored) { return 'home'; }
}

function renderTv() {
  // No television on this box, no tab and no panel. Not disabled -- absent.
  var here = !!tvState().installed;
  document.getElementById('tvTab').hidden = !here;
  // The bar shows as soon as there is anywhere else to go, which is either
  // half: a house with a dial and no television still needs it.
  document.getElementById('tabs').hidden =
    !here && !(state.dial || []).length && !beaconList().length
    && !networkState();
  if (!here) {
    document.getElementById('tvPanel').hidden = true;
    return;
  }
  renderOnAir();
  renderControls();
  renderTyping();
  renderJobs();
  renderChannels();
}

function render() {
  document.getElementById('version').textContent = 'v' + (state.version || '');
  var badge = document.getElementById('badge');
  if (state.satellite && state.satellite.mode) {
    badge.textContent = 'Satellite - following ' + (state.satellite.master || 'the master');
    badge.hidden = false;
  } else {
    badge.hidden = true;
  }
  renderStop();
  renderScenes();
  renderSequences();
  renderPalette();
  renderDevices();
  // Before renderTv, which decides whether the tab bar shows at all and needs
  // to know whether there is a dial to show it for.
  renderDial();
  renderBeacons();
  renderNetwork();
  renderTv();
  // Re-decided now that there is something to decide with. At load there was
  // no snapshot, so a remembered tab was taken on trust; this is where a
  // remembered one that no longer exists falls back.
  showTab(wantedTab());
}

document.getElementById('fullscreen').addEventListener('click', function () {
  if (inFullscreen()) {
    rememberFullscreen(false);
    leaveFullscreen();
  } else {
    rememberFullscreen(true);
    enterFullscreen();
  }
});
document.addEventListener('fullscreenchange', paintFullscreenButton);
document.addEventListener('webkitfullscreenchange', paintFullscreenButton);
paintFullscreenButton();
armFullscreen();

document.getElementById('signin').addEventListener('click', function () {
  // Signing in is a gesture, and on a panel that has asked for full screen it
  // is the one that gets there without needing a second tap.
  if (wantsFullscreen()) { enterFullscreen(); }
  signIn();
});
document.getElementById('pin').addEventListener('keydown', function (event) {
  if (event.key === 'Enter') { signIn(); }
});
document.getElementById('signout').addEventListener('click', function () {
  api('/api/logout', 'POST', {}).then(showLogin);
});
document.getElementById('reread').addEventListener('click', function () {
  act('states', {});
});
document.getElementById('rediscover').addEventListener('click', function () {
  act('refresh', {});
});

var allBright = document.getElementById('allBright');
var allBrightValue = document.getElementById('allBrightValue');
allBright.addEventListener('input', function () {
  allBrightValue.firstChild.nodeValue = allBright.value;
});
allBright.addEventListener('change', function () {
  act('brightness', {value: allBright.value});
});

Array.prototype.forEach.call(document.querySelectorAll('[data-act]'), function (node) {
  node.addEventListener('click', function () { act(node.dataset.act, {}); });
});
Array.prototype.forEach.call(document.querySelectorAll('[data-temp]'), function (node) {
  node.addEventListener('click', function () {
    act('temp', {value: node.dataset.temp});
  });
});

Array.prototype.forEach.call(document.querySelectorAll('#tabs button'),
  function (button) {
    button.addEventListener('click', function () {
      showTab(button.getAttribute('data-tab'));
    });
  });
showTab(wantedTab());
wireKeys();
wireScrubber();
document.getElementById('tv_typeForm').addEventListener('submit', function (e) {
  // A form, so Enter in the field sends -- which is what the key is for.
  e.preventDefault();
  sendTyped();
});
document.addEventListener('keydown', function (event) {
  // Only while the television half is the one being looked at. On the lights
  // tab an arrow key is a page scroll and has no business moving a cursor on
  // a television in another room.
  if (document.getElementById('tvPanel').hidden) { return; }
  tvKeyPressed(event);
});

// A scene fired from the television, or a satellite copying from its master,
// changes what this page should be showing. Only while it is actually on
// screen: a page left open in a background tab has no business waking the
// service twice a minute.
//
// The television half wants a closer eye than the lights: a keyboard opening
// over there should show a field here within a second, and what is on
// changes without anybody touching this page.
var pollAt = 0;
setInterval(function () {
  if (document.hidden || !state || busy) { return; }
  var tv = tvState();
  var every = 20000;
  var beacons = !document.getElementById('beaconsPanel').hidden;
  if (tv.installed && !document.getElementById('tvPanel').hidden) {
    every = (tv.input && tv.input.open) ? 1000 : 2500;
  } else if (beacons) {
    // A progress bar that moves, and a pause pressed in the kitchen
    // showing up on the tablet in the office.
    every = 3000;
  }
  var now = Date.now();
  if (now - pollAt < every) { return; }
  pollAt = now;
  if (beacons) { pollBeacons(); } else { load(); }
}, 1000);

foldSections();

document.addEventListener('visibilitychange', function () {
  if (!document.hidden && state) { readOnOpen(); }
});

load();
</script>
</body>
</html>
"""
