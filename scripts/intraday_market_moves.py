"""Poll the market-wide Eastmoney change feed during mainland trading hours."""

import argparse
from collections import defaultdict
from datetime import datetime, time, timedelta
from http.client import HTTPException
import json
import math
import time as clock
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
INTERVAL = timedelta(minutes=5)
SESSIONS = [(time(9, 30), time(11, 30)), (time(13), time(15))]
EVENTS = {
    4: "封涨停板", 8: "封跌停板", 16: "打开涨停板", 32: "打开跌停板",
    8201: "快速拉升", 8203: "高台跳水", 8204: "加速下跌",
}
SOURCE = "https://quote.eastmoney.com/changes/"


def feed(endpoint, **params):
    # Public web client identifier used by the Eastmoney change feed.
    params.update(ut="7eea3edcaed734bea9cbfc24409ed989", dpt="wzchanges")
    url = "https://push2ex.eastmoney.com/" + endpoint + "?" + urlencode(params)
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": SOURCE})
    for attempt, timeout in enumerate((8, 12, 18), start=1):
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
            if payload.get("rc") != 0 or not isinstance(payload.get("data"), dict):
                raise ValueError(f"Unavailable Eastmoney feed: {endpoint}")
            return payload["data"]
        except (OSError, HTTPException, ValueError) as exc:
            if attempt == 3:
                raise RuntimeError(f"Eastmoney {endpoint} failed after three attempts") from exc
            clock.sleep(attempt)


