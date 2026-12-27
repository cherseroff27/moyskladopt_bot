"""Live-search ranking remains usable on noisy catalogue names."""
import unittest

from app.services.inline_ranker import ProductRanker, normalize_name


class InlineRankerTests(unittest.TestCase):
    def setUp(self):
        self.index = ProductRanker([
            ("a", "Сыр Моцарелла 1кг", "S-100"),
            ("b", "Сыр плавленый", "S-200"),
            ("c", "Пакет бумажный", "PK-40"),
            ("d", "Сыр Моцарелла 200г", "S-101"),
        ])

    def test_research_normalization_of_yo_decimal_and_dimensions(self):
        self.assertEqual(normalize_name("Ёмкость 0,5л 20×30"), "емкость 0.5 л 20 x 30")

    def test_exact_article_and_words_find_intended_product(self):
        self.assertEqual(self.index.search("S-100")[0][0], "a")
        self.assertEqual(self.index.search("моцарелла 1кг")[0][0], "a")

    def test_typo_still_finds_mozzarella(self):
        result, _ = self.index.search("моцарела", limit=4)
        self.assertIn("a", result[:3])
        self.assertIn("d", result[:3])

    def test_page_order_is_repeatable_and_empty_query_is_bounded(self):
        first, next_page = self.index.search("сыр", limit=1)
        second, _ = self.index.search("сыр", limit=1, offset=1)
        self.assertTrue(next_page)
        self.assertNotEqual(first, second)
        self.assertEqual((first, second), (self.index.search("сыр", 1)[0],
                                          self.index.search("сыр", 1, 1)[0]))
        self.assertEqual(self.index.search(""), ([], False))

    def test_empty_catalogue_does_not_raise_on_a_normal_query(self):
        self.assertEqual(ProductRanker([]).search("сыр"), ([], False))
