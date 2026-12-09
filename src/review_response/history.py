"""Response history: SQLite storage plus embedding-based similarity search at store and brand level."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import numpy as np

from .retrieval import Candidate, most_at_risk, trigram_containment

log = logging.getLogger(__name__)


@dataclass
class ResponseRecord:
    """One generated response and its full lifecycle state (one row in the history table)."""

    review_id: str
    location_id: str = ""
    brand_name: str = ""
    business_name: str = ""
    business_category: str = ""
    review_text: str = ""
    star_rating: float | None = None
    reviewer_name: str = ""
    review_date: str = ""
    sentiment: str = ""
    rating_check: str = ""  # Consistent | Mismatch | N/A (text sentiment vs star rating)
    language: str = ""
    response: str = ""
    uniqueness_score: float | None = None
    contextual_relevance: float | None = None
    guardrail_status: str = "Flagged"  # Passed | Flagged
    guardrail_notes: str = ""
    approval_required: bool = True
    approval_reason: str = ""
    approval_status: str = "Pending"  # Pending | Approved | Rejected
    publishing_status: str = "Pending"  # Pending | Published | Failed
    published_at: str = ""
    error: str = ""
    status: str = "Failed"  # Success | Failed
    processed_at: str = ""
    attempts: int = 0
    embedding_model: str = ""
    embedding: list[float] = field(default_factory=list)
    reused: bool = False  # not persisted: True when generate() returned an existing decided record instead of regenerating


@dataclass(frozen=True)
class SimilarityMatch:
    review_id: str
    response: str
    similarity: float  # combined: (1 - lexical_weight) * cosine + lexical_weight * phrase overlap
    scope: str  # "store" or "brand"
    cosine: float = 0.0
    lexical: float = 0.0


_TRANSIENT = {"embedding", "reused"}
_COLUMNS = [f.name for f in fields(ResponseRecord) if f.name not in _TRANSIENT]
_UPDATABLE = {"approval_status", "publishing_status", "published_at", "error", "response", "guardrail_status", "guardrail_notes", "status"}
_SQL_TYPES = {
    "star_rating": "REAL", "uniqueness_score": "REAL", "contextual_relevance": "REAL",
    "approval_required": "INTEGER", "attempts": "INTEGER",
}


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b / denominator) if denominator else 0.0


class ResponseHistory:
    """Persistent store of every generated response; the memory behind the uniqueness engine."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._warned_embeddings = False
        self._db.row_factory = sqlite3.Row
        columns = ", ".join(f"{c} {_SQL_TYPES.get(c, 'TEXT')}" for c in _COLUMNS if c != "review_id")
        self._db.execute(f"CREATE TABLE IF NOT EXISTS responses (review_id TEXT PRIMARY KEY, {columns}, embedding BLOB)")
        existing = {row["name"] for row in self._db.execute("PRAGMA table_info(responses)")}
        for column in [c for c in _COLUMNS if c not in existing]:  # a history.db from an older version: add what is missing
            self._db.execute(f"ALTER TABLE responses ADD COLUMN {column} {_SQL_TYPES.get(column, 'TEXT')}")
        self._db.execute("CREATE INDEX IF NOT EXISTS idx_brand ON responses (brand_name)")
        self._db.commit()

    # -- writes ---------------------------------------------------------------------------------

    def save(self, record: ResponseRecord) -> None:
        values = asdict(record)
        blob = np.asarray(record.embedding, dtype=np.float32).tobytes() if record.embedding else None
        placeholders = ", ".join("?" for _ in _COLUMNS)
        self._db.execute(
            f"INSERT OR REPLACE INTO responses ({', '.join(_COLUMNS)}, embedding) VALUES ({placeholders}, ?)",
            [_to_sql(values[c]) for c in _COLUMNS] + [blob],
        )
        self._db.commit()

    def update(self, review_id: str, **changes: str) -> bool:
        """Update lifecycle fields of one record. Returns False when the review is unknown."""
        unknown = set(changes) - _UPDATABLE
        if unknown:
            raise ValueError(f"cannot update field(s): {', '.join(sorted(unknown))}")
        assignments = ", ".join(f"{k} = ?" for k in changes)  # keys are whitelisted above, values are bound parameters
        cursor = self._db.execute(f"UPDATE responses SET {assignments} WHERE review_id = ?", [*changes.values(), review_id])
        self._db.commit()
        return cursor.rowcount > 0

    def save_edited_response(self, review_id: str, response: str, passed_guardrails: bool, notes: str) -> bool:
        """Store a human-edited reply and its fresh guardrail verdict (an edited reply is a new draft)."""
        return self.update(
            review_id, response=response.strip(),
            guardrail_status="Passed" if passed_guardrails else "Flagged",
            guardrail_notes=notes, status="Success" if passed_guardrails else "Partial",
        )

    # -- reads ----------------------------------------------------------------------------------

    def get(self, review_id: str) -> ResponseRecord | None:
        row = self._db.execute("SELECT * FROM responses WHERE review_id = ?", [review_id]).fetchone()
        return _to_record(row) if row else None

    def list(self, approval_status: str | None = None, publishing_status: str | None = None) -> list[ResponseRecord]:
        clauses, params = [], []
        if approval_status:
            clauses.append("approval_status = ?"), params.append(approval_status)
        if publishing_status:
            clauses.append("publishing_status = ?"), params.append(publishing_status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._db.execute(f"SELECT * FROM responses {where} ORDER BY processed_at, review_id", params).fetchall()
        return [_to_record(r) for r in rows]

    def count(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM responses").fetchone()[0])

    def recent_responses(self, brand_name: str, location_id: str, limit: int, exclude_review_id: str = "") -> tuple[list[str], list[str]]:
        """Most recent response texts for (this store, other stores of the same brand).

        A blank location id means "unknown store": no store scope, only the brand scope. The review's own
        earlier reply (a re-run) is excluded: it is being replaced, not avoided.
        """
        store = self._db.execute(
            "SELECT response FROM responses WHERE location_id = ? AND location_id <> '' AND response <> '' "
            "AND review_id <> ? ORDER BY processed_at DESC LIMIT ?",
            [location_id, exclude_review_id, limit],
        ).fetchall()
        brand = self._db.execute(
            "SELECT response FROM responses WHERE lower(brand_name) = lower(?) AND brand_name <> '' "
            "AND (location_id <> ? OR location_id = '') AND response <> '' AND review_id <> ? ORDER BY processed_at DESC LIMIT ?",
            [brand_name, location_id, exclude_review_id, limit],
        ).fetchall()
        return [r["response"] for r in store], [r["response"] for r in brand]

    def most_similar(
        self, embedding: list[float], text: str, brand_name: str, location_id: str, exclude_review_id: str = "",
        lexical_weight: float = 0.5, ignore_phrases: tuple[str, ...] = (),
    ) -> SimilarityMatch | None:
        """The closest previous response within the same store or brand.

        Similarity combines meaning and wording: ``(1 - w) * cosine(embeddings) + w * trigram containment``.
        Embeddings alone cannot separate two different replies that share an intent ("glad you enjoyed it,
        come back soon" scores 0.85+ against any other polite thank-you); phrase overlap is what a reader
        experiences as repetition, and the embedding part still catches paraphrased templates.
        ``ignore_phrases`` (sign-off, store name) are removed before the wording comparison because the brand
        mandates them. Rows embedded with a different model (different vector length) count with their
        wording only and are reported, so changing ``LLM_EMBEDDING_MODEL`` degrades gracefully.
        """
        query = np.asarray(embedding, dtype=np.float32)
        own_text = _strip_phrases(text, ignore_phrases)
        matches, skipped = [], 0
        for row in self._scope_rows(brand_name, location_id, exclude_review_id):
            if not row["response"]:
                continue  # a failed row has no reply to be similar to
            stored = np.frombuffer(row["embedding"], dtype=np.float32) if row["embedding"] else None
            if stored is None or stored.shape != query.shape:
                skipped += 1
                cosine = 0.0
            else:
                cosine = cosine_similarity(query, stored)
            lexical = trigram_containment(own_text, _strip_phrases(row["response"], ignore_phrases))
            scope = "store" if location_id and row["location_id"] == location_id else "brand"
            combined = round((1 - lexical_weight) * cosine + lexical_weight * lexical, 4)
            matches.append(SimilarityMatch(row["review_id"], row["response"], combined, scope, round(cosine, 4), round(lexical, 4)))
        if skipped and not self._warned_embeddings:
            self._warned_embeddings = True  # once per run is enough
            log.warning("%s stored replies have no comparable embedding (different model); compared by wording only", skipped)
        if not matches:
            return None
        # highest similarity wins; on a tie prefer the same store, then the first review id (rows are ordered)
        return max(matches, key=lambda m: (m.similarity, m.scope == "store"))

    def at_risk_responses(self, review_text: str, review_embedding: list[float], brand_name: str, location_id: str, k: int, exclude_review_id: str = "") -> list[str]:
        """Previous replies of the brand most likely to be repeated for this review: hybrid kNN (review embedding
        vs stored reply embeddings) + BM25 (review wording vs stored review + reply wording), fused by RRF."""
        query = np.asarray(review_embedding, dtype=np.float32) if review_embedding else None
        candidates, responses = [], {}
        for row in self._scope_rows(brand_name, location_id, exclude_review_id):
            stored = np.frombuffer(row["embedding"], dtype=np.float32) if row["embedding"] else None
            comparable = stored if (stored is not None and query is not None and stored.shape == query.shape) else None
            candidates.append(Candidate(row["review_id"], f"{row['review_text']} {row['response']}", comparable))
            responses[row["review_id"]] = row["response"]
        return [responses[c.review_id] for c in most_at_risk(review_text, query, candidates, k)]

    def _scope_rows(self, brand_name: str, location_id: str, exclude_review_id: str) -> list[sqlite3.Row]:
        """Stored replies of this store or any store of the brand (ordered by review id for determinism)."""
        return self._db.execute(
            "SELECT review_id, review_text, response, location_id, embedding FROM responses WHERE response <> '' "
            "AND review_id <> ? AND ((location_id = ? AND location_id <> '') OR (lower(brand_name) = lower(?) AND brand_name <> '')) "
            "ORDER BY review_id",
            [exclude_review_id, location_id, brand_name],
        ).fetchall()


def _strip_phrases(text: str, phrases: tuple[str, ...]) -> str:
    lowered = text.lower()
    for phrase in phrases:
        if phrase.strip():
            lowered = lowered.replace(phrase.strip().lower(), " ")
    return lowered


def _to_sql(value: object) -> object:
    return int(value) if isinstance(value, bool) else value


def _to_record(row: sqlite3.Row) -> ResponseRecord:
    data = {c: row[c] for c in _COLUMNS}
    data["approval_required"] = bool(data["approval_required"])
    data["attempts"] = int(data["attempts"] or 0)
    blob = row["embedding"]
    data["embedding"] = np.frombuffer(blob, dtype=np.float32).tolist() if blob else []
    return ResponseRecord(**data)
