"""Graded (slab) pricing — roadmap #11, phase 2 of condition/grade.

Covers the graded_price_snapshot series (record/read/staleness), the daily job's
graded_fill (held combos only, budget, give-up), and what GET /portfolio does
with a slab price once one exists.
"""
import os
import sys
from datetime import timedelta

import pytest

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import snapshot_all
from app.models import GradedPriceSnapshot, utcnow
from app.services import card_catalog
from app.services.price_history import (
    GRADED_MAX_AGE_DAYS, graded_history, graded_recorded_today,
    latest_graded_prices, record_graded_snapshot,
)
from conftest import TestingSessionLocal, make_card


CHARIZARD = ("base1-4", "PSA", "10")


def seed_graded(card_id, grader, grade, price, days_ago=0, sales=5):
    db = TestingSessionLocal()
    row = GradedPriceSnapshot(card_id=card_id, grader=grader, grade=grade,
                              price=price, sale_count=sales,
                              snapshot_date=utcnow() - timedelta(days=days_ago))
    db.add(row)
    db.commit()
    db.close()


class TestGradedSeries:
    def test_records_one_row_per_holding_per_day(self):
        db = TestingSessionLocal()
        assert record_graded_snapshot(db, *CHARIZARD, 900.0, 6) is True
        assert record_graded_snapshot(db, *CHARIZARD, 900.0, 6) is False
        assert db.query(GradedPriceSnapshot).count() == 1
        db.close()

    def test_same_day_rerun_refreshes_the_price(self):
        db = TestingSessionLocal()
        record_graded_snapshot(db, *CHARIZARD, 900.0, 6)
        record_graded_snapshot(db, *CHARIZARD, 950.0, 8)
        row = db.query(GradedPriceSnapshot).one()
        assert (row.price, row.sale_count) == (950.0, 8)
        db.close()

    def test_grades_of_one_card_are_separate_series(self):
        db = TestingSessionLocal()
        record_graded_snapshot(db, "base1-4", "PSA", "10", 900.0)
        record_graded_snapshot(db, "base1-4", "PSA", "9", 400.0)
        record_graded_snapshot(db, "base1-4", "BGS", "10", 850.0)
        assert db.query(GradedPriceSnapshot).count() == 3
        prices = latest_graded_prices(db, [("base1-4", "PSA", "10"),
                                           ("base1-4", "PSA", "9"),
                                           ("base1-4", "BGS", "10")])
        assert prices[("base1-4", "PSA", "10")][0] == 900.0
        assert prices[("base1-4", "PSA", "9")][0] == 400.0
        assert prices[("base1-4", "BGS", "10")][0] == 850.0
        db.close()

    def test_latest_wins(self):
        seed_graded(*CHARIZARD, 800.0, days_ago=3)
        seed_graded(*CHARIZARD, 900.0, days_ago=1)
        db = TestingSessionLocal()
        assert latest_graded_prices(db, [CHARIZARD])[CHARIZARD][0] == 900.0
        db.close()

    def test_stale_price_is_not_current(self):
        # Past the window, the honest answer is "no current price", not a
        # months-old median presented as today's market
        seed_graded(*CHARIZARD, 900.0, days_ago=GRADED_MAX_AGE_DAYS + 2)
        db = TestingSessionLocal()
        assert latest_graded_prices(db, [CHARIZARD]) == {}
        assert latest_graded_prices(db, [CHARIZARD], max_age_days=None)[CHARIZARD][0] == 900.0
        db.close()

    def test_unknown_holding_is_absent_not_zero(self):
        db = TestingSessionLocal()
        assert latest_graded_prices(db, [CHARIZARD]) == {}
        assert latest_graded_prices(db, []) == {}
        db.close()

    def test_sale_count_rides_along(self):
        seed_graded(*CHARIZARD, 900.0, sales=17)
        db = TestingSessionLocal()
        assert latest_graded_prices(db, [CHARIZARD])[CHARIZARD][2] == 17
        db.close()

    def test_recorded_today_only_reports_wanted_holdings(self):
        db = TestingSessionLocal()
        record_graded_snapshot(db, "base1-4", "PSA", "10", 900.0)
        record_graded_snapshot(db, "base1-4", "PSA", "9", 400.0)
        done = graded_recorded_today(db, [("base1-4", "PSA", "10"),
                                          ("base1-4", "BGS", "10")])
        assert done == {("base1-4", "PSA", "10")}
        db.close()

    def test_history_is_oldest_first(self):
        seed_graded(*CHARIZARD, 800.0, days_ago=2)
        seed_graded(*CHARIZARD, 900.0, days_ago=1)
        db = TestingSessionLocal()
        points = graded_history(db, *CHARIZARD, days=30)
        assert [p["price"] for p in points] == [800.0, 900.0]
        db.close()


