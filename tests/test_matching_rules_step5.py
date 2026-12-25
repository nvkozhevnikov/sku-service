"""ADR-033: which exact number, execution mark or shared target may make a link automatic."""
import json
import unittest

from sterbrust_matching.matching import Product, match_product
from sterbrust_matching.product_identity import axis_counts, controller_families, title_power_watts, without_counted_parts
from universal_supplier.automatic_matching import SHARED_TARGET, hold_shared_targets
from universal_supplier.matching_service import _foreign_article


def P(key, name, brand="", model="", **extra):
    return Product(key=key, name=name, brand=brand, model=model, **extra)


def cnc1(code, name="Фрезерный станок 3-х осевой MetalCraft VMC1160 с ЧПУ Fanuc 0i Mf(3) Plus", **extra):
    return P("s", f"{name} ({code})", "MetalCraft", "VMC1160", manufacturer_execution=code, supplier_code="cnc1_metalcraft", **extra)


def site(key, code, name="3-осевой фрезерный станок MetalCraft VMC1160 с ЧПУ Fanuc 0i MF(3) Plus", **extra):
    return P(key, name, "MetalCraft", "VMC1160", manufacturer_article=code, **extra)


class ExecutionCode(unittest.TestCase):
    cards = [site("148541", "VMC1160.F.11/15.10.20.P"), site("148542", "VMC1160.F.11/15.10.20.T.P"),
             site("148543", "VMC1160.F.11/15.10.20.T.D.P")]

    def test_each_execution_finds_its_own_card(self):
        for card in self.cards:
            result = match_product(cnc1(card.manufacturer_article), self.cards)
            self.assertEqual((result.candidate_key, result.method, result.auto_accepted),
                             (card.key, "MANUFACTURER_EXECUTION_CODE", True))

    def test_code_is_compared_literally(self):
        result = match_product(cnc1("VMC1160.F.11.15.10.20.P"), self.cards[:1])
        self.assertFalse(result.auto_accepted)

    def test_two_cards_with_one_code_go_to_a_person(self):
        twin = site("999", "VMC1160.F.11/15.10.20.P")
        result = match_product(cnc1("VMC1160.F.11/15.10.20.P"), [self.cards[0], twin])
        self.assertEqual((result.status, result.method), ("REVIEW", "DUPLICATE_EXECUTION_CODE"))

    def test_foreign_brand_with_the_same_code_is_not_proof(self):
        other = P("1", "Станок VMC1160", "Other", "VMC1160", manufacturer_article="VMC1160.F.11/15.10.20.P")
        self.assertFalse(match_product(cnc1("VMC1160.F.11/15.10.20.P"), [other]).auto_accepted)

    def test_code_without_its_card_is_never_automatic(self):
        plain = P("1", "3-осевой фрезерный станок MetalCraft VMC1160 с ЧПУ Fanuc", "MetalCraft", "VMC1160")
        self.assertFalse(match_product(cnc1("VMC1160.F.11/15.10.20.P"), [plain]).auto_accepted)

    def test_a_real_contradiction_still_blocks(self):
        siemens = site("1", "VMC1160.F.11/15.10.20.P", "3-осевой фрезерный станок MetalCraft VMC1160 с ЧПУ Siemens 828D")
        result = match_product(cnc1("VMC1160.F.11/15.10.20.P"), [siemens])
        self.assertEqual(result.status, "CONFLICT")
        self.assertIn("cnc_controller", result.conflicts)


class Titles(unittest.TestCase):
    def test_counted_parts_are_not_a_model(self):
        self.assertNotIn("3", without_counted_parts("Фрезерный станок 3-х осевой MetalCraft").split("MetalCraft")[0])
        self.assertEqual(without_counted_parts("Filato Boring 21 шпиндель"), "Filato Boring 21")
        self.assertEqual(without_counted_parts("Filato Boring 32 шпинделя"), "Filato Boring 32")

    def test_marks(self):
        self.assertEqual(axis_counts("Трёхосевой станок"), axis_counts("станок 3-х осевой"))
        self.assertEqual(axis_counts("Количество осей: 4"), {4})
        self.assertEqual(title_power_watts("LF3015 1500Вт"), title_power_watts("LF3015 1,5 кВт"))
        self.assertEqual(controller_families("ITX-408 HCNC"), {"hnc"})
        self.assertEqual(controller_families("ITX-408 ЦТО CNC X2"), {"cto"})
        self.assertEqual(controller_families("Станок с ЧПУ C 808"), frozenset())


class ExecutionMarks(unittest.TestCase):
    def match(self, ours, theirs, brand, model):
        return match_product(P("s", ours, brand, model), [P("t", theirs, brand, model)])

    def test_different_axis_count_is_a_conflict(self):
        result = self.match("Обрабатывающий центр 3-осевой KMT KVL1050", "Обрабатывающий центр 4-осевой KMT KVL1050", "KMT", "KVL1050")
        self.assertFalse(result.auto_accepted)
        self.assertIn("axis_count", result.conflicts)

    def test_execution_stated_by_one_side_goes_to_a_person(self):
        for ours, theirs, brand, model in (
            ("Лазер GWEIKE LF3015LN 1500Вт", "Оптоволоконный лазер GWEIKE LF3015LN", "GWEIKE", "LF3015LN"),
            ("Станок лазерной резки IRONMAC 3015MK2", "Станок лазерной резки IRONMAC 3015MK2 6000 Вт", "IRONMAC", "3015MK2"),
        ):
            result = self.match(ours, theirs, brand, model)
            self.assertEqual((result.status, result.method), ("REVIEW", "EXECUTION_NOT_CONFIRMED"))
            self.assertIn("power", result.evidence["unconfirmed_execution"])

    def test_property_confirms_the_title(self):
        result = match_product(P("s", "Лазер GWEIKE LF3015LN 1500Вт", "GWEIKE", "LF3015LN"),
                               [P("t", "Лазер GWEIKE LF3015LN", "GWEIKE", "LF3015LN", properties={"Мощность излучателя": "1,5 кВт"})])
        self.assertTrue(result.auto_accepted)

    def test_target_title_must_print_the_model(self):
        result = self.match("Станок гидроабразивной резки HEAD1520BB", "Станок гидроабразивной резки HEAD1020BB", "Head Waterjet", "HEAD1520BB")
        self.assertEqual(result.method, "EXECUTION_NOT_CONFIRMED")
        self.assertIn("model_not_in_target_title", result.evidence["unconfirmed_execution"])


