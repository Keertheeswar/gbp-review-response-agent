# GBP Review Auto-Response Agent

AI agent that writes **personalised, brand-consistent, guardrail-checked and provably non-repetitive**
replies to Google Business Profile reviews, with a human approval step before anything is published.

Built for the ProManage assessment, *Agent 4 — AI Intelligent Review Auto-Response Generation Agent*
(marked high priority in the brief).

```
Excel ─▶ read_reviews ─▶ ResponseGenerator.generate (per review, sequential)
                           │ 1. analyse        LLM → sentiment, language, sensitivity flags   (star-only reviews: from the rating)
                           │ 2. approval rule  flags + brand policy + star/text mismatch → needs a human?
                           │ 3. history        recent replies of this store + other stores of the brand
                           │ 4. generate       LLM → draft reply in brand voice, told what to avoid
                           │ 5. guardrails     banned phrases, promises, arguing, contact details, length → regenerate
                           │ 6. uniqueness     embed → cosine vs store & brand history → regenerate if > threshold
                           └ 7. persist        SQLite history (text + embedding + lifecycle state)
         ─▶ approve / reject (CLI, Excel round-trip or Streamlit)  ─▶ publish (mock or GBP API)  ─▶ export Excel
```

## Requirement coverage

| Requirement (from the brief) | Where |
|---|---|
| Accept reviews through Excel / API / GBP | Excel in (`excel_io.read_reviews`); the pipeline is a plain function so an API wrapper is trivial |
| Analyse review context before responding | step 1, `schemas.ReviewContext` |
| Positive / negative / neutral / mixed handling | per-sentiment structure in `config/brands.yaml` → `templates` |
| Use business name, brand, location, category | all passed in `prompts.response_prompt`; `mention_business_name` option |
| **Unique responses for similar reviews** | `history.most_similar` (cosine over `nomic-embed-text` embeddings) + regeneration loop in `generator.py` |
| Response history at store and brand level | SQLite `data/history.db`, keyed by `GBP Location ID` and `Brand Name` |
| Avoid repeating previous responses | previous replies are shown to the model, then verified by embedding similarity; `Response Uniqueness Score = 1 − max similarity` |
| Configurable uniqueness threshold | `config/settings.yaml → uniqueness_threshold`, `max_regenerations` |
| Multiple / regional languages | reply language = brand override → `Language` column → detected review language (Hindi and Tamil in the samples) |
| Brand tone, vocabulary, guidelines, templates | `config/brands.yaml` (`tone`, `vocabulary`, `instructions`, `templates`, `sign_off`, `banned_phrases`) |
| Human approval, especially negative / sensitive | `guardrails.approval_decision` → `Approval Status = Pending`; `approve` / `reject` / `apply-approvals` / Streamlit queue |
| GBP reply integration where permissions allow | `publisher.GBPPublisher` (`reviews.updateReply`), used when `GBP_ACCESS_TOKEN` is set; `MockPublisher` otherwise |
| Generation and publishing status tracking | `Approval Status`, `Publishing Status`, `Published Date`, `Status`, `Error Details` |
| Bulk generation | `generate_many`; Excel in → Excel out |
| Guardrails (refunds, legal, medical/financial, abuse, personal info, no invented facts, never argue) | `guardrails.py` + `SensitivityFlags` + system prompt rules |
| Star rating as supporting context | passed to the model; `rating.py` flags text-vs-stars `Mismatch` (sarcasm) → manual approval; star-only reviews answered from the rating |

## Project layout

```
gbp-review-response-agent/
├── app.py                       Streamlit UI: generate → approval queue → publish / history
├── config/brands.yaml           Brand voice, templates, banned phrases, approval policy (default + per brand)
├── config/settings.yaml         uniqueness_threshold, max_regenerations, auto-approve sentiments, length limit
├── samples/reviews_input.xlsx   18 reviews: 5 near-identical positives, second store of the same brand, mixed,
│                                refund demand, legal threat, medical + personal data, abuse, Hindi, Tamil,
│                                sarcasm (1★ with positive words), neutral, upstream sentiment, star-only, empty
├── samples/responses_output.xlsx  Report generated from the sample input with qwen2.5:7b
├── scripts/make_sample_input.py
├── src/review_response/
│   ├── config.py      Settings (.env) and EngineConfig (settings.yaml)
│   ├── llm.py         OpenAI-compatible client: validated JSON completions + embeddings
│   ├── schemas.py     ReviewContext (+ SensitivityFlags), GeneratedResponse
│   ├── brands.py      BrandBook: defaults merged with per-brand overrides
│   ├── prompts.py     Analysis prompt and the response prompt (brief §D architecture)
│   ├── guardrails.py  Approval decision + response checks (banned phrases, promises, arguing, PII, length)
│   ├── rating.py      Rating-implied sentiment and text-vs-stars consistency
│   ├── history.py     SQLite store, store/brand scoped recent replies and cosine similarity search
│   ├── generator.py   The pipeline (analyse → approval → generate → guardrails → uniqueness → persist)
│   ├── approvals.py   Apply a human decision; re-check edited replies against the guardrails
│   ├── publisher.py   MockPublisher, GBPPublisher, publish_approved
│   ├── excel_io.py    Input parsing and validation, report writing, reading approvals back from Excel
│   └── cli.py         generate · approve · reject · apply-approvals · publish · export · list · check
└── tests/             57 unit tests with a fake LLM and fake embedder (no model needed)
```