def seed_lot(client, headers, card_id="base1-4", **body):
    return client.post("/portfolio/add",
                       json={"card_id": card_id, "purchase_price": 500.0, **body},
                       headers=headers)


class TestHeldCombos:
    def test_lists_distinct_graded_holdings_only(self, client, auth_headers, upstream):
        upstream.add(make_card("base1-4", price=50.0))
        upstream.add(make_card("base1-2", price=50.0))
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_lot(client, auth_headers, grading="PSA", grade="10")  # a second lot, same holding
        seed_lot(client, auth_headers, grading="BGS", grade="9.5")
        seed_lot(client, auth_headers, grading="Raw", grade="Near Mint")
        seed_lot(client, auth_headers, "base1-2")  # no condition at all

        db = TestingSessionLocal()
        combos = set(snapshot_all.held_graded_combos(db))
        db.close()
        assert combos == {("base1-4", "PSA", "10"), ("base1-4", "BGS", "9.5")}


class FakeGradedEstimator:
    """Stands in for _estimate_graded_one: median per (card, grader, grade)."""

    def __init__(self, medians, failing=frozenset()):
        self.medians = medians
        self.failing = failing
        self.calls = []

    def __call__(self, card, grader, grade):
        key = (card["number"], grader, grade)
        self.calls.append((card["name"], grader, grade))
        if key in self.failing:
            return None
        med = self.medians.get(key)
        return {"count": 7 if med else 0, "median": med}


@pytest.fixture
def graded_fill(monkeypatch):
    """Run graded_fill against the test DB with a fake estimator, no sleeping."""
    monkeypatch.setattr(snapshot_all.time, "sleep", lambda s: None)

    def run(medians, budget=10, failing=frozenset()):
        fake = FakeGradedEstimator(medians, failing)
        monkeypatch.setattr(snapshot_all, "_estimate_graded_one", fake)
        db = TestingSessionLocal()
        try:
            return snapshot_all.graded_fill(db, budget), fake
        finally:
            db.close()

    return run


def seed_catalog(card_id="base1-4", name="Charizard", number="4",
                 set_name="Base", release="1999/01/09", printed_total=102):
    """Seed a catalog row the way the crawl really does: a BARE collector number
    plus the set's printedTotal. The two are paired into "4/102" by
    _display_number — testing with a pre-joined number hid a bug where the comp
    filter rejected every "4/102" title."""
    db = TestingSessionLocal()
    card = make_card(card_id, name, price=50.0)
    card["number"] = number
    card["set"] = {"id": "base1", "name": set_name, "releaseDate": release,
                   "printedTotal": printed_total}
    card_catalog.upsert_cards(db, [card])
    db.close()


class TestDisplayNumber:
    """The catalog stores "4"; sellers write "4/102". Pairing the two is what
    lets the comp filter recognise a real listing."""

    def test_pairs_a_bare_number_with_the_set_total(self):
        assert snapshot_all._display_number("4", 102) == "4/102"

    def test_leaves_a_lettered_number_alone(self):
        assert snapshot_all._display_number("SWSH066", 307) == "SWSH066"
        assert snapshot_all._display_number("TG12", 30) == "TG12"

    def test_falls_back_to_the_bare_number_without_a_set_total(self):
        assert snapshot_all._display_number("4", None) == "4"

    def test_passes_through_nothing(self):
        assert snapshot_all._display_number(None, 102) is None


