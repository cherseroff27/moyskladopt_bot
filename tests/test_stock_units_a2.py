"""Единицы измерения: извлечение метаданных и fallback, без HTTP-запросов."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import stock_units_service as u

A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
D = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
E = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


def meta(x):
    return {"meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/uom/{x}"}}


class StockUnitPureTests(unittest.TestCase):
    def test_uuid_from_metadata(self):
        self.assertEqual(u._meta_uuid(meta(A)), A)
        self.assertEqual(u._meta_uuid({"id": B}), B)
        self.assertIsNone(u._meta_uuid({"meta": {"href": "javascript:bad"}}))

    def test_labels_not_inferred(self):
        self.assertIsNone(u._clean_label("   "))
        self.assertIsNone(u._clean_label("x" * 61))
        self.assertEqual(u._clean_label(" упаковка "), "упаковка")
        self.assertEqual(u.format_stock_unit(None), "ед. учёта")
        self.assertEqual(u.format_stock_unit("кг"), "кг")

    def test_no_uom_is_not_assumed(self):
        self.assertIsNone(u._unit_reference({"name": "Стаканы 300 шт"}))
        self.assertEqual(u._unit_reference({"uom": meta(A)}), A)


class StockUnitAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_parent_variant_and_bundle_inheritance(self):
        fake_pages = [
            [{"id": A, "name": "шт"}, {"id": B, "name": "кг"}],
            [{"id": C, "uom": meta(A)}],
            [{"id": D, "uom": meta(B)}],
            [{"id": E, "product": {"meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/product/{C}"}}}],
        ]
        with patch.object(u, "fetch_pages", new_callable=AsyncMock, side_effect=fake_pages):
            scan = await u.fetch_unit_labels()
        self.assertEqual(scan.labels[C], "шт")
        self.assertEqual(scan.labels[D], "кг")
        self.assertEqual(scan.labels[E], "шт")
        self.assertEqual(scan.scanned, 3)

    async def test_missing_table_uses_generic_without_error(self):
        session = SimpleNamespace(scalar=AsyncMock(return_value=None), scalars=AsyncMock())
        labels = await u.get_unit_labels(session, [C])
        self.assertEqual(labels, {})
        session.scalars.assert_not_awaited()

    async def test_missing_units_report_fails_closed(self):
        with patch.object(u, "fetch_pages", new_callable=AsyncMock, return_value=[]):
            with self.assertRaisesRegex(ValueError, "единиц"):
                await u.fetch_unit_labels()


if __name__ == "__main__":
    unittest.main()
