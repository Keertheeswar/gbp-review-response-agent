"""Brand communication guidelines loaded from config/brands.yaml."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml


@dataclass(frozen=True)
class BrandGuidelines:
    brand_name: str = "the business"
    tone: str = "warm, professional, concise"
    language: str = ""
    sign_off: str = ""
    mention_business_name: bool = True
    contact_channel: str = "the store manager or our customer care team"
    vocabulary: tuple[str, ...] = ()
    banned_phrases: tuple[str, ...] = ()
    instructions: str = ""
    templates: dict[str, str] = field(default_factory=dict)
    require_approval_for: tuple[str, ...] = ("Negative", "Mixed")

    def template_for(self, sentiment: str) -> str:
        return self.templates.get(sentiment.lower(), "")


class BrandBook:
    """Resolves effective guidelines for a brand: defaults overridden by the brand's own entry."""

    def __init__(self, default: BrandGuidelines, brands: dict[str, BrandGuidelines]) -> None:
        self.default = default
        self._brands = {name.strip().lower(): spec for name, spec in brands.items()}

    def get(self, brand_name: str) -> BrandGuidelines:
        guidelines = self._brands.get((brand_name or "").strip().lower(), self.default)
        return replace(guidelines, brand_name=brand_name.strip() or self.default.brand_name)

    @property
    def configured_brands(self) -> list[str]:
        return sorted(self._brands)


def _merge(base: BrandGuidelines, spec: dict) -> BrandGuidelines:
    approval = spec.get("approval") or {}
    overrides = {
        key: value
        for key, value in {
            "tone": spec.get("tone"),
            "language": spec.get("language"),
            "sign_off": spec.get("sign_off"),
            "mention_business_name": spec.get("mention_business_name"),
            "contact_channel": spec.get("contact_channel"),
            "vocabulary": tuple(spec["vocabulary"]) if "vocabulary" in spec else None,
            "banned_phrases": tuple(p.lower() for p in spec["banned_phrases"]) if "banned_phrases" in spec else None,
            "instructions": spec.get("instructions"),
            "templates": {**base.templates, **{k.lower(): v for k, v in (spec.get("templates") or {}).items()}},
            "require_approval_for": tuple(str(s).strip().title() for s in approval["require_for_sentiments"]) if "require_for_sentiments" in approval else None,
        }.items()
        if value is not None
    }
    return replace(base, **overrides)


def load_brands(path: str | Path) -> BrandBook:
    """Parse brands.yaml into a BrandBook. Missing sections fall back to built-in defaults."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    default = _merge(BrandGuidelines(), data.get("default") or {})
    brands = {name: _merge(default, spec or {}) for name, spec in (data.get("brands") or {}).items()}
    return BrandBook(default, brands)