class TestGradedFill:
    def test_prices_held_slabs_and_snapshots_them(self, client, auth_headers,
                                                  upstream, graded_fill):
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog()
        seed_lot(client, auth_headers, grading="PSA", grade="10")

        result, fake = graded_fill({("4/102", "PSA", "10"): 900.0})
        assert result.prices == {("base1-4", "PSA", "10"): 900.0}
        assert result.attempted == 1 and result.eligible == 1
        assert fake.calls == [("Charizard", "PSA", "10")]

        db = TestingSessionLocal()
        assert latest_graded_prices(db, [CHARIZARD])[CHARIZARD][:1] == (900.0,)
        db.close()

    def test_passes_the_set_year_to_the_estimator(self, client, auth_headers,
                                                  upstream, monkeypatch):
        # The year is what separates a reprint from the original at the same
        # collector number, so it has to reach the comp filter
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog(release="2021/10/08")
        seed_lot(client, auth_headers, grading="PSA", grade="10")

        seen = {}
        monkeypatch.setattr(snapshot_all.time, "sleep", lambda s: None)
        monkeypatch.setattr(snapshot_all, "_estimate_graded_one",
                            lambda card, g, gr: seen.update(card) or {"count": 0, "median": None})
        db = TestingSessionLocal()
        snapshot_all.graded_fill(db, 10)
        db.close()
        assert seen["year"] == 2021
        assert seen["number"] == "4/102"

    def test_skips_holdings_already_priced_today(self, client, auth_headers,
                                                 upstream, graded_fill):
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog()
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_graded(*CHARIZARD, 900.0)

        result, fake = graded_fill({("4/102", "PSA", "10"): 950.0})
        assert fake.calls == [] and result.eligible == 0

    def test_slab_without_recent_comps_records_nothing(self, client, auth_headers,
                                                       upstream, graded_fill):
        # Normal for a slab that hasn't traded lately — costs the run nothing
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog()
        seed_lot(client, auth_headers, grading="PSA", grade="10")

        result, _ = graded_fill({})
        assert result.prices == {} and result.no_sales == 1
        db = TestingSessionLocal()
        assert db.query(GradedPriceSnapshot).count() == 0
        db.close()

    def test_unsearchable_grading_is_not_a_failure(self, client, auth_headers,
                                                  upstream, graded_fill):
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog()
        seed_lot(client, auth_headers, grading="Other", grade="Mint 10")

        result, fake = graded_fill({})
        assert result.unpriceable == 1
        assert result.attempted == 0 and result.failures == 0
        assert fake.calls == []

    def test_card_missing_from_the_catalog_is_skipped(self, client, auth_headers,
                                                     upstream, graded_fill):
        upstream.add(make_card("base1-4", price=50.0))
        seed_lot(client, auth_headers, grading="PSA", grade="10")  # no catalog row

        result, fake = graded_fill({("4/102", "PSA", "10"): 900.0})
        assert result.unpriceable == 1 and fake.calls == []

    def test_budget_caps_the_pass(self, client, auth_headers, upstream, graded_fill):
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog()
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_lot(client, auth_headers, grading="PSA", grade="9")
        seed_lot(client, auth_headers, grading="BGS", grade="9.5")

        result, fake = graded_fill({}, budget=2)
        assert len(fake.calls) == 2 and result.eligible == 3

    def test_gives_up_after_consecutive_failed_fetches(self, client, auth_headers,
                                                      upstream, graded_fill):
        # Consecutive failed FETCHES are the bot-block signature
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog()
        grades = ["10", "9", "8", "7", "6", "5"]
        for g in grades:
            seed_lot(client, auth_headers, grading="PSA", grade=g)

        result, fake = graded_fill(
            {}, budget=10, failing={("4/102", "PSA", g) for g in grades})
        assert result.gave_up is True
        assert result.failures == snapshot_all._EBAY_GIVEUP
        assert len(fake.calls) == snapshot_all._EBAY_GIVEUP

    def test_no_graded_holdings_does_nothing(self, graded_fill):
        result, fake = graded_fill({("4/102", "PSA", "10"): 900.0})
        assert result.attempted == 0 and fake.calls == []


