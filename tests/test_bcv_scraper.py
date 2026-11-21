from decimal import Decimal

import pytest

from pagomovil.bcv_scraper import BCVError, extract_usd_rate, parse_ve_number, usd_to_ves

HTML = """
<div id="dolar"><div class="row">
  <span>USD</span><div class="col-sm-6"><strong> 36,12345678 </strong></div>
</div></div>
"""


def test_parse_ve_number():
    assert parse_ve_number("36,1234") == Decimal("36.1234")
    assert parse_ve_number("1.234,5") == Decimal("1234.5")


def test_extract_rate():
    assert extract_usd_rate(HTML) == Decimal("36.12345678")


def test_extract_rate_fallback():
    assert extract_usd_rate("<p>USD 40,5</p>") == Decimal("40.5")


def test_extract_rate_missing():
    with pytest.raises(BCVError):
        extract_usd_rate("<html></html>")


def test_usd_to_ves():
    assert usd_to_ves(Decimal("30"), Decimal("36.12345678")) == Decimal("1083.70")
