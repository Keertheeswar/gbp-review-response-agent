"""Command-line interface: generate → approve/reject → publish → export, plus eval against the golden set."""

from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd
import typer

from .approvals import apply_decision
from .brands import load_brands
from .cache import open_cache
from .config import DEFAULT_BRANDS_PATH, DEFAULT_GOLDEN_PATH, DEFAULT_SETTINGS_PATH, EngineConfig, Settings
from .evaluation import evaluate, load_golden, write_report
from .excel_io import Decision, read_approvals, read_reviews, write_results
from .generator import ResponseGenerator
from .history import ResponseHistory, ResponseRecord
from .llm import LLMClient
from .publisher import GBPPublisher, MockPublisher, Publisher, publish_approved
from .schemas import GeneratedResponse

app = typer.Typer(help="AI Intelligent Review Auto-Response Generation Agent", add_completion=False)

ENV_OPTION = typer.Option(None, "--env-file", help=".env file with LLM_* / HISTORY_DB / GBP_ACCESS_TOKEN")
DB_OPTION = typer.Option(None, "--db", help="SQLite history file (default: HISTORY_DB or data/history.db)")


@app.callback()
def _configure(verbose: bool = typer.Option(False, "--verbose", "-v", help="Show info/debug logs")) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "httpx2", "httpcore2", "openai"):  # -v is for this agent's decisions, not HTTP wire chatter
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _history(settings: Settings, db: Path | None) -> ResponseHistory:
    return ResponseHistory(db or settings.db_path)


def _publisher(settings: Settings) -> Publisher:
    return GBPPublisher(settings.gbp_access_token) if settings.gbp_access_token else MockPublisher()


@app.command()
def generate(
    input: Path = typer.Option(..., "--input", "-i", exists=True, dir_okay=False, help="Input Excel with reviews"),
    output: Path = typer.Option(..., "--output", "-o", dir_okay=False, help="Output Excel report"),
    brands: Path = typer.Option(DEFAULT_BRANDS_PATH, "--brands", exists=True, help="Brand guidelines YAML"),
    settings_file: Path = typer.Option(DEFAULT_SETTINGS_PATH, "--settings", help="Engine settings YAML"),
    force: bool = typer.Option(False, "--force", help="Regenerate reviews that were already approved, rejected or published"),
    db: Path | None = DB_OPTION,
    env_file: Path | None = ENV_OPTION,
) -> None:
    """Generate a unique, guardrail-checked reply for every review in INPUT."""
    settings = Settings.from_env(env_file)
    config = EngineConfig.load(settings_file)
    llm = LLMClient(settings, cache=open_cache(settings.cache_path, settings.redis_url), uncached=(GeneratedResponse,))  # drafts are never cached
    history = _history(settings, db)
    generator = ResponseGenerator(llm, llm, history, load_brands(brands), config)
    reviews = read_reviews(input)
    typer.echo(f"Loaded {len(reviews)} review(s). Model: {settings.model}, embeddings: {settings.embedding_model} @ {settings.base_url}")
    typer.echo(f"History: {history.count()} previous replies in {db or settings.db_path}. Uniqueness threshold: {config.uniqueness_threshold}")

    def progress(done: int, total: int, r: ResponseRecord) -> None:
        score = f"{r.uniqueness_score:.2f}" if r.uniqueness_score is not None else "-"
        kept = " (kept existing, use --force to regenerate)" if r.reused else ""
        typer.echo(f"[{done}/{total}] {r.review_id}: {r.status} | {r.sentiment or '-'} | uniqueness {score} | guardrail {r.guardrail_status} | approval {r.approval_status}{kept}")

    records = generator.generate_many(reviews, on_progress=progress, force=force)
    write_results(records, output)
    typer.echo(
        f"Done. Pending approval: {sum(r.approval_status == 'Pending' for r in records)}, "
        f"auto-approved: {sum(r.approval_status == 'Approved' for r in records)}, failed: {sum(r.status == 'Failed' for r in records)}, "
        f"kept from history: {sum(r.reused for r in records)} -> {output}"
    )


def _apply_decisions(decisions: list[Decision], db: Path | None, env_file: Path | None, brands: Path, settings_file: Path) -> None:
    history = _history(Settings.from_env(env_file), db)
    book, config = load_brands(brands), EngineConfig.load(settings_file)
    failed = 0
    for decision in decisions:
        result = apply_decision(history, decision, book, config)
        failed += not result.applied
        typer.echo(f"{result.review_id}: {result.message}")
    if failed:
        raise typer.Exit(code=1)


@app.command()
def approve(
    review_id: list[str] = typer.Option(..., "--review-id", "-r", help="Review ID(s) to approve"),
    reply: str = typer.Option("", "--reply", help="Edited reply text (single --review-id only); re-checked by the guardrails"),
    brands: Path = typer.Option(DEFAULT_BRANDS_PATH, "--brands", exists=True),
    settings_file: Path = typer.Option(DEFAULT_SETTINGS_PATH, "--settings"),
    db: Path | None = DB_OPTION,
    env_file: Path | None = ENV_OPTION,
) -> None:
    """Approve pending replies (human-in-the-loop), optionally with an edited reply."""
    if reply and len(review_id) != 1:
        raise typer.BadParameter("--reply can only be used with exactly one --review-id")
    _apply_decisions([Decision(rid, "Approved", reply) for rid in review_id], db, env_file, brands, settings_file)