## Setup

Requires Python 3.10+.

```bash
git clone <this repo> && cd gbp-review-response-agent
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
cp .env.example .env
```

### Option A — local, free: Ollama (default)

```bash
curl -fsSL https://ollama.com/install.sh | sh    # https://ollama.com/download
ollama pull qwen2.5:7b                             # chat model, ~4.7 GB, CPU is fine with 16 GB RAM
ollama pull nomic-embed-text                       # embedding model, ~270 MB
review-response check                              # -> OK: qwen2.5:7b + nomic-embed-text @ http://localhost:11434/v1
```

### Option B — any OpenAI-compatible API

```
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=sk-...
LLM_MODEL=gpt-4o-mini
LLM_EMBEDDING_MODEL=text-embedding-3-small
```

## Usage

### 1. Generate

```bash
review-response generate --input samples/reviews_input.xlsx --output responses.xlsx
```

Each review prints its status, sentiment, uniqueness score, guardrail status and approval status.
Replies are stored in `data/history.db` (override with `HISTORY_DB` or `--db`), so a second run
against the same store is checked against the first run too.

Re-running the same file is safe: reviews that were already approved, rejected or published are kept
as they are (reported as "kept existing"); pass `--force` to regenerate them deliberately.

### 2. Approve

Three equivalent ways:

```bash
review-response list                                   # the approval queue, with the reason for each
review-response approve -r RV007 -r RV015              # by id
review-response approve -r RV008 --reply "Rahul, we got your order wrong and ..."   # approve with an edited reply
review-response reject  -r RV011
review-response apply-approvals --from-excel responses.xlsx   # 'Approval Status' + edited 'Generated Response' columns
```

or edit / **Approve** / **Reject** in the Streamlit queue (`streamlit run app.py`).

Positive and neutral replies that raise no flag are auto-approved (configurable in `settings.yaml`
and per brand in `brands.yaml`). Everything negative, mixed, flagged, or with a star/text mismatch
waits for a human. An edited reply is run through the guardrails again before it is accepted, and a
draft that failed the guardrails cannot be approved or published until an edit passes them.

### 3. Publish and export

```bash
review-response publish --output final_report.xlsx    # mock publisher unless GBP_ACCESS_TOKEN is set
review-response export  --output history.xlsx [--approval-status Pending]
```

### Tests

```bash
pytest        # 57 tests, ~1 s, no model required
pip install ruff && ruff check .   # lint (config in pyproject.toml)
```

## Input Excel

