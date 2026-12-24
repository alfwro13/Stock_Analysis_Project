"""publishers: paywalled domains are dropped, bot-blocking ones kept headline-only, learned blocks retried after 14 days."""
from datetime import timedelta

import pytest

from db.database import get_connection
from news.gfetcher import client, publishers
from news.gfetcher.publishers import DROP, FETCH, HEADLINE_ONLY, PublisherPolicy

from .helpers import TABLES

pytestmark = pytest.mark.restore_tables(*TABLES)


@pytest.fixture(autouse=True)
def _clean():
    conn = get_connection()
    try:
        conn.execute("DELETE FROM gfetcher_publishers")
        conn.commit()
    finally:
        conn.close()


NOW = client._now()


@pytest.mark.parametrize("url,decision", [
    ("https://www.barrons.com/a", DROP),
    ("https://www.benzinga.com/a", HEADLINE_ONLY),
    ("https://uk.investing.com/a", HEADLINE_ONLY),
    ("https://www.zacks.com/a", HEADLINE_ONLY),
    ("https://www.fool.com/a", FETCH),
    ("https://never-seen.example/a", FETCH),
])
def test_seeded_rules(url, decision):
    assert PublisherPolicy(NOW).decide(url) == decision


@pytest.mark.parametrize("url,refused", [
    ("https://www.barrons.com/a", True),
    ("https://www.zacks.com/a", True),
    ("https://www.fool.com/a", False),
    ("https://never-seen.example/a", False),
])
def test_refuses_text(url, refused):
    assert publishers.refuses_text(url, NOW) is refused


def test_the_seed_is_written_once_and_manual_rules_are_not_relearned():
    policy = PublisherPolicy(NOW)
    policy.record("https://www.benzinga.com/a", "full")
    policy.save()
    again = PublisherPolicy(NOW)
    assert again.rows["benzinga.com"]["full_count"] == 1
    assert again.decide("https://www.benzinga.com/b") == HEADLINE_ONLY


@pytest.mark.parametrize("statuses,decision", [
    (["paywall", "paywall"], DROP),
    (["blocked", "unreachable"], HEADLINE_ONLY),
    (["blocked"], FETCH),
    (["blocked", "blocked", "full"], FETCH),
])
def test_a_domain_is_learned_after_two_refusals_without_a_success(statuses, decision):
    policy = PublisherPolicy(NOW)
    for status in statuses:
        policy.record("https://new.example/a", status)
    assert policy.decide("https://new.example/b") == decision


def test_a_learned_block_is_retried_after_fourteen_days():
    policy = PublisherPolicy(NOW)
    for _ in range(2):
        policy.record("https://new.example/a", "blocked")
    policy.save()
    assert PublisherPolicy(NOW + timedelta(days=13)).decide("https://new.example/b") == HEADLINE_ONLY
    later = PublisherPolicy(NOW + timedelta(days=15))
    assert later.decide("https://new.example/b") == FETCH
    later.record("https://new.example/b", "blocked")
    assert later.decide("https://new.example/c") == HEADLINE_ONLY


def _recorded(statuses):
    policy = PublisherPolicy(NOW)
    for status in statuses:
        policy.record("https://new.example/a", status)
    policy.save()
    return PublisherPolicy(NOW)


@pytest.mark.parametrize("statuses,decision", [
    (["full"] * 7 + ["blocked"] * 18, FETCH),
    (["full"] * 7 + ["blocked"] * 19, HEADLINE_ONLY),
    (["full"] * 7 + ["unreachable"] * 10 + ["short"] + ["blocked"] * 9, HEADLINE_ONLY),
    (["full"] * 7 + ["blocked"] * 10 + ["short", "full"] + ["blocked"] * 8, FETCH),
    (["full"] + ["paywall"] * 20, DROP),
    (["paywall"] * 30 + ["full"] * 2 + ["blocked"] * 20, HEADLINE_ONLY),
    (["blocked"] * 30 + ["full"] * 2 + ["paywall"] * 20, DROP),
    (["full"] + ["blocked", "no_text", "error"] * 18, FETCH),
])
def test_a_domain_with_old_successes_is_judged_by_its_last_twenty_downloads(statuses, decision):
    assert _recorded(statuses).decide("https://new.example/b") == decision


