"""TCGCSV price client: set-name→group matching, card-number normalization,
the products×prices join, variant mapping, and its never-raise failure modes
(network faked — the fetch helpers are monkeypatched with fixture JSON)."""
import pytest

from app.services import tcgcsv


GROUPS = [
    {"groupId": 24380, "name": "ME05: Pitch Black"},
    {"groupId": 604, "name": "Crown Zenith: Galarian Gallery"},
    {"groupId": 7, "name": "Base Set"},
    {"groupId": 1428, "name": "XY - Ancient Origins"},
    {"groupId": 1364, "name": "Diamond and Pearl"},
    {"groupId": 3064, "name": "Pokemon GO"},
]

PRODUCTS = [
    {"productId": 1, "name": "Tropius",
     "imageUrl": "https://cdn.example/product/1_200w.jpg",
     "extendedData": [{"name": "Rarity", "value": "Common"},
                      {"name": "Number", "value": "001/084"}]},
    {"productId": 2, "name": "Lurantis ex",
     "extendedData": [{"name": "Number", "value": "004/084"}]},
    {"productId": 3, "name": "Booster Box", "extendedData": []},  # not a card
    {"productId": 4, "name": "Gallery Card",
     "extendedData": [{"name": "Number", "value": "TG12/TG30"}]},
    {"productId": 5, "name": "Priceless Card",
     "extendedData": [{"name": "Number", "value": "009/084"}]},
    {"productId": 6, "name": "Vintage Holo",
     "extendedData": [{"name": "Number", "value": "010/062"}]},
]

PRICES = [
    {"productId": 1, "subTypeName": "Normal", "lowPrice": 0.01, "midPrice": 0.08,
     "highPrice": 1.0, "marketPrice": 0.04, "directLowPrice": None},
    {"productId": 1, "subTypeName": "Reverse Holofoil", "lowPrice": 0.05,
     "midPrice": 0.25, "highPrice": 2.0, "marketPrice": 0.15},
    {"productId": 2, "subTypeName": "Holofoil", "lowPrice": 1.0, "midPrice": 2.0,
     "highPrice": 3.0, "marketPrice": 1.5},
    {"productId": 3, "subTypeName": "Normal", "marketPrice": 99.0},  # no Number
    {"productId": 4, "subTypeName": "Normal", "lowPrice": 5.0, "highPrice": 9.0,
     "marketPrice": None, "midPrice": None},  # nothing extract_price could use
    {"productId": 5, "subTypeName": "1st Edition Holofoil", "midPrice": 40.0,
     "marketPrice": None},  # mid-only rows still count
    # vintage WOTC subtypes map onto the keys pokemontcg.io uses
    {"productId": 6, "subTypeName": "Unlimited Holofoil", "marketPrice": 42.5,
     "midPrice": 30.0},
    {"productId": 6, "subTypeName": "1st Edition", "marketPrice": 81.9,
     "midPrice": 113.25},
]


@pytest.fixture(autouse=True)
def fake_fetches(monkeypatch):
    """Serve the fixture JSON and reset the module memos between tests."""
    monkeypatch.setattr(tcgcsv, "_groups_cache", None)
    monkeypatch.setattr(tcgcsv, "_prices_cache", {})
    monkeypatch.setattr(tcgcsv, "_fetch_groups", lambda: GROUPS)
    monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: PRODUCTS)
    monkeypatch.setattr(tcgcsv, "_fetch_prices", lambda gid: PRICES)


