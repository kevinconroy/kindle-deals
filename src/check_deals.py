#!/usr/bin/env python3
import argparse
import html as html_lib
import logging
import asyncio
import sys
import os
import random
import re
import time
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Tuple

from config import Config
from database import Database
from scraper import AmazonScraper
from deal_logic import should_notify, is_deal, rank_deals_for_email, filter_by_email_price
from similarity_matcher import SimilarityMatcher
from email_notifier import EmailNotifier
import purchaser
from price_parser import extract_kindle_prices

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def get_current_deal_day() -> datetime:
    """
    Get the current "deal day" considering 3 AM Eastern reset time.

    Deals reset at 3 AM Eastern. Uses zoneinfo for correct DST handling
    (EST is UTC-5, EDT is UTC-4; zoneinfo handles this automatically).
    Returns midnight of the current deal day.
    """
    try:
        from zoneinfo import ZoneInfo
        now_eastern = datetime.now(ZoneInfo('America/New_York'))
    except ImportError:
        # Python < 3.9: approximate Eastern time using UTC with DST heuristic
        # DST: second Sunday of March to first Sunday of November
        import calendar
        now_utc = datetime.utcnow()
        year = now_utc.year
        # Second Sunday of March
        march_first_weekday = calendar.weekday(year, 3, 1)
        dst_start_day = 1 + (6 - march_first_weekday) % 7 + 7
        dst_start = datetime(year, 3, dst_start_day, 2, 0, 0)
        # First Sunday of November
        nov_first_weekday = calendar.weekday(year, 11, 1)
        dst_end_day = 1 + (6 - nov_first_weekday) % 7
        dst_end = datetime(year, 11, dst_end_day, 2, 0, 0)
        is_dst = dst_start <= now_utc < dst_end
        offset_hours = -4 if is_dst else -5
        now_eastern = now_utc + timedelta(hours=offset_hours)

    if now_eastern.hour < 3:
        deal_day = now_eastern.date() - timedelta(days=1)
    else:
        deal_day = now_eastern.date()

    return datetime.combine(deal_day, datetime.min.time())


def calculate_savings_percent(current_price: float, list_price: float) -> int:
    """Calculate savings percentage"""
    if list_price == 0:
        return 0

    savings = ((list_price - current_price) / list_price) * 100
    return int(round(savings))


# Kindle-edition price elements only. Generic selectors (#price, #corePrice,
# #rightCol, the selected format swatch) give the paperback price on print
# product pages, and page-wide ones match carousel prices.
KINDLE_PRICE_SELECTORS = [
    '#kindle-price',
    '#tmm-grid-swatch-KINDLE .a-color-price',
    '.kindle-price .a-color-price',
    '.ebook-price-value',
]
# Amazon's buy-box layout since 2026-11 has no "Kindle Price:" label; the price is
# in this accessibility label ("$9.00 with 50 percent savings"). Trusted only in a
# Kindle buy box (see price_parser.is_kindle_buybox).
PRICE_TO_PAY_SELECTOR = '#buybox .apex-pricetopay-accessibility-label'


# Amazon bot checks: the "Click the button below to continue shopping"
# interstitial (form posting to /errors_page/validateCaptcha) and the
# "I am human" checkbox page (redirect to /checkpoint/continue). These need a
# human; the scrapers skip the page and say so rather than scraping junk.
BOT_CHECK_SELECTORS = ['form[action*="captcha" i]', 'iframe[src*="/checkpoint/"]']


def is_bot_check(page) -> bool:
    """True if Amazon served a human-verification page instead of content."""
    if '/checkpoint/' in (getattr(page, 'url', None) or ''):
        return True
    return any(page.locator(sel).count() > 0 for sel in BOT_CHECK_SELECTORS)


async def _async_is_bot_check(page) -> bool:
    """Async is_bot_check."""
    if '/checkpoint/' in (page.url or ''):
        return True
    for sel in BOT_CHECK_SELECTORS:
        if await page.locator(sel).count() > 0:
            return True
    return False


# Amazon serves /error/500 ("Sorry! Something went wrong!") when it throttles a
# session. That is not "no price": the book must be retried, not recorded as checked.
# After this many in a row a phase stops instead of hammering a throttled site.
MAX_CONSECUTIVE_ERRORS = 5
TRANSIENT_ERROR = {'transient_error': True}


def is_error_page(page) -> bool:
    """True if Amazon redirected to its generic error page (throttling)."""
    return '/error/' in (getattr(page, 'url', None) or '')


# Bot checks hit during this run: {'where', 'url', 'resolved'}. Reset per run;
# unresolved ones are reported in the email's status line (run_status_lines).
BOT_CHECKS: List[Dict[str, Any]] = []

# Per-run counts for the status line at the top of the deals email. Reset per run.
RUN_STATS: Dict[str, int] = {}

# Tracked samples are Kindle books, so nearly all should yield a price. When most
# don't, the scraper no longer matches Amazon's page layout. On 2026-11-11 a buy-box
# redesign made every price check fail, and the runs silently reported "No deals
# found" for five days, so this case now sends an alert email.
PRICE_FAILURE_ALERT_MIN_CHECKED = 10
PRICE_FAILURE_ALERT_RATIO = 0.5


def wait_for_human(page, timeout_seconds: int, poll_seconds: int = 3) -> bool:
    """
    Poll until the person at the browser clears the bot check, or time out.

    Like sync_library.wait_for_library: watches the page rather than blocking
    on a keypress, so it also works when not attached to a terminal.
    """
    waited = 0
    while is_bot_check(page):
        if waited >= timeout_seconds:
            return False
        page.wait_for_timeout(poll_seconds * 1000)
        waited += poll_seconds
    return True


def handle_bot_check(page, where: str, url: str, wait_seconds: int = 0) -> bool:
    """
    Return True if the page is usable, waiting for a human if allowed.

    With wait_seconds > 0 (a visible browser), print a prompt and wait for the
    person to complete the check, then reload `url`. The check itself is never
    automated. Every check is recorded in BOT_CHECKS for the end-of-run alert.
    """
    if not is_bot_check(page):
        return True

    if wait_seconds > 0:
        print("\n" + "=" * 70)
        print(f"  Amazon wants a human check ({where}).")
        print("  Complete it in the browser window; the run continues on its own.")
        print("=" * 70)
        logger.warning(f"Waiting up to {wait_seconds}s for a human to clear the bot check ({where})")
        if wait_for_human(page, wait_seconds):
            page.goto(url, wait_until='domcontentloaded', timeout=30000)
            page.wait_for_timeout(2000)
            if not is_bot_check(page):
                logger.info(f"Bot check cleared ({where}), continuing")
                BOT_CHECKS.append({'where': where, 'url': url, 'resolved': True})
                return True

    BOT_CHECKS.append({'where': where, 'url': url, 'resolved': False})
    logger.error(f"Amazon human-verification page blocked {where} - skipping")
    return False


def pause_seconds(check_delay_ms: int) -> float:
    """
    Pause between page loads: check_delay plus up to 60% random jitter.

    Evenly spaced requests look automated; a varied, slower pace trips Amazon's
    human check less often (it hit after purchases and deletes in Nov 2026).
    """
    return check_delay_ms / 1000 * random.uniform(1.0, 1.6)


def run_status_lines(stats: Dict[str, int], bot_checks: List[Dict[str, Any]]) -> List[str]:
    """One line per phase that ran: how many titles were checked and how many Amazon blocked."""
    def line(label, checked, total):
        blocked = total - checked
        text = f"{label}: {checked} checked"
        if blocked:
            text += f", {blocked} blocked by Amazon (retried next run)"
        return text

    lines = []
    if 'tracked_total' in stats:
        lines.append(line("Tracked titles", stats['tracked_checked'], stats['tracked_total']))
    if 'rec_total' in stats:
        lines.append(line("Recommendations", stats['rec_checked'], stats['rec_total']))
    if any(e['where'] == 'daily deals' and not e['resolved'] for e in bot_checks):
        lines.append("Daily deals: page blocked by Amazon's human check")
    elif 'daily_scanned' in stats:
        lines.append(f"Daily deals: {stats['daily_scanned']} scanned")
    return lines


