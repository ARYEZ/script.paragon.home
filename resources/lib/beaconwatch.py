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
"""

import time

# Answers missed in a row before a beacon is said to be offline.
MISSES = 2


def minutes(seconds):
    # (rounded half up by hand: Python 2 and 3 round 2.5 differently)
    whole = max(1, int(seconds / 60.0 + 0.5))
    return '%d minute%s' % (whole, '' if whole == 1 else 's')


class BeaconWatch(object):
    """Remembers each beacon's misses and says when it goes and comes back."""

    def __init__(self, repeat_minutes=5, clock=time.time):
        # 0: no reminders, only the offline and back-online notices.
        self.repeat = max(0, int(repeat_minutes or 0)) * 60
        self.clock = clock
        self.state = {}

    def check(self, answers):
        """[(device id, name, answered)] for this round -> the notices to give,
        oldest first. A beacon not in this round is forgotten (see forget)."""
        now = self.clock()
        notices = []
        seen = set()
        for device_id, name, answered in answers:
            seen.add(device_id)
            state = self.state.setdefault(
                device_id, {'misses': 0, 'since': None, 'offline': False,
                            'told': None})
            if answered:
                if state['offline']:
                    notices.append('%s is back online: Total Downtime %s'
                                   % (name, minutes(now - state['since'])))
                state.update(misses=0, since=None, offline=False, told=None)
                continue
            state['misses'] += 1
            if state['since'] is None:
                state['since'] = now
            if not state['offline']:
                if state['misses'] >= MISSES:
                    state['offline'] = True
                    state['told'] = now
                    notices.append('%s is offline' % name)
            elif self.repeat and now - state['told'] >= self.repeat:
                state['told'] = now
                notices.append('%s is still offline: Current Downtime %s'
                               % (name, minutes(now - state['since'])))
        self.forget(keep=seen)
        return notices

    def forget(self, keep=()):
        """Drop every beacon not in `keep`: one removed from the device list
        says nothing more, and one added back starts afresh."""
        for device_id in list(self.state):
            if device_id not in keep:
                del self.state[device_id]
