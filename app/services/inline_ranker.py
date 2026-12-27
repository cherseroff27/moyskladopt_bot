"""Fast, in-memory product name ranking for Telegram inline queries.

The normalization and BM25 / character TF-IDF formulas are adapted from
https://github.com/cherseroff27/fuzzy-search-research/blob/main/fuzzy_search_research/search.py
Only the retrieval core is used; research snapshots and expert labels are not.
"""
from collections import Counter, defaultdict
import math
import re
import unicodedata


def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    value = re.sub(r"(?<=\d),(?=\d)", ".", value)
    value = re.sub(r"(?<=\d)\s*[xх×*]\s*(?=\d)", " x ", value)
    return " ".join(re.findall(r"\d+(?:\.\d+)*|[^\W\d_]+|%", value))


def _ngrams(text: str) -> Counter[str]:
    return Counter(text[i:i + n] for n in range(3, 6) for i in range(len(text) - n + 1))


class ProductRanker:
    """Index the current stock catalogue once; rank only names and articles."""

    def __init__(self, products):
        rows = sorted((product_id, normalize_name(name), normalize_name(article or ""))
                      for product_id, name, article in products)
        if len({row[0] for row in rows}) != len(rows):
            raise ValueError("Повторный ID товара")
        self.rows = {pid: (name, article) for pid, name, article in rows}
        self.bm25 = defaultdict(list)
        self.tfidf = defaultdict(list)
        self.char_idf = {}
        if not rows:
            return
        # The experimental ranker uses normalized names. The bot adds the article
        # to the document so an exact article search remains useful to customers.
        documents = [(pid, " ".join(filter(None, (name, article)))) for pid, name, article in rows]
        tokens = [Counter(text.split()) for _, text in documents]
        n = len(documents)
        lengths = [sum(t.values()) for t in tokens]
        avg = sum(lengths) / n or 1
        df = Counter(term for terms in tokens for term in terms)
        for (pid, _), terms, length in zip(documents, tokens, lengths):
            norm = 1.2 * (0.25 + 0.75 * length / avg)
            for term, count in terms.items():
                idf = math.log1p((n - df[term] + 0.5) / (df[term] + 0.5))
                self.bm25[term].append((pid, idf * count * 2.2 / (count + norm)))
        features = [_ngrams(text) for _, text in documents]
        char_df = Counter(term for terms in features for term in terms)
        self.char_idf = {term: math.log((n + 1) / (freq + 1)) + 1 for term, freq in char_df.items()}
        for (pid, _), terms in zip(documents, features):
            weights = {term: count * self.char_idf[term] for term, count in terms.items()}
            norm = math.sqrt(sum(w * w for w in weights.values())) or 1
            for term, weight in weights.items():
                self.tfidf[term].append((pid, weight / norm))

    def search(self, raw_query: str, limit: int = 15, offset: int = 0) -> tuple[list[str], bool]:
        if not 1 <= limit <= 50 or not 0 <= offset <= 500:
            raise ValueError("Некорректная страница поиска")
        query = normalize_name(raw_query)
        if len(query) < 2:
            return [], False
        lexical = defaultdict(float)
        for token in sorted(set(query.split())):
            for pid, weight in self.bm25.get(token, ()):
                lexical[pid] += weight
        chars = defaultdict(float)
        weights = {term: count * self.char_idf[term]
                   for term, count in _ngrams(query).items() if term in self.char_idf}
        norm = math.sqrt(sum(w * w for w in weights.values())) or 1
        for term, weight in weights.items():
            for pid, doc_weight in self.tfidf[term]:
                chars[pid] += weight / norm * doc_weight
        # Exact token matches first, then tolerant character retrieval. A small
        # cosine floor keeps unrelated products out of typo suggestions.
        candidates = {pid for pid, score in chars.items() if score >= 0.16} | set(lexical)
        ranked = sorted(candidates, key=lambda pid: (
            -int(query == self.rows[pid][1]),
            -int(query == self.rows[pid][0]),
            -int(self.rows[pid][0].startswith(query)),
            -int(query in self.rows[pid][0]),
            -int(query in self.rows[pid][1]),
            -int(pid in lexical), -lexical[pid], -chars[pid], pid,
        ))
        return ranked[offset:offset + limit], len(ranked) > offset + limit