class TestGradedOnlyRun:
    """`--graded-only` exists because the graded pass sits after the crawl in
    main(), so a flaky pokemontcg.io (page 1 retries over ~75 minutes) otherwise
    blocks a fill that never needed upstream at all."""

    def test_never_touches_the_upstream_crawl(self, monkeypatch, client,
                                              auth_headers, upstream):
        upstream.add(make_card("base1-4", price=50.0))
        seed_catalog()
        seed_lot(client, auth_headers, grading="PSA", grade="10")

        def boom(*a, **kw):
            raise AssertionError("--graded-only must not crawl upstream")

        monkeypatch.setattr(snapshot_all, "fetch_all_prices", boom)
        monkeypatch.setattr(snapshot_all, "SessionLocal", TestingSessionLocal)
        monkeypatch.setattr(snapshot_all.time, "sleep", lambda s: None)
        monkeypatch.setattr(snapshot_all, "_estimate_graded_one",
                            lambda card, g, gr: {"count": 5, "median": 900.0})
        monkeypatch.setattr(sys, "argv", ["snapshot_all.py", "--graded-only"])

        assert snapshot_all.main() == 0

        db = TestingSessionLocal()
        assert latest_graded_prices(db, [CHARIZARD])[CHARIZARD][0] == 900.0
        db.close()

    def test_no_holdings_is_a_clean_exit(self, monkeypatch):
        monkeypatch.setattr(snapshot_all, "SessionLocal", TestingSessionLocal)
        monkeypatch.setattr(sys, "argv", ["snapshot_all.py", "--graded-only"])
        assert snapshot_all.main() == 0


class TestPortfolioUsesGradedPrice:
    def test_graded_lot_priced_from_its_slab_series(self, client, auth_headers, upstream):
        upstream.add(make_card("base1-4", price=50.0))  # raw market stays low
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_graded(*CHARIZARD, 900.0, sales=12)

        [row] = client.get("/portfolio", headers=auth_headers).json()
        assert row["current_price"] == 900.0
        assert row["gain_loss"] == 400.0
        assert row["price_source"] == "ebay_graded"
        assert row["price_sample"] == 12

    def test_graded_lot_without_a_slab_price_stays_at_cost(self, client, auth_headers,
                                                           upstream):
        upstream.add(make_card("base1-4", price=50.0))
        seed_lot(client, auth_headers, grading="PSA", grade="10")

        [row] = client.get("/portfolio", headers=auth_headers).json()
        assert row["current_price"] is None
        assert row["gain_loss"] is None
        assert row["price_source"] is None

    def test_a_stale_slab_price_falls_back_to_cost(self, client, auth_headers, upstream):
        upstream.add(make_card("base1-4", price=50.0))
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_graded(*CHARIZARD, 900.0, days_ago=GRADED_MAX_AGE_DAYS + 5)

        [row] = client.get("/portfolio", headers=auth_headers).json()
        assert row["current_price"] is None

    def test_another_grade_never_prices_this_holding(self, client, auth_headers,
                                                     upstream):
        upstream.add(make_card("base1-4", price=50.0))
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_graded("base1-4", "PSA", "9", 400.0)  # only the 9 has comps

        [row] = client.get("/portfolio", headers=auth_headers).json()
        assert row["current_price"] is None

    def test_raw_lot_is_untouched_by_the_graded_series(self, client, auth_headers,
                                                      upstream):
        upstream.add(make_card("base1-4", price=50.0))
        seed_lot(client, auth_headers, grading="Raw", grade="Near Mint")
        seed_graded(*CHARIZARD, 900.0)

        [row] = client.get("/portfolio", headers=auth_headers).json()
        assert row["current_price"] == 50.0
        assert row["price_source"] is None

    def test_graded_lot_gets_no_day_change_from_the_raw_series(self, client,
                                                               auth_headers, upstream):
        # The raw baseline would measure a slab against the ungraded card's
        # yesterday — a nonsense percentage
        upstream.add(make_card("base1-4", price=50.0))
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_graded(*CHARIZARD, 900.0)
        db = TestingSessionLocal()
        from app.models import CardPriceSnapshot
        db.add(CardPriceSnapshot(card_id="base1-4", price=25.0,
                                 snapshot_date=utcnow() - timedelta(days=1)))
        db.commit()
        db.close()

        [row] = client.get("/portfolio", headers=auth_headers).json()
        assert row["current_price"] == 900.0
        assert row["price_change"] is None