class TestGroupMatching:
    def test_code_prefix_on_group_name_is_ignored(self):
        # pokemontcg.io says "Pitch Black"; TCGplayer says "ME05: Pitch Black"
        assert tcgcsv.group_id_for_set("Pitch Black") == 24380

    def test_match_is_case_and_punctuation_insensitive(self):
        assert tcgcsv.group_id_for_set("pitch black") == 24380
        assert tcgcsv.group_id_for_set("Crown Zenith Galarian Gallery") == 604

    def test_era_dash_prefix_on_group_name_is_ignored(self):
        # XY/SM-era groups are "XY - Ancient Origins" style on TCGplayer
        assert tcgcsv.group_id_for_set("Ancient Origins") == 1428

    def test_and_and_ampersand_are_interchangeable(self):
        # pokemontcg.io says "Diamond & Pearl"; TCGplayer says "Diamond and Pearl"
        assert tcgcsv.group_id_for_set("Diamond & Pearl") == 1364

    def test_accents_are_folded(self):
        # pokemontcg.io says "Pokémon GO"; TCGplayer says "Pokemon GO"
        assert tcgcsv.group_id_for_set("Pokémon GO") == 3064

    def test_unknown_set_returns_none(self):
        assert tcgcsv.group_id_for_set("Not A Real Set") is None

    def test_set_id_override_wins_over_name_matching(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_GROUP_OVERRIDES", {"me5": 24380})
        assert tcgcsv.group_id_for_set("Totally Different Name", "me5") == 24380

    def test_groups_fetched_once_per_run(self, monkeypatch):
        calls = []
        monkeypatch.setattr(tcgcsv, "_fetch_groups",
                            lambda: calls.append(1) or GROUPS)
        tcgcsv.group_id_for_set("Pitch Black")
        tcgcsv.group_id_for_set("Base Set")
        assert len(calls) == 1


class TestNumberNormalization:
    def test_denominator_and_leading_zeros_dropped(self):
        assert tcgcsv.norm_number("001/084") == "1"
        assert tcgcsv.norm_number("190/086") == "190"

    def test_alphanumeric_numbers_kept(self):
        # Trainer Gallery / promo style numbers must survive (case-folded,
        # since both sides pass through the same normalizer)
        assert tcgcsv.norm_number("TG12/TG30") == "tg12"
        assert tcgcsv.norm_number("TG12") == "tg12"

    def test_zero_padding_after_a_letter_prefix_dropped(self):
        # e-Card holos: TCGCSV says "H01/H32", pokemontcg.io says "H1"
        assert tcgcsv.norm_number("H01/H32") == "h1"
        assert tcgcsv.norm_number("H1") == "h1"
        # symmetric on both sides, so padded promo numbers still join
        assert tcgcsv.norm_number("SWSH039") == "swsh39"
        assert tcgcsv.norm_number("SWSH39") == "swsh39"

    def test_zero_survives_the_strip(self):
        assert tcgcsv.norm_number("0") == "0"


class TestPricesForGroup:
    def test_join_keyed_by_normalized_number_with_mapped_variants(self):
        joined = tcgcsv.prices_for_group(24380)
        assert joined["1"] == {
            "normal": {"low": 0.01, "mid": 0.08, "high": 1.0, "market": 0.04},
            "reverseHolofoil": {"low": 0.05, "mid": 0.25, "high": 2.0,
                                "market": 0.15},
        }
        assert joined["4"] == {
            "holofoil": {"low": 1.0, "mid": 2.0, "high": 3.0, "market": 1.5},
        }
        assert joined["9"] == {"1stEditionHolofoil": {"mid": 40.0}}

    def test_vintage_wotc_subtypes_map_to_pokemontcgio_keys(self):
        # "Unlimited Holofoil"/"1st Edition" (Fossil-era groups) become the
        # holofoil/1stEditionNormal keys pokemontcg.io itself would use
        joined = tcgcsv.prices_for_group(630)
        assert joined["10"] == {
            "holofoil": {"mid": 30.0, "market": 42.5},
            "1stEditionNormal": {"mid": 113.25, "market": 81.9},
        }

    def test_products_without_numbers_and_null_price_rows_skipped(self):
        joined = tcgcsv.prices_for_group(24380)
        assert "tg12" not in joined  # market AND mid both null
        # the sealed Booster Box (no Number entry) contributes nothing
        assert not any(v.get("market") == 99.0
                       for variants in joined.values()
                       for v in variants.values())

    def test_group_fetched_once_per_run(self, monkeypatch):
        calls = []
        monkeypatch.setattr(tcgcsv, "_fetch_products",
                            lambda gid: calls.append(gid) or PRODUCTS)
        tcgcsv.prices_for_group(24380)
        tcgcsv.prices_for_group(24380)
        assert calls == [24380]


# Two products sharing one number: the regular prerelease promo and its
# [Staff] stamp (a different, rarer physical card) — plus, in merged groups,
# outright different cards (the EX Trainer Kit half-decks both have a "4/12").
DUP_PRODUCTS = [
    {"productId": 10, "name": "Charizard - SWSH066 (Prerelease) [Staff]",
     "imageUrl": "https://cdn.example/product/10_200w.jpg",
     "extendedData": [{"name": "Number", "value": "SWSH066"}]},
    {"productId": 11, "name": "Charizard - SWSH066 (Prerelease)",
     "imageUrl": "https://cdn.example/product/11_200w.jpg",
     "extendedData": [{"name": "Number", "value": "SWSH066"}]},
    {"productId": 12, "name": "Meowth - 4/12",
     "extendedData": [{"name": "Number", "value": "4/12"}]},
    {"productId": 13, "name": "Chimecho - 4/12",
     "extendedData": [{"name": "Number", "value": "4/12"}]},
]

DUP_PRICES = [
    {"productId": 10, "subTypeName": "Holofoil", "marketPrice": 580.92,
     "midPrice": 5299.99},
    {"productId": 11, "subTypeName": "Holofoil", "marketPrice": 98.49,
     "midPrice": 169.47},
    {"productId": 12, "subTypeName": "Normal", "marketPrice": 1.06},
    {"productId": 13, "subTypeName": "Normal", "marketPrice": 2.5},
]


class TestPickProduct:
    @pytest.fixture(autouse=True)
    def duplicate_products(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: DUP_PRODUCTS)
        monkeypatch.setattr(tcgcsv, "_fetch_prices", lambda gid: DUP_PRICES)

    def test_bracket_qualified_products_lose_to_the_base_version(self):
        # the [Staff] stamp must never price the regular promo
        cands = tcgcsv.candidates_for_group(2545)["swsh66"]
        assert len(cands) == 2
        assert tcgcsv.pick_product(cands, "Charizard")["holofoil"]["market"] == 98.49
        # even with no name to go on, the pick is the deterministic base
        assert tcgcsv.pick_product(cands)["holofoil"]["market"] == 98.49

    def test_card_name_disambiguates_shared_numbers(self):
        cands = tcgcsv.candidates_for_group(2545)["4"]
        assert tcgcsv.pick_product(cands, "Chimecho")["normal"]["market"] == 2.5
        assert tcgcsv.pick_product(cands, "Meowth")["normal"]["market"] == 1.06

    def test_unrecognized_name_falls_back_to_the_base_pick(self):
        # a formatting mismatch (Nidoran♀-style) mustn't cost the fill a price
        cands = tcgcsv.candidates_for_group(2545)["swsh66"]
        assert tcgcsv.pick_product(cands, "Nidoran♀") is not None

    def test_require_name_returns_none_without_a_match(self):
        # override paths must NOT settle for a number-only match
        cands = tcgcsv.candidates_for_group(2545)["4"]
        assert tcgcsv.pick_product(cands, "Pikachu", require_name=True) is None
        assert tcgcsv.pick_product(cands, "Meowth",
                                   require_name=True)["normal"]["market"] == 1.06

    def test_prices_for_group_resolves_duplicates_to_the_base_product(self):
        assert tcgcsv.prices_for_group(2545)["swsh66"]["holofoil"]["market"] == 98.49

    def test_card_prices_uses_the_card_name(self):
        assert tcgcsv.card_prices("tk2a", "Base Set", "4/12",
                                  card_name="Chimecho")["normal"]["market"] == 2.5

    def test_pick_candidate_keeps_image_with_its_product(self):
        # image substitution must use the SAME product the price pick would
        # choose — never the [Staff] stamp's scan
        cands = tcgcsv.candidates_for_group(2545)["swsh66"]
        chosen = tcgcsv.pick_candidate(cands, "Charizard")
        assert chosen["prices"]["holofoil"]["market"] == 98.49
        assert chosen["image"] == "https://cdn.example/product/11_200w.jpg"

    def test_pick_candidate_keeps_product_id_with_its_product(self):
        # the snapshot job builds tcgplayer.com/product/{id} buy links from it —
        # it must be the base product's id, never the [Staff] stamp's
        cands = tcgcsv.candidates_for_group(2545)["swsh66"]
        assert tcgcsv.pick_candidate(cands, "Charizard")["productId"] == 11


class TestProductImages:
    def test_join_carries_the_product_image(self):
        cands = tcgcsv.candidates_for_group(24380)["1"]
        assert cands[0]["image"] == "https://cdn.example/product/1_200w.jpg"

    def test_join_carries_the_product_id(self):
        cands = tcgcsv.candidates_for_group(24380)["1"]
        assert cands[0]["productId"] == 1

    def test_images_block_shapes_small_and_large(self):
        images = tcgcsv.product_images(
            {"name": "Tropius", "prices": {},
             "image": "https://cdn.example/product/1_200w.jpg"})
        assert images == {
            "small": "https://cdn.example/product/1_200w.jpg",
            "large": "https://cdn.example/product/1_in_1000x1000.jpg",
            "source": "tcgplayer",
        }

    def test_none_without_an_image(self):
        assert tcgcsv.product_images({"name": "x", "prices": {}}) is None
        assert tcgcsv.product_images(
            {"name": "x", "prices": {}, "image": None}) is None
        assert tcgcsv.product_images(None) is None

    def test_unexpected_url_shape_reused_for_both_sizes(self):
        images = tcgcsv.product_images(
            {"name": "x", "prices": {}, "image": "https://cdn.example/odd.png"})
        assert images["small"] == images["large"] == "https://cdn.example/odd.png"


class TestCardPrices:
    def test_returns_tcgplayer_prices_shape(self):
        prices = tcgcsv.card_prices("me5", "Pitch Black", "1")
        assert prices["normal"]["market"] == 0.04

    def test_number_normalized_on_the_lookup_side_too(self):
        assert tcgcsv.card_prices("me5", "Pitch Black", "001/084") is not None

    def test_none_for_unknown_number_set_or_missing_number(self):
        assert tcgcsv.card_prices("me5", "Pitch Black", "999") is None
        assert tcgcsv.card_prices("xx1", "Not A Real Set", "1") is None
        assert tcgcsv.card_prices("me5", "Pitch Black", None) is None


class TestFailureModes:
    """Any fetch failure yields empty/None — never an exception."""

    def test_failed_groups_fetch(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_groups", lambda: None)
        assert tcgcsv.group_id_for_set("Pitch Black") is None

    def test_failed_groups_fetch_leaves_cache_unset_for_retry(self, monkeypatch):
        fetches = [None, GROUPS]
        monkeypatch.setattr(tcgcsv, "_fetch_groups", lambda: fetches.pop(0))
        assert tcgcsv.group_id_for_set("Pitch Black") is None
        assert tcgcsv.group_id_for_set("Pitch Black") == 24380

    def test_failed_products_or_prices_fetch(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: None)
        assert tcgcsv.prices_for_group(24380) == {}
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: PRODUCTS)
        monkeypatch.setattr(tcgcsv, "_fetch_prices", lambda gid: None)
        assert tcgcsv.prices_for_group(24380) == {}

    def test_failed_group_fetch_not_cached_as_empty(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: None)
        assert tcgcsv.prices_for_group(24380) == {}
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: PRODUCTS)
        assert tcgcsv.prices_for_group(24380)["1"]["normal"]["market"] == 0.04


