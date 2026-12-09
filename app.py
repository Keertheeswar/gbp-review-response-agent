"""Streamlit UI: generate replies from Excel, work the approval queue, publish, browse history."""

from __future__ import annotations

import io

import streamlit as st

from review_response.approvals import apply_decision
from review_response.brands import load_brands
from review_response.cache import open_cache
from review_response.config import DEFAULT_BRANDS_PATH, DEFAULT_SETTINGS_PATH, EngineConfig, Settings
from review_response.excel_io import Decision, read_reviews, results_frame, write_results
from review_response.generator import ResponseGenerator
from review_response.history import ResponseHistory
from review_response.llm import LLMClient
from review_response.publisher import GBPPublisher, MockPublisher, publish_approved
from review_response.schemas import GeneratedResponse

st.set_page_config(page_title="Review Auto-Response Agent", page_icon="💬", layout="wide")

settings = Settings.from_env()
config = EngineConfig.load(DEFAULT_SETTINGS_PATH)
brands = load_brands(DEFAULT_BRANDS_PATH)


@st.cache_resource
def get_history() -> ResponseHistory:
    return ResponseHistory(settings.db_path)


@st.cache_resource
def get_generator() -> ResponseGenerator:
    llm = LLMClient(settings, cache=open_cache(settings.cache_path, settings.redis_url), uncached=(GeneratedResponse,))
    return ResponseGenerator(llm, llm, get_history(), brands, config)


history = get_history()
st.title("AI Intelligent Review Auto-Response Agent")
st.caption(
    f"Model `{settings.model}` · embeddings `{settings.embedding_model}` · uniqueness threshold {config.uniqueness_threshold} · "
    f"history: {history.count()} replies · publisher: {'Google Business Profile' if settings.gbp_access_token else 'mock'}"
)

generate_tab, queue_tab, history_tab = st.tabs(["1 · Generate", "2 · Approval queue", "3 · History & publishing"])

with generate_tab:
    uploaded = st.file_uploader("Input Excel (Review ID, GBP Location ID, Business Name, Brand Name, Business Category, Review Text, Star Rating, ...)", type=["xlsx"])
    if uploaded and st.button("Generate replies", type="primary"):
        try:
            reviews = read_reviews(uploaded)
        except ValueError as exc:
            st.error(str(exc))
            st.stop()
        bar = st.progress(0.0, text=f"0 / {len(reviews)}")
        records = get_generator().generate_many(
            reviews, on_progress=lambda done, total, r: bar.progress(done / total, text=f"{done} / {total} · {r.review_id}: {r.status}, approval {r.approval_status}")
        )
        st.session_state["last_run"] = records
    if "last_run" in st.session_state:
        records = st.session_state["last_run"]
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Generated", sum(r.status != "Failed" for r in records))
        c2.metric("Auto-approved", sum(r.approval_status == "Approved" for r in records))
        c3.metric("Needs approval", sum(r.approval_status == "Pending" and r.status != "Failed" for r in records))
        c4.metric("Failed", sum(r.status == "Failed" for r in records))
        buffer = io.BytesIO()
        write_results(records, buffer)
        st.download_button("Download report (.xlsx)", buffer.getvalue(), "review_responses.xlsx")
        st.dataframe(results_frame(records), width="stretch", hide_index=True)

with queue_tab:
    pending = [r for r in history.list(approval_status="Pending") if r.response]
    st.subheader(f"{len(pending)} repl{'y' if len(pending) == 1 else 'ies'} waiting for approval")
    for r in pending:
        with st.container(border=True):
            left, right = st.columns([3, 1])
            left.markdown(f"**{r.business_name or r.brand_name}** · {r.sentiment} · {r.star_rating or '-'}★ · guardrail **{r.guardrail_status}**")
            left.markdown(f"> {r.review_text or '_(star rating only)_'}")
            edited = left.text_area(
                f"Reply ({r.language}, uniqueness {r.uniqueness_score if r.uniqueness_score is not None else '-'}) — edit if needed",
                r.response, key=f"t-{r.review_id}-{hash(r.response)}", height=110,
            )
            if r.approval_reason:
                left.caption(f"Why it needs review: {r.approval_reason}")
            if r.status != "Success":
                left.warning(f"This draft failed the guardrails ({r.guardrail_notes}). Edit it before approving.")
            if right.button("Approve", key=f"a-{r.review_id}", type="primary", width="stretch"):
                result = apply_decision(history, Decision(r.review_id, "Approved", edited), brands, config)
                if result.applied:
                    st.rerun()
                st.error(result.message)
            if right.button("Reject", key=f"r-{r.review_id}", width="stretch"):
                apply_decision(history, Decision(r.review_id, "Rejected", ""), brands, config)
                st.rerun()

with history_tab:
    approved_pending = history.list(approval_status="Approved", publishing_status="Pending")
    if st.button(f"Publish {len(approved_pending)} approved repl{'y' if len(approved_pending) == 1 else 'ies'}", disabled=not approved_pending, type="primary"):
        publisher = GBPPublisher(settings.gbp_access_token) if settings.gbp_access_token else MockPublisher()
        touched = publish_approved(history, publisher)
        st.success(f"Published {sum(r.publishing_status == 'Published' for r in touched)} of {len(touched)} via {publisher.name} publisher.")
    everything = history.list()
    buffer = io.BytesIO()
    write_results(everything, buffer)
    st.download_button("Export full history (.xlsx)", buffer.getvalue(), "response_history.xlsx")
    st.dataframe(results_frame(everything), width="stretch", hide_index=True)
