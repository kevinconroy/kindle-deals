import os
import sys

import pytest

# check_deals.py uses flat imports (`from config import Config`), so src must
# be importable as a top-level package directory.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

import check_deals  # noqa: E402


class _FakeLocator:
    """Stand-in for a Playwright locator over a fixed element list."""

    def __init__(self, elements):
        self._elements = elements

    def count(self):
        return len(self._elements)

    def all(self):
        return list(self._elements)


class _FakeElement:
    def __init__(self, attrs):
        self._attrs = attrs

    def get_attribute(self, name):
        return self._attrs.get(name)


class _FakePage:
    """Fake page that serves elements per selector, recording navigation."""

    def __init__(self, selectors):
        self._selectors = selectors
        self.url = None

    def goto(self, url, **kwargs):
        self.url = url

    def wait_for_timeout(self, ms):
        pass

    def locator(self, selector):
        return _FakeLocator(self._selectors.get(selector, []))


def _link(href):
    return _FakeElement({'href': href})


def test_scrape_daily_deals_extracts_asins_from_product_links():
    """Current Amazon book-deals markup has no data-asin; ASINs live in /dp/ links.

    Regression for the silent Phase 2 failure: the deals page returned
    "Found 0 products" every day while the page was rendering fine.
    """
    page = _FakePage({
        'a[href*="/dp/"]': [
            _link('/dp/B000FBJHDA/ref=deals'),
            _link('https://www.amazon.com/Some-Title/dp/B000FC292K?tag=x'),
            _link('/dp/B000FCK3BE'),
        ],
    })

    asins = check_deals.scrape_daily_deals(page)

    assert sorted(asins) == ['B000FBJHDA', 'B000FC292K', 'B000FCK3BE']


def test_scrape_daily_deals_deduplicates_asins():
    page = _FakePage({
        'a[href*="/dp/"]': [
            _link('/dp/B000FBJHDA/ref=one'),
            _link('/dp/B000FBJHDA/ref=two'),
        ],
    })

    assert check_deals.scrape_daily_deals(page) == ['B000FBJHDA']


def test_scrape_daily_deals_falls_back_to_data_asin_markup():
    """Legacy grid markup must still work if Amazon serves it again."""
    page = _FakePage({
        'a[href*="/dp/"]': [],
        '[data-asin]': [
            _FakeElement({'data-asin': 'B000FBJHDA'}),
            _FakeElement({'data-asin': ''}),          # placeholder rows
            _FakeElement({'data-asin': 'tooshort'}),  # not an ASIN
        ],
    })

    assert check_deals.scrape_daily_deals(page) == ['B000FBJHDA']


def test_scrape_daily_deals_ignores_non_asin_dp_links():
    page = _FakePage({
        'a[href*="/dp/"]': [
            _link('/dp/not-an-asin'),
            _link('/gp/help/dp/'),
            _link(None),
        ],
        '[data-asin]': [],
    })

    assert check_deals.scrape_daily_deals(page) == []


def test_scrape_daily_deals_returns_empty_on_login_page():
    page = _FakePage({
        'input[name="email"]': [_FakeElement({})],
        'a[href*="/dp/"]': [_link('/dp/B000FBJHDA')],
    })

    assert check_deals.scrape_daily_deals(page) == []


def test_scrape_daily_deals_returns_empty_on_captcha():
    page = _FakePage({
        'form[action*="captcha" i]': [_FakeElement({})],
        'a[href*="/dp/"]': [_link('/dp/B000FBJHDA')],
    })

    assert check_deals.scrape_daily_deals(page) == []


def test_scrape_daily_deals_ignores_footer_links():
    """A blocked deals page still has footer ads with /dp/ links; they are not deals."""
    page = _FakePage({
        'a[href*="/dp/"]': [
            _link('/dp/product/B084KP3NG6?plattr=SCFOOT&ref_=footer_ACB'),
            _link('/dp/B0DVBL912R?plattr=ACOMFO&ie=UTF-8&ref_=footer_pay_sbcc'),
            _link('/dp/B000FBJHDA/ref=deals'),
        ],
    })

    assert check_deals.scrape_daily_deals(page) == ['B000FBJHDA']