class TestManualValue:
    """The owner's own figure for a slab, until graded comps can be sourced."""

    SLAB = {"card_id": "base1-4", "grading": "PSA", "grade": "10"}

    @pytest.fixture(autouse=True)
    def held(self, client, auth_headers, upstream):
        upstream.add(make_card("base1-4", price=50.0))
        self.lot_id = seed_lot(client, auth_headers, grading="PSA", grade="10").json()["id"]

    def put(self, client, headers, value, **over):
        return client.put("/portfolio/graded-value", headers=headers,
                          json={**self.SLAB, "value": value, **over})

    def rows(self, client, headers):
        return client.get("/portfolio", headers=headers).json()

    def test_values_the_slab(self, client, auth_headers):
        assert self.put(client, auth_headers, 900).status_code == 200
        [row] = self.rows(client, auth_headers)
        assert row["current_price"] == 900
        assert row["gain_loss"] == 400
        assert row["price_source"] == "manual"
        assert row["price_set_at"] and row["price_sample"] is None

    def test_update_replaces_rather_than_duplicates(self, client, auth_headers):
        self.put(client, auth_headers, 900)
        self.put(client, auth_headers, 950)
        assert self.rows(client, auth_headers)[0]["current_price"] == 950

    def test_covers_copies_added_later_but_not_other_grades(self, client, auth_headers):
        self.put(client, auth_headers, 900)
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        seed_lot(client, auth_headers, grading="PSA", grade="9")
        seed_lot(client, auth_headers, grading="Raw", grade="Near Mint")
        prices = [(r["grading"], r["grade"], r["current_price"])
                  for r in self.rows(client, auth_headers)]
        assert sorted(prices[:2]) == [("PSA", "10", 900), ("PSA", "10", 900)]
        assert prices[2:] == [("PSA", "9", None), ("Raw", "Near Mint", 50)]

    def test_beats_an_automatic_price_until_cleared(self, client, auth_headers):
        seed_graded(*CHARIZARD, 700.0)
        self.put(client, auth_headers, 900)
        assert self.rows(client, auth_headers)[0]["price_source"] == "manual"
        assert self.put(client, auth_headers, None).status_code == 200
        [row] = self.rows(client, auth_headers)
        assert (row["current_price"], row["price_source"]) == (700.0, "ebay_graded")

    def test_is_private_to_its_owner(self, client, auth_headers, second_auth_headers):
        self.put(client, auth_headers, 900)
        assert self.put(client, second_auth_headers, 1).status_code == 404  # doesn't hold it
        seed_lot(client, second_auth_headers, grading="PSA", grade="10")
        assert self.rows(client, second_auth_headers)[0]["current_price"] is None

    @pytest.mark.parametrize("value", [0, -5])
    def test_rejects_non_positive_values(self, client, auth_headers, value):
        assert self.put(client, auth_headers, value).status_code == 422

    def test_rejects_raw_cards(self, client, auth_headers):
        res = self.put(client, auth_headers, 60, grading="Raw", grade="Near Mint")
        assert res.status_code == 400

    def test_requires_login(self, client):
        assert self.put(client, {}, 900).status_code == 401

    def test_forgotten_once_the_last_copy_is_removed(self, client, auth_headers):
        self.put(client, auth_headers, 900)
        client.delete(f"/portfolio/{self.lot_id}", headers=auth_headers)
        seed_lot(client, auth_headers, grading="PSA", grade="10")
        assert self.rows(client, auth_headers)[0]["current_price"] is None

    def test_forgotten_when_the_last_copy_is_regraded(self, client, auth_headers):
        self.put(client, auth_headers, 900)
        url = f"/portfolio/{self.lot_id}"
        client.patch(url, headers=auth_headers, json={"grading": "PSA", "grade": "9"})
        client.patch(url, headers=auth_headers, json={"grading": "PSA", "grade": "10"})
        assert self.rows(client, auth_headers)[0]["current_price"] is None

    def test_deleted_with_the_account(self, client, auth_headers):
        from app.models import GradedManualValue
        self.put(client, auth_headers, 900)
        assert client.delete("/auth/me", headers=auth_headers).status_code == 200
        db = TestingSessionLocal()
        assert db.query(GradedManualValue).count() == 0
        db.close()


