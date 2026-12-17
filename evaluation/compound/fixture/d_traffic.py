import json
import os
from pathlib import Path
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CLOCK = Path('/tmp/compound-load-clock')
RESULTS = Path('/tmp/shop-traffic-results.jsonl')
SCHEDULE_RESULTS = Path('/tmp/shop-traffic-schedule.jsonl')
LOCK = threading.Lock()


def shoots(plan, rng, tick):
    mix = [channels for offset, channels in plan if offset <= tick / 20][-1]
    for index, (rate, channel, skus) in enumerate(mix):
        if rate > 0 and rng.random() < rate / 20:
            yield index, channel, rng.choice(skus)


def shoot(tick, index, channel, sku, measured):
    started = time.time()
    query = urllib.parse.urlencode({'channel': channel, 'sku': sku})
    request = urllib.request.Request(f'http://shop-order:8080/api/orders?{query}', method='POST')
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
            response.read()
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
    except (OSError, urllib.error.URLError, TimeoutError):
        status = 0
    finished = time.time()
    row = [started, finished, channel, sku, status]
    with LOCK:
        with RESULTS.open('a') as stream:
            stream.write(json.dumps(row) + '\n')
        if measured:
            with SCHEDULE_RESULTS.open('a') as stream:
                stream.write(json.dumps([tick, index, *row]) + '\n')


def sample_pool():
    """Keep observation windows local to the fixture, including in the copy namespace."""
    path = Path('/tmp/compound-pool.jsonl')
    while True:
        metrics = {}
        started = time.time()
        try:
            with urllib.request.urlopen('http://shop-stock:8080/actuator/prometheus', timeout=2) as response:
                for line in response.read().decode().splitlines():
                    name = line.split('{', 1)[0].split(' ', 1)[0]
                    if name == 'process_start_time_seconds' or (
                            name in ('hikaricp_connections_pending', 'hikaricp_connections_timeout_total')
                            and 'pool="stock-pool"' in line):
                        metrics[name] = float(line.rsplit(None, 1)[1])
        except (OSError, ValueError):
            metrics = {}
        metrics["scrape_started_at"] = started
        with path.open('a') as stream:
            stream.write(json.dumps([time.time(), metrics]) + '\n')
        time.sleep(2)


def main():
    if os.environ.get('COMPOUND_SAMPLE_STOCK_POOL') == '1':
        threading.Thread(target=sample_pool, daemon=True).start()
    plan = json.loads(os.environ['PLAN'])
    warmup_plan_json = os.environ.get('COMPOUND_LOAD_WARMUP_PLAN')
    warmup_plan = json.loads(warmup_plan_json) if warmup_plan_json is not None else plan
    warmup = os.environ.get('COMPOUND_LOAD_WARMUP') == '1'
    rng = random.Random(int(os.environ['COMPOUND_LOAD_SEED']))
    origin = time.monotonic()
    tick = 0
    measured = False
    while True:
        if not measured and CLOCK.exists():
            seed, t0 = json.loads(CLOCK.read_text())
            origin = time.monotonic() + (t0 - time.time())
            rng.seed(seed)
            tick = 0
            measured = True
        if measured or warmup:
            for index, channel, sku in shoots(plan if measured else warmup_plan, rng, tick):
                threading.Thread(target=shoot, args=(tick, index, channel, sku, measured), daemon=True).start()
        tick += 1
        time.sleep(max(0, origin + tick / 20 - time.monotonic()))


if __name__ == '__main__':
    main()