class _CheckpointPage(_FakePage):
    """Amazon redirects to an "I am human" checkpoint instead of the deals page."""

    def goto(self, url, **kwargs):
        self.url = 'https://www.amazon.com/checkpoint/continue?token=v1.abc'


def test_scrape_daily_deals_returns_empty_on_human_check_redirect(caplog):
    page = _CheckpointPage({'a[href*="/dp/"]': [_link('/dp/B000FBJHDA')]})

    with caplog.at_level('ERROR'):
        assert check_deals.scrape_daily_deals(page) == []

    assert any('human' in r.getMessage().lower() for r in caplog.records)


def test_is_bot_check_detects_interstitial_and_checkpoint():
    assert check_deals.is_bot_check(_FakePage({'form[action*="captcha" i]': [_FakeElement({})]}))
    checkpoint = _FakePage({})
    checkpoint.url = 'https://www.amazon.com/checkpoint/continue?token=x'
    assert check_deals.is_bot_check(checkpoint)
    normal = _FakePage({})
    normal.url = 'https://www.amazon.com/dp/B000FBJHDA'
    assert not check_deals.is_bot_check(normal)


def test_scrape_daily_deals_warns_when_page_yields_nothing(caplog):
    """A rendering page with zero ASINs is a scraper failure, not a quiet day."""
    page = _FakePage({'a[href*="/dp/"]': [], '[data-asin]': []})

    with caplog.at_level('WARNING'):
        assert check_deals.scrape_daily_deals(page) == []

    assert any(r.levelname == 'WARNING' for r in caplog.records)


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, *args):
        pass

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def cursor(self, *a, **k):
        return _FakeCursor(self._rows)


class _FakeDB:
    """Minimal Database stand-in for the daily-deals phase."""

    def __init__(self, checked_today=()):
        self.conn = _FakeConn([(a,) for a in checked_today])
        self.deal_checks = []

    def get_bulk_last_notifications(self, asins):
        return {}

    def get_bulk_last_notification_dates(self, asins):
        return {}

    def get_bulk_previous_prices(self, asins):
        return {}

    def batch_writes(self):
        import contextlib
        return contextlib.nullcontext()

    def add_recommendation_book(self, asin, title=None, author=None):
        pass

    def add_deal_check(self, asin, was_deal, notified):
        self.deal_checks.append(asin)


class _NoMatchMatcher:
    """Matcher that loads cleanly but never matches, so the phase stops early."""

    sample_authors = ()
    sample_series = ()
    recommended_asins = ()

    def __init__(self, db):
        pass

    def is_match(self, asin, author, title):
        return False, None


@pytest.fixture
def _phase_env(monkeypatch):
    scraped = []
    monkeypatch.setattr(check_deals, 'SimilarityMatcher', _NoMatchMatcher)
    monkeypatch.setattr(check_deals, 'scrape_daily_deals', lambda *a, **k: ['B000FBJHDA'])

    def _fake_light(page, asin, **kwargs):
        scraped.append(asin)
        return {'title': 'A Title', 'author': 'An Author'}

    monkeypatch.setattr(check_deals, 'scrape_book_title_author', _fake_light)
    return scraped


def test_daily_deals_skips_asins_already_checked_today(_phase_env):
    db = _FakeDB(checked_today=['B000FBJHDA'])

    check_deals.check_daily_deals_phase(None, db, check_delay=0)

    assert _phase_env == []  # skipped, never scraped


def test_daily_deals_force_rechecks_asins_already_checked_today(_phase_env):
    """--force is documented as "check even if already checked today"; Phase 3
    writes deal_checks for every recommendation, so without this a forced re-run
    silently skips any deal that is also a tracked recommendation."""
    db = _FakeDB(checked_today=['B000FBJHDA'])

    check_deals.check_daily_deals_phase(None, db, check_delay=0, force=True)

    assert _phase_env == ['B000FBJHDA']  # re-checked despite today's record


