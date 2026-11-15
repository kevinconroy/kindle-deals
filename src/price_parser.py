"""
Kindle price extraction from product-page text.

Pure functions with no dependencies, so both the sync and async scrapers share
one implementation and it can be tested against captured page text.

Kindle Unlimited books show a "$0.00" KU offer next to the real buy price, and
print product pages show a "$0.00" Kindle Unlimited format swatch. Page-wide
price selectors pick those up, which emailed KU and print books as FREE deals.
The buy box's own labels ("Kindle Price: $X", "Digital List Price: $Y") are
therefore authoritative, and a $0.00 price is only believed when the buy box
literally says "Kindle Price: $0.00".

"Print List Price" is deliberately ignored: it is the paperback price, and
measuring the 50%-off rule against it turns ordinary Kindle prices (e.g. $9.00
vs an $18.00 paperback) into false deals.
"""
import re
from typing import Iterable, Optional, Tuple

_PRICE = r'\$\s?(\d{1,3}(?:,\d{3})*\.\d{2})'
_KINDLE_PRICE_RE = re.compile(r'Kindle Price:\s*' + _PRICE)
_LIST_PRICE_RE = re.compile(r'Digital List Price:\s*' + _PRICE)
_KU_BUY_RE = re.compile(_PRICE + r'\s+to buy')
# Only a Kindle buy box carries the content-license notice; print buy boxes
# use the same "apex" price markup, so this is what makes price-to-pay safe.
_KINDLE_BUYBOX_RE = re.compile(r"Kindle'?s? Store Terms", re.IGNORECASE)


def is_kindle_buybox(buybox_text: Optional[str]) -> bool:
    """True when the buy box is selling a Kindle edition (not print)."""
    return bool(_KINDLE_BUYBOX_RE.search(buybox_text or ''))


def parse_price(text: Optional[str]) -> Optional[float]:
    """Return the first dollar amount in text, or None."""
    if not text:
        return None
    match = re.search(_PRICE, text)
    return float(match.group(1).replace(',', '')) if match else None


def extract_kindle_prices(buybox_text: Optional[str], ku_extra_text: Optional[str] = None,
                          selector_texts: Iterable[Optional[str]] = (),
                          price_to_pay_text: Optional[str] = None
                          ) -> Tuple[Optional[float], Optional[float]]:
    """
    Work out the Kindle buy price and list price.

    Args:
        buybox_text: inner text of the buy box (#buybox)
        ku_extra_text: inner text of .kindleExtraMessage ("... or $X.XX to buy")
        selector_texts: texts of Kindle price elements, most specific first,
            used only when the buy box has no "Kindle Price:" label
        price_to_pay_text: the buy box's "apex" price-to-pay label
            ("$9.00 with 50 percent savings"), Amazon's layout since 2026-11.
            Used only when the buy box is a Kindle buy box.

    Returns:
        (current_price, list_price); (None, None) when there is no trustworthy
        Kindle buy price.
    """
    buybox_text = buybox_text or ''
    current = None

    ku_match = _KU_BUY_RE.search(ku_extra_text or '')
    if ku_match:
        current = float(ku_match.group(1).replace(',', ''))

    if current is None:
        kindle_match = _KINDLE_PRICE_RE.search(buybox_text)
        if kindle_match:
            current = float(kindle_match.group(1).replace(',', ''))
            if current == 0:
                return 0.0, 0.0  # explicitly free to buy

    if current is None and is_kindle_buybox(buybox_text):
        current = parse_price(price_to_pay_text)

    if current is None:
        for text in selector_texts:
            current = parse_price(text)
            if current is not None:
                break

    # Any $0.00 not labelled "Kindle Price" is the Kindle Unlimited offer or swatch.
    if not current:
        return None, None

    list_price = current
    list_match = _LIST_PRICE_RE.search(buybox_text)
    if list_match:
        candidate = float(list_match.group(1).replace(',', ''))
        if candidate >= current:
            list_price = candidate

    return current, list_price
