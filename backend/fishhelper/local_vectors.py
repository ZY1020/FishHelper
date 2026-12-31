"""Offline lexical vectors for matching copy requests to saved text."""
import asyncio
import math
import re
import unicodedata
from collections import Counter
from hashlib import blake2s


_TOKENS = re.compile(r"[a-z0-9]+|[^\W_a-z0-9]+")


def _features(text):
    for token in _TOKENS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if token.isascii():
            # Keep brand and model tokens such as HD08 intact.
            yield token
        else:
            for width in (1, 2, 3):
                for start in range(len(token) - width + 1):
                    yield token[start:start + width]


class LocalTextVectors:
    """Signed feature hashing. Bump the version if tokenization or weights change."""

    model = "fishhelper-lexical-ngram-v1"
    dimensions = 1536

    @classmethod
    def _vector(cls, text):
        vector = [0.0] * cls.dimensions
        for feature, count in Counter(_features(text)).items():
            # Python's built-in hash changes between processes. Stored rows must
            # use exactly the same coordinates as queries after a restart.
            digest = blake2s(feature.encode("utf-8"), digest_size=8).digest()
            index = 1 + int.from_bytes(digest[:4], "little") % (cls.dimensions - 1)
            sign = -1 if digest[4] & 1 else 1
            weight = 0.45 if len(feature) == 1 else 1.0
            vector[index] += sign * weight * (1 + math.log(count))
        magnitude = math.hypot(*vector)
        if not magnitude:
            # Reserve a separate axis for empty input, orthogonal to real text.
            vector[0] = 1.0
            return vector
        return [value / magnitude for value in vector]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(lambda: [self._vector(text) for text in texts])