def test_daily_deals_go_to_recommended_section_not_tracked():
    """Daily deals match by author/series/recommendation — they are not tracked samples."""
    tracked = [{'asin': 'B0TRACKED1'}]
    daily = [{'asin': 'B0DAILY001', 'match_reason': 'Same author: X'},
             {'asin': 'B0TRACKED1', 'match_reason': 'Same author: X'}]
    phase3 = [{'asin': 'B0REC00001'}, {'asin': 'B0DAILY001'}]

    tracked_out, recommended_out = check_deals.assign_deal_sections(tracked, daily, phase3)

    assert [d['asin'] for d in tracked_out] == ['B0TRACKED1']
    assert [d['asin'] for d in recommended_out] == ['B0DAILY001', 'B0REC00001']


class _ClearingPage(_FakePage):
    """Serves a checkpoint until `clears_after` polls, then the real page."""

    def __init__(self, selectors, clears_after):
        super().__init__(selectors)
        self.clears_after = clears_after
        self.polls = 0
        self.slept = 0
        self.gotos = []

    def goto(self, url, **kwargs):
        self.gotos.append(url)
        self.url = 'https://www.amazon.com/checkpoint/continue?token=x' if self.polls < self.clears_after else url

    def wait_for_timeout(self, ms):
        self.slept += ms
        self.polls += 1
        if self.polls >= self.clears_after and '/checkpoint/' in (self.url or ''):
            self.url = 'https://www.amazon.com/after-check'

    def wait_for_load_state(self, *args, **kwargs):
        pass


def test_wait_for_human_returns_when_check_cleared():
    page = _ClearingPage({}, clears_after=3)
    page.url = 'https://www.amazon.com/checkpoint/continue?token=x'

    assert check_deals.wait_for_human(page, timeout_seconds=60, poll_seconds=1) is True
    assert page.polls == 3


def test_wait_for_human_times_out():
    page = _ClearingPage({}, clears_after=999)
    page.url = 'https://www.amazon.com/checkpoint/continue?token=x'

    assert check_deals.wait_for_human(page, timeout_seconds=3, poll_seconds=1) is False


def test_handle_bot_check_headless_records_unresolved():
    check_deals.BOT_CHECKS.clear()
    page = _FakePage({})
    page.url = 'https://www.amazon.com/checkpoint/continue?token=x'

    assert check_deals.handle_bot_check(page, 'daily deals', 'https://x/deals', wait_seconds=0) is False
    assert [(e['where'], e['resolved']) for e in check_deals.BOT_CHECKS] == [('daily deals', False)]


def test_handle_bot_check_waits_for_human_then_reloads():
    check_deals.BOT_CHECKS.clear()
    page = _ClearingPage({}, clears_after=2)
    page.url = 'https://www.amazon.com/checkpoint/continue?token=x'

    assert check_deals.handle_bot_check(page, 'daily deals', 'https://x/deals', wait_seconds=60) is True
    assert page.gotos == ['https://x/deals']
    assert [(e['where'], e['resolved']) for e in check_deals.BOT_CHECKS] == [('daily deals', True)]


def test_scrape_daily_deals_waits_through_human_check():
    check_deals.BOT_CHECKS.clear()
    page = _ClearingPage({'a[href*="/dp/"]': [_link('/dp/B000FBJHDA')]}, clears_after=2)

    assert check_deals.scrape_daily_deals(page, bot_wait=60) == ['B000FBJHDA']


def test_run_status_lines():
    stats = {'tracked_total': 141, 'tracked_checked': 66,
             'rec_total': 505, 'rec_checked': 505, 'daily_scanned': 150}
    assert check_deals.run_status_lines(stats, []) == [
        "Tracked titles: 66 checked, 75 blocked by Amazon (retried next run)",
        "Recommendations: 505 checked",
        "Daily deals: 150 scanned",
    ]
    blocked_deals = [{'where': 'daily deals', 'url': 'u', 'resolved': False}]
    assert check_deals.run_status_lines({'daily_scanned': 0}, blocked_deals) == [
        "Daily deals: page blocked by Amazon's human check"]
    assert check_deals.run_status_lines({}, []) == []  # skipped phases are omitted


def test_is_error_page_detects_amazon_500():
    page = _FakePage({})
    page.url = 'https://www.amazon.com/error/500'
    assert check_deals.is_error_page(page)
    page.url = 'https://www.amazon.com/dp/B000FBJHDA'
    assert not check_deals.is_error_page(page)