class TestValueOverTime:
    """GET /portfolio/history values a slab the way GET /portfolio does."""

    @pytest.fixture(autouse=True)
    def held(self, client, auth_headers, upstream):
        # Two slabs that cost $500 each; the ungraded card is worth $50
        upstream.add(make_card("base1-4", price=50.0))
        seed_lot(client, auth_headers, grading="PSA", grade="10", quantity=2)
        self.seed_raw(40, 20, 10, 5, 0)

    def seed_raw(self, *days_ago):
        from app.models import CardPriceSnapshot
        db = TestingSessionLocal()
        for ago in days_ago:
            db.add(CardPriceSnapshot(card_id="base1-4", price=50.0,
                                     snapshot_date=utcnow() - timedelta(days=ago)))
        db.commit()
        db.close()

    def seed_own(self, value, days_ago):
        from app.models import GradedManualValue, User
        db = TestingSessionLocal()
        db.add(GradedManualValue(user_id=db.query(User).first().id, card_id="base1-4",
                                 grader="PSA", grade="10", value=value,
                                 set_at=utcnow() - timedelta(days=days_ago)))
        db.commit()
        db.close()

    def put(self, client, headers, value):
        res = client.put("/portfolio/graded-value", headers=headers, json={
            "card_id": "base1-4", "grading": "PSA", "grade": "10", "value": value})
        assert res.status_code == 200

    def totals(self, client, headers):
        return [p["total_value"] for p in
                client.get("/portfolio/history", headers=headers).json()]

    def test_unpriced_slab_counts_at_cost_not_the_raw_price(self, client, auth_headers):
        assert self.totals(client, auth_headers) == [1000] * 5

    def test_own_value_applies_from_the_day_it_was_set(self, client, auth_headers):
        self.seed_own(900, days_ago=10)
        assert self.totals(client, auth_headers) == [1000, 1000, 1800, 1800, 1800]

    def test_updating_keeps_the_earlier_value_in_the_past(self, client, auth_headers):
        self.seed_own(900, days_ago=10)
        self.put(client, auth_headers, 950)
        assert self.totals(client, auth_headers) == [1000, 1000, 1800, 1800, 1900]

    def test_removing_ends_the_value_today_only(self, client, auth_headers):
        self.seed_own(900, days_ago=10)
        self.put(client, auth_headers, None)
        assert self.totals(client, auth_headers) == [1000, 1000, 1800, 1800, 1000]
        [row] = client.get("/portfolio", headers=auth_headers).json()
        assert row["current_price"] is None

    def test_same_day_changes_leave_one_row_or_none(self, client, auth_headers):
        from app.models import GradedManualValue
        def count():
            db = TestingSessionLocal()
            n = db.query(GradedManualValue).count()
            db.close()
            return n
        self.put(client, auth_headers, 900)
        self.put(client, auth_headers, 950)
        assert count() == 1
        self.put(client, auth_headers, None)
        assert count() == 0

    def test_slab_price_is_used_until_it_goes_stale(self, client, auth_headers):
        seed_graded(*CHARIZARD, 700.0, days_ago=40)
        # 40 days ago is the sale itself, 20 later is recent, then past the limit
        assert self.totals(client, auth_headers) == [1400, 1400, 1400, 1000, 1000]

    def test_raw_and_graded_copies_are_valued_separately(self, client, auth_headers):
        seed_lot(client, auth_headers, grading="Raw", grade="Near Mint")
        assert self.totals(client, auth_headers) == [1050] * 5

    def test_last_point_matches_the_headline_total(self, client, auth_headers):
        seed_lot(client, auth_headers, grading="Raw", grade="Near Mint")
        self.put(client, auth_headers, 900)
        rows = client.get("/portfolio", headers=auth_headers).json()
        headline = sum((r["current_price"] or r["purchase_price"]) * r["quantity"] for r in rows)
        assert self.totals(client, auth_headers)[-1] == headline == 1850