class ArticleRoutes(unittest.TestCase):
    def test_foreign_article_is_ignored_only_when_both_brands_are_known(self):
        ours = P("s", "Камнерезный станок Battipav Elite 80", "Battipav", "Elite 80", manufacturer_article="9000")
        self.assertTrue(_foreign_article(ours, {"brand": "Aurora"}))
        self.assertFalse(_foreign_article(ours, {"brand": ""}))
        self.assertFalse(_foreign_article(ours, {"brand": "BATTIPAV"}))

    def optimum(self, article, name, model, **extra):
        return P("s", name, "Optimum", model, manufacturer_article=article, supplier_article=article, supplier_code="vekprom", **extra)

    def test_duplicate_site_cards_go_to_a_person(self):
        ours = self.optimum("3071435", "Магнитный сверлильный станок Optimum DM 35 PF", "DM35PF")
        linked = P("80726", "Магнитно-сверлильный станок Optimum 3071435 OPTIdrill DM35PF (220 В)", "Optimum", "DM35PF",
                   manufacturer_article="3071435", supplier_identifiers={"vekprom": ("3071435",)})
        twin = P("99936", "Магнитный сверлильный станок OPTIdrill DM 35PF", "Optimum", "DM35PF", manufacturer_article="3071435")
        result = match_product(ours, [linked, twin])
        self.assertEqual((result.status, result.method), ("REVIEW", "STRONG_ROUTES_DISAGREE"))
        self.assertEqual(result.evidence["candidate_keys"], ["80726", "99936"])

    def test_card_that_prints_another_optimum_article(self):
        card = P("24112", "Стол делительный Optimum RT100 3356110", "Optimum", "RT100")
        for article, conflict in (("335 6110", False), ("335 6150", True), ("335 6200", True)):
            result = match_product(P("s", "Делительные столы Optimum RT100 / RT150 / RT200", "Optimum", "",
                                     manufacturer_article=article, supplier_code="uss_stanko"), [], existing_link=card)
            self.assertEqual("card_article" in result.conflicts, conflict, article)

    def test_execution_letter_of_the_article_is_not_another_article(self):
        card = P("80735", "Сверлильный станок Optimum 3020620F OPTIdrill DP26-F (220 В)", "Optimum", "DP26-F", manufacturer_article="3020620F")
        result = match_product(self.optimum("3020620F", "Станок OPTIdrill DP26-F (220 В)", "DP26-F"), [], existing_link=card)
        self.assertNotIn("card_article", result.conflicts)


class SharedTarget(unittest.TestCase):
    def plan(self, external, reason, target="146993"):
        return {"source_external_id": external, "bucket": "AUTO", "reason": reason, "write_action": "ACCEPT_EXACT",
                "decision": {"sterbrust_product_id": target, "status": "EXACT_MATCH", "match_method": reason,
                             "auto_accepted": "TRUE", "evidence": "{}"}}

    def held(self, plans, contexts=None):
        return [p["reason"] == SHARED_TARGET for p in hold_shared_targets(plans, contexts or {})]

    def test_equal_proof_holds_everybody(self):
        self.assertEqual(self.held([self.plan("1", "BRAND_MODEL"), self.plan("2", "BRAND_MODEL")]), [True, True])
        self.assertEqual(self.held([self.plan("1", "SUPPLIER_ARTICLE_EXACT"), self.plan("2", "MANUFACTURER_IDENTIFIER")]), [True, True])

    def test_the_only_exact_number_wins(self):
        self.assertEqual(self.held([self.plan("1", "BRAND_MODEL"), self.plan("2", "SUPPLIER_ARTICLE_EXACT")]), [True, False])

    def test_saved_link_keeps_its_card(self):
        plans = [self.plan("new", "MANUFACTURER_IDENTIFIER")]
        self.assertEqual(self.held(plans, {"old": {"sterbrust_product_id": 146993}}), [True])
        held = hold_shared_targets(plans, {"old": {"sterbrust_product_id": 146993}})[0]
        self.assertEqual((held["bucket"], held["write_action"], held["decision"]["auto_accepted"]), ("REVIEW", "RECORD_PROPOSAL", "FALSE"))
        self.assertEqual(json.loads(held["decision"]["evidence"])["shared_target"], {"claimants": ["new", "old"], "linked": ["old"]})
        self.assertEqual(plans[0]["bucket"], "AUTO")

    def test_different_targets_are_untouched(self):
        self.assertEqual(self.held([self.plan("1", "BRAND_MODEL", "1"), self.plan("2", "BRAND_MODEL", "2")]), [False, False])


if __name__ == "__main__":
    unittest.main()
