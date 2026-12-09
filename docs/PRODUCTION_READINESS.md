# Production readiness checklist

Status of every non-functional aspect, where it lives in the code, and what is deliberately deferred.
"Done" means implemented and covered by a test or a committed measurement; "Gap" means not in this
prototype, with the intended production answer.

## Security

| Aspect | Status | Where |
|---|---|---|
| Prompt injection through review text | Done | System prompt marks the review as untrusted data; `guardrails.injection_signals` (deterministic) forces human approval; guardrails block codes, offers and phone numbers in every draft; `RV019` in the sample set and golden file; evaluation counts "forbidden content published" separately |
| Output guardrails (promises, PII, arguing, generic phrases, wrong language, third-party names, length) | Done | `guardrails.check_response`, 50-case matrix + 14 unit tests; human edits re-checked with the same rules (`approvals.py`) |
| Excel formula injection | Done | Every cell written as text (`excel_io.py`); `test_excel_and_publish.py` |
| Input validation | Done | Required columns, blank or duplicate ids, exact duplicate headers, literal "NA" cells kept as text; one bad row never aborts the batch |
| SQL injection | Done | All queries parameterised; column names come from a fixed list, never from input (`history.py`) |
| Secrets | Done | `.env` git-ignored; API key and GBP token only from the environment; git history scanned for key-like strings (clean, 2026-12-09) |
| Dependency vulnerabilities | Done | `pip-audit -r requirements.txt` clean on 2026-12-09; runs in CI on every push; `requirements.lock` records the tested versions |
| Personal data in logs | Done | Logs carry review ids, statuses and scores, never review text or replies |
| Transport | Done | GBP calls over HTTPS with `httpx` and a timeout; Ollama is local by default |
| Streamlit app exposure | Gap | The app has no login: it is a local operator tool. In production put it behind the company's SSO or reverse proxy, and set `server.maxUploadSize` |
| Data retention (reviewer names, review text in `history.db`) | Gap | No purge command yet. Production: retention policy per brand and a scheduled purge; India's DPDP Act applies to reviewer names |

## Idempotency

| Operation | Behaviour | Test |
|---|---|---|
| `generate` twice on the same file | One row per review (upsert by review id); rows a human approved, rejected or that were published are kept unless `--force` | `test_idempotency.py`, `test_review_fixes.py` |
| `approve` twice | Second call is a no-op with the same end state | `test_idempotency.py` |
| `publish` twice | Only `Approved` + `Pending` rows are sent; a published row is never re-sent | `test_idempotency.py` |
| Failed publish | Stays `Failed` with the reason; re-approving resets it to `Pending` for one more attempt | `test_review_round2.py` |
| GBP API | `reviews.updateReply` is a PUT: repeating it with the same body is idempotent on Google's side | `publisher.py` |

## Caching

| Aspect | Status | Where |
|---|---|---|
| Analysis calls and embeddings | Done, exact-match | `cache.py` (SQLite at `data/cache.db`, off with `LLM_CACHE_DB=off`); key = model, temperature, JSON mode, token cap, schema, full prompt |
| Shared cache across workers | Done, optional | `REDIS_URL` switches to Redis (7-day TTL); the `redis` package is only imported when configured |
| Reply generation | Never cached, by design | `LLMClient(..., uncached=(GeneratedResponse,))`: every draft must be fresh for the uniqueness requirement; `test_cache.py` |
| Semantic cache | Rejected, measured | With `nomic-embed-text`: "Staff were helpful" vs "Staff were not helpful" = 0.90 cosine, "Clean rooms" vs "Dirty rooms" = 0.82, while "Good" vs "Good!" = 0.85. A threshold that merges the harmless pair also serves a negation its opposite's cached sentiment. Exact match only |
| Stale entries after a schema change | Done | A cached value that no longer validates is ignored and refreshed |

## Retrieval and reranking

Two stages, both model-free beyond the embeddings already stored:

1. **Recall** (`retrieval.py`): BM25 over tokens and kNN over embeddings, fused by reciprocal rank fusion,
   return the previous replies most at risk of being repeated for *this* review. They are shown to the model
   before drafting, with the openers and vocabulary already used.
2. **Precision / rerank** (`history.most_similar`): every draft is scored against the whole store and brand
   history with the blended measure 0.5·cosine + 0.5·trigram containment (sign-off and store name removed).
   This is the reranker: it decides, not the recall stage.

A cross-encoder reranker is not used. History per brand is thousands of replies at most, the blended score
already separates templated from distinct replies (calibrated in `docs/ENGINEERING_LOG.md`, entry 8), and a
cross-encoder would add a second model to the CPU budget. It becomes worth adding when a brand's history
grows past what the full scan handles in a few hundred milliseconds, or when the uniqueness miss rate on
the golden group rises.

## Resilience

| Aspect | Status | Where |
|---|---|---|
| Model errors | Retries with exponential backoff; non-retryable errors fail fast | `llm.py`, `test_llm.py` |
| Malformed JSON | Corrective retry with the validation error and the expected shape; typographic quotes repaired; per-completion token cap | `llm.py` |
| Timeouts | Per-request timeout (`LLM_TIMEOUT_SECONDS`), GBP calls with `httpx` timeout | `config.py`, `publisher.py` |
| Partial failure | Per-review isolation: `Failed` row with the reason, batch continues | `generator.py` |
| Schema drift of the local database | Missing columns added at startup | `history.py`, `test_review_round2.py` |
| Health check | `review-response check` round-trips the chat and embedding models | `cli.py` |
| Concurrency | Sequential per brand by design (each reply becomes history for the next); scale out with one worker per brand sharing the Redis cache | README design notes |

## Observability

| Aspect | Status |
|---|---|
| Per-record decision trail | `Approval Reason`, `Guardrail Notes`, `Response Uniqueness Score`, `Attempts`, `Error Details` on every row |
| Logs | Structured messages with review id, attempt, scores; no content |
| Quality | `eval/REPORT.md` (golden set + independent guardrail re-check), `eval/dashboard.html` (tests, lint, eval) |
| Gap | No metrics endpoint or tracing. Production: OpenTelemetry spans per pipeline step and counters for guardrail rejections, regenerations and publish failures |

## Reproducibility and delivery

| Aspect | Status |
|---|---|
| Tests | 164 tests, fake model, under three seconds; `.github/workflows/ci.yml` runs lint, tests and `pip-audit` on every push |
| Versions | `requirements.lock` lists the versions the committed runs used; model tags pinned in `.env.example` |
| Golden sets | `eval/golden.yaml`; results of the committed run in `eval/REPORT.md` |
| Defect history | `docs/ENGINEERING_LOG.md`, every entry with its commit |
