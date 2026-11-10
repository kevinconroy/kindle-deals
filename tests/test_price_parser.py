"""Price parsing tests, using buy-box text captured from live product pages."""
from src.price_parser import extract_kindle_prices, parse_price

# Kindle Unlimited book, not a KU member: KU offer, then the real buy price.
KU_BUYBOX = (
    "Millions of stories to read or listen to, instantly, on any device. Learn more\n"
    "Read for Free\nStart your 30-day free trial\nOR\n"
    "Print List Price:\t$23.95\nKindle Price:\t$10.99\n\nSave $12.96 (54%)\n\n"
    "You Earn:\n\t\n33 pts Details\nBuy now with 1-Click"
)

KU_BUYBOX_NO_LIST = (
    "Millions of stories to read or listen to, instantly, on any device. Learn more\n"
    "Read for Free\nStart your 30-day free trial\nOR\nKindle Price:\t$9.99\n\n"
    "You Earn:\n\t\n30 pts Details\nBuy now with 1-Click"
)

DIGITAL_LIST_BUYBOX = (
    "Read for Free\nOR\nDigital List Price:\t$25.20\nKindle Price:\t$14.99\n"
    "Buy now with 1-Click"
)

# A print (paperback) product page: no Kindle price at all.
PRINT_BUYBOX = "$9.99\n$9\n.\n99\nYou Earn: 10 pts  Learn more\nFREE delivery Sunday\nIn Stock\nAdd to cart\nBuy Now"

FREE_BUYBOX = "Kindle Price:\t$0.00\nBuy now with 1-Click"


def test_parse_price():
    assert parse_price('$12.99') == 12.99
    assert parse_price('Kindle Price: $1,299.00') == 1299.00
    assert parse_price('') is None
    assert parse_price(None) is None
    assert parse_price('Read for Free') is None


def test_ku_book_uses_kindle_price_not_ku_zero():
    # The page-wide price selectors return the KU "$0.00"; the buy box has the real price.
    assert extract_kindle_prices(KU_BUYBOX, selector_texts=['$0.00'])[0] == 10.99


def test_print_list_price_is_not_the_kindle_list_price():
    # Comparing a Kindle price to the paperback price would fake a 50%-off deal.
    assert extract_kindle_prices(KU_BUYBOX) == (10.99, 10.99)


def test_ku_book_without_list_price_uses_current_as_list():
    assert extract_kindle_prices(KU_BUYBOX_NO_LIST, selector_texts=['$0.00']) == (9.99, 9.99)


def test_digital_list_price():
    assert extract_kindle_prices(DIGITAL_LIST_BUYBOX) == (14.99, 25.20)


def test_ku_extra_message_buy_price_wins():
    assert extract_kindle_prices('', ku_extra_text='$0.00 Kindle Unlimited or $4.99 to buy',
                                 selector_texts=['$0.00']) == (4.99, 4.99)


def test_zero_from_selectors_is_never_a_price():
    # Print page whose only "price" match is the KU swatch's $0.00 -> no Kindle price.
    assert extract_kindle_prices(PRINT_BUYBOX, selector_texts=['', '$0.00']) == (None, None)


def test_zero_from_ku_extra_message_is_rejected():
    assert extract_kindle_prices('', ku_extra_text='$0.00 with Kindle Unlimited') == (None, None)


def test_genuinely_free_kindle_book_is_accepted():
    assert extract_kindle_prices(FREE_BUYBOX) == (0.0, 0.0)


def test_selector_fallback_when_buybox_has_no_kindle_price():
    assert extract_kindle_prices('', selector_texts=['', '$3.99\n\nSave $10.95 (73%)']) == (3.99, 3.99)


def test_list_price_below_current_is_ignored():
    assert extract_kindle_prices('Digital List Price: $2.00\nKindle Price: $4.99') == (4.99, 4.99)