def test_a_successful_retry_allows_the_domain_again_until_twenty_new_results():
    _recorded(["full"] + ["blocked"] * 20)
    later = PublisherPolicy(NOW + timedelta(days=15))
    later.record("https://new.example/b", "full")
    assert later.rows["new.example"]["recent"] == "1"
    for _ in range(18):
        later.record("https://new.example/c", "blocked")
    assert later.decide("https://new.example/d") == FETCH
    later.record("https://new.example/d", "blocked")
    assert later.decide("https://new.example/e") == HEADLINE_ONLY


def test_a_refused_retry_blocks_the_domain_for_another_fourteen_days():
    _recorded(["full"] + ["blocked"] * 20)
    later = PublisherPolicy(NOW + timedelta(days=15))
    assert later.decide("https://new.example/b") == FETCH
    later.record("https://new.example/b", "blocked")
    assert later.decide("https://new.example/c") == HEADLINE_ONLY
    later.save()
    assert PublisherPolicy(NOW + timedelta(days=28)).decide("https://new.example/c") == HEADLINE_ONLY
    assert PublisherPolicy(NOW + timedelta(days=29)).decide("https://new.example/c") == FETCH


def test_a_retry_that_answers_in_another_language_waits_another_fourteen_days():
    _recorded(["blocked"] * 2)
    later = PublisherPolicy(NOW + timedelta(days=15))
    before = dict(later.rows["new.example"])
    later.record("https://uk.new.example/b", "non_english")
    assert later.decide("https://new.example/c") == HEADLINE_ONLY
    later.save()
    after = PublisherPolicy(NOW + timedelta(days=28))
    assert after.decide("https://new.example/c") == HEADLINE_ONLY
    assert {k: v for k, v in after.rows["new.example"].items() if k != "updated_at"} == {k: v for k, v in before.items() if k != "updated_at"}
    assert PublisherPolicy(NOW + timedelta(days=29)).decide("https://new.example/c") == FETCH


def test_a_page_in_another_language_leaves_an_allowed_or_unknown_domain_alone():
    _recorded(["full"])
    policy = PublisherPolicy(NOW + timedelta(days=1))
    before = dict(policy.rows["new.example"])
    policy.record("https://new.example/b", "non_english")
    policy.record("https://other.example/b", "non_english")
    assert policy.rows["new.example"] == before
    assert "other.example" not in policy.rows


def test_clearing_a_rule_judges_the_downloads_recorded_under_it():
    _recorded(["full"])
    publishers.set_rule("new.example", "allow", NOW)
    assert _recorded(["blocked"] * 20).decide("https://new.example/b") == FETCH
    row = publishers.clear_rule("new.example", NOW)
    assert (row["policy"], row["source"]) == ("block_bots", "auto")


def test_statuses_that_say_nothing_about_the_publisher_are_not_counted():
    policy = PublisherPolicy(NOW)
    policy.record("https://new.example/a", "non_english")
    assert "new.example" not in policy.rows


def test_an_operator_rule_is_manual_keeps_its_counts_and_is_never_relearned():
    policy = PublisherPolicy(NOW)
    for _ in range(3):
        policy.record("https://new.example/a", "blocked")
    policy.save()
    row = publishers.set_rule("new.example", "allow", NOW)
    assert (row["policy"], row["source"], row["blocked_count"]) == ("allow", "manual", 3)
    again = PublisherPolicy(NOW)
    again.record("https://new.example/b", "blocked")
    assert again.decide("https://new.example/c") == FETCH


def test_clearing_a_rule_goes_back_to_what_the_counts_teach():
    policy = PublisherPolicy(NOW)
    for _ in range(2):
        policy.record("https://new.example/a", "paywall")
    policy.save()
    publishers.set_rule("new.example", "allow", NOW)
    row = publishers.clear_rule("new.example", NOW)
    assert (row["policy"], row["source"]) == ("block_paywall", "auto")
    assert publishers.clear_rule("never-seen.example", NOW) is None


def test_a_rule_for_a_new_domain_is_created():
    row = publishers.set_rule("fresh.example", "block_bots", NOW)
    assert (row["policy"], row["source"], row["full_count"]) == ("block_bots", "manual", 0)
    assert PublisherPolicy(NOW).decide("https://fresh.example/x") == HEADLINE_ONLY


def test_the_list_includes_the_seed_without_writing_it():
    domains = [r["domain"] for r in publishers.list_rules(NOW)]
    assert {"barrons.com"} <= set(domains) and domains == sorted(domains)
    conn = get_connection()
    try:
        assert conn.execute("SELECT COUNT(*) FROM gfetcher_publishers").fetchone()[0] == 0
    finally:
        conn.close()