class TestMatchingCandidates:
    @pytest.fixture(autouse=True)
    def duplicate_products(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: DUP_PRODUCTS)
        monkeypatch.setattr(tcgcsv, "_fetch_prices", lambda gid: DUP_PRICES)

    def test_matches_both_the_regular_and_stamped_products(self):
        cands = tcgcsv.candidates_for_group(2545)["swsh66"]
        assert {c["productId"]
                for c in tcgcsv.matching_candidates(cands, "Charizard")} == {10, 11}

    def test_no_card_name_returns_all(self):
        cands = tcgcsv.candidates_for_group(2545)["4"]
        assert len(tcgcsv.matching_candidates(cands, None)) == 2

    def test_trailing_qualifier_without_a_number_tail_still_matches(self):
        # "Charizard (Black Dot Error)" has no " - <number>" tail; its trailing
        # qualifier must still be stripped so it reduces to "Charizard"
        cands = [{"productId": 99, "name": "Charizard (Black Dot Error)",
                  "prices": {"holofoil": {"market": 5.0}}}]
        assert tcgcsv.matching_candidates(cands, "Charizard")[0]["productId"] == 99

    def test_a_number_disambiguator_is_stripped_too(self):
        # "Mew (8)" — the "(8)" is the collector number, not a card-name part
        cands = [{"productId": 7, "name": "Mew (8)", "prices": {"normal": {}}}]
        assert tcgcsv.matching_candidates(cands, "Mew")[0]["productId"] == 7


