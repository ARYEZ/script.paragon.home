# -*- coding: utf-8 -*-
"""
Paragon Home
Creator: Aryez
Year: 2026
Part of: Paragon TV Project

beaconwatch.py -- which beacons have stopped answering, turned into what to say.

A beacon is only asked anything when a step plays on it, so one that was
unplugged, lost its Wi-Fi or crashed its script is found out at the worst
moment: the announcement that never came. The service asks each beacon what it
is doing once a minute (speaker_lan's GET /status, the cheapest thing it
answers) and hands the answers in here.

One missed answer is a busy Pi or a dropped packet, not a beacon that has gone,
so it takes two in a row. Then it says so once, again every few minutes while
it stays gone, and once more when it is back, with how long it was away --
the same words Paragon Transit uses for a box, so the two read alike on the
screen:

    Beacon1 is offline
    Beacon1 is still offline: Current Downtime 6 minutes
    Beacon1 is back online: Total Downtime 13 minutes

How long is counted from the first missed answer, not the second: that is when
it went.

Since 2.84.0 the same counting serves the whole network watch (netwatch.py):
the router, the NAS, the boxes and the lights are all said through observe(),
with None for a round that could not tell -- the router was down -- which
neither counts nor answers a miss.
"""

import time

# Answers missed in a row before a beacon is said to be offline.
MISSES = 2

# What is said, by what kind of thing it is. The network watch (netwatch.py)
# says everything it watches through one of these: OFFLINE for anything that
# answers or does not -- a beacon, the router, a box -- and LIGHT for a light
# or plug that Paragon Home last turned on and that is not on. %(why)s and
# %(still)s are the light's own reason ("is off" / "off").
OFFLINE = {
    'down': '%(name)s is offline',
    'still': '%(name)s is still offline: Current Downtime %(length)s',
    'back': '%(name)s is back online: Total Downtime %(length)s',
}
LIGHT = {
    'down': '%(name)s should be on but %(why)s (turned on by %(by)s)',
    'still': '%(name)s is still %(still)s: Current Downtime %(length)s',
    'back': '%(name)s is on again: Total Downtime %(length)s',
}


def _count(number, unit):
    return '%d %s%s' % (number, unit, '' if number == 1 else 's')


def minutes(seconds):
    """"1 minute", "6 minutes", "1 hour 5 minutes", "2 hours" -- Paragon
    Transit's words for a length of time, for reading from the sofa."""
    # (rounded half up by hand: Python 2 and 3 round 2.5 differently)
    whole = max(1, int(seconds / 60.0 + 0.5))
    hours, mins = divmod(whole, 60)
    if hours and mins:
        return '%s %s' % (_count(hours, 'hour'), _count(mins, 'minute'))
    if hours:
        return _count(hours, 'hour')
    return _count(mins, 'minute')


def _fresh():
    return {'misses': 0, 'since': None, 'offline': False, 'told': None,
            'mark': None}


class BeaconWatch(object):
    """Remembers each thing's misses and says when it goes and comes back.

    Named for the beacons it was written for; the network watch uses it for
    everything it watches."""

    def __init__(self, repeat_minutes=5, clock=time.time):
        # 0: no reminders, only the offline and back-online notices.
        self.repeat = max(0, int(repeat_minutes or 0)) * 60
        self.clock = clock
        self.state = {}

    def observe(self, key, name, up, now=None, words=None, detail=None,
                mark=None):
        """One check of one thing. The notice to give, or None.

        `up` None is "could not tell this round" -- the router was down, so
        the NAS behind it was not really asked: nothing is said and nothing
        is counted, either way. `mark` names what is being checked against
        -- for a light, the command it was last sent -- and a different mark
        starts the count again, silently: a lamp turned on afresh is a new
        question, not the old one answered.
        """
        now = self.clock() if now is None else now
        words = words or OFFLINE
        state = self.state.setdefault(key, _fresh())
        if state['mark'] != mark:
            state.clear()
            state.update(_fresh())
            state['mark'] = mark
        if up is None:
            return None
        said = dict(detail or {}, name=name)
        if up:
            message = None
            if state['offline']:
                said['length'] = minutes(now - state['since'])
                message = words['back'] % said
            state.update(_fresh())
            state['mark'] = mark
            return message
        state['misses'] += 1
        if state['since'] is None:
            state['since'] = now
        if not state['offline']:
            if state['misses'] >= MISSES:
                state['offline'] = True
                state['told'] = now
                return words['down'] % said
            return None
        if self.repeat and now - state['told'] >= self.repeat:
            state['told'] = now
            said['length'] = minutes(now - state['since'])
            return words['still'] % said
        return None

    def check(self, answers):
        """[(id, name, answered)] for this round -> the notices to give,
        oldest first. `answered` None: unknown this round (see observe). A
        thing not in this round is forgotten (see forget)."""
        now = self.clock()
        notices = []
        seen = set()
        for device_id, name, answered in answers:
            seen.add(device_id)
            message = self.observe(device_id, name, answered, now)
            if message:
                notices.append(message)
        self.forget(keep=seen)
        return notices

    def forget(self, keep=()):
        """Drop everything not in `keep`: one removed from the list says
        nothing more, and one added back starts afresh."""
        keep = set(keep)
        for device_id in list(self.state):
            if device_id not in keep:
                del self.state[device_id]
