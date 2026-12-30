# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Kindle Deals Monitor is a Python application that tracks price changes on Kindle books in your "My Books" library and sends email notifications when deals are found. The application uses web scraping (via Playwright) to collect your book list from Amazon's "My Books" page and check prices.

## Quick Start Commands

### Python version

The venv uses Homebrew's **Python 3.11** (`/usr/local/opt/python@3.11`). It was Python 3.7.3
from pyenv until 2026-12-30: that build links Homebrew's `openssl@1.1`, which Homebrew removed
on 2026-12-29, so `ssl` failed to import and the run did all its work but could not send the
email. `scheduled_run.sh` now checks `import ssl` before starting and shows a macOS notification
when a run fails. To rebuild: `rm -rf venv && python3.11 -m venv venv && venv/bin/pip install
-r requirements.txt` (Playwright 1.35 reuses the Chromium in `~/Library/Caches/ms-playwright`).

### Development Setup
```bash
# One-line setup
./setup.sh

# Or manually:
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
python setup.py

# Edit config.yaml with your settings
```

### Running Tests
```bash
# Run all tests
pytest

# Run specific test module
pytest tests/test_database.py
pytest tests/test_deal_logic.py
pytest tests/test_config.py
pytest tests/test_email_notifier.py

# Run with verbose output
pytest -v

# Run with coverage
pytest --cov=src
```

### Running Scripts

**Quick Start (Recommended):**
```bash
# Run complete workflow: sync library + check deals
./check_all_deals.sh

# Dry run (no emails, no database changes)
./check_all_deals.sh --dry-run

# Verbose output
./check_all_deals.sh --verbose

# Skip library sync, only check deals
./check_all_deals.sh --skip-sync

# Skip sample book price checks, only check daily deals
./check_all_deals.sh --skip-samples

# Skip daily deals, only check sample books
./check_all_deals.sh --skip-daily

# Force full sync (disable early stopping)
./check_all_deals.sh --force

# Skip auto-adding samples to collection
./check_all_deals.sh --skip-collections

# Skip recommended book price checks
./check_all_deals.sh --skip-recommendations

# Skip deleting samples of owned books from the Amazon library
./check_all_deals.sh --skip-cleanup
```

**Individual Scripts:**
```bash
# Sync Kindle library from Amazon digital console
python src/sync_library.py

# Force full sync (disable early stopping, enable removal tracking)
python src/sync_library.py --force

# Skip auto-adding uncollected samples to collection
python src/sync_library.py --skip-collections

# Check for deals (sample books + daily deals)
python src/check_deals.py

# Check specific book by ASIN
python src/check_deals.py --asin B01234567X

# Skip sample book checks, only check daily deals
python src/check_deals.py --skip-samples

# Skip daily deals, only check sample books
python src/check_deals.py --skip-daily

# Skip recommended book price checks
python src/check_deals.py --skip-recommendations

# Send test email notification
python src/send_notification.py --test

# List samples that have an owned copy (eligible for deletion)
python src/cleanup_samples.py

# List and automatically open cleanup URLs in browser tabs
python src/cleanup_samples.py --open

# Delete samples of purchased/owned books from the Amazon digital console
python src/cleanup_samples.py --delete
python src/cleanup_samples.py --delete --dry-run          # verify only, delete nothing
python src/cleanup_samples.py --delete --asin B003XT60E0  # one book (repeatable)
```

### Schedule (LaunchAgent, not cron)

The daily run is the LaunchAgent `com.kindle-deals.daily` (`launchd/com.kindle-deals.daily.plist`,
installed in `~/Library/LaunchAgents`). At 6:00 AM it runs `scheduled_run.sh`: on Sundays a
library sync plus the deal check, on other days the deal check only (`--skip-sync`). One job, not
two, so a Mac waking after both times never runs the sync and the check together on the same
browser profile, and a lock (`~/.kindle-deals/run.lock`) skips a second run while one is going.
The log is `~/Library/Logs/kindle-deals.log`.

Cron was dropped on 2026-12-30: cron skips a job while the Mac is asleep and never runs it
later (lid closed at 6 AM → no run that day), and the old `/tmp/kindle-deals.log` was wiped by
the reboot. launchd runs a missed calendar job as soon as the Mac wakes, and a LaunchAgent runs
in the login session, so the headed sync/cleanup browser can open.

