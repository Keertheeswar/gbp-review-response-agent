"""Publishing approved replies: a mock publisher for demos and a Google Business Profile publisher."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Protocol

import httpx

from .history import ResponseHistory, ResponseRecord

log = logging.getLogger(__name__)


class PublishError(RuntimeError):
    """The reply could not be published."""


class Publisher(Protocol):
    name: str

    def publish(self, record: ResponseRecord) -> None: ...


class MockPublisher:
    """Simulates publishing (default). Lets the whole workflow run without GBP credentials."""

    name = "mock"

    def __init__(self) -> None:
        self.published: list[str] = []

    def publish(self, record: ResponseRecord) -> None:
        if not record.response.strip():
            raise PublishError("nothing to publish: response is empty")
        self.published.append(record.review_id)
        log.info("[mock publish] %s (%s): %s", record.review_id, record.business_name, record.response)


class GBPPublisher:
    """Posts the reply through the Google Business Profile API (``reviews.updateReply``).

    Requires an OAuth2 access token with the business.manage scope, and ``location_id`` values in
    the input that are full resource names (``accounts/{accountId}/locations/{locationId}``).
    Not exercised against a live account in this prototype: that needs a verified business profile.
    """

    name = "gbp"
    ENDPOINT = "https://mybusiness.googleapis.com/v4/{location}/reviews/{review_id}/reply"

    def __init__(self, access_token: str, timeout: float = 30.0) -> None:
        if not access_token:
            raise ValueError("GBP access token is required")
        self._client = httpx.Client(headers={"Authorization": f"Bearer {access_token}"}, timeout=timeout)

    def publish(self, record: ResponseRecord) -> None:
        if not record.location_id.startswith("accounts/"):
            raise PublishError("location_id must be a GBP resource name like accounts/123/locations/456")
        url = self.ENDPOINT.format(location=record.location_id, review_id=record.review_id)
        try:
            response = self._client.put(url, json={"comment": record.response})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PublishError(f"GBP API error: {exc}") from exc


def publish_approved(history: ResponseHistory, publisher: Publisher) -> list[ResponseRecord]:
    """Publish every Approved reply that is still pending publication; returns the records touched."""
    touched = []
    for record in history.list(approval_status="Approved", publishing_status="Pending"):
        try:
            if record.status != "Success":  # a draft that failed guardrails must be edited (re-checked) before it can go out
                raise PublishError("reply failed guardrails and was not edited; edit the reply, then approve again")
            publisher.publish(record)
            record.publishing_status, record.published_at, record.error = "Published", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), ""
        except PublishError as exc:
            record.publishing_status, record.error = "Failed", str(exc)
            log.error("Publishing %s failed: %s", record.review_id, exc)
        history.update(record.review_id, publishing_status=record.publishing_status, published_at=record.published_at, error=record.error)
        touched.append(record)
    return touched
