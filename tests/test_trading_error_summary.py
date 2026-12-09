"""Trading failure logs must show eBay's full error, not 200 chars of envelope."""
from src.utils.sold_through_relist import trading_error_summary

XML = """<?xml version="1.0" encoding="UTF-8"?>
<ReviseFixedPriceItemResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Timestamp>2026-12-08T10:00:00.000Z</Timestamp>
<Ack>Failure</Ack><Errors><ShortMessage>This item is in a promotion.</ShortMessage>
<LongMessage>You can&apos;t change the price of this item while it is part of a markdown sale.</LongMessage>
<ErrorCode>21919188</ErrorCode><SeverityCode>Error</SeverityCode></Errors>
<Errors><ShortMessage>Warn only</ShortMessage><ErrorCode>21917</ErrorCode><SeverityCode>Warning</SeverityCode></Errors>
</ReviseFixedPriceItemResponse>"""


def test_summary_has_code_and_full_long_message():
    out = trading_error_summary(XML)
    assert "[Error/21919188] You can't change the price of this item while it is part of a markdown sale." in out
    assert "[Warning/21917] Warn only" in out


def test_falls_back_to_raw_body_and_limits_length():
    assert trading_error_summary("HTTP 503 Service Unavailable") == "HTTP 503 Service Unavailable"
    assert trading_error_summary(None) == ""
    assert len(trading_error_summary("x" * 2000)) == 600