```bash
cp launchd/com.kindle-deals.daily.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.kindle-deals.daily.plist
launchctl kickstart gui/$(id -u)/com.kindle-deals.daily      # run now
launchctl bootout gui/$(id -u)/com.kindle-deals.daily        # uninstall
```

**IMPORTANT — `sync_library.py` is unreliable unattended.** Amazon intermittently
bounces the digital console (`/hz/mycd/digital-console/...`) to `/ap/signin` with
`openid.pape.max_auth_age=3600`, demanding a recent password entry that a stored
`browser_session_path` cannot satisfy; the sync then exits 2. Every weekly cron sync
from 2026-08-23 through 2026-09-13 failed this way, and the last successful sample sync
before 2026-09-13 was 2026-06-26.

**Headless appears to be the main trigger.** Across 2026-09-13, headed runs succeeded
2/2 while headless failed 6/7 (including every weekly cron sync from 2026-08-23). It is
not fully deterministic — one headless probe did succeed — so treat it as strongly
indicated rather than proven. `sync.headless: false` therefore runs the library sync with
a visible browser; `check_deals.py` still uses `scraping.headless: true`, since the
product pages it scrapes have never shown this problem.

**macOS caveat:** a cron job may not have access to the GUI session, so a headed browser
launched from cron can fail to open. The schedule is now a LaunchAgent (see Schedule above),
which runs inside the user's login session.

`check_deals.py` is unaffected — the product and book-deals pages it uses work from the
saved session indefinitely.

When a sync does hit the password page, run it with a human available to sign in:

```bash
# Opens a visible browser (--login forces headless=False), waits for you to sign in.
# It watches for the library to render rather than blocking on a keypress, so it
# proceeds on its own if no sign-in turns out to be needed.
python src/sync_library.py --login --force
```

Because the sync exits 2 with no notification, a weekly `sync_library.py` cron entry
fails silently every week. Surface those failures (or run the sync manually) rather than
assuming cron keeps the library current.

## Architecture

### Core Modules

The application consists of these main modules:

1. **database.py** - MySQL database interface
   - Uses mysql-connector-python for MySQL connections
   - Manages six tables: books, price_history, notifications, recommendations, deal_checks, purchases
   - Auto-creates database and tables on initialization
   - Provides methods for adding/retrieving books, prices, notifications, and recommendations

2. **deal_logic.py** - Deal detection logic
   - Pure functions with no dependencies
   - Implements deal criteria ($4 and 50% rules)
   - Determines when notifications should be sent

3. **config.py** - Configuration management
   - Loads settings from config.yaml
   - Provides dot-notation access (e.g., config.get("amazon.domain"))
   - All configuration including passwords stored in config.yaml
   - Validates required settings

4. **email_notifier.py** - Email notification system
   - Sends HTML emails via SMTP
   - Generates formatted deal notifications with book covers
   - Two-section layout: "Tracked Deals" (your own samples, Phase 1 only) and "Recommended Deals"
     (daily-deal author/series/also-bought matches from Phase 2 plus Phase 3), deduped by ASIN in
     `assign_deal_sections()` (with backward-compatible flat layout)
   - Cover image and title link to the product page, same URL as the buy button
   - Shows current price, list price, and previous price for comparison
   - Displays both overall savings and new price drops
   - Supports Gmail SMTP (configurable)

5. **scraper.py** - Web scraping utilities for "My Books"
   - Uses Playwright for browser automation
   - Provides session persistence for authenticated scraping
   - Contains helper functions for price extraction
   - NOTE: Only used for collecting book list, not for price checking

6. **similarity_matcher.py** - Book similarity matching
   - Matches books by author, series, or recommendations
   - Caches data in memory for fast lookups
   - Used by daily deals checker