def run_queued_purchases(page, db: Database, queue: List[Dict[str, Any]], domain: str,
                         scraper=None, bot_wait: int = 0, require_full: bool = True,
                         screenshot_dir: Optional[str] = None, action_delay: int = 500,
                         max_points: int = 500) -> List[str]:
    """
    Auto-buy queued tracked deals at the end of the browser session.

    Re-opens each product page and re-reads the price first (the queue can be an
    hour old), then buys only if it is unchanged. Updates each deal dict in place
    for the email. Returns the ASINs recorded as purchased.
    """
    purchased = []
    for deal in queue:
        asin, title, price = deal['asin'], deal['title'], deal['current_price']
        info = scrape_book_info(page, asin, domain=domain, scraper=scraper, bot_wait=bot_wait)
        reason = None
        if not info or info.get('transient_error'):
            reason = "Amazon blocked the product page before buying"
        elif info.get('already_owned'):
            db.mark_book_deleted(asin)
            deal['drop'] = True  # bought some other way; nothing to tell the user
            logger.info(f"Not buying {title}: already in your library")
            continue
        elif info.get('current_price') is None or abs(info['current_price'] - price) > 0.01:
            reason = f"price changed before buying (now {info.get('current_price')})"
        if reason:
            deal['needs_manual_purchase'] = True
            deal['manual_reason'] = reason
            logger.warning(f"Did NOT auto-purchase {title} (${price:.2f}): {reason}")
            continue

        result = purchaser.attempt_purchase(
            page, asin, price, require_full_coverage=require_full,
            screenshot_dir=screenshot_dir, action_delay=action_delay / 1000,
            max_points=max_points)
        if result['success'] or result.get('unconfirmed'):
            # Record immediately (idempotency): an unconfirmed order was placed with
            # points confirmed, and must never be bought a second time.
            db.add_purchase(asin, price, result['points_applied'])
            purchased.append(asin)
            deal['auto_purchased'] = True
            deal['points_applied'] = result['points_applied']
            if result.get('unconfirmed'):
                deal['purchase_note'] = "Amazon's human check hid the confirmation; check Your Orders"
                logger.warning(f"AUTO-PURCHASE UNCONFIRMED {title} - ${price:.2f}: {result['reason']}")
            else:
                logger.info(f"AUTO-PURCHASED {title} - ${price:.2f} "
                            f"(points ${result['points_applied']:.2f})")
        else:
            # We did NOT buy (never spend cash without confirmation).
            deal['needs_manual_purchase'] = True
            deal['manual_reason'] = result['reason']
            logger.warning(f"Did NOT auto-purchase {title} (${price:.2f}): "
                           f"{result['reason']}. Flagged for manual confirmation.")
    return purchased


def needs_price_failure_alert(priced: int, unpriced: int) -> bool:
    """True if so many tracked books had no price that the scraper is likely broken."""
    total = priced + unpriced
    return total >= PRICE_FAILURE_ALERT_MIN_CHECKED and unpriced / total >= PRICE_FAILURE_ALERT_RATIO


def send_price_failure_alert(config: Config, priced: int, unpriced: int,
                             examples: List[str], dry_run: bool = False) -> None:
    """Email the user that price scraping is failing (likely an Amazon layout change)."""
    total = priced + unpriced
    items = "".join(f"<li><a href=\"{html_lib.escape(u)}\">{html_lib.escape(u)}</a></li>"
                    for u in examples[:10])
    html = (
        "<html><body style=\"font-family: sans-serif\">"
        "<h2>Kindle Deals: price checks are failing</h2>"
        f"<p>No Kindle price could be read for {unpriced} of {total} tracked books this run, "
        "so deals are not being detected. Amazon has most likely changed its product page "
        "layout and <code>src/price_parser.py</code> needs updating.</p>"
        f"<p>Examples:</p><ul>{items}</ul>"
        "</body></html>"
    )
    if dry_run:
        logger.info(f"DRY RUN: would send price-failure alert ({unpriced}/{total} unpriced)")
        return
    notifier = EmailNotifier(
        smtp_server=config.get('email.smtp_server'),
        smtp_port=config.get('email.smtp_port'),
        from_address=config.get('email.from_address'),
        password=config.get_email_password()
    )
    notifier.send_email(config.get('email.to_address'),
                        "Kindle Deals: price checks are failing", html)
    logger.info("Sent price-failure alert email")


def _inner_text(page, selector: str) -> str:
    """Inner text of the first match, or '' if absent."""
    try:
        elem = page.locator(selector).first
        return elem.inner_text().strip() if elem.count() > 0 else ''
    except Exception:
        return ''


async def _async_inner_text(page, selector: str) -> str:
    """Async inner text of the first match, or '' if absent."""
    try:
        elem = page.locator(selector).first
        return (await elem.inner_text()).strip() if await elem.count() > 0 else ''
    except Exception:
        return ''


def scrape_book_info(page, asin: str, domain: str = 'amazon.com',
                     scraper=None, bot_wait: int = 0) -> Optional[Dict[str, Any]]:
    """Scrape book information from Amazon product page"""
    try:
        # Navigate to product page
        url = f"https://www.{domain}/dp/{asin}"
        logger.debug(f"Navigating to {url}")
        page.goto(url, wait_until='domcontentloaded', timeout=15000)
        if is_error_page(page):
            logger.warning(f"Amazon error page for {asin} (throttled?) - will retry next run")
            return dict(TRANSIENT_ERROR)

        # Check if we hit a CAPTCHA or login page
        if page.locator('input[name="email"]').count() > 0:
            logger.error(f"Hit login page for {asin} - session may have expired")
            if scraper:
                scraper.mark_session_invalid()
            return None

        if not handle_bot_check(page, f"product {asin}", url, bot_wait):
            if scraper:
                scraper.mark_session_invalid()
            return None

        # Check if book is already owned (has "Read Now" button)
        # Note: "Read for Free" just means Kindle Unlimited, NOT owned
        already_owned = False
        read_now_selectors = [
            ('button:has-text("Read Now")', 'button with text Read Now'),
            ('a:has-text("Read Now")', 'link with text Read Now'),
            ('#kindle-reader-button', 'kindle reader button'),
            ('a[href*="/read/"]', 'read link'),
            ('input[value*="Read Now"]', 'input with Read Now'),
            ('#kop-button-ingress', 'Kindle Owners Program button')
        ]
        for selector, description in read_now_selectors:
            try:
                count = page.locator(selector).count()
                if count > 0:
                    logger.info(f"Book {asin} already owned (found {description})")
                    already_owned = True
                    break
            except Exception as e:
                logger.debug(f"Error checking selector {selector}: {e}")
                continue

        if already_owned:
            return {
                'title': None,
                'author': None,
                'cover_url': None,
                'current_price': None,
                'list_price': None,
                'already_owned': True
            }
        else:
            # Check for "Buy now" button to confirm it's not owned
            buy_now_count = page.locator('input[value*="Buy now"], button:has-text("Buy now")').count()
            if buy_now_count > 0:
                logger.debug(f"Book {asin} not owned (found 'Buy now' button)")
            else:
                logger.debug(f"Book {asin} not owned (no 'Read Now' button found)")

        # Extract title
        title = None
        try:
            title_elem = page.locator('#productTitle').first
            title_elem.wait_for(state='visible', timeout=3000)
            title = title_elem.inner_text().strip()
            logger.debug(f"Found title: {title}")
        except Exception as e:
            logger.debug(f"Could not find title: {e}")
            pass

        # Extract author - try multiple selectors
        author = None
        author_selectors = [
            '.author .contributorNameID',
            '#bylineInfo .author a.contributorNameID',
            'span.author a',
            '#bylineInfo span.author',
            'a[data-asin] .author',
            '.contributorNameTrigger'
        ]
        for selector in author_selectors:
            try:
                author_elem = page.locator(selector).first
                if author_elem.count() > 0:
                    author = author_elem.inner_text().strip()
                    logger.debug(f"Found author: {author} using selector: {selector}")
                    break
            except Exception:
                continue
        if not author:
            logger.debug(f"Could not find author for {asin}")

        # Extract cover image - try multiple selectors
        cover_url = None
        cover_selectors = [
            '#ebooksImgBlkFront',
            '#imgBlkFront',
            '#ebooksProductImage',
            '#landingImage',
            'img.a-dynamic-image',
            '#main-image',
            'img[data-a-dynamic-image]'
        ]
        for selector in cover_selectors:
            try:
                img_elem = page.locator(selector).first
                if img_elem.count() > 0:
                    cover_url = img_elem.get_attribute('src')
                    logger.debug(f"Found cover: {cover_url} using selector: {selector}")
                    break
            except Exception:
                continue
        if not cover_url:
            logger.debug(f"Could not find cover for {asin}")

        # Extract Kindle buy price and list price (see price_parser for why the
        # buy box labels, not page-wide price selectors, are authoritative)
        current_price, list_price = extract_kindle_prices(
            _inner_text(page, '#buybox'),
            _inner_text(page, '.kindleExtraMessage'),
            [_inner_text(page, sel) for sel in KINDLE_PRICE_SELECTORS],
            _inner_text(page, PRICE_TO_PAY_SELECTOR),
        )
        if current_price is None:
            logger.debug(f"No Kindle buy price found for {asin}")

        return {
            'title': title,
            'author': author,
            'cover_url': cover_url,
            'current_price': current_price,
            'list_price': list_price
        }

    except Exception as e:
        logger.error(f"Failed to scrape {asin}: {e}")
        return None


