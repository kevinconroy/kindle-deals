import pytest
from src import purchaser


def test_parse_points_amount_with_decimals():
    text = "Use $9.99 (999 points) of Amazon Rewards Visa Card points Learn More"
    assert purchaser.parse_points_amount(text) == 9.99


def test_parse_points_amount_whole_dollars():
    text = "Use $5 (500 points) of Amazon Rewards Visa Card points"
    assert purchaser.parse_points_amount(text) == 5.0


def test_parse_points_amount_no_match_returns_none():
    assert purchaser.parse_points_amount("Add audiobook for $7.47") == 7.47
    assert purchaser.parse_points_amount("no money here") is None
    assert purchaser.parse_points_amount("") is None
    assert purchaser.parse_points_amount(None) is None


def test_points_label_recognizes_old_and_new_wording():
    """2026-12: Amazon renamed "Amazon Rewards Visa Card points" to "Amazon Visa
    Rewards points"; the old phrase match failed every purchase since Dec 2 as
    "no points checkbox"."""
    assert purchaser.is_points_label(
        "Use $9.99 (999 points) of Amazon Rewards Visa Card points Learn More")
    assert purchaser.is_points_label(
        "Use $12.99 (1299 points) of Amazon Visa Rewards points Learn More")
    assert purchaser.is_points_label("Use $1,012.99 (101,299 points) of Amazon Visa Rewards points")


def test_points_label_rejects_other_buybox_lines():
    assert not purchaser.is_points_label("Redeem 300 pts for a $3.00 reward. (Balance: 375 pts) Details")
    assert not purchaser.is_points_label("Add an audiobook $6.09 $27.55")
    assert not purchaser.is_points_label("You Earn: 39 pts Details")
    assert not purchaser.is_points_label("")
    assert not purchaser.is_points_label(None)


class _DummyPage:
    """Stand-in page; attempt_purchase's DOM access is monkeypatched away."""
    pass


def _patch(monkeypatch, label, box_ok, confirmed, points_applied=True):
    monkeypatch.setattr(purchaser, 'get_points_label_text', lambda page: label)
    monkeypatch.setattr(purchaser, 'check_points_box', lambda page: box_ok)
    monkeypatch.setattr(purchaser, 'points_applied_to_order', lambda page: points_applied)
    monkeypatch.setattr(purchaser, 'click_buy_now', lambda page: None)
    monkeypatch.setattr(purchaser, 'purchase_confirmed', lambda page: confirmed)
    monkeypatch.setattr(purchaser, '_save_screenshot', lambda *a, **k: None)


def test_attempt_purchase_no_points_checkbox(monkeypatch):
    _patch(monkeypatch, label=None, box_ok=True, confirmed=True)
    result = purchaser.attempt_purchase(_DummyPage(), 'B0X', 3.99, action_delay=0,
                                        points_confirm_timeout=0)
    assert result['success'] is False
    assert 'no points' in result['reason'].lower()


def test_attempt_purchase_partial_coverage_skipped(monkeypatch):
    _patch(monkeypatch, label="Use $3.00 (300 points) of Amazon Rewards Visa Card points",
           box_ok=True, confirmed=True)
    result = purchaser.attempt_purchase(_DummyPage(), 'B0X', 5.00,
                                        require_full_coverage=True, action_delay=0,
                                        points_confirm_timeout=0)
    assert result['success'] is False
    assert 'cover' in result['reason'].lower()


def test_attempt_purchase_aborts_when_points_not_applied_to_order(monkeypatch):
    """Box ticks but the order never reflects points -> MUST NOT buy (would charge cash)."""
    bought = {"clicked": False}
    _patch(monkeypatch, label="Use $4.99 (499 points) of Amazon Rewards Visa Card points",
           box_ok=True, confirmed=True, points_applied=False)
    monkeypatch.setattr(purchaser, 'click_buy_now',
                        lambda page: bought.__setitem__("clicked", True))
    result = purchaser.attempt_purchase(_DummyPage(), 'B0X', 4.99, action_delay=0,
                                        points_confirm_timeout=0)
    assert result['success'] is False
    assert 'points' in result['reason'].lower()
    assert bought["clicked"] is False  # critically, never clicked buy