7. **purchaser.py** - Auto-purchase via 1-Click
   - Buys eligible tracked samples (≤ configurable `max_price`) when Amazon Rewards points fully cover the price
   - Ticks the points checkbox (`#balance-checkbox-0`) and clicks "Buy now with 1-Click" (`#one-click-button`)
   - SAFETY: treats the points-label amount ("Use $X.XX (N points)") as the authoritative charge, not the scraped price. Aborts (never buys) if the charge exceeds `max_points`, if the charge doesn't match the scraped on-sale price within a cent (wrong price / not actually on sale / partial coverage), or if `payment.applicableBalances[0]=ExternalPoints` is not confirmed in the buyOneClick form before clicking. The checkbox has no name/value; its handler injects that field ~0.5s after ticking, so the code waits for and re-verifies it.
   - The points label is recognized by `is_points_label()` ("Use $X (N points) of Amazon ...
     Rewards ..."). Amazon renamed "Amazon Rewards Visa Card points" to "Amazon Visa Rewards
     points" in early 2026-12; the old exact-phrase match then failed every purchase as "no points
     checkbox" (nothing auto-bought from Dec 2 to Dec 30). "no points checkbox" in the email
     therefore usually means the label wording changed again, not that points ran out
   - Confirms the order before recording it; never touches the adjacent audiobook checkbox
   - 1-Click is instant (no review page); writes before/after screenshots to the session dir
   - Purchases are deferred to the end of the Phase 1/2 browser session (`run_queued_purchases()`),
     which re-reads the price and buys only if unchanged. On 2026-11-16 a 1-Click set off Amazon's
     human check, which hid the order confirmation and blocked the 75 tracked books after it.
   - If the human check replaces the confirmation page, the order was placed (points were already
     confirmed): `attempt_purchase()` returns `unconfirmed`, and it is recorded as a purchase so it
     is never bought twice; the email tells the user to check Your Orders

8. **sample_cleaner.py** - Deletes leftover samples from the digital console
   - Kindle usually keeps the sample after a purchase; this removes it
   - SAFETY: the owned copy and sample share an ASIN, and the per-row Delete button id
     (`DELETE_TITLE_ACTION_{ASIN}`) is the same on both rows, so it is never used. The flow
     searches the console by title, requires both `{ASIN}:KindleEBook` and
     `{ASIN}:KindleEBookSample`, reloads the search in the Samples view
     (`contentlist/booksSamples/dateDsc/{term}` — the All/Samples dropdown drops the search
     term, so it is not used), ticks only the sample
     (the real `<input>` is hidden; click `{id}_checkmark`), requires it to be the only
     checked box, bulk-deletes, then reloads until the sample is gone and the owned copy remains
   - Amazon removes items asynchronously — the sample can still list for a few seconds
   - Waits 20s after a delete before the first verification reload (an immediate reload reliably
     drew the human check) and pauses `check_delay` (+ jitter) between books
   - Console search returns nothing for terms containing `&`, `!`, `,`, dashes or apostrophes
     (straight or curly); `search_term()` keeps the title before `:`/`(`, turns punctuation into
     spaces and drops words containing an apostrophe ("Howl's Moving Castle" → "Moving Castle")
   - Amazon's "I am human" checkpoint (`/checkpoint/continue`) can block the console, typically
     right after a bulk delete or after a long scraping run. `is_console_bot_check()` detects it;
     in a visible browser `cleanup_samples.py` waits (`scraping.bot_check_wait_seconds`) for a
     person to clear it. Blocked before deleting → the run stops and the rest are retried next run
     (BLOCKED); blocked after the delete click → UNVERIFIED, and the next run sees "owned, no sample"
     and marks it removed. Undetected (before 2026-11-15) it looked like "found neither copy"
   - Runs headed per `sync.headless` (same digital-console sign-in problem as the sync)

9. **price_parser.py** - Kindle price extraction (pure functions, shared by both scrapers)
   - Kindle Unlimited books show a "$0.00" KU offer beside the real buy price, and print product
     pages (e.g. ISBN-10 recommendations) show a "$0.00" KU format swatch. Page-wide selectors
     picked those up and emailed KU/print books as FREE deals.
   - The buy box labels are authoritative: "Kindle Price: $X", "Digital List Price: $Y" ("Print List
     Price" is ignored — it is the paperback price and would fake 50%-off deals),
     or KU's ".kindleExtraMessage" "$X to buy". Fallbacks are Kindle-specific elements only
     (`KINDLE_PRICE_SELECTORS`), never `#price`/`#corePrice`/`#rightCol`/the selected swatch,
     which give the paperback price on print pages.
   - A $0.00 price is only accepted when the buy box literally says "Kindle Price: $0.00";
     otherwise there is no price and the book is skipped.
   - Since ~2026-11-11 Amazon's buy box has no "Kindle Price:" label (both headed and headless).
     The price is in `#buybox .apex-pricetopay-accessibility-label` ("$9.00 with 50 percent
     savings", `PRICE_TO_PAY_SELECTOR`). Print pages use the same markup, so it is trusted only
     when the buy box is a Kindle one (`is_kindle_buybox()`: the "Kindle's Store Terms" license
     notice). The redesign made every price check fail and runs silently reported "No deals found"
     for five days; now, when ≥50% of ≥10 tracked books have no price, check_deals logs an ERROR
     and emails a "price checks are failing" alert (`needs_price_failure_alert()`).
   - Bot checks: `is_bot_check()` in check_deals detects Amazon's "Click the button below to
     continue shopping" interstitial (form posting to `/errors_page/validateCaptcha`, matched
     case-insensitively) and the "I am human" checkbox page (redirect to `/checkpoint/continue`).
     The check is never automated; a human has to complete it. `handle_bot_check()` makes that
     cheap: in a visible browser it prints a prompt and waits (`scraping.bot_check_wait_seconds`,
     default 300) for the person to clear it, then reloads and continues. Headless runs can't
     wait, so the page is skipped and recorded in `BOT_CHECKS`; if the daily deals page was
     blocked, Phase 2 is retried in a visible browser. There is no separate alert email: the deals
     email opens with a status box (`run_status_lines()` from `RUN_STATS`) giving, per phase, how
     many titles were checked and how many Amazon blocked. Blocked titles aren't recorded as
     checked, so the next run (or a plain re-run the same day) picks them up. Phase 1 and Phase 3
     check titles in random order each day so a block never starves the same books. On
     2026-11-10 the daily deals page was stuck behind the checkbox, and Phase 2 had been
     "finding" only the footer's Amazon-card ad link; footer links (`ref_=footer`, `plattr=`)
     are now ignored so a blocked page reports 0 deals and logs the human-check error.

### Scripts

**Main Workflow:**
- **check_all_deals.sh** - All-in-one script that runs sync + deal checks
  - Handles virtual environment activation
  - Runs library sync with recommendations
  - Checks deals on sample books and daily deals
  - Deletes samples of owned books (`cleanup_samples.py --delete`) after the deal check, so a
    book auto-purchased in the run has its sample removed in the same run (runs even if the deal
    check fails). If the new purchase isn't in the library yet, it is retried next run
  - Supports `--dry-run`, `--verbose`, `--force`, `--skip-sync`, `--skip-samples`, `--skip-daily`, `--skip-collections`, `--skip-recommendations`, `--skip-cleanup` flags

**Individual Scripts:**
1. **sync_library.py** - Syncs your Kindle library from Amazon digital console using Playwright
   - Scrapes both owned books and samples from `booksAll` URL
   - Classifies items as sample (`is_sample=1`) or owned (`is_sample=0`)
   - Early-stop optimization: stops after N consecutive known ASINs (configurable, default 10)
   - Auto-adds uncollected samples to a configurable collection (e.g., "Read Me 2026")
   - Also scrapes "also bought" recommendations for each sample, skipping ISBN-10 ASINs
     (print editions — no Kindle price); `get_unchecked_recommendation_asins()` skips them too
   - `--force` disables early stopping and enables removal tracking, and clears `has_owned_copy`
     for ASINs the full scan saw only as a sample. The dual-state check also fires for Kindle
     Unlimited / Prime Reading borrows (a `KindleEBook` under the same ASIN); once returned, the
     stale flag kept the book out of deal checks — 13 books were stuck this way as of 2026-10-07
   - `--skip-collections` skips collection management
2. **check_deals.py** - Checks book prices, daily deals, and recommended books via web scraping, sends notifications
   - Phase 1: Sample book price checks (also auto-purchases eligible samples — see `auto_purchase` config — paying with Rewards points and flagging them as "Auto-purchased" in the email)
   - Phase 2: Daily deals matching (by author, series, or recommendation) — emailed under Recommended.
     A match that is one of your own tracked samples goes to Tracked (and the purchase queue),
     unless Phase 1 already found it the same run (`split_tracked_daily_deals(already_found=...)`);
     `assign_deal_sections()` also dedupes Tracked. 2026-12-14: Rabbit Cake was found by both
     phases and was queued, emailed and notified twice
   - Phase 3: Recommendation price checking with async Playwright on a pool of
     `recommendation_concurrency` pages (`run_paced_scrapes()`). Each worker pauses while still
     holding its page, so the pool really is paced; before 2026-12-30 the pause came after the page
     was returned, and Phase 3 ran unpaced. Human-check, sign-in and Amazon error pages all count
     toward a streak; after 10 in a row the rest are skipped (not recorded, retried next run). On
     2026-12-30 the human check that followed a 1-Click blocked every recommendation and Phase 3
     kept loading about one page a second
   - Supports `--skip-samples`, `--skip-daily`, and `--skip-recommendations` flags for granular control
3. **send_notification.py** - Sends test email notifications
4. **cleanup_samples.py** - Lists samples with an owned copy; `--delete` removes them from Amazon
   - Candidates: auto-purchased books plus samples the sync flagged `has_owned_copy`, until `sample_removed_date` is set
   - Never deletes when the owned copy isn't visible in the console (e.g. a purchase not yet delivered); retries next run
   - Fetches a missing title from the product page first (sync-flagged dual-state books never pass through check_deals, so they can be untitled)
   - When only the sample exists and the book was never purchased, clears the false `has_owned_copy` flag so the book returns to deal tracking

## Database Schema

The application uses MySQL with six tables:

### books table
```sql
CREATE TABLE books (
    asin VARCHAR(20) PRIMARY KEY,
    title VARCHAR(500),
    author VARCHAR(255),
    cover_url VARCHAR(1000),
    date_added DATETIME NOT NULL,
    is_sample TINYINT(1) DEFAULT 1,
    is_deleted TINYINT(1) DEFAULT 0,
    is_recommendation TINYINT(1) DEFAULT 0,
    has_owned_copy TINYINT(1) DEFAULT 0,
    sample_removed_date DATETIME NULL
)
```

Note: Title can be NULL when books are first synced from library (ASIN only). The check_deals script will fetch and populate title/author/cover_url via web scraping. `is_sample=1` for samples, `0` for owned books. `is_deleted=1` for books removed from library (only tracked during `--force` full syncs). `is_recommendation=1` for books added via recommendation price checking (not in user's library). `has_owned_copy=1` when the sync sees both a sample and an owned copy. `sample_removed_date` is set (and `is_deleted=1`) once the sample is verified gone from the Amazon library.

### price_history table
```sql
CREATE TABLE price_history (
    id INT AUTO_INCREMENT PRIMARY KEY,
    asin VARCHAR(20) NOT NULL,
    price DECIMAL(10,2),
    list_price DECIMAL(10,2),
    check_date DATETIME NOT NULL,
    FOREIGN KEY (asin) REFERENCES books(asin)
)
```

### notifications table
```sql
CREATE TABLE notifications (
    id INT AUTO_INCREMENT PRIMARY KEY,
    asin VARCHAR(20) NOT NULL,
    notified_price DECIMAL(10,2) NOT NULL,
    notified_date DATETIME NOT NULL,
    FOREIGN KEY (asin) REFERENCES books(asin)
)
```

### recommendations table
```sql
CREATE TABLE recommendations (
    id INT AUTO_INCREMENT PRIMARY KEY,
    source_asin VARCHAR(20) NOT NULL,
    recommended_asin VARCHAR(20) NOT NULL,
    created_date DATETIME NOT NULL,
    FOREIGN KEY (source_asin) REFERENCES books(asin),
    INDEX idx_recommended_asin (recommended_asin),
    UNIQUE KEY unique_recommendation (source_asin, recommended_asin)
)
```

Note: Stores Amazon "also bought" recommendations. Only source_asin has a foreign key (user's books); recommended_asin references external books that may not be in the user's library.

### deal_checks table
```sql
CREATE TABLE deal_checks (
    id INT AUTO_INCREMENT PRIMARY KEY,
    asin VARCHAR(20) NOT NULL,
    check_date DATE NOT NULL,
    was_deal TINYINT(1) NOT NULL,
    notified TINYINT(1) NOT NULL,
    UNIQUE KEY unique_daily_check (asin, check_date)
)
```

Note: Tracks which daily deals have been checked to prevent duplicate processing on the same day.

### purchases table
```sql
CREATE TABLE purchases (
    id INT AUTO_INCREMENT PRIMARY KEY,
    asin VARCHAR(20) NOT NULL,
    price DECIMAL(10,2) NOT NULL,
    points_applied DECIMAL(10,2),
    purchased_date DATETIME NOT NULL,
    UNIQUE KEY unique_purchase (asin),
    FOREIGN KEY (asin) REFERENCES books(asin)
)
```

Note: Records books auto-purchased via 1-Click with Rewards points. Written immediately on a confirmed purchase (idempotency via UNIQUE asin; `is_purchased()` guards against re-buying); the book is marked `is_deleted=1` after the email is sent.

## Deal Logic

### Deal Criteria

A book qualifies as a deal if it meets EITHER condition:
- Current price is under $4.00, OR
- Current price is at least 50% off the list price

### Notification Rules

Users are notified when:
1. A book first meets deal criteria (first-time notification)
2. A previously notified book drops to a lower price (price drop notification)
3. A still-live deal was last notified more than `notification_cooldown_days` ago
   (re-notification). Without this, a book already at its floor price (e.g. $0.99)
   can never drop further and goes silent permanently.

Users are NOT notified if:
- Book doesn't meet deal criteria
- Book was already notified at the same or lower price within the cooldown window
- This prevents duplicate notifications for the same deal

### Email Price Cap

No deal priced above `deals.max_email_price` (default $5.00) is ever emailed, in either
section, however big the discount (`filter_by_email_price()`). A capped deal gets no
notification row, so it is emailed if its price later falls under the cap.

### Email Volume

The cooldown surfaces a backlog of long-suppressed deals at once, so each email is
capped at `deals.max_deals_per_email` (default 15), highest percent-off first. Deals
over the cap are held back and picked up on later runs. Auto-purchased books and books
needing manual purchase always go in the email regardless of the cap.

Notification rows are written **after** the email is sent successfully, for the books
actually included. A deal held back by the cap therefore stays unnotified and surfaces
on a later run. (`deal_checks.notified` still records that the book *qualified* to
notify that day; it is a reporting column and is not read by notification logic.)

### Implementation

The logic is implemented in `src/deal_logic.py`:
- `is_deal(current_price, list_price)` - Returns True if book qualifies as a deal
- `should_notify(current_price, list_price, last_notified_price, last_notified_date=None, cooldown_days=None)` - Returns True if user should be notified
- `rank_deals_for_email(deals, limit)` - Orders deals best-discount-first and caps them

## Configuration

Configuration is stored in `config.yaml` (created from `config.yaml.example`).

### Configuration Sections

**amazon** - Amazon settings
- `domain`: Amazon domain (e.g., "amazon.com")

**database** - MySQL connection settings
- `host`: MySQL server host (default: "localhost")
- `user`: MySQL username (default: "root")
- `password`: MySQL password
- `database`: Database name (default: "kindle_deals")

**storage** - File storage settings
- `browser_session_path`: Directory for Playwright browser session data

**email** - SMTP email settings
- `smtp_server`: SMTP server (e.g., "smtp.mail.me.com")
- `smtp_port`: SMTP port (e.g., 587 for TLS)
- `from_address`: Sender email address
- `to_address`: Recipient email address
- `password`: Email password (app-specific password for iCloud/Gmail)
- `subject_template`: Email subject template

**deals** - Deal detection criteria
- `max_price`: Maximum price for automatic deals (default: 4.00)
- `min_discount_percent`: Minimum discount percentage (default: 50)
- `notification_cooldown_days`: Days before re-notifying about same book
- `max_email_price`: Never email a deal priced above this (default: 5.00; 0 = no cap)
- `recommendation_concurrency`: Number of parallel browser tabs for recommendation checking (default: 3)

**auto_purchase** - Auto-purchase settings (Phase 1)
- `enabled`: Auto-buy eligible tracked samples with 1-Click (default: false if section absent)
- `max_price`: Only auto-buy at or below this scraped price (default: 5.00)
- `max_points`: HARD cap on points actually spent per book, based on the real order charge from the points label, not the scraped price (default: 500 = $5.00)
- `require_points_full_coverage`: Only buy when the real charge equals the on-sale price within a cent — guards against wrong scraped prices and partial coverage (default: true)
- `max_purchases_per_run`: Safety cap on purchases per run (default: 5)

**scraping** - Playwright browser settings
- `headless`: Run browser in headless mode
- `page_load_timeout`: Page load timeout in milliseconds
- `element_timeout`: Element wait timeout in milliseconds
- `check_delay`: Delay between page loads in ms (default 5000), plus up to 60% random jitter (`pause_seconds()`). The unattended 6 AM run relies on a slow, irregular pace to avoid Amazon's human check; recommendations also use `deals.recommendation_concurrency: 1`. A full run takes about 2.5 hours
- `action_delay`: Delay between page actions
- `bot_check_wait_seconds`: In a visible browser, how long to wait for you to complete Amazon's
  human check before skipping the page (default 300; 0 = never wait)

**sync** - Library sync settings
- `headless`: Run the library sync headless (default: falls back to `scraping.headless`).
  Set to `false` — the digital console refuses headless sessions far more often. Overridden
  by the `--headless` flag; `--login` always forces a visible browser.
- `collection_name`: Collection to auto-add uncollected samples to (default: "Read Me 2026")
- `early_stop_threshold`: Stop after this many consecutive known ASINs (default: 10)

## Testing

### Test Structure

Tests are located in the `tests/` directory and use pytest:

- **test_database.py** - Database module tests
  - Tests require MySQL server running
  - Uses a test database (kindle_deals_test)
  - Tests book storage, price history, and notification tracking

- **test_deal_logic.py** - Deal logic tests
  - Pure unit tests with no external dependencies
  - Tests deal criteria and notification rules

- **test_config.py** - Configuration module tests
  - Tests YAML loading and dot-notation access
  - Tests password retrieval methods

- **test_email_notifier.py** - Email notifier tests
  - Tests HTML email generation
  - Tests SMTP integration (with mocking)

- **test_daily_deals.py** - Daily deals (Phase 2) tests
  - Tests ASIN extraction from the deals page with a fake Playwright page
  - Covers the `/dp/` link markup, the legacy `data-asin` fallback, and login/CAPTCHA bailout
  - Asserts a rendering page with 0 ASINs logs a WARNING (silent scraper rot)
  - Tests that `--force` re-checks deals already recorded in `deal_checks` today

### Test Requirements

- MySQL server must be running for database tests
- config.yaml must be configured with MySQL credentials
- Tests create and clean up a test database automatically
- Use pytest fixtures for setup/teardown

### Running Tests

```bash
# All tests
pytest

# Specific module
pytest tests/test_database.py

# With verbose output
pytest -v

# With coverage report
pytest --cov=src --cov-report=html
```

## Price Checking Method

The application uses web scraping (Playwright) for both collecting the book list from "My Books" and checking prices. No Amazon API credentials are required.

## Development Notes

### Adding New Features

When adding new features:
1. Write tests first (TDD approach)
2. Update config.yaml.example if new settings are needed
3. Update this CLAUDE.md file with relevant information
4. Ensure all tests pass before committing

### Code Style

- Follow PEP 8 Python style guidelines
- Use type hints for function parameters and return values
- Include docstrings for all public functions and classes
- Keep functions focused and testable

### Database Changes

When modifying the database schema:
1. Update the `_create_tables()` method in database.py
2. Update the Database Schema section in this file
3. Consider migration path for existing databases
4. Update relevant tests in test_database.py

### Common Patterns

- Use context managers for database connections
- Store all configuration including passwords in config.yaml
- Use logging for operational messages (not print statements)
- Validate configuration on startup
- Handle errors gracefully with retries where appropriate