class TestAlternateCandidate:
    """Alternate printings live in cross-set groups, not their set's own group.
    Product names and prices are real TCGCSV rows from Dec 2026."""

    ROWS = {
        1938: [("Charmander - 18a/147", "18a/147", 10.49),
               ("Sightseer - 189a/214", "189a/214", 9.41),
               ("Tapu Lele GX - 60a/145", "60a/145", 7.59)],
        1539: [("Welder - 189a/214 (Regional Championships)", "189a/214", 26.86),
               ("Welder - 189a/214 (Regional Championships) [Staff]", "189a/214", 100.0),
               ("Acerola - 112a/147 (League Challenge) [1st Place]", "112a/147", 28.03),
               ("Acerola - 112a/147 (League Challenge) [3rd Place]", "112a/147", 7.19),
               ("Acerola - 112a/147 (League Challenge) [4th Place]", "112a/147", 7.52),
               ("Choice Band - 121a/145 (Oceania Championships)", "121a/145", 53.2),
               ("Choice Band - 121a/145 (North America Championships)", "121a/145", 29.09),
               ("Fiery Flint - 60a/70 (Pokemon League)", "060a/070", 0.45),
               ("Beast Ring - 102/131 (Pokemon League)", "102/131", 5.0)],
        1840: [("Machamp - 8/102", "008/102", 24.48),
               ("Machamp - 8/102 (Base Set Shadowless)", "008/102", 99.75)],
    }

    @pytest.fixture(autouse=True)
    def cross_set_groups(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: [
            {"productId": i, "name": name,
             "extendedData": [{"name": "Number", "value": number}]}
            for i, (name, number, _) in enumerate(self.ROWS.get(gid, []))])
        monkeypatch.setattr(tcgcsv, "_fetch_prices", lambda gid: [
            {"productId": i, "subTypeName": "Reverse Holofoil", "marketPrice": price}
            for i, (_, _, price) in enumerate(self.ROWS.get(gid, []))])

    @pytest.mark.parametrize("card_id, number, name, price", [
        ("sm3-18a", "18a", "Charmander", 10.49),
        ("sm2-60a", "60a", "Tapu Lele-GX", 7.59),
        ("sm75-60a", "60a", "Fiery Flint", 0.45),    # number also taken in the first group
        ("sm10-189a", "189a", "Welder", 26.86),      # never the [Staff] stamp
        ("sm3-112a", "112a", "Acerola", 7.19),       # only placement stamps: the cheapest
        ("sm2-121a", "121a", "Choice Band", 29.09),  # two events: the cheapest
        ("base1-8", "8", "Machamp", 24.48),
    ])
    def test_finds_the_product(self, card_id, number, name, price):
        found = tcgcsv.alternate_candidate(card_id, number, name)
        assert found["prices"]["reverseHolofoil"]["market"] == price

    def test_regular_card_is_never_priced_from_its_stamped_copy(self):
        assert tcgcsv.alternate_candidate("sm6-102", "102", "Beast Ring") is None

    def test_different_card_with_the_same_number_is_rejected(self):
        assert tcgcsv.alternate_candidate("sm3-18a", "18a", "Squirtle") is None
        assert tcgcsv.alternate_candidate("sm3-18a", "18a", None) is None

    def test_failed_fetch_returns_none(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: None)
        assert tcgcsv.alternate_candidate("sm3-18a", "18a", "Charmander") is None