def scrape_book_title_author(page, asin: str, domain: str = 'amazon.com',
                             scraper=None, bot_wait: int = 0) -> Optional[Dict[str, Any]]:
    """Lightweight scrape: only fetch title and author for Phase 2 match-gate filtering."""
    try:
        url = f"https://www.{domain}/dp/{asin}"
        page.goto(url, wait_until='domcontentloaded', timeout=15000)
        if is_error_page(page):
            logger.warning(f"Amazon error page for {asin} (throttled?) - will retry next run")
            return dict(TRANSIENT_ERROR)

        # Check for session issues
        if page.locator('input[name="email"]').count() > 0:
            logger.error(f"Hit login page for {asin}")
            if scraper:
                scraper.mark_session_invalid()
            return None
        if not handle_bot_check(page, f"product {asin}", url, bot_wait):
            if scraper:
                scraper.mark_session_invalid()
            return None

        title = None
        try:
            title_elem = page.locator('#productTitle').first
            title_elem.wait_for(state='visible', timeout=3000)
            title = title_elem.inner_text().strip()
        except Exception:
            pass

        author = None
        for selector in ['.author .contributorNameID', '#bylineInfo .author a.contributorNameID',
                         'span.author a', '#bylineInfo span.author',
                         'a[data-asin] .author', '.contributorNameTrigger']:
            try:
                elem = page.locator(selector).first
                if elem.count() > 0:
                    author = elem.inner_text().strip()
                    break
            except Exception:
                continue

        return {'title': title, 'author': author}
    except Exception as e:
        logger.error(f"Failed lightweight scrape for {asin}: {e}")
        return None


def scrape_daily_deals(page, domain: str = 'amazon.com', bot_wait: int = 0) -> List[str]:
    """Scrape ASINs from Amazon's daily Kindle deals page."""
    deals_url = f"https://www.{domain}/amz-books/book-deals?filters=v1%3AFORMAT%5Bkindle_edition%5D"

    logger.info("Navigating to daily deals page...")
    try:
        page.goto(deals_url, wait_until='domcontentloaded', timeout=30000)
        page.wait_for_timeout(3000)
    except Exception as e:
        logger.error(f"Failed to load daily deals page: {e}")
        return []

    if is_error_page(page):
        logger.warning("Daily deals page returned Amazon's error page (throttled?) - "
                       "Phase 2 skipped this run")
        return []

    # Check for session expiry or CAPTCHA
    if page.locator('input[name="email"]').count() > 0:
        logger.error("Hit login page on daily deals — session expired")
        return []
    if not handle_bot_check(page, 'daily deals', deals_url, bot_wait):
        return []

    asins = []
    try:
        # The deals page renders books as product links; it carries no
        # data-asin attributes, so pull the ASIN out of the /dp/ URL.
        links = page.locator('a[href*="/dp/"]').all()
        logger.info(f"Found {len(links)} product links on deals page")
        for link in links:
            try:
                href = link.get_attribute('href')
                if not href or 'ref_=footer' in href or 'plattr=' in href:
                    continue  # site footer ads (Amazon card, etc.), not deals
                match = re.search(r'/dp/([A-Z0-9]{10})', href)
                if match:
                    asins.append(match.group(1))
            except Exception as e:
                logger.debug(f"Error extracting ASIN: {e}")
                continue

        # Fall back to the legacy grid markup if Amazon serves it again.
        if not asins:
            products = page.locator('[data-asin]').all()
            logger.info(f"No /dp/ links matched; trying {len(products)} data-asin elements")
            for product in products:
                try:
                    asin = product.get_attribute('data-asin')
                    if asin and len(asin) == 10:
                        asins.append(asin)
                except Exception as e:
                    logger.debug(f"Error extracting ASIN: {e}")
                    continue
    except Exception as e:
        logger.error(f"Error scraping daily deals ASINs: {e}")
        return []

    unique_asins = list(set(asins))
    if not unique_asins:
        # The page loaded without login/CAPTCHA yet yielded nothing — that is a
        # broken scraper, not a day with no deals. Make it loud in the log.
        logger.warning(
            "Deals page yielded 0 ASINs — the deal grid did not load (Amazon throttling "
            "this session) or the markup changed; Phase 2 found nothing this run"
        )
    else:
        logger.info(f"Found {len(unique_asins)} unique deal ASINs")
    return unique_asins