class _ErrorPage(_FakePage):
    def goto(self, url, **kwargs):
        self.url = 'https://www.amazon.com/error/500'

    def wait_for_load_state(self, *args, **kwargs):
        pass


def test_scrapers_flag_error_pages_as_transient():
    page = _ErrorPage({})
    assert check_deals.scrape_book_info(page, 'B000FBJHDA') == {'transient_error': True}
    assert check_deals.scrape_book_title_author(page, 'B000FBJHDA') == {'transient_error': True}


def test_scrape_daily_deals_reports_amazon_error_page(caplog):
    page = _ErrorPage({'a[href*="/dp/"]': [_link('/dp/B000FBJHDA')]})

    with caplog.at_level('WARNING'):
        assert check_deals.scrape_daily_deals(page) == []

    assert any('error page' in r.getMessage().lower() for r in caplog.records)


def test_price_failure_alert_threshold():
    # Most tracked books unpriced -> the scraper no longer matches Amazon's layout.
    assert check_deals.needs_price_failure_alert(priced=0, unpriced=141)
    assert check_deals.needs_price_failure_alert(priced=5, unpriced=5)
    assert not check_deals.needs_price_failure_alert(priced=130, unpriced=11)
    assert not check_deals.needs_price_failure_alert(priced=0, unpriced=9)  # too few to judge
    assert not check_deals.needs_price_failure_alert(priced=0, unpriced=0)


def test_price_failure_alert_dry_run_sends_nothing(monkeypatch):
    sent = []
    monkeypatch.setattr(check_deals, 'EmailNotifier', lambda **kw: sent.append(kw))
    check_deals.send_price_failure_alert(None, 0, 20, ['https://www.amazon.com/dp/B0X'], dry_run=True)
    assert sent == []


class _PurchaseDB:
    def __init__(self):
        self.purchases, self.deleted = [], []

    def add_purchase(self, asin, price, points):
        self.purchases.append((asin, price, points))

    def mark_book_deleted(self, asin):
        self.deleted.append(asin)


def _queued(price=2.99):
    return {'asin': 'B07QPHT8CB', 'title': 'Cerulean', 'current_price': price}


def _run_queue(monkeypatch, info, result=None):
    bought = []
    monkeypatch.setattr(check_deals, 'scrape_book_info', lambda *a, **k: info)

    def attempt(page, asin, price, **kw):
        bought.append(asin)
        return result
    monkeypatch.setattr(check_deals.purchaser, 'attempt_purchase', attempt)
    db, deal = _PurchaseDB(), _queued()
    purchased = check_deals.run_queued_purchases(None, db, [deal], 'amazon.com')
    return db, deal, purchased, bought


def test_queued_purchase_buys_when_price_unchanged(monkeypatch):
    db, deal, purchased, bought = _run_queue(
        monkeypatch, {'current_price': 2.99},
        {'success': True, 'points_applied': 2.99, 'reason': 'purchased'})
    assert bought == ['B07QPHT8CB'] and purchased == ['B07QPHT8CB']
    assert db.purchases == [('B07QPHT8CB', 2.99, 2.99)]
    assert deal['auto_purchased'] is True


def test_queued_purchase_skipped_when_price_changed(monkeypatch):
    db, deal, purchased, bought = _run_queue(monkeypatch, {'current_price': 4.50})
    assert bought == [] and purchased == [] and db.purchases == []
    assert deal['needs_manual_purchase'] is True


def test_queued_purchase_skipped_when_page_blocked(monkeypatch):
    db, deal, purchased, bought = _run_queue(monkeypatch, None)
    assert bought == [] and db.purchases == []
    assert 'blocked' in deal['manual_reason']


def test_queued_purchase_dropped_when_already_owned(monkeypatch):
    db, deal, purchased, bought = _run_queue(monkeypatch, {'already_owned': True})
    assert bought == [] and db.deleted == ['B07QPHT8CB'] and deal['drop'] is True


def test_unconfirmed_purchase_is_recorded_so_it_is_never_rebought(monkeypatch):
    db, deal, purchased, bought = _run_queue(
        monkeypatch, {'current_price': 2.99},
        {'success': False, 'unconfirmed': True, 'points_applied': 2.99, 'reason': 'hidden'})
    assert db.purchases == [('B07QPHT8CB', 2.99, 2.99)]
    assert deal['auto_purchased'] is True and 'Your Orders' in deal['purchase_note']


