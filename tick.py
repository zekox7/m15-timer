"""Public timer. It only asks another workflow to start on M15 closes: no trading code, no prices, no response bodies printed.

`python3 tick.py` waits for the next quarter-hour close and requests one start when that slot is due.
`python3 tick.py chain` starts the next timer run, unless a newer timer run already continues the chain.
"""
import base64
import datetime
import json
import os
import sys
import time
import urllib.request

SLOT = 900
# Every private start bills one of the 2,000 free minutes a month; the timer stops well below it.
BUDGET = 1900
UTC = datetime.timezone.utc


def market_open(ts):
    d = datetime.datetime.fromtimestamp(ts, UTC)
    day, hour = d.weekday(), d.hour  # Monday is 0
    return not (day == 5 or (day == 4 and hour >= 22) or (day == 6 and hour < 22))


def planned(slot):
    """The slots the timer asks for when the month's allowance is not short."""
    if not market_open(slot):
        return slot % 21600 == 0  # weekend: four starts a day keep reports and expiries moving
    hour = datetime.datetime.fromtimestamp(slot, UTC).hour
    return slot % (SLOT if 3 <= hour < 19 else 1800) == 0  # every 15 minutes 03:00-19:00 UTC, every 30 otherwise


def due(slot, used):
    if not planned(slot):
        return False
    if used is None:
        return slot % 1800 == 0  # usage unreadable: keep the pace that always fits the allowance
    left = BUDGET - used
    if left <= 0:
        return False
    d = datetime.datetime.fromtimestamp(slot, UTC)
    end = int(datetime.datetime(d.year + (d.month == 12), d.month % 12 + 1, 1, tzinfo=UTC).timestamp())
    remaining = sum(1 for t in range(slot, end, SLOT) if planned(t))
    step = SLOT if left >= remaining else 1800 if left * 2 >= remaining else 3600
    return slot % step == 0


def gateway(path, method='GET', body=None):
    request = urllib.request.Request(
        'https://connector-gateway.lovable.dev/github/repos/' + os.environ['TARGET_REPO'] + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': 'Bearer ' + os.environ['GATEWAY_KEY'], 'X-Connection-Api-Key': os.environ['CONNECTION_KEY'],
                 'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


def tick():
    now = time.time()
    last = int(now) // SLOT * SLOT
    late = now - last
    if late < 60:
        time.sleep(60 - late)  # one minute after the close, so the closed candle is available
        slot = last
    elif late <= 420:
        slot = last
    else:
        time.sleep(last + SLOT + 60 - now)
        slot = last + SLOT
    used = None
    try:
        state = json.loads(base64.b64decode(gateway('/contents/state.json?ref=monitor-state')['content']))
        usage = state.get('usage') or {}
        used = usage.get('runs', 0) if usage.get('month') == datetime.datetime.fromtimestamp(slot, UTC).strftime('%Y-%m') else 0
    except Exception:
        print('usage unreadable')
    stamp = datetime.datetime.fromtimestamp(slot, UTC).strftime('%Y-%m-%d %H:%M UTC')
    if not due(slot, used):
        print('slot ' + stamp + ': not due')
        return
    try:
        runs = gateway('/actions/runs?per_page=1').get('workflow_runs') or []
        if runs and time.time() - datetime.datetime.fromisoformat(runs[0]['created_at'].replace('Z', '+00:00')).timestamp() < 480:
            print('slot ' + stamp + ': a start already exists')
            return
    except Exception:
        pass
    gateway('/actions/workflows/monitor.yml/dispatches', 'POST', {'ref': 'main', 'inputs': {'source': 'timer'}})
    print('slot ' + stamp + ': start requested')


def chain():
    repo, me = os.environ['GITHUB_REPOSITORY'], int(os.environ['GITHUB_RUN_ID'])
    headers = {'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'}
    base = 'https://api.github.com/repos/' + repo + '/actions/workflows/timer.yml'
    try:
        with urllib.request.urlopen(urllib.request.Request(base + '/runs?per_page=30', headers=headers), timeout=30) as response:
            runs = json.loads(response.read()).get('workflow_runs') or []
        if any(r['status'] != 'completed' and r['id'] > me for r in runs):
            print('a newer timer run continues the chain')
            return
    except Exception:
        print('run list unreadable; continuing the chain')
    urllib.request.urlopen(urllib.request.Request(base + '/dispatches', method='POST', headers=headers, data=json.dumps({'ref': 'main'}).encode()), timeout=30).close()
    print('next timer run requested')


if __name__ == '__main__':
    try:
        chain() if sys.argv[1:] == ['chain'] else tick()
    except Exception as error:
        print('stopped: ' + type(error).__name__)
        raise SystemExit(1)