def test_attempt_purchase_aborts_over_points_cap(monkeypatch):
    """Real charge (points label) exceeds the points cap -> MUST NOT buy.
    Regression for B009TCU58C: scraped $2.99 but order charged 999 points."""
    bought = {"clicked": False}
    _patch(monkeypatch, label="Use $9.99 (999 points) of Amazon Rewards Visa Card points",
           box_ok=True, confirmed=True, points_applied=True)
    monkeypatch.setattr(purchaser, 'click_buy_now',
                        lambda page: bought.__setitem__("clicked", True))
    result = purchaser.attempt_purchase(_DummyPage(), 'B009TCU58C', 2.99,
                                        action_delay=0, points_confirm_timeout=0,
                                        max_points=500)
    assert result['success'] is False
    assert 'cap' in result['reason'].lower()
    assert bought["clicked"] is False


def test_attempt_purchase_aborts_on_price_mismatch(monkeypatch):
    """Real charge != scraped on-sale price -> book not actually on sale, MUST NOT buy.
    Regression for the carousel-price scrape bug."""
    bought = {"clicked": False}
    _patch(monkeypatch, label="Use $3.50 (350 points) of Amazon Rewards Visa Card points",
           box_ok=True, confirmed=True, points_applied=True)
    monkeypatch.setattr(purchaser, 'click_buy_now',
                        lambda page: bought.__setitem__("clicked", True))
    result = purchaser.attempt_purchase(_DummyPage(), 'B0X', 2.99,
                                        action_delay=0, points_confirm_timeout=0,
                                        max_points=500)
    assert result['success'] is False
    assert 'sale' in result['reason'].lower()
    assert bought["clicked"] is False


def test_attempt_purchase_success(monkeypatch):
    _patch(monkeypatch, label="Use $4.99 (499 points) of Amazon Rewards Visa Card points",
           box_ok=True, confirmed=True, points_applied=True)
    result = purchaser.attempt_purchase(_DummyPage(), 'B0X', 4.99,
                                        require_full_coverage=True, action_delay=0,
                                        points_confirm_timeout=0, max_points=500)
    assert result['success'] is True
    assert result['points_applied'] == 4.99
    assert result['points_applied'] == 4.99


def test_attempt_purchase_box_check_fails(monkeypatch):
    _patch(monkeypatch, label="Use $4.99 (499 points) of Amazon Rewards Visa Card points",
           box_ok=False, confirmed=True)
    result = purchaser.attempt_purchase(_DummyPage(), 'B0X', 4.99, action_delay=0,
                                        points_confirm_timeout=0)
    assert result['success'] is False
    assert 'box' in result['reason'].lower()


def test_attempt_purchase_not_confirmed(monkeypatch):
    _patch(monkeypatch, label="Use $4.99 (499 points) of Amazon Rewards Visa Card points",
           box_ok=True, confirmed=False)
    result = purchaser.attempt_purchase(_DummyPage(), 'B0X', 4.99, action_delay=0,
                                        points_confirm_timeout=0)
    assert result['success'] is False
    assert 'confirm' in result['reason'].lower()


def test_human_check_after_buy_click_is_unconfirmed_not_failed(monkeypatch):
    """2026-11-16: the order went through but the human check hid the confirmation."""
    _patch(monkeypatch, label="Use $2.99 (299 points) of Amazon Rewards Visa Card points",
           box_ok=True, confirmed=False)
    page = _DummyPage()
    page.url = 'https://www.amazon.com/checkpoint/continue?token=x'
    result = purchaser.attempt_purchase(page, 'B07QPHT8CB', 2.99, action_delay=0,
                                        points_confirm_timeout=0)
    assert result['success'] is False
    assert result['unconfirmed'] is True
    assert result['points_applied'] == 2.99
    assert 'Your Orders' in result['reason']