def board_snapshot():
    data = feed("getAllBKChanges", pageindex=0, pagesize=5000)
    stamp = datetime.strptime(str(data["dt"]), "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
    rows = data["allbk"]
    if not rows or len(rows) < int(data["tc"]):
        raise ValueError("Incomplete board snapshot")
    boards = {}
    for row in rows:
        try:
            pct = float(row["u"])
        except (TypeError, ValueError):
            continue
        if math.isfinite(pct):
            boards[row["c"]] = (row["n"], pct)
    if not boards:
        raise ValueError("No usable board quotes")
    return stamp, boards


def is_a_share(code):
    return len(code) == 6 and code.isdigit() and code.startswith(
        ("00", "30", "60", "68", "43", "83", "87", "88", "92")
    )


def stock_events(start, end):
    """Stock rows carry time-of-day only; callers validate the board feed date first."""
    rows = []
    size = 1000
    page = 0
    while True:
        data = feed("getAllStockChanges", type=",".join(map(str, EVENTS)),
                    pagesize=size, pageindex=page)
        batch = data.get("allstock") or []
        if not batch and int(data["tc"]) > page * size:
            raise ValueError("Incomplete stock event page")
        if page == 0 and batch:
            latest = datetime.strptime(str(batch[0]["tm"]).zfill(6), "%H%M%S").time()
            if latest > (end + timedelta(minutes=3)).time():
                raise ValueError("Stock feed clock is inconsistent with board snapshot")
        for row in batch:
            code, event = str(row["c"]), int(row["t"])
            when = datetime.strptime(str(row["tm"]).zfill(6), "%H%M%S").time()
            if start.time() < when <= end.time() and is_a_share(code) and event in EVENTS:
                rows.append((when, code, row["n"], event))
        page += 1
        if not batch or page * size >= int(data["tc"]) or int(batch[-1]["tm"]) < int(start.strftime("%H%M%S")):
            return rows


def bulletin(stamp, boards, previous, events, seen):
    groups = defaultdict(list)
    keys = set()
    for code, (name, pct) in boards.items():
        last = previous.get(code)
        delta = round(pct - last[1], 2) if last else 0.0
        # Absolute and short-window movement can point in opposite directions.
        for direction in (1, -1):
            if pct * direction < 3 and delta * direction < 1:
                continue
            key = ("board", code, direction)
            if key not in seen:
                detail = f"{name} {pct:+.2f}%"
                if last:
                    detail += f"（较上轮 {delta:+.2f} 个百分点）"
                groups["板块走强" if direction == 1 else "板块走弱"].append((max(pct * direction / 3, delta * direction), detail))
                keys.add(key)
    for when, code, name, event in sorted(events, reverse=True):
        key = ("stock", code, event)
        if key in seen or key in keys:
            continue
        groups[EVENTS[event]].append((when, f"{name} {code}（{when:%H:%M}）"))
        keys.add(key)
    if not groups:
        return "", keys
    lines = [f"## A股盘中异动 · {stamp:%m-%d %H:%M}"]
    for label in ["板块走强", "板块走弱", *EVENTS.values()]:
        items = groups.get(label)
        if items:
            examples = "、".join(detail for _, detail in sorted(items, reverse=True)[:3])
            lines.append(f"**{label}（{len(items)}）** {examples}")
    lines.append(f"[查看全部盘口异动]({SOURCE})")
    return "\n\n".join(lines), keys


def tick(day, hhmm):
    return datetime.combine(day, hhmm, SHANGHAI)


def run(check=False):
    from src.config import get_config
    from src.core.trading_calendar import get_trading_dates
    from src.notification_sender.feishu_sender import FeishuSender

    config = get_config()
    if not config.feishu_webhook_url or not config.feishu_webhook_secret:
        raise RuntimeError("Missing signed Feishu webhook configuration")
    sender = FeishuSender(config)

    def now():
        return datetime.now(SHANGHAI)

    day = now().date()
    dates = get_trading_dates("cn", day, day)
    if dates is None:
        raise RuntimeError("Mainland exchange calendar unavailable")
    if check:
        stamp, boards = board_snapshot()
        events = stock_events(stamp - INTERVAL, stamp)
        print(f"Read-only check: snapshot {stamp.isoformat()}, {len(boards)} boards, "
              f"{len(events)} stock events in the last five minutes; signed webhook configured.")
        return
    if len(dates) == 0:
        print("Exchange closed today.")
        return
    if now() > tick(day, SESSIONS[-1][1]) + timedelta(minutes=1):
        raise RuntimeError("Scheduled monitor started after the market closed")
    seen = set()
    degraded = False
    for opening, closing in SESSIONS:
        begin, end = tick(day, opening), tick(day, closing)
        if now() > end + timedelta(minutes=1):
            continue
        # Poll shortly after each five-minute boundary, including both session closes.
        slot = max(0, int((now() - begin).total_seconds()) // 300)
        cursor = max(begin - timedelta(seconds=1), begin + (slot - 1) * INTERVAL)
        previous, last_stamp = {}, None
        failures = 0
        while begin + slot * INTERVAL <= end:
            boundary = begin + slot * INTERVAL
            clock.sleep(max(0, (boundary + timedelta(seconds=15) - now()).total_seconds()))
            try:
                stamp, boards = board_snapshot()
                age = now() - stamp
                if stamp.date() != day or stamp < begin or not timedelta(seconds=-30) <= age <= timedelta(minutes=3):
                    raise ValueError("Stale or out-of-session market snapshot")
                if last_stamp is not None and stamp <= last_stamp:
                    raise ValueError("Market snapshot stopped advancing")
                start = max(cursor, stamp - INTERVAL - timedelta(seconds=30))
                events = stock_events(start, stamp)
                compare = previous if last_stamp and stamp - last_stamp <= timedelta(minutes=7) else {}
                message, keys = bulletin(stamp, boards, compare, events, seen)
                if message and not sender.send_to_feishu(message):
                    raise RuntimeError("Feishu delivery failed")
                seen.update(keys)
                previous, last_stamp, cursor = boards, stamp, stamp
                failures = 0
                print(f"Sample {stamp:%H:%M:%S}: {len(boards)} boards, {len(events)} events, {len(keys)} new alerts.", flush=True)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                failures += 1
                print(f"::warning::Market monitor sample failed ({type(exc).__name__}: {exc})", flush=True)
                if failures >= 3 or boundary == end:
                    print("::error::Market monitoring coverage was interrupted.", flush=True)
                    degraded = True
            slot = max(slot + 1, int((now() - begin).total_seconds()) // 300)
    if degraded:
        raise RuntimeError("Monitoring finished with coverage gaps")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate feeds and configuration without sending alerts")
    run(parser.parse_args().check)