def test_failed_purchase_is_not_recorded(monkeypatch):
    db, deal, purchased, bought = _run_queue(
        monkeypatch, {'current_price': 2.99},
        {'success': False, 'points_applied': None, 'reason': 'points not applied'})
    assert db.purchases == [] and deal['needs_manual_purchase'] is True


def test_tracked_samples_in_daily_deals_become_tracked_deals():
    daily = [{'asin': 'B084357H23', 'current_price': 2.99, 'match_reason': 'Same author'},
             {'asin': 'B000FBFNT2', 'current_price': 2.99, 'match_reason': 'Same author'}]
    own, rest = check_deals.split_tracked_daily_deals(daily, {'B084357H23'})
    assert [d['asin'] for d in own] == ['B084357H23']
    assert [d['asin'] for d in rest] == ['B000FBFNT2']
    assert 'match_reason' not in own[0] and own[0]['auto_purchased'] is False


def test_pause_seconds_is_delay_plus_jitter():
    for _ in range(50):
        assert 5.0 <= check_deals.pause_seconds(5000) <= 8.0


def test_tracked_daily_deal_already_found_in_phase1_is_not_added_twice():
    """2026-12-14: Rabbit Cake was found by Phase 1 and again on the deals page;
    it was queued to buy twice, emailed twice and notified twice."""
    daily = [{'asin': 'B01N3MPFHR', 'current_price': 2.99, 'match_reason': 'Same author'},
             {'asin': 'B000FBFNT2', 'current_price': 2.99, 'match_reason': 'Same author'}]
    own, rest = check_deals.split_tracked_daily_deals(
        daily, {'B01N3MPFHR'}, already_found={'B01N3MPFHR'})
    assert own == []
    assert [d['asin'] for d in rest] == ['B000FBFNT2']


def test_assign_deal_sections_dedupes_within_tracked():
    tracked = [{'asin': 'B01N3MPFHR'}, {'asin': 'B01N3MPFHR'}, {'asin': 'B0OTHER001'}]
    tracked_out, _ = check_deals.assign_deal_sections(tracked, [], [])
    assert [d['asin'] for d in tracked_out] == ['B01N3MPFHR', 'B0OTHER001']


def _run_paced(monkeypatch, results, pause=0.0, concurrency=1):
    import asyncio, time as _t
    monkeypatch.setattr(check_deals, 'pause_seconds', lambda ms: pause)
    calls = []

    async def scrape(page, asin):
        calls.append((asin, _t.monotonic()))
        return results(asin)

    pages = [object() for _ in range(concurrency)]
    out = asyncio.run(check_deals.run_paced_scrapes(
        [f'A{i}' for i in range(30)], pages, scrape, check_delay=5000))
    return calls, out


def test_paced_scrapes_stop_after_repeated_human_checks(monkeypatch):
    """2026-12-30: after a purchase every recommendation hit the human check, and
    Phase 3 kept loading ~1 page/s - a bot check didn't count as an error."""
    calls, out = _run_paced(monkeypatch, lambda asin: {'session_invalid': True})
    assert len(calls) == check_deals.MAX_CONSECUTIVE_ERRORS * 2
    assert len(out) == 30
    assert all(info.get('session_invalid') or info.get('transient_error') for _, info in out)


def test_paced_scrapes_pause_between_page_loads(monkeypatch):
    """The pause has to hold the tab: sleeping after returning it to the pool let
    the next task load a page immediately, so Phase 3 was never paced."""
    calls, _ = _run_paced(monkeypatch, lambda asin: {'title': asin}, pause=0.02)
    gaps = [b[1] - a[1] for a, b in zip(calls, calls[1:])]
    assert len(calls) == 30
    assert min(gaps) >= 0.018


def test_paced_scrapes_success_resets_error_streak(monkeypatch):
    seq = iter([{'transient_error': True}] * 9 + [{'title': 'ok'}] + [{'transient_error': True}] * 20)
    calls, _ = _run_paced(monkeypatch, lambda asin: next(seq))
    assert len(calls) == 20  # 9 errors, 1 success, then 10 errors before stopping
