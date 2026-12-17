"""Public timer. It only asks another workflow to start on M15 closes: no trading code, no prices, no response bodies printed.

`python3 tick.py` waits for the next quarter-hour close and requests one start when that slot is due.
`python3 tick.py extra` asks for the two starts 5 and 10 minutes after the close, only inside the 5-minute window.
`python3 tick.py chain` starts the next timer run, unless a newer timer run already continues the chain.
`python3 tick.py schedule` is GitHub's own cron: it asks for the newest planned start only when no start exists, 150 seconds after the close.
`python3 tick.py revive` starts the chain again when no chain run is waiting or running.
"""
import base64
import datetime
import json
import os
import sys
import time
import urllib.request

SLOT = 900
GRID = 300
# The owner's 5-minute window (UTC hours, start inclusive, end exclusive); 30 minutes otherwise. Mirror plannedSlot in freeMonitor.ts.
HOT = (12, 15)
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
    return slot % (GRID if HOT[0] <= hour < HOT[1] else 1800) == 0  # every 5 minutes in the window, every 30 otherwise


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
    remaining = sum(1 for t in range(slot, end, GRID) if planned(t))
    # Short allowance: thin the 5-minute window first (to M15 closes), then everything to 30 and 60 minutes.
    step = GRID if left >= remaining else SLOT if left * 2 >= remaining else 1800 if left * 3 >= remaining else 3600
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


def tick(source='timer', delay=60):
    now = time.time()
    last = int(now) // SLOT * SLOT
    late = now - last
    if late < delay:
        time.sleep(delay - late)  # after the close, so the closed candle is available
        slot = last
    elif late <= 420:
        slot = last
    else:
        time.sleep(last + SLOT + delay - now)
        slot = last + SLOT
    request(slot, source)


def request(slot, source, recent=None):
    if recent is None:  # inside the 5-minute window the previous start is only 5 minutes old and must not cancel this one
        recent = 200 if planned(slot - GRID) else 480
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
        if runs and time.time() - datetime.datetime.fromisoformat(runs[0]['created_at'].replace('Z', '+00:00')).timestamp() < recent:
            print('slot ' + stamp + ': a start already exists')
            return
    except Exception:
        pass
    asked = time.time()
    gateway('/actions/workflows/monitor.yml/dispatches', 'POST', {'ref': 'main', 'inputs': {'source': source}})
    print('slot ' + stamp + ': start requested')
    for _ in range(6):  # the request returns no run; look for the run it created
        time.sleep(5)
        try:
            runs = gateway('/actions/runs?per_page=1').get('workflow_runs') or []
            if runs and datetime.datetime.fromisoformat(runs[0]['created_at'].replace('Z', '+00:00')).timestamp() >= asked - 5:
                print('slot ' + stamp + ': start confirmed')
                return
        except Exception:
            pass
    print('slot ' + stamp + ': start not seen after 30 seconds')


def scheduled():
    """GitHub's own cron (every 5 minutes when GitHub fires it): the newest planned slot of the last 15 minutes, asked for
    150 seconds after its close and only when no start exists since about that slot. It never adds a start."""
    now = time.time()
    base = int(now) // GRID * GRID
    for slot in (base, base - GRID, base - 2 * GRID):
        if planned(slot):
            time.sleep(max(0, slot + 150 - now))
            request(slot, 'timer_schedule', 280 if planned(slot - GRID) else 900)
            return
    print('no planned slot in the last 15 minutes')


def extra():
    """Inside the 5-minute window: the starts 5 and 10 minutes after the M15 close the chain run already asked for."""
    base = int(time.time()) // SLOT * SLOT
    for slot in (base + GRID, base + 2 * GRID):
        if not planned(slot):
            print('outside the 5-minute window')
            return
        wait = slot + 60 - time.time()
        if wait < -120:
            continue
        time.sleep(max(0, wait))
        request(slot, 'timer', 200)


def chain(revive=False):
    repo, me = os.environ['GITHUB_REPOSITORY'], int(os.environ['GITHUB_RUN_ID'])
    headers = {'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'}
    base = 'https://api.github.com/repos/' + repo + '/actions/workflows/timer.yml'
    try:
        with urllib.request.urlopen(urllib.request.Request(base + '/runs?per_page=30', headers=headers), timeout=30) as response:
            runs = json.loads(response.read()).get('workflow_runs') or []
        # Only chain runs count: a cron run of this workflow never continues the chain.
        if any(r['event'] == 'workflow_dispatch' and r['status'] != 'completed' and (revive or r['id'] > me) for r in runs):
            print('the chain is alive' if revive else 'a newer timer run continues the chain')
            return
    except Exception:
        print('run list unreadable; continuing the chain')
    for attempt in range(3):  # one refused request must not end the chain
        try:
            urllib.request.urlopen(urllib.request.Request(base + '/dispatches', method='POST', headers=headers, data=json.dumps({'ref': 'main'}).encode()), timeout=30).close()
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(10)
    print('chain restarted' if revive else 'next timer run requested')


if __name__ == '__main__':
    try:
        mode = sys.argv[1] if sys.argv[1:] else 'tick'
        chain() if mode == 'chain' else extra() if mode == 'extra' else chain(True) if mode == 'revive' else scheduled() if mode == 'schedule' else tick()
    except Exception as error:
        print('stopped: ' + type(error).__name__)
        raise SystemExit(1)