def assign_deal_sections(tracked: List[Dict[str, Any]], daily: List[Dict[str, Any]],
                         recommended: List[Dict[str, Any]]
                         ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Split deals into the email's Tracked and Recommended sections.

    Tracked is only the user's own samples (Phase 1). Daily deals (Phase 2) are
    matched by author, series or "also bought", so they are recommendations,
    alongside Phase 3. Each ASIN appears once: a book already in Tracked is
    dropped from Recommended, and daily deals win over Phase 3 duplicates.
    """
    seen = set()
    unique_tracked = []
    for deal in tracked:  # a tracked sample can arrive from Phase 1 and Phase 2
        if deal['asin'] not in seen:
            seen.add(deal['asin'])
            unique_tracked.append(deal)
    merged = []
    for deal in daily + recommended:
        if deal['asin'] not in seen:
            seen.add(deal['asin'])
            merged.append(deal)
    return unique_tracked, merged


def split_tracked_daily_deals(daily: List[Dict[str, Any]], tracked_asins: set,
                              already_found: Optional[set] = None
                              ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Separate daily-deal matches that are the user's own tracked samples.

    Phase 2 records every deal it checks, so Phase 1 skips those books for the
    rest of the day; a tracked sample found on the deals page must therefore be
    handled as a tracked deal (Tracked section, auto-purchase) right here.
    2026-11-16: Addie LaRue ($2.99, tracked) only reached the Recommended section.

    A tracked sample Phase 1 already found (`already_found`) is dropped from both
    lists. 2026-12-14: Rabbit Cake was found by both phases and queued to buy,
    emailed and notified twice.
    """
    already_found = already_found or set()
    own = [d for d in daily if d['asin'] in tracked_asins and d['asin'] not in already_found]
    rest = [d for d in daily if d['asin'] not in tracked_asins]
    for deal in own:
        deal.pop('match_reason', None)
        deal.update(auto_purchased=False, points_applied=None,
                    needs_manual_purchase=False, manual_reason=None)
    return own, rest


def check_daily_deals_phase(page, db: Database, check_delay: int, dry_run: bool = False,
                            domain: str = 'amazon.com', scraper=None,
                            force: bool = False,
                            cooldown_days: int = None,
                            bot_wait: int = 0) -> List[Dict[str, Any]]:
    """
    Check today's daily deals for matches against user's interests.

    Args:
        force: Re-check deals even if already recorded in deal_checks today
        cooldown_days: Re-notify about a still-live deal after this many days

    Returns list of deal dicts for matched books.
    """
    matcher = SimilarityMatcher(db)
    logger.info(f"Loaded matcher with {len(matcher.sample_authors)} authors, "
                f"{len(matcher.sample_series)} series, "
                f"{len(matcher.recommended_asins)} recommendations")

    deals_found = []
    deal_asins = scrape_daily_deals(page, domain=domain, bot_wait=bot_wait)
    RUN_STATS['daily_scanned'] = len(deal_asins)
    consecutive_errors = 0
    logger.info(f"Checking {len(deal_asins)} daily deals for matches...")

    # Bulk fetch already-checked ASINs for today (unless force mode)
    if not dry_run and not force:
        cursor = db.conn.cursor()
        try:
            cursor.execute("SELECT asin FROM deal_checks WHERE check_date = CURDATE()")
            already_checked_today = {row[0] for row in cursor.fetchall()}
        finally:
            cursor.close()
    else:
        already_checked_today = set()

    # Bulk pre-fetch notification and price data for all deal ASINs
    bulk_last_notifs = db.get_bulk_last_notifications(deal_asins)
    bulk_last_notif_dates = db.get_bulk_last_notification_dates(deal_asins)
    bulk_prev_prices = db.get_bulk_previous_prices(deal_asins)

    for asin in deal_asins:
        # Skip if already checked today
        if not dry_run and asin in already_checked_today:
            logger.debug(f"Skipping {asin} - already checked today")
            continue

        # Step 1: Lightweight scrape for match check only (avoids full scrape for non-matches)
        light_info = scrape_book_title_author(page, asin, domain=domain, scraper=scraper,
                                              bot_wait=bot_wait)
        time.sleep(pause_seconds(check_delay))  # Delay after every page load to avoid rate limiting

        if light_info and light_info.get('transient_error'):
            consecutive_errors += 1
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                logger.warning(f"{consecutive_errors} Amazon error pages in a row - "
                               "stopping daily deals; unchecked deals are retried next run")
                break
            continue  # not recorded, so it is retried
        consecutive_errors = 0

        if not light_info or not light_info.get('title'):
            logger.warning(f"Could not scrape title/author for {asin}")
            if not dry_run:
                with db.batch_writes():
                    db.add_recommendation_book(asin)
                    db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        title = light_info.get('title')
        author = light_info.get('author', '')

        # Step 2: Check for match BEFORE full scrape
        is_match, match_reason = matcher.is_match(asin, author, title)
        if not is_match:
            logger.debug(f"No match: {title}")
            if not dry_run:
                with db.batch_writes():
                    db.add_recommendation_book(asin, title, author)
                    db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        # Step 3: Only full-scrape books that actually matched
        book_info = scrape_book_info(page, asin, domain=domain, scraper=scraper,
                                     bot_wait=bot_wait)
        time.sleep(pause_seconds(check_delay))  # Delay after every full scrape

        if book_info and book_info.get('transient_error'):
            continue  # not recorded, so it is retried

        if not book_info or book_info.get('already_owned'):
            if not dry_run:
                with db.batch_writes():
                    db.add_recommendation_book(asin, title, author)
                    db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        # Prefer richer data from full scrape over lightweight scrape
        title = book_info.get('title') or title
        author = book_info.get('author') or author
        cover_url = book_info.get('cover_url')
        current_price = book_info.get('current_price')
        list_price = book_info.get('list_price')

        # Check price
        if current_price is None or list_price is None:
            logger.debug(f"Skipping {title} - no price info")
            if not dry_run:
                with db.batch_writes():
                    db.add_recommendation_book(asin, title, author, cover_url)
                    db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        if not is_deal(current_price, list_price):
            logger.info(f"Match but not a deal: {title} (${current_price})")
            if not dry_run:
                with db.batch_writes():
                    db.add_recommendation_book(asin, title, author, cover_url)
                    db.add_price_history(asin, current_price, list_price)
                    db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        # Check notification rules — do not re-notify at same/higher price
        last_notified_price = bulk_last_notifs.get(asin)
        if not should_notify(current_price, list_price, last_notified_price,
                             bulk_last_notif_dates.get(asin), cooldown_days):
            logger.debug(f"Skipping {title} - already notified at same/lower price (${last_notified_price})")
            if not dry_run:
                with db.batch_writes():
                    db.add_recommendation_book(asin, title, author, cover_url)
                    db.add_price_history(asin, current_price, list_price)
                    db.add_deal_check(asin, was_deal=True, notified=False)
            continue

        savings_percent = calculate_savings_percent(current_price, list_price)
        previous_price = bulk_prev_prices.get(asin)
        logger.info(f"Daily deal match: {title} - ${current_price:.2f} ({match_reason})")

        deals_found.append({
            'asin': asin,
            'title': title,
            'author': author,
            'cover_url': cover_url,
            'current_price': current_price,
            'list_price': list_price,
            'previous_price': previous_price,
            'savings_percent': savings_percent,
            'match_reason': match_reason
        })

        if not dry_run:
            with db.batch_writes():
                db.add_recommendation_book(asin, title, author, cover_url)
                db.add_price_history(asin, current_price, list_price)
                # Notification rows are written after the email actually goes out,
                # so a deal held back by the per-email cap is not suppressed.
                db.add_deal_check(asin, was_deal=True, notified=True)

    logger.info(f"Found {len(deals_found)} daily deal matches")
    return deals_found


async def _async_scrape_book_info(page, asin: str, domain: str = 'amazon.com') -> Optional[Dict[str, Any]]:
    """Async version of scrape_book_info for parallel recommendation checking."""
    try:
        url = f"https://www.{domain}/dp/{asin}"
        logger.debug(f"Navigating to {url}")
        await page.goto(url, wait_until='domcontentloaded', timeout=15000)
        if is_error_page(page):
            return dict(TRANSIENT_ERROR)

        # Check for CAPTCHA or login
        if await page.locator('input[name="email"]').count() > 0:
            logger.error(f"Hit login page for {asin} - session may have expired")
            return {'session_invalid': True}
        if await _async_is_bot_check(page):
            logger.error(f"Hit Amazon human-verification page for {asin} - skipping")
            return {'session_invalid': True}

        # Check if already owned
        already_owned = False
        for selector in [
            'button:has-text("Read Now")', 'a:has-text("Read Now")',
            '#kindle-reader-button', 'a[href*="/read/"]',
            'input[value*="Read Now"]', '#kop-button-ingress'
        ]:
            try:
                if await page.locator(selector).count() > 0:
                    already_owned = True
                    break
            except Exception:
                continue

        if already_owned:
            return {'title': None, 'author': None, 'cover_url': None,
                    'current_price': None, 'list_price': None, 'already_owned': True}

        # Extract title
        title = None
        try:
            title_elem = page.locator('#productTitle').first
            await title_elem.wait_for(state='visible', timeout=3000)
            title = (await title_elem.inner_text()).strip()
        except Exception:
            pass

        # Extract author
        author = None
        for selector in ['.author .contributorNameID', '#bylineInfo .author a.contributorNameID',
                         'span.author a', '#bylineInfo span.author',
                         'a[data-asin] .author', '.contributorNameTrigger']:
            try:
                elem = page.locator(selector).first
                if await elem.count() > 0:
                    author = (await elem.inner_text()).strip()
                    break
            except Exception:
                continue

        # Extract cover
        cover_url = None
        for selector in ['#ebooksImgBlkFront', '#imgBlkFront', '#ebooksProductImage',
                         '#landingImage', 'img.a-dynamic-image', '#main-image',
                         'img[data-a-dynamic-image]']:
            try:
                elem = page.locator(selector).first
                if await elem.count() > 0:
                    cover_url = await elem.get_attribute('src')
                    break
            except Exception:
                continue

        # Extract Kindle buy price and list price (shared with scrape_book_info)
        current_price, list_price = extract_kindle_prices(
            await _async_inner_text(page, '#buybox'),
            await _async_inner_text(page, '.kindleExtraMessage'),
            [await _async_inner_text(page, sel) for sel in KINDLE_PRICE_SELECTORS],
            await _async_inner_text(page, PRICE_TO_PAY_SELECTOR),
        )

        return {'title': title, 'author': author, 'cover_url': cover_url,
                'current_price': current_price, 'list_price': list_price}

    except Exception as e:
        logger.error(f"Failed to scrape {asin}: {e}")
        return None


async def run_paced_scrapes(asins: List[str], pages: list, scrape, check_delay: int
                            ) -> List[Any]:
    """
    Scrape each ASIN on a fixed pool of pages, paced and with a circuit breaker.

    - Each worker sleeps `pause_seconds(check_delay)` while still holding its page,
      so with N pages there are at most N page loads per pause. (Sleeping after
      returning the page let the next task load immediately: Phase 3 was unpaced.)
    - Amazon error pages (`transient_error`) and human-check / sign-in pages
      (`session_invalid`) both count toward the error streak; after
      MAX_CONSECUTIVE_ERRORS * 2 in a row the remaining ASINs are returned as
      TRANSIENT_ERROR without loading anything, and are retried next run.
      2026-12-30: after a 1-Click every recommendation hit the human check and
      Phase 3 kept loading about one page a second.

    Returns asyncio.gather results: (asin, info_or_None) tuples or exceptions.
    """
    page_pool: asyncio.Queue = asyncio.Queue()
    for page in pages:
        page_pool.put_nowait(page)
    state = {'errors': 0, 'checked': 0}

    async def scrape_one(asin: str):
        page = await page_pool.get()
        result = None
        try:
            if state['errors'] >= MAX_CONSECUTIVE_ERRORS * 2:
                return (asin, dict(TRANSIENT_ERROR))  # throttled: stop hitting Amazon
            logger.debug(f"Scraping recommendation: {asin}")
            try:
                result = await scrape(page, asin)
            except Exception as e:
                logger.error(f"Worker error for {asin}: {e}")
            if result and (result.get('transient_error') or result.get('session_invalid')):
                state['errors'] += 1
                if state['errors'] == MAX_CONSECUTIVE_ERRORS * 2:
                    logger.warning(f"{state['errors']} blocked/error pages in a row - stopping "
                                   "recommendation checks; the rest are retried next run")
            elif result is not None:
                state['errors'] = 0
            state['checked'] += 1
            if state['checked'] % 10 == 0:
                logger.info(f"Progress: {state['checked']}/{len(asins)} recommendations checked")
            await asyncio.sleep(pause_seconds(check_delay))  # pace while holding the page
            return (asin, result)
        finally:
            page_pool.put_nowait(page)

    return await asyncio.gather(*(scrape_one(a) for a in asins), return_exceptions=True)


async def _async_scrape_recommendations(session_path: str, headless: bool,
                                         page_timeout: int, rec_asins: List[str],
                                         check_delay: int, concurrency: int,
                                         domain: str = 'amazon.com') -> List[tuple]:
    """
    Scrape recommendation book info using async Playwright with concurrency control.

    Returns list of (asin, book_info_dict_or_None) tuples.
    """
    from playwright.async_api import async_playwright

    results = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        context = await browser.new_context(
            storage_state=session_path if os.path.exists(session_path) else None
        )
        context.set_default_timeout(page_timeout)

        # A fixed pool of pages, reused — avoids per-ASIN page creation/teardown
        # overhead that causes CPU spikes
        pages = []
        try:
            pages = [await context.new_page() for _ in range(concurrency)]

            async def scrape(page, asin):
                return await _async_scrape_book_info(page, asin, domain=domain)

            raw_results = await run_paced_scrapes(rec_asins, pages, scrape, check_delay)

            # Handle exceptions (CancelledError is BaseException, not caught by inner try/except)
            results = []
            for raw in raw_results:
                if isinstance(raw, BaseException):
                    logger.error(f"Async task raised: {raw}")
                    continue
                results.append(raw)  # each is (asin, info_or_None)

        finally:
            for p_obj in pages:
                try:
                    await p_obj.close()
                except Exception:
                    pass

        # Only save session state if at least one scrape succeeded (not session_invalid)
        successful = sum(
            1 for _, info in results
            if info is not None
            and isinstance(info, dict)
            and not info.get('session_invalid')
            and not info.get('transient_error')
        )
        if successful > 0:
            await context.storage_state(path=session_path)
        else:
            logger.warning("No recommendations scraped successfully — not saving session state")
        await context.close()
        await browser.close()

    return results


def check_recommendations_phase(session_path: str, headless: bool, page_timeout: int,
                                 db: Database, check_delay: int,
                                 concurrency: int = 3, dry_run: bool = False,
                                 domain: str = 'amazon.com',
                                 cooldown_days: int = None,
                                 force: bool = False) -> List[Dict[str, Any]]:
    """
    Check prices for all recommended books using parallel async Playwright tabs.

    Uses async Playwright with asyncio.Semaphore for concurrency control.
    Scraping happens concurrently; DB operations happen sequentially after.

    Args:
        session_path: Path to browser session state file
        headless: Run browser in headless mode
        page_timeout: Page load timeout in milliseconds
        db: Database instance
        check_delay: Delay between checks in milliseconds
        concurrency: Number of parallel browser tabs
        dry_run: If True, don't update database

    Returns:
        List of deal dicts for recommended books that qualify
    """
    rec_asins = db.get_unchecked_recommendation_asins(force=force)
    if not rec_asins:
        logger.info("No unchecked recommendation ASINs to process")
        return []

    random.shuffle(rec_asins)  # see Phase 1: don't starve the same books when blocked
    logger.info(f"Checking {len(rec_asins)} recommended books with {concurrency} parallel tabs...")

    # Run async scraping
    scrape_results = asyncio.run(_async_scrape_recommendations(
        session_path, headless, page_timeout, rec_asins, check_delay, concurrency,
        domain=domain
    ))

    # Process results with DB operations (synchronous)
    deals_found = []
    error_count = 0
    transient_count = 0
    blocked_count = 0

    # Reconnect after potentially long async scraping session
    db.ping_reconnect()

    # Bulk pre-fetch previous prices, last notifications, and recommendation sources
    result_asins = [asin for asin, _ in scrape_results]
    bulk_prev_prices = db.get_bulk_previous_prices(result_asins)
    bulk_last_notifs = db.get_bulk_last_notifications(result_asins)
    bulk_last_notif_dates = db.get_bulk_last_notification_dates(result_asins)
    bulk_rec_sources = db.get_bulk_recommendation_sources(result_asins)

    for asin, book_info in scrape_results:
        if book_info is None:
            error_count += 1
            if not dry_run:
                db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        if book_info.get('session_invalid'):
            blocked_count += 1
            logger.warning(f"Session invalid during recommendation check for {asin} — skipping (will retry tomorrow)")
            continue

        if book_info.get('transient_error'):
            transient_count += 1
            continue  # Amazon error page: not recorded, so it is retried next run

        if book_info.get('already_owned'):
            if not dry_run:
                db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        title = book_info.get('title')
        author = book_info.get('author', '')
        cover_url = book_info.get('cover_url')
        current_price = book_info.get('current_price')
        list_price = book_info.get('list_price')

        if not title or current_price is None or list_price is None:
            if not dry_run:
                db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        # Check deal criteria
        was_deal = is_deal(current_price, list_price)
        previous_price = bulk_prev_prices.get(asin)
        last_notified_price = bulk_last_notifs.get(asin)
        notified_flag = False

        if not was_deal:
            if not dry_run:
                db.add_deal_check(asin, was_deal=False, notified=False)
            continue

        # Check notification rules (from bulk pre-fetch)
        if should_notify(current_price, list_price, last_notified_price,
                         bulk_last_notif_dates.get(asin), cooldown_days):
            savings_percent = calculate_savings_percent(current_price, list_price)
            source_title = bulk_rec_sources.get(asin)
            match_reason = f"Recommended from: {source_title}" if source_title else "Recommended"

            deals_found.append({
                'asin': asin,
                'title': title,
                'author': author,
                'cover_url': cover_url,
                'current_price': current_price,
                'list_price': list_price,
                'previous_price': previous_price,
                'savings_percent': savings_percent,
                'match_reason': match_reason
            })

            notified_flag = True
            logger.info(f"Recommended deal: {title} - ${current_price:.2f} ({match_reason})")

        # Wrap all per-ASIN writes in a single atomic batch
        if not dry_run:
            with db.batch_writes():
                db.add_recommendation_book(asin, title, author, cover_url)
                db.add_price_history(asin, current_price, list_price)
                # add_notification happens post-email (see check_deals)
                db.add_deal_check(asin, was_deal=True, notified=notified_flag)

    blocked = blocked_count + transient_count
    RUN_STATS['rec_total'] = len(rec_asins)
    RUN_STATS['rec_checked'] = len(scrape_results) - blocked
    logger.info(f"Recommendation check complete: {len(scrape_results)} checked, {error_count} errors, "
                f"{transient_count} Amazon error pages (retried next run), {len(deals_found)} deals found")
    if transient_count > len(scrape_results) // 2:
        logger.warning("Most recommendation pages returned Amazon's error page - Amazon is "
                       "likely throttling this session")
    return deals_found


def check_deals(config: Config, db: Database, target_asin: str = None, force: bool = False,
                dry_run: bool = False, skip_samples: bool = False, skip_daily: bool = False,
                skip_recommendations: bool = False):
    """
    Check for deals on tracked books and daily deals page.

    Args:
        config: Configuration object
        db: Database instance
        target_asin: Optional specific ASIN to check
        force: Force check even if already checked today
        dry_run: If True, don't send emails or update database
        skip_samples: If True, skip checking sample book prices
        skip_daily: If True, skip checking daily deals page
        skip_recommendations: If True, skip checking recommended book prices
    """
    session_path = os.path.expanduser(config.get('storage.browser_session_path'))
    os.makedirs(os.path.dirname(session_path), exist_ok=True)

    headless = config.get('scraping.headless', True)
    page_timeout = config.get('scraping.page_timeout', 30) * 1000
    check_delay = config.get('scraping.check_delay', 5000)
    amazon_domain = config.get('amazon.domain', 'amazon.com')

    # Auto-purchase settings
    cooldown_days = config.get('deals.notification_cooldown_days')
    max_per_email = config.get('deals.max_deals_per_email', 15)
    max_email_price = config.get('deals.max_email_price', 5.00)

    ap_enabled = config.get('auto_purchase.enabled', False)
    ap_max_price = config.get('auto_purchase.max_price', 5.00)
    ap_require_full = config.get('auto_purchase.require_points_full_coverage', True)
    ap_max_per_run = config.get('auto_purchase.max_purchases_per_run', 5)
    ap_max_points = config.get('auto_purchase.max_points', 500)
    action_delay = config.get('scraping.action_delay', 500)
    screenshot_dir = os.path.dirname(session_path)
    purchased_asins = []
    purchase_queue: List[Dict[str, Any]] = []  # tracked deals to auto-buy at session end

    def take_tracked_daily_deals(deals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Move tracked samples out of the daily deals into Tracked (+ purchase queue)."""
        own, rest = split_tracked_daily_deals(deals, {b['asin'] for b in db.get_sample_books()},
                                              already_found={d['asin'] for d in tracked_deals})
        for deal in own:
            tracked_deals.append(deal)
            if (ap_enabled and not dry_run and deal['current_price'] <= ap_max_price
                    and len(purchase_queue) < ap_max_per_run and not db.is_purchased(deal['asin'])):
                purchase_queue.append(deal)
        return rest

    def buy_queued(buy_page, buy_scraper, wait) -> None:
        nonlocal tracked_deals
        if not purchase_queue:
            return
        purchased_asins.extend(run_queued_purchases(
            buy_page, db, purchase_queue, amazon_domain, buy_scraper, wait,
            require_full=ap_require_full, screenshot_dir=screenshot_dir,
            action_delay=action_delay, max_points=ap_max_points))
        purchase_queue.clear()
        tracked_deals = [d for d in tracked_deals if not d.get('drop')]
    priced_count = 0  # Phase 1 books with a Kindle price (scraper health)
    unpriced_urls: List[str] = []

    # Get current deal day (considers 3 AM Eastern reset)
    deal_day = get_current_deal_day()
    logger.info(f"Deal day: {deal_day.date()} (deals reset at 3 AM Eastern)")

    tracked_deals = []
    daily_deals = []
    recommended_deals = []

    # A visible browser can wait for a person to clear Amazon's human check;
    # a headless one cannot, so it records the block for the alert instead.
    BOT_CHECKS.clear()
    RUN_STATS.clear()
    bot_wait_config = config.get('scraping.bot_check_wait_seconds', 300) or 0
    bot_wait = 0 if headless else bot_wait_config

    db.ping_reconnect()
    with AmazonScraper(session_path, headless, page_timeout) as scraper:
        page = scraper.new_page()

        try:
            # Phase 1: Check sample book prices
            if not skip_samples:
                # Get books to check
                if target_asin:
                    book = db.get_book(target_asin)
                    if book and (book['is_sample'] == 0 or book['is_deleted'] == 1):
                        logger.warning(f"Book {target_asin} is not a sample or is deleted - skipping")
                        books = []
                    else:
                        books = [book] if book else []
                else:
                    books = db.get_sample_books()
                    logger.debug(f"Fetched {len(books)} books from get_sample_books()")

                # Filter out inactive books and books already checked today (unless force flag is set)
                books_to_check = []
                skipped_count = 0
                inactive_count = 0

                # Bulk fetch already-checked ASINs for today (unless force mode)
                already_checked = db.get_checked_today_asins(deal_day) if not force else set()

                for book in books:
                    # Double-check that book is actually active (safety check)
                    if book['is_sample'] == 0 or book['is_deleted'] == 1:
                        logger.debug(f"Skipping {book['title'] or book['asin']} (not sample or deleted)")
                        inactive_count += 1
                        continue

                    # Skip books already checked today (unless force flag)
                    if not force and book['asin'] in already_checked:
                        logger.debug(f"Skipping {book['title'] or book['asin']} (already checked today)")
                        skipped_count += 1
                        continue

                    books_to_check.append(book)

                books = books_to_check

                if inactive_count > 0:
                    logger.warning(f"Filtered out {inactive_count} inactive books (these should not have been in the active books list)")
                if skipped_count > 0:
                    logger.info(f"Skipped {skipped_count} books already checked today (use --force to override)")

                # Random order each day: when Amazon blocks part of a run, a fixed
                # order would starve the same books every time.
                random.shuffle(books)
                RUN_STATS['tracked_total'] = len(books)
                RUN_STATS['tracked_checked'] = 0
                logger.info(f"Checking {len(books)} active books for deals...")

                # Bulk pre-fetch previous prices and last notifications to avoid N+1 queries
                candidate_asins = [b['asin'] for b in books]
                bulk_prev_prices = db.get_bulk_previous_prices(candidate_asins)
                bulk_last_notifs = db.get_bulk_last_notifications(candidate_asins)
                bulk_last_notif_dates = db.get_bulk_last_notification_dates(candidate_asins)

                consecutive_errors = 0
                for book in books:
                    asin = book['asin']
                    title = book['title'] or asin
                    url = f"https://www.{amazon_domain}/dp/{asin}"
                    logger.info(f"Checking {title}... ({url})")

                    try:
                        # Scrape book information
                        book_info = scrape_book_info(page, asin, domain=amazon_domain, scraper=scraper,
                                                     bot_wait=bot_wait)

                        if not book_info:
                            logger.warning(f"Could not scrape info for {asin}")
                            continue

                        if book_info.get('transient_error'):
                            consecutive_errors += 1
                            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                                logger.warning(f"{consecutive_errors} Amazon error pages in a row - "
                                               "stopping sample checks; the rest are retried next run")
                                break
                            continue
                        consecutive_errors = 0
                        RUN_STATS['tracked_checked'] += 1

                        # Check if book is already owned
                        if book_info.get('already_owned'):
                            logger.info(f"Marking {asin} as inactive (already owned)")
                            if not dry_run:
                                db.mark_book_deleted(asin)
                            continue

                        current_price = book_info['current_price']
                        list_price = book_info['list_price']

                        # Upsert book metadata with latest scraped data
                        scraped_title = book_info['title']
                        scraped_author = book_info['author']
                        scraped_cover = book_info['cover_url']

                        # Use scraped data if available, otherwise keep existing
                        title = scraped_title or book['title'] or asin
                        author = scraped_author or book['author']
                        cover_url = scraped_cover or book['cover_url']

                        # Handle free books (price could be 0 or None)
                        if current_price is None:
                            logger.warning(f"Could not determine price for {title}")
                            unpriced_urls.append(url)
                            continue
                        priced_count += 1

                        # If no list price, use current price
                        if list_price is None:
                            list_price = current_price

                        # Get previous price before saving new price history (from bulk pre-fetch)
                        previous_price = bulk_prev_prices.get(asin)

                        # Check if should notify (from bulk pre-fetch)
                        last_notified_price = bulk_last_notifs.get(asin)
                        notify = should_notify(current_price, list_price, last_notified_price,
                                               bulk_last_notif_dates.get(asin), cooldown_days)

                        # Auto-purchase candidate: tracked sample, qualifies as a deal,
                        # <= cap, not already bought, under per-run cap. The purchase
                        # itself is deferred to the end of the browser session
                        # (run_queued_purchases): a 1-Click often triggers Amazon's
                        # human check, which then blocked every later page
                        # (2026-11-16: 75 tracked books skipped after one purchase).
                        deal_qualifies = is_deal(current_price, list_price)
                        purchase_candidate = (ap_enabled and not dry_run and deal_qualifies
                                              and current_price <= ap_max_price
                                              and len(purchase_queue) < ap_max_per_run
                                              and not db.is_purchased(asin))
                        if (ap_enabled and dry_run and deal_qualifies
                                and current_price <= ap_max_price):
                            logger.info(f"DRY RUN: would attempt auto-purchase {title} (${current_price:.2f})")

                        # Notify if we're notifying or it may be bought
                        notify_record = notify or purchase_candidate

                        # Wrap all per-book writes in a single atomic batch
                        if not dry_run:
                            with db.batch_writes():
                                # Update metadata if we got any new data from scraping
                                if scraped_title or scraped_author or scraped_cover:
                                    logger.debug(f"Updating metadata for {asin}")
                                    db.update_book_metadata(asin, title, author, cover_url)
                                db.add_price_history(asin, current_price, list_price)
                                # add_notification happens post-email (see below)
                        else:
                            # dry_run: still update metadata in-memory log but no DB writes
                            if scraped_title or scraped_author or scraped_cover:
                                logger.debug(f"Updating metadata for {asin}")

                        if notify_record:
                            savings_percent = calculate_savings_percent(current_price, list_price)

                            deal = {
                                'asin': asin,
                                'title': title,
                                'author': author,
                                'cover_url': cover_url,
                                'current_price': current_price,
                                'list_price': list_price,
                                'previous_price': previous_price,
                                'savings_percent': savings_percent,
                                'auto_purchased': False,
                                'points_applied': None,
                                'needs_manual_purchase': False,
                                'manual_reason': None
                            }
                            tracked_deals.append(deal)
                            if purchase_candidate:
                                purchase_queue.append(deal)

                            # Log with proper formatting (handle free books)
                            if current_price == 0:
                                logger.info(f"Deal found: {title} - FREE (100% off)")
                            else:
                                logger.info(f"Deal found: {title} - ${current_price:.2f} ({savings_percent}% off)")

                        # Delay between checks to avoid rate limiting
                        time.sleep(pause_seconds(check_delay))

                    except Exception as e:
                        logger.error(f"Failed to process {asin}: {e}")
                        import traceback
                        traceback.print_exc()
                        continue

            # Phase 2: Check daily deals
            if not skip_daily and not target_asin:
                daily_deals = check_daily_deals_phase(page, db, check_delay, dry_run,
                                                      domain=amazon_domain, scraper=scraper,
                                                      force=force,
                                                      cooldown_days=cooldown_days,
                                                      bot_wait=bot_wait)

                daily_deals = take_tracked_daily_deals(daily_deals)

            # Last in this browser session, so a human check set off by a purchase
            # cannot block the price checks above.
            buy_queued(page, scraper, bot_wait)

        finally:
            page.close()

    # The deals page is the one most often stuck behind the human check. If the
    # headless run was blocked, retry Phase 2 in a visible browser and wait for
    # someone to complete the check (a cron job without GUI access just fails here).
    blocked = [e for e in BOT_CHECKS if e['where'] == 'daily deals' and not e['resolved']]
    if blocked and headless and bot_wait_config and not skip_daily and not target_asin:
        logger.info("Retrying daily deals in a visible browser so the human check can be completed...")
        before = len(BOT_CHECKS)
        try:
            with AmazonScraper(session_path, False, page_timeout) as headed:
                headed_page = headed.new_page()
                try:
                    daily_deals = check_daily_deals_phase(
                        headed_page, db, check_delay, dry_run, domain=amazon_domain,
                        scraper=headed, force=force, cooldown_days=cooldown_days,
                        bot_wait=bot_wait_config)
                    daily_deals = take_tracked_daily_deals(daily_deals)
                    buy_queued(headed_page, headed, bot_wait_config)
                finally:
                    headed_page.close()
            if not any(e['where'] == 'daily deals' and not e['resolved']
                       for e in BOT_CHECKS[before:]):
                for e in blocked:
                    e['resolved'] = True
        except Exception as e:
            logger.error(f"Could not retry daily deals in a visible browser: {e}")

    # Phase 3: Check recommended book prices (uses its own async Playwright instance)
    if not skip_recommendations and not target_asin:
        concurrency = config.get('deals.recommendation_concurrency', 3)
        recommended_deals = check_recommendations_phase(
            session_path, headless, page_timeout, db, check_delay, concurrency, dry_run,
            domain=amazon_domain, cooldown_days=cooldown_days, force=force
        )

    tracked_deals, recommended_deals = assign_deal_sections(
        tracked_deals, daily_deals, recommended_deals)

    # Never email a deal over the price cap, however big the discount. Dropped deals
    # get no notification row, so they'd be emailed if the price falls under the cap.
    before = len(tracked_deals) + len(recommended_deals)
    tracked_deals = filter_by_email_price(tracked_deals, max_email_price)
    recommended_deals = filter_by_email_price(recommended_deals, max_email_price)
    over_cap = before - len(tracked_deals) - len(recommended_deals)
    if over_cap:
        logger.info(f"Left {over_cap} deal(s) over ${max_email_price:.2f} out of the email")

    # Cap how many deals go in one email. Enabling the re-notification cooldown
    # surfaces a large backlog of long-suppressed deals at once; sending the best
    # discounts first and holding the rest spreads it over subsequent runs.
    # Anything already bought is always included — the user must be told.
    def _must_send(deal):
        return bool(deal.get('auto_purchased') or deal.get('needs_manual_purchase'))

    forced = [d for d in tracked_deals + recommended_deals if _must_send(d)]
    optional = [d for d in tracked_deals + recommended_deals if not _must_send(d)]
    budget = max(max_per_email - len(forced), 0) if max_per_email else None
    selected_asins = {d['asin'] for d in forced}
    selected_asins.update(d['asin'] for d in rank_deals_for_email(optional, budget))

    held_back = len(optional) + len(forced) - len(selected_asins)
    if held_back > 0:
        logger.info(f"Holding back {held_back} deal(s) for a later run "
                    f"(max {max_per_email} per email)")

    tracked_deals = [d for d in tracked_deals if d['asin'] in selected_asins]
    recommended_deals = [d for d in recommended_deals if d['asin'] in selected_asins]

    # Send email if deals found in either section
    all_deals = tracked_deals + recommended_deals
    if all_deals and not dry_run:
        logger.info(f"Sending email for {len(tracked_deals)} tracked + {len(recommended_deals)} recommended deals...")

        notifier = EmailNotifier(
            smtp_server=config.get('email.smtp_server'),
            smtp_port=config.get('email.smtp_port'),
            from_address=config.get('email.from_address'),
            password=config.get_email_password()
        )

        html = EmailNotifier.generate_email_html(tracked_deals, recommended_deals=recommended_deals,
                                                 run_status=run_status_lines(RUN_STATS, BOT_CHECKS))
        today = datetime.now().strftime('%Y-%m-%d')
        subject = f"Kindle Deals {today}: {len(all_deals)} book(s) on sale!"
        to_address = config.get('email.to_address')

        notifier.send_email(to_address, subject, html)
        logger.info("Email sent successfully")

        # Only now record the notifications — a deal held back by the cap stays
        # unnotified so it surfaces on a later run instead of going silent.
        with db.batch_writes():
            for deal in all_deals:
                db.add_notification(deal['asin'], deal['current_price'])
    elif all_deals and dry_run:
        logger.info(f"DRY RUN: Would send email for {len(tracked_deals)} tracked + {len(recommended_deals)} recommended deals:")
        for line in run_status_lines(RUN_STATS, BOT_CHECKS):
            logger.info(f"  Status: {line}")
        for deal in tracked_deals:
            logger.info(f"  [Tracked] {deal['title']} (${deal['current_price']:.2f})")
        for deal in recommended_deals:
            logger.info(f"  [Recommended] {deal['title']} (${deal['current_price']:.2f})")
    else:
        logger.info("No deals found")
        for line in run_status_lines(RUN_STATS, BOT_CHECKS):
            logger.info(f"  Status: {line}")

    # After the email: stop tracking books we just bought (now owned)
    for asin in purchased_asins:
        db.mark_book_deleted(asin)
    if purchased_asins:
        logger.info(f"Marked {len(purchased_asins)} auto-purchased book(s) as owned/untracked")

    if needs_price_failure_alert(priced_count, len(unpriced_urls)):
        logger.error(f"No price for {len(unpriced_urls)} of {priced_count + len(unpriced_urls)} "
                     "tracked books - Amazon's page layout has likely changed")
        try:
            send_price_failure_alert(config, priced_count, len(unpriced_urls), unpriced_urls, dry_run)
        except Exception as e:
            logger.error(f"Failed to send price-failure alert: {e}")


    # Samples of owned books are deleted by the cleanup step in check_all_deals.sh
    cleanup_count = len(db.get_sample_cleanup_candidates())
    if cleanup_count:
        logger.info(f"{cleanup_count} sample(s) of owned books can be deleted: "
                    "python src/cleanup_samples.py --delete")


def send_notification_for_recent_deals(config: Config, db: Database, hours: int = 24):
    """Send email notification for recent deals found in the database"""
    import mysql.connector

    # Get recent notifications
    cursor = db.conn.cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT n.asin, n.notified_price, n.notified_date,
                   b.title, b.author, b.cover_url,
                   ph.list_price
            FROM notifications n
            JOIN books b ON n.asin = b.asin
            LEFT JOIN price_history ph ON n.asin = ph.asin
                AND ph.check_date = (
                    SELECT MAX(check_date) FROM price_history WHERE asin = n.asin
                )
            WHERE n.notified_date >= DATE_SUB(NOW(), INTERVAL %s HOUR)
            ORDER BY n.notified_date DESC
        """, (hours,))
        notifications = cursor.fetchall()
    finally:
        cursor.close()

    if not notifications:
        logger.info(f"No deals found in the last {hours} hours")
        return

    # Convert to deals format
    deals = []
    for notif in notifications:
        list_price = notif['list_price'] or notif['notified_price']
        savings_percent = calculate_savings_percent(notif['notified_price'], list_price)

        deals.append({
            'asin': notif['asin'],
            'title': notif['title'] or notif['asin'],
            'author': notif['author'],
            'cover_url': notif['cover_url'],
            'current_price': notif['notified_price'],
            'list_price': list_price,
            'savings_percent': savings_percent
        })

    # Send email
    logger.info(f"Sending email for {len(deals)} recent deals...")

    notifier = EmailNotifier(
        smtp_server=config.get('email.smtp_server'),
        smtp_port=config.get('email.smtp_port'),
        from_address=config.get('email.from_address'),
        password=config.get_email_password()
    )

    html = EmailNotifier.generate_email_html(deals)
    today = datetime.now().strftime('%Y-%m-%d')
    subject = f"Kindle Deals {today}: {len(deals)} book(s) on sale!"
    to_address = config.get('email.to_address')

    notifier.send_email(to_address, subject, html)
    logger.info("Email sent successfully")


def main():
    parser = argparse.ArgumentParser(description='Check for Kindle deals')
    parser.add_argument('--config', default='config.yaml', help='Path to config file')
    parser.add_argument('--asin', help='Check specific ASIN')
    parser.add_argument('--verbose', action='store_true', help='Verbose output')
    parser.add_argument('--dry-run', action='store_true',
                        help='Check deals but don\'t send email or update database')
    parser.add_argument('--force', action='store_true',
                        help='Force check all books, even if already checked today')
    parser.add_argument('--skip-samples', action='store_true',
                        help='Skip checking sample book prices')
    parser.add_argument('--skip-daily', action='store_true',
                        help='Skip checking daily deals page')
    parser.add_argument('--skip-recommendations', action='store_true',
                        help='Skip checking recommended book prices')
    parser.add_argument('--send-notification', action='store_true',
                        help='Send email for recent deals without checking prices')
    parser.add_argument('--hours', type=int, default=24,
                        help='Hours to look back for recent deals (default: 24)')

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    try:
        config = Config(args.config)

        db = Database(
            host=config.get('database.host'),
            user=config.get('database.user'),
            password=config.get('database.password'),
            database=config.get('database.database')
        )

        if args.send_notification:
            send_notification_for_recent_deals(config, db, args.hours)
        else:
            check_deals(config, db, target_asin=args.asin, force=args.force,
                        dry_run=args.dry_run, skip_samples=args.skip_samples,
                        skip_daily=args.skip_daily, skip_recommendations=args.skip_recommendations)

        db.close()

        sys.exit(0)

    except Exception as e:
        logger.error(f"Fatal error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == '__main__':
    main()