@app.command()
def reject(
    review_id: list[str] = typer.Option(..., "--review-id", "-r", help="Review ID(s) to reject"),
    brands: Path = typer.Option(DEFAULT_BRANDS_PATH, "--brands", exists=True),
    settings_file: Path = typer.Option(DEFAULT_SETTINGS_PATH, "--settings"),
    db: Path | None = DB_OPTION,
    env_file: Path | None = ENV_OPTION,
) -> None:
    """Reject pending replies so they are never published."""
    _apply_decisions([Decision(rid, "Rejected", "") for rid in review_id], db, env_file, brands, settings_file)


@app.command(name="apply-approvals")
def apply_approvals(
    from_excel: Path = typer.Option(..., "--from-excel", exists=True, dir_okay=False, help="Edited report: 'Approval Status' column (and edited 'Generated Response' text) are applied"),
    brands: Path = typer.Option(DEFAULT_BRANDS_PATH, "--brands", exists=True),
    settings_file: Path = typer.Option(DEFAULT_SETTINGS_PATH, "--settings"),
    db: Path | None = DB_OPTION,
    env_file: Path | None = ENV_OPTION,
) -> None:
    """Apply Approved / Rejected decisions (and edited replies) that a reviewer entered in the exported Excel."""
    decisions = read_approvals(from_excel)
    if not decisions:
        typer.echo("No Approved/Rejected decisions found in the file.")
        raise typer.Exit(code=1)
    _apply_decisions(decisions, db, env_file, brands, settings_file)


@app.command()
def publish(
    output: Path | None = typer.Option(None, "--output", "-o", help="Also export the full history after publishing"),
    db: Path | None = DB_OPTION,
    env_file: Path | None = ENV_OPTION,
) -> None:
    """Publish every approved reply (mock publisher unless GBP_ACCESS_TOKEN is set)."""
    settings = Settings.from_env(env_file)
    history = _history(settings, db)
    publisher = _publisher(settings)
    touched = publish_approved(history, publisher)
    for r in touched:
        typer.echo(f"{r.review_id}: {r.publishing_status}{' - ' + r.error if r.error else ''}")
    typer.echo(f"Publisher: {publisher.name}. Published {sum(r.publishing_status == 'Published' for r in touched)} of {len(touched)} approved repl(ies).")
    if output:
        write_results(history.list(), output)
        typer.echo(f"Exported history -> {output}")


@app.command()
def export(
    output: Path = typer.Option(..., "--output", "-o", help="Excel file to write"),
    approval_status: str | None = typer.Option(None, help="Filter: Pending / Approved / Rejected"),
    db: Path | None = DB_OPTION,
    env_file: Path | None = ENV_OPTION,
) -> None:
    """Export the response history (optionally filtered) to Excel."""
    settings = Settings.from_env(env_file)
    records = _history(settings, db).list(approval_status=approval_status)
    write_results(records, output)
    typer.echo(f"Exported {len(records)} record(s) -> {output}")


@app.command(name="list")
def list_cmd(
    approval_status: str | None = typer.Option("Pending", help="Filter: Pending / Approved / Rejected (empty for all)"),
    db: Path | None = DB_OPTION,
    env_file: Path | None = ENV_OPTION,
) -> None:
    """Show replies in the history, by default the approval queue."""
    settings = Settings.from_env(env_file)
    for r in _history(settings, db).list(approval_status=approval_status or None):
        typer.echo(f"{r.review_id} | {r.business_name} | {r.sentiment} | approval={r.approval_status} | publish={r.publishing_status}")
        typer.echo(f"   review : {r.review_text[:120]}")
        typer.echo(f"   reply  : {r.response[:160]}")
        if r.approval_reason:
            typer.echo(f"   reason : {r.approval_reason}")


@app.command(name="eval")
def eval_(
    results: Path = typer.Option(..., "--results", "-r", exists=True, dir_okay=False, help="Excel written by `generate`, `publish` or `export`"),
    golden: Path = typer.Option(DEFAULT_GOLDEN_PATH, "--golden", "-g", exists=True, help="Golden expectations YAML"),
    out_dir: Path = typer.Option(Path("eval"), "--out", help="Where report.json and REPORT.md are written"),
    brands_file: Path = typer.Option(DEFAULT_BRANDS_PATH, "--brands", exists=True),
    settings_file: Path = typer.Option(DEFAULT_SETTINGS_PATH, "--settings", exists=True),
) -> None:
    """Score a run output against the golden set and re-check every reply with the guardrails (no model needed)."""
    config = EngineConfig.load(settings_file)
    report = evaluate(pd.read_excel(results), load_golden(golden), load_brands(brands_file), config.uniqueness_threshold, config.max_response_chars)
    for key, value in report.metrics.items():
        typer.echo(f"{key:<30} {value:.1%}" if isinstance(value, float) and not key.startswith("uniqueness_group_m") else f"{key:<30} {value}")
    for miss in report.misses:
        typer.echo(f"  miss: {miss}")
    typer.echo(f"Report -> {write_report(report, out_dir, str(results))}")


@app.command()
def check(env_file: Path | None = ENV_OPTION) -> None:
    """Verify the chat and embedding models are reachable."""
    settings = Settings.from_env(env_file)
    try:
        LLMClient(settings).ping()
    except Exception as exc:  # noqa: BLE001
        typer.echo(f"FAILED: {settings.model} / {settings.embedding_model} @ {settings.base_url}: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"OK: {settings.model} + {settings.embedding_model} @ {settings.base_url}")


if __name__ == "__main__":
    app()
