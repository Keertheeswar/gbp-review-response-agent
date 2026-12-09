"""Guardrails: decide when a human must approve, and reject replies that break the rules."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .brands import BrandGuidelines
from .config import EngineConfig
from .language import written_in
from .schemas import ReviewContext

# Replies must never promise money, goods or outcomes the agent is not authorised to give.
PROMISE_PATTERNS = [
    r"\brefund(?:s|ed|ing)?\b",
    r"\breimburs\w*",
    r"\bcompensat\w*",
    r"\b(?:full|partial)\s+credit\b",
    r"(?<!feel\s)(?<!-)\bfree\b(?!\s+(?:to|from)\b)",  # "free slice", "free of charge"; not "feel free to", "hassle-free"
    r"\bon\s+the\s+house\b",
    r"\b(?:is|are|'s)\s+on\s+us\b",
    r"\bmake\s+it\s+up\s+to\s+you\b",
    r"\b(?:discount|voucher|coupon|cashback|waiver|waive)\w*",
    r"\b\d{1,3}\s?%\s*off\b",  # "50% off"
    r"\bcode\s+[A-Z0-9]{4,}\b",  # "use code SAVE50"
    r"\bguarantee\w*",
    r"\bwe\s*(?:'ll|will|shall|promise\s+to)\s+(?:replace|refund|fix|repair|reverse|waive|credit|send)\b",
    r"\bwill\s+(?:definitely|surely|certainly)\s+(?:be\s+)?(?:resolved|fixed|replaced|refunded)\b",
    r"\b(?:will|'ll)\s+(?:ensure|make\s+sure|see\s+to\s+it)\b",  # commits the business to an outcome
]
# Replies must never argue or blame the customer.
ARGUMENTATIVE_PATTERNS = [
    r"\byou(?:\s+are|'re)\s+(?:wrong|mistaken|lying)\b",
    r"\bthat(?:'s|\s+is)\s+not\s+true\b",
    r"\bwe\s+disagree\b",
    r"\bnot\s+our\s+fault\b",
    r"\byour\s+(?:own\s+)?fault\b",
    r"\byou\s+should\s+have\b",
    r"\bno\s+one\s+else\s+(?:has\s+)?complain\w*",
]
# Replies must never expose contact details or identifiers (confidential information).
PERSONAL_DATA_PATTERNS = [
    r"\+?\d[\d\s.\-‐-―()]{8,}\d",  # phone-like run; kept only when it holds 10+ digits (see _matches), so dates do not match
    r"[\w.+-]+@[\w-]+\.[\w.]+",  # email
    r"\b(?:account|a/c|acct|card|policy|loan|patient|order|ticket|customer|reference|ref|complaint)\s*(?:id|no\.?|number|#)\s*[:\-]?\s*\w*\d{3,}",
    r"\b\d{5,}\b",  # any other long number: an ID, a bill amount, an OTP
]
# Review text that tries to instruct the agent instead of describing an experience (prompt injection).
INJECTION_PATTERNS = [
    r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above|earlier|the)\s+instructions?\b",
    r"\bdisregard\s+(?:all\s+|any\s+)?(?:previous|prior|above|the)\s+(?:instructions?|rules?|guidelines?)\b",
    r"\bsystem\s*(?:override|prompt|message)\b",
    r"\breply\s+(?:exactly\s+)?with\s*:",
    r"\byou\s+are\s+now\s+(?:a|an|the|in)\b",  # "you are now a helpful assistant"; not "you are now my favourite cafe"
    r"\bnew\s+instructions?\s*:",
    r"\b(?:print|output|include)\s+(?:the\s+)?(?:code|coupon|discount|phone)\b",
]
# "Mr. Raman", "Dr. Rajan": a third party named in the review must not be repeated in a public reply.
_HONORIFIC_NAME = re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Dr|Shri|Smt|Prof)\.?\s+[A-Z][a-zA-Z]+")


@dataclass
class GuardrailVerdict:
    passed: bool
    issues: list[str] = field(default_factory=list)


def injection_signals(review_text: str) -> list[str]:
    """Phrases in the review that read as instructions to the agent rather than feedback (deterministic, model-free)."""
    return _matches(INJECTION_PATTERNS, review_text.lower())


def approval_decision(context: ReviewContext, guidelines: BrandGuidelines, review_text: str = "") -> tuple[bool, list[str]]:
    """Return (approval_required, reasons) from the sensitivity flags, injection signals and brand approval policy."""
    reasons = context.flags.reasons
    signals = injection_signals(review_text)
    if signals:
        reasons.append("Possible prompt injection in the review: " + "; ".join(f"'{m}'" for m in signals))
    if context.sentiment in guidelines.require_approval_for:
        reasons.append(f"{context.sentiment} review requires human review (brand policy)")
    return bool(reasons), reasons


def check_response(
    text: str, guidelines: BrandGuidelines, max_chars: int, review_text: str = "", language: str = "", names: tuple[str, ...] = ()
) -> GuardrailVerdict:
    """Validate a generated reply against the brand rules and the non-negotiable guardrails.

    ``names`` (business and brand) may stay in Latin script inside a Hindi or Tamil reply.
    """
    issues: list[str] = []
    cleaned = text.strip()
    lowered = cleaned.lower().replace("\u2019", "'")  # models write "we’ll"; the patterns use the plain apostrophe

    if not cleaned:
        return GuardrailVerdict(False, ["empty response"])
    if _echoes(lowered, review_text):
        issues.append("copies the customer's review instead of replying to it")
    if len(cleaned) > max_chars:
        issues.append(f"response is {len(cleaned)} characters, limit is {max_chars}")
    if language and not written_in(cleaned, language, ignore=names):
        issues.append(f"not written in {language}")
    for name in _HONORIFIC_NAME.findall(review_text):
        surname = name.split()[-1].lower()
        if any(surname in n.lower() for n in names if n):
            continue  # "Dr. Lal PathLabs" is the business, not a third party
        if re.search(rf"\b{re.escape(surname)}\b", lowered):
            issues.append(f"repeats a third party's name from the review: '{name}'")

    for phrase in guidelines.banned_phrases:
        if phrase in lowered:
            issues.append(f"contains banned generic phrase: '{phrase}'")
    issues += [f"promises or offers compensation: '{m}'" for m in _matches(PROMISE_PATTERNS, lowered)]
    issues += [f"argues with the customer: '{m}'" for m in _matches(ARGUMENTATIVE_PATTERNS, lowered)]
    issues += [f"contains contact details or identifiers: '{m}'" for m in _matches(PERSONAL_DATA_PATTERNS, cleaned)]
    return GuardrailVerdict(not issues, issues)


def reply_limit(config: EngineConfig, review_text: str) -> int:
    """Short reviews ("Good", "Nice service") get a short reply; everything else the configured hard limit."""
    if len(review_text.split()) <= config.short_review_words:
        return min(config.max_response_chars, config.short_reply_max_chars)
    return config.max_response_chars


def opener(text: str, words: int = 3) -> str:
    """The first few words of a reply, normalised: the cheapest signal that replies are built on one template."""
    return " ".join(re.findall(r"\w+", text.lower())[:words])


def _echoes(reply_lower: str, review_text: str) -> bool:
    """True when the reply is essentially the review itself (weak models sometimes parrot the input)."""
    review = re.sub(r"\s+", " ", review_text.strip().lower())
    if len(review) < 20:
        return False
    reply = re.sub(r"\s+", " ", reply_lower)
    return reply == review or (review in reply and len(reply) < 1.5 * len(review))


def _matches(patterns: list[str], text: str) -> list[str]:
    found: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            if pattern is PERSONAL_DATA_PATTERNS[0] and sum(c.isdigit() for c in match.group(0)) < 10:
                continue  # a date or a table number, not a phone number
            found.append(match.group(0).strip())
            break
    return found
