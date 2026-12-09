"""Hybrid retrieval of the previous replies most at risk of being repeated: embedding kNN + BM25, fused by RRF.

Recency alone misses the real risk: the reply that said the same thing three weeks ago. Showing the model the
nearest previous replies by meaning (cosine over embeddings) and by wording (BM25 over tokens) lets it steer
away from both before the post-generation uniqueness check runs.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

import numpy as np

_TOKEN = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class Candidate:
    review_id: str
    text: str
    embedding: np.ndarray | None  # None when embedded with a different model (or not at all)


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def trigram_containment(a: str, b: str, n: int = 3) -> float:
    """Share of word n-grams of the shorter text that also occur in the other: phrase reuse, 0..1."""
    words_a, words_b = tokenize(a), tokenize(b)
    if words_a == words_b:
        return 1.0
    n = min(n, len(words_a))  # a two-word new reply is compared by its bigram; a two-word *old* reply must not taint every later one
    if n == 0 or len(words_b) < n:
        return 0.0
    grams_a, grams_b = _ngrams(words_a, n), _ngrams(words_b, n)
    return len(grams_a & grams_b) / min(len(grams_a), len(grams_b))


def _ngrams(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def bm25_scores(query: str, documents: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
    """Okapi BM25 score of each document for the query (plain implementation, no dependency)."""
    docs = [tokenize(d) for d in documents]
    if not docs:
        return []
    avg_len = sum(len(d) for d in docs) / len(docs) or 1.0
    doc_freq = Counter(term for d in docs for term in set(d))
    scores = []
    for doc in docs:
        counts = Counter(doc)
        score = 0.0
        for term in set(tokenize(query)):
            if term not in counts:
                continue
            idf = math.log(1 + (len(docs) - doc_freq[term] + 0.5) / (doc_freq[term] + 0.5))
            tf = counts[term]
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(doc) / avg_len))
        scores.append(score)
    return scores


def embedding_scores(query: np.ndarray, candidates: list[Candidate]) -> list[float]:
    """Cosine similarity of the query embedding to each candidate (0 when the candidate has no comparable vector)."""
    norm = float(np.linalg.norm(query))
    out = []
    for c in candidates:
        if c.embedding is None or c.embedding.shape != query.shape or not norm:
            out.append(0.0)
            continue
        denominator = norm * float(np.linalg.norm(c.embedding))
        out.append(float(query @ c.embedding / denominator) if denominator else 0.0)
    return out


def reciprocal_rank_fusion(*rankings: list[float], k: int = 60) -> list[float]:
    """Fuse several score lists (same length) into one: sum over lists of 1 / (k + rank). Zero scores do not vote."""
    fused = [0.0] * (len(rankings[0]) if rankings else 0)
    for scores in rankings:
        order = sorted((i for i, s in enumerate(scores) if s > 0), key=lambda i: -scores[i])
        for rank, index in enumerate(order, start=1):
            fused[index] += 1.0 / (k + rank)
    return fused


def most_at_risk(query_text: str, query_embedding: np.ndarray | None, candidates: list[Candidate], k: int) -> list[Candidate]:
    """Top-k previous replies closest to the query by meaning and by wording (hybrid kNN + BM25, RRF-fused)."""
    if not candidates or k <= 0:
        return []
    lexical = bm25_scores(query_text, [c.text for c in candidates])
    semantic = embedding_scores(query_embedding, candidates) if query_embedding is not None else [0.0] * len(candidates)
    fused = reciprocal_rank_fusion(semantic, lexical)
    ranked = sorted(range(len(candidates)), key=lambda i: (-fused[i], candidates[i].review_id))
    return [candidates[i] for i in ranked[:k] if fused[i] > 0]
