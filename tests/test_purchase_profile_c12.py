"""Профиль закупок на фиксированных датах, без вызовов внешних сервисов."""
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app.services.purchase_profile_service import CatalogItem, HistoryLine, build_profile

TODAY = date(2026, 11, 13)
END = TODAY + timedelta(days=1)


def line(item, age, document, quantity=1, *, kind="demand", assortment="product"):
    return HistoryLine(item, assortment, document, kind, Decimal(quantity),
                       datetime.combine(TODAY - timedelta(days=age), time.min))


def product(item, name, stocks=None):
    return CatalogItem(item, name, "шт", {"main": Decimal(5)} if stocks is None else stocks)


def profile(lines=(), products=(), *, business="Кофейня", coverage=180, limit=10):
    return build_profile(
        today=TODAY, business_type=business, snapshot_status="loaded" if coverage else "missing",
        snapshot_period=(END - timedelta(days=coverage), END) if coverage else None,
        lines=list(lines), catalog={item.item_id: item for item in products}, warehouse_snapshots={}, limit=limit,
    )


class PurchaseProfileTests(unittest.TestCase):
    def test_windows_include_today_and_exclude_future_and_day_181(self):
        result = profile(line("a", age, str(age)) for age in (-1, 0, 29, 30, 89, 90, 179, 180))
        counts = [len(result.history[0].windows[days].documents) for days in (30, 90, 180)]
        self.assertEqual(counts, [2, 4, 6])

    def test_partial_coverage_is_explicit(self):
        result = profile(coverage=90)
        self.assertEqual([(window.covered, window.days) for window in result.coverage], [(30, 30), (90, 90), (90, 180)])

    def test_split_lines_and_same_day_do_not_inflate_repeat_purchases(self):
        result = profile([line("a", 2, "a1"), line("a", 2, "a1"), line("a", 2, "a2"), line("a", 6, "a3")])
        stats = result.history[0].windows[30]
        self.assertEqual((len(stats.documents), len(stats.purchase_days), stats.net, stats.median_gap_days), (3, 2, 4, 4))
        self.assertEqual(result.purchase_days_90, 2)
        self.assertEqual(result.mode, "mixed")

    def test_return_reduces_net_and_is_not_counted_as_a_purchase(self):
        result = profile([line("a", 4, "d", 5), line("a", 1, "r", -2, kind="salesreturn")])
        stats = result.history[0].windows[30]
        self.assertEqual((stats.shipped, stats.returned, stats.net, len(stats.documents)), (5, 2, 3, 1))
        self.assertEqual(result.history[0].last_purchase, TODAY - timedelta(days=4))

    def test_full_return_excludes_item_even_if_it_matches_business(self):
        result = profile([line("a", 4, "d", 5), line("a", 1, "r", -5, kind="salesreturn")], [product("a", "Кофе")])
        self.assertEqual(result.mode, "business")
        self.assertFalse(result.recommendations)

    def test_regular_client_prioritizes_repeat_items_over_single_large_order(self):
        lines = [line("repeat", age, str(age)) for age in (2, 8, 15, 60)] + [line("once", 0, "big", 5000)]
        products = [product("repeat", "Картофель фри"), product("once", "Соус"), product("coffee", "Кофе")]
        result = profile(lines, products)
        self.assertEqual(result.mode, "history")
        self.assertEqual([entry.product.item_id for entry in result.recommendations], ["repeat", "once"])
        self.assertIn("3", result.recommendations[0].reason)

    def test_recent_repeat_has_priority_over_old_repeat(self):
        lines = [line("old", age, f"o{age}") for age in (94, 100, 110, 120)]
        lines += [line("recent", age, f"r{age}") for age in (1, 6)]
        self.assertEqual(profile(lines).history[0].item_id, "recent")

    def test_empty_history_uses_business_and_prefers_stock_within_category(self):
        products = [product("zero", "Арабика кофе", {"main": Decimal(0)}), product("coffee", "Эспрессо кофе"),
                    product("milk", "Молоко"), product("garlic", "Чеснок"), product("old", "Кофе старый", {})]
        result = profile(products=products)
        self.assertEqual(result.mode, "business")
        self.assertEqual([entry.product.item_id for entry in result.recommendations], ["coffee", "milk", "zero"])
        self.assertTrue(all(entry.source == "business" for entry in result.recommendations))

    def test_ingredient_words_do_not_match_unrelated_products(self):
        products = [
            product("pastry", "Круассан с шоколадом и сиропом"),
            product("powder", "Сухая смесь с какао для глазури"),
            product("soy", "Соус на основе кокосового молока"),
            product("cups", "Крышка для стаканов 90 мм"),
        ]
        result = profile(products=products)
        self.assertEqual([entry.product.item_id for entry in result.recommendations], ["pastry", "cups"])
        self.assertIn("Десерты", result.recommendations[0].reason)

    def test_bakery_packaging_is_specific(self):
        products = [product("a", "Коробка для торта"), product("b", "Коробка для гамбургера"),
                    product("c", "Картофель фри")]
        result = profile(products=products, business="Пекарня")
        self.assertEqual([entry.product.item_id for entry in result.recommendations], ["a"])

    def test_out_of_stock_does_not_displace_available_items_in_other_categories(self):
        products = [product("a", "Кофе"), product("b", "Чизкейк", {"main": Decimal(0)}),
                    product("c", "Стакан бумажный")]
        result = profile(products=products, limit=2)
        self.assertEqual([entry.product.item_id for entry in result.recommendations], ["a", "c"])

    def test_sparse_history_combines_signals_without_repeating_same_product(self):
        products = [product("a", "Кофе"), product("b", "Молоко"), product("c", "Чизкейк")]
        result = profile([line("a", 3, "d")], products, limit=3)
        self.assertEqual(result.mode, "mixed")
        self.assertEqual([entry.source for entry in result.recommendations], ["history", "business", "business"])
        self.assertEqual([entry.product.item_id for entry in result.recommendations], ["a", "b", "c"])

    def test_unknown_business_does_not_generate_unrelated_suggestions(self):
        result = profile(products=[product("a", "Кофе")], business="Другое", coverage=0)
        self.assertEqual(result.snapshot_status, "missing")
        self.assertFalse(result.recommendations)

    def test_missing_catalog_product_is_kept_in_history(self):
        result = profile([line("a", 4, "d", assortment="variant")])
        self.assertEqual(result.history[0].assortment_type, "variant")
        self.assertFalse(result.recommendations)


if __name__ == "__main__":
    unittest.main()
