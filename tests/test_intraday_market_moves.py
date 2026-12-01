from datetime import datetime, time, timedelta
from unittest.mock import patch

from scripts import intraday_market_moves as watch


NOW = datetime(2026, 12, 1, 10, 5, tzinfo=watch.SHANGHAI)


def test_short_moves_large_moves_and_daily_dedup():
    boards = {"B1": ("行业甲", -3.2), "B2": ("行业乙", 0.2)}
    previous = {"B1": ("行业甲", -4.5), "B2": ("行业乙", 0.1)}
    event = (time(10, 3), "600001", "示例股", 4)
    message, seen = watch.bulletin(NOW, boards, previous, [event, event], set())
    assert "板块走强（1）" in message and "板块走弱（1）" in message
    assert "行业乙" not in message and "封涨停板（1）" in message
    assert watch.bulletin(NOW, boards, previous, [event], seen) == ("", set())


def test_feed_window_and_market_filter():
    def row(code, stamp):
        return {"c": code, "tm": stamp, "n": "示例", "t": 4}
    rows = [row("920001", 100501), row("600001", 100500), row("200001", 100400),
            row("300001", 100000)]
    with patch.object(watch, "feed", return_value={"allstock": rows, "tc": len(rows)}):
        actual = watch.stock_events(NOW - timedelta(minutes=5), NOW)
    assert actual == [(NOW.time(), "600001", "示例", 4)]
    assert watch.is_a_share("920001")


def test_no_alert_without_a_move():
    assert watch.bulletin(NOW, {"B1": ("行业甲", 0.2)}, {}, [], set()) == ("", set())


def test_feed_recovers_from_transient_tls_timeout():
    from io import BytesIO

    response = BytesIO(b'{"rc":0,"data":{"tc":0}}')
    with patch.object(watch, "urlopen", side_effect=[TimeoutError(), response]) as call:
        with patch.object(watch.clock, "sleep"):
            assert watch.feed("getAllStockChanges") == {"tc": 0}
    assert call.call_count == 2
