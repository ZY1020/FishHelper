import math
import unittest

from fishhelper.local_vectors import LocalTextVectors


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


class LocalTextVectorsTest(unittest.IsolatedAsyncioTestCase):
    async def test_normalization_and_batch_order(self):
        provider = LocalTextVectors()
        self.assertLessEqual(provider.dimensions, 2000)
        self.assertEqual(await provider.embed([]), [])
        inputs = ["ＣＯＡＣＨ　围巾", "coach 围巾", "hd08 吹风机", "羊毛围巾" * 200]
        rows = await provider.embed(inputs)
        self.assertEqual(rows[0], rows[1])
        self.assertEqual(await LocalTextVectors().embed(inputs[::-1]), rows[::-1])
        for row in rows:
            self.assertEqual(len(row), provider.dimensions)
            self.assertAlmostEqual(math.hypot(*row), 1.0)

    async def test_empty_and_symbol_only_input(self):
        blank, symbols, actual = await LocalTextVectors().embed(["  ", "！！！", "围巾"])
        self.assertEqual(blank, symbols)
        self.assertEqual(math.hypot(*blank), 1.0)
        self.assertEqual(cosine(blank, actual), 0.0)

    async def test_product_and_model_matches(self):
        query, same, different, unrelated = await LocalTextVectors().embed([
            "给我写一份 Demo 针织围巾的文案",
            "DEMO 条纹针织围巾，秋冬搭配",
            "冬季纯色围巾",
            "HD08 高速吹风机，冷热两档",
        ])
        self.assertGreater(cosine(query, same), cosine(query, different))
        self.assertGreater(cosine(query, different), cosine(query, unrelated))
        model, other = await LocalTextVectors().embed(["HD08", "HD09"])
        self.assertGreater(cosine(unrelated, model), cosine(unrelated, other))