class TestVarietyCandidates:
    """Stamp/mark products sharing a number fork into their own cards; finishes
    and different cards colliding on a number never do."""

    @pytest.fixture(autouse=True)
    def duplicate_products(self, monkeypatch):
        monkeypatch.setattr(tcgcsv, "_fetch_products", lambda gid: DUP_PRODUCTS)
        monkeypatch.setattr(tcgcsv, "_fetch_prices", lambda gid: DUP_PRICES)

    def test_staff_stamp_forks_from_the_regular_card(self):
        cands = tcgcsv.candidates_for_group(2545)["swsh66"]
        varieties = tcgcsv.variety_candidates(cands, "Charizard")
        assert [v["productId"] for v in varieties] == [10]  # the [Staff] stamp
        assert varieties[0]["prices"]["holofoil"]["market"] == 580.92

    def test_the_base_pick_is_never_its_own_variety(self):
        cands = tcgcsv.candidates_for_group(2545)["swsh66"]
        pids = {v["productId"] for v in tcgcsv.variety_candidates(cands, "Charizard")}
        assert 11 not in pids  # 11 is the regular card = the base

    def test_a_different_card_sharing_a_number_is_not_a_variety(self):
        # Meowth and Chimecho collide on "4/12" in a merged group — neither forks
        cands = tcgcsv.candidates_for_group(2545)["4"]
        assert tcgcsv.variety_candidates(cands, "Meowth") == []
        assert tcgcsv.variety_candidates(cands, "Chimecho") == []

    def test_finishes_never_fork(self):
        # one product with two finish rows stays on the base card — never a
        # separate variety (finishes are sub-types of one productId)
        cands = [{"productId": 1, "name": "Tropius", "image": None,
                  "prices": {"normal": {"market": 0.04},
                             "reverseHolofoil": {"market": 0.15}}}]
        assert tcgcsv.variety_candidates(cands, "Tropius") == []


class TestVarietyName:
    def test_strips_number_tail_keeps_qualifier(self):
        assert (tcgcsv.variety_name("Rillaboom - SWSH006 (Prerelease) [Staff]")
                == "Rillaboom (Prerelease) [Staff]")

    def test_no_number_tail_is_unchanged(self):
        assert (tcgcsv.variety_name("Charizard (Black Dot Error)")
                == "Charizard (Black Dot Error)")


class TestVarietyIds:
    def test_round_trip(self):
        vid = tcgcsv.variety_id("swshp-SWSH006", 208260)
        assert vid == "swshp-SWSH006~v208260"
        assert tcgcsv.is_variety_id(vid)
        assert tcgcsv.base_of(vid) == "swshp-SWSH006"

    def test_real_ids_are_not_varieties(self):
        assert not tcgcsv.is_variety_id("base1-4")
        assert not tcgcsv.is_variety_id("swshp-SWSH066")
        assert not tcgcsv.is_variety_id(None)
        assert tcgcsv.base_of("base1-4") == "base1-4"