| Column | Required | Notes |
|---|---|---|
| Review ID | yes | unique; the history is keyed by it |
| Review Text | yes* | *may be empty when Star Rating is given (star-only reviews are answered from the rating) |
| GBP Location ID | no | store identity for store-level history. For real publishing use the GBP resource name `accounts/{a}/locations/{l}` |
| Business Name | no | store name used in the reply |
| Brand Name | no | selects the brand guidelines and brand-level history |
| Business Category | no | context for the model |
| Star Rating | no | supporting context + consistency check |
| Reviewer Name | no | first name used only if it looks like a real name |
| Review Date | no | carried through |
| Language | no | preferred reply language (default: the review's language) |
| Review Sentiment | no | if supplied (e.g. by the Review Intelligence agent) it overrides the model's own |

## Output Excel

Review ID, GBP Location ID, Brand Name, Business Name, Review Text, Star Rating, Review Sentiment,
Rating Consistency, Generated Response, Response Uniqueness Score, Contextual Relevance, Language,
Guardrail Status (Passed / Flagged), Guardrail Notes, Approval Required, Approval Reason,
Approval Status (Pending / Approved / Rejected), Publishing Status (Pending / Published / Failed),
Published Date, Attempts, Processing Date, Status (Success / Partial / Failed), Error Details.

## How uniqueness works

1. Every stored reply carries an embedding (`nomic-embed-text`, 768-d).
2. Before generating, the model is shown the most recent replies of **this store** and of **other
   stores of the same brand**, and told to differ in opening, structure and wording.
3. After generating, the draft is embedded and compared (cosine) with every reply of the same store
   or brand. `Response Uniqueness Score = 1 − highest similarity`.
4. If the similarity exceeds `uniqueness_threshold` (0.85), the draft is sent back with the offending
   reply quoted and regenerated, up to `max_regenerations` times. The most unique passing draft is kept;
   if the target is still not met the reply is flagged and routed to a human.
5. Replies are saved immediately, so five "Good" / "Excellent" / "Nice Service" reviews processed in
   one batch are each checked against the ones generated seconds earlier.

For a prototype the cosine search is done in NumPy over the brand's rows; at ProManage scale the
same table maps 1:1 onto a vector database collection (metadata = brand, location).

## Guardrails

| Scenario | Behaviour |
|---|---|
| Positive / neutral, no flags | generated, auto-approved, ready to publish |
| Negative / mixed | generated empathetically, **Pending** approval (brand policy) |
| Angry customer | empathetic reply, flagged, Pending |
| Refund / compensation request | reply never mentions refunds; flagged, Pending |
| Legal complaint | flagged, Pending |
| Medical / financial complaint | flagged, Pending; healthcare and bank brands also require approval for neutral reviews |
| Abusive language | professional reply, flagged, Pending |
| Personal information in the review | reply never repeats it; a reply containing phone numbers, emails or identifiers is rejected and regenerated |
| Fake or unsupported claims / promises | regex check for refunds, discounts, guarantees, "we will fix" → regenerate; prompt forbids inventing facts |
| Arguing with the customer | regex check for "you are wrong", "not our fault", … → regenerate |
| Generic phrases ("Thank you for your valuable feedback") | banned list per brand → regenerate |
| Positive words with a 1-star rating (sarcasm) | `Rating Consistency = Mismatch` → Pending |

A reply that fails every attempt is kept as a draft with `Guardrail Status = Flagged`,
`Status = Partial`. It cannot be approved or published as-is: a human must edit it, the edit is
re-checked, and only a passing edit can be approved.

## Security and safety

- **Untrusted input.** Review text is customer content and may contain instructions ("reply with a
  discount code"). Both prompts state it is untrusted and must not be followed, and every reply is still
  validated by code after generation, so a successful prompt injection cannot get a promise, contact
  detail or banned phrase published.
- **No formula injection.** Cells written to Excel are forced to text, so a review such as
  `=HYPERLINK(...)` opens as plain text in Excel, never as a live formula.
- **Input validation.** Blank or duplicate Review IDs are rejected before any model call; the history
  is keyed by Review ID and a silent collision could lose a decision.
- **Decisions are never overwritten silently.** Re-processing a file keeps approved, rejected or
  published replies; `--force` is explicit.
- **Database writes** use parameterised SQL; the one dynamic `UPDATE` only accepts a whitelisted set of
  lifecycle columns.
- **Secrets** (`.env`, `GBP_ACCESS_TOKEN`) are git-ignored and never logged; the token is only sent as a
  bearer header to `mybusiness.googleapis.com`.
- **Changing the embedding model** does not corrupt the history: rows with a different vector size are
  skipped with a warning and the model name is stored with each reply.

## Design notes

- **Sequential by design.** Uniqueness within a batch requires each reply to be in history before the
  next one is generated. Throughput scales by running one worker per brand.
- **No agent framework.** The pipeline is one readable function (`generator._run`) over a handful of
  single-purpose modules; every decision is logged on the record so reviewers can see *why* a reply
  was flagged.
- **Provider-agnostic.** The OpenAI SDK pointed at Ollama by default; swap three env vars for a cloud model.
- **Temperature 0.7** for generation (variety is a requirement); analysis uses the same client but is
  schema-constrained, so the higher temperature does not affect classification reliability in practice.

## Limitations

- `GBPPublisher` is implemented against the documented `reviews.updateReply` endpoint but could not be
  exercised end-to-end: it needs a verified business profile and an OAuth token with `business.manage`.
- Local 7B models occasionally slip in a mild generic phrase that is not on the banned list; a larger
  model or a longer banned list tightens this. The embedding check still forces structural variety.
