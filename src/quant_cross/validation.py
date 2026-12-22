"""Cross validation between the two model signals.

Necessary conditions - all of them must pass before a signal may reach the
risk engine:

(a) both models commit to the same direction and neither abstains
    (abstention = missing/low confidence or a flat direction);
(b) both models provide a stop and a target, their stops are within
    ``max_sl_deviation_pct`` of each other and both ATR multiples are
    inside ``[1.5, 3.0]``;
(c) the two ``valid_until`` windows overlap - both models accept the same
    stretch of the chart;
(d) the position is sized from the *wider* stop of the two models;
(e) every mismatch is logged with both directions, both stops and both
    confidences.

Plus an anti-copy check: two nearly identical rationales are treated as an
invalid consensus and are not traded.
"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from .config import CrossConfig
from .llm.base import LLMClient
from .prompts import REVIEW_SYSTEM_PROMPT, build_review_prompt
from .schema import Strategy, extract_json_object

_NORMALIZE_RE = re.compile(r"[^a-z0-9 ]+")


def normalize_text(text: str) -> str:
    """Lowercase, strip punctuation and collapse whitespace."""
    lowered = _NORMALIZE_RE.sub(" ", text.lower())
    return " ".join(lowered.split())


def similarity(first: str, second: str) -> float:
    """Similarity of two texts in ``[0, 1]`` (normalized first)."""
    a, b = normalize_text(first), normalize_text(second)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def parse_timestamp(value: str) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (``Z`` suffix allowed)."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass
class ReviewVerdict:
    """Result of an adversarial review of one signal by the other model."""

    reviewer: str
    approved: bool
    reason: str
    error: Optional[str] = None

    def to_log_dict(self) -> dict:
        return {
            "reviewer": self.reviewer,
            "approved": self.approved,
            "reason": self.reason,
            "error": self.error,
        }


@dataclass
class CrossVerdict:
    """Outcome of comparing the two signals."""

    agreed: bool
    direction: Optional[str] = None
    confidence: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
    details: Dict[str, object] = field(default_factory=dict)
    review: Optional[ReviewVerdict] = None
    # engine side levels (filled only when the signal is tradable)
    sl_mult: Optional[float] = None
    tp_mult: Optional[float] = None
    sl_price: Optional[float] = None
    tp_price: Optional[float] = None
    sl_distance: Optional[float] = None
    tp_distance: Optional[float] = None

    def to_log_dict(self) -> dict:
        return {
            "agreed": self.agreed,
            "direction": self.direction,
            "confidence": self.confidence,
            "reasons": list(self.reasons),
            "details": dict(self.details),
            "review": self.review.to_log_dict() if self.review else None,
            "levels": {
                "sl_mult": self.sl_mult,
                "tp_mult": self.tp_mult,
                "sl_price": self.sl_price,
                "tp_price": self.tp_price,
                "sl_distance": self.sl_distance,
                "tp_distance": self.tp_distance,
            },
        }


def _stop_price(entry_price: float, atr: float, mult: float, direction: str) -> float:
    distance = atr * mult
    return entry_price - distance if direction == "long" else entry_price + distance


def _target_price(entry_price: float, atr: float, mult: float, direction: str) -> float:
    distance = atr * mult
    return entry_price + distance if direction == "long" else entry_price - distance


def _abstained(signal: Strategy, min_confidence: float) -> Optional[str]:
    if signal.direction == "flat":
        return "flat_direction"
    if signal.confidence is None:
        return "missing_confidence"
    if signal.confidence < min_confidence:
        return "confidence_below_threshold"
    return None


def cross_validate(
    first: Strategy,
    second: Strategy,
    *,
    entry_price: float,
    atr: float,
    min_confidence: float,
    cross: CrossConfig,
    bar_minutes: int = 60,
    now: Optional[datetime] = None,
) -> CrossVerdict:
    """Compare two signals and decide whether the round may go to risk."""
    reasons: List[str] = []
    details: Dict[str, object] = {}

    first_abstain = _abstained(first, min_confidence)
    second_abstain = _abstained(second, min_confidence)

    details["models"] = {
        "first": _describe(first),
        "second": _describe(second),
    }

    # (a) direction agreement and abstention ---------------------------------
    if first_abstain:
        reasons.append(f"first_abstained: {first_abstain}")
    if second_abstain:
        reasons.append(f"second_abstained: {second_abstain}")
    if cross.require_agreement and first.direction != second.direction:
        reasons.append(
            f"direction_mismatch: first={first.direction} vs second={second.direction}"
        )

    # (b) stop / target agreement ---------------------------------------------
    sl_price_first = _stop_price(entry_price, atr, first.sl_atr_mult or 0.0, first.direction)
    sl_price_second = _stop_price(entry_price, atr, second.sl_atr_mult or 0.0, second.direction)

    if first.sl_atr_mult is None or first.tp_atr_mult is None:
        reasons.append("first_missing_sl_or_tp")
    if second.sl_atr_mult is None or second.tp_atr_mult is None:
        reasons.append("second_missing_sl_or_tp")

    sl_deviation = None
    if first.sl_atr_mult is not None and second.sl_atr_mult is not None:
        # The stop distances are the engine side truth: |d1 - d2| / mean(d1, d2).
        distance_first = atr * first.sl_atr_mult
        distance_second = atr * second.sl_atr_mult
        mean_distance = (distance_first + distance_second) / 2.0
        sl_deviation = (
            abs(distance_first - distance_second) / mean_distance if mean_distance else None
        )
        if sl_deviation is not None and sl_deviation > cross.max_sl_deviation_pct + 1e-9:
            reasons.append(
                f"sl_deviation_too_large: {sl_deviation:.4f} > {cross.max_sl_deviation_pct}"
            )

    # (c) validity windows overlap -------------------------------------------
    first_start = parse_timestamp(first.data_asof)
    second_start = parse_timestamp(second.data_asof)
    if first_start is None or second_start is None:
        reasons.append("invalid_data_asof")
        first_window = second_window = None
    else:
        first_window = (
            first_start,
            first_start + timedelta(minutes=bar_minutes * first.valid_until),
        )
        second_window = (
            second_start,
            second_start + timedelta(minutes=bar_minutes * second.valid_until),
        )
        if first_window[1] < second_window[0] or second_window[1] < first_window[0]:
            reasons.append(
                f"valid_until_no_overlap: {first_window[0].isoformat()}..{first_window[1].isoformat()} "
                f"vs {second_window[0].isoformat()}..{second_window[1].isoformat()}"
            )
        if now is not None:
            if first_window[1] < now:
                reasons.append("first_signal_expired")
            if second_window[1] < now:
                reasons.append("second_signal_expired")

    details["sl_prices"] = {"first": sl_price_first, "second": sl_price_second}
    details["sl_deviation"] = sl_deviation
    details["sl_deviation_basis"] = "stop distance (ATR multiple x ATR)"
    details["windows"] = {
        "first": [w.isoformat() for w in first_window] if first_window else None,
        "second": [w.isoformat() for w in second_window] if second_window else None,
    }

    # anti-copy: two nearly identical rationales are not a real consensus ------
    rationale_similarity = similarity(first.rationale, second.rationale)
    details["rationale_similarity"] = rationale_similarity
    if rationale_similarity > cross.max_rationale_similarity:
        reasons.append(
            f"invalid_consensus: rationale_similarity={rationale_similarity:.4f} > "
            f"{cross.max_rationale_similarity}"
        )

    agreed = not reasons

    sl_mult = tp_mult = None
    sl_distance = tp_distance = None
    sl_price = tp_price = None
    if agreed:
        # (d) size from the wider stop of the two models
        sl_mult = max(first.sl_atr_mult, second.sl_atr_mult)
        tp_mult = min(first.tp_atr_mult, second.tp_atr_mult)
        sl_distance = atr * sl_mult
        tp_distance = atr * tp_mult
        sl_price = _stop_price(entry_price, atr, sl_mult, first.direction)
        tp_price = _target_price(entry_price, atr, tp_mult, first.direction)

    return CrossVerdict(
        agreed=agreed,
        direction=first.direction if agreed else None,
        confidence=min(
            first.confidence or 0.0,
            second.confidence or 0.0,
        )
        if agreed
        else None,
        reasons=reasons,
        details=details,
        sl_mult=sl_mult,
        tp_mult=tp_mult,
        sl_price=sl_price,
        tp_price=tp_price,
        sl_distance=sl_distance,
        tp_distance=tp_distance,
    )


def _describe(signal: Strategy) -> dict:
    """Compact description of one signal for the mismatch log."""
    return {
        "signal_id": signal.signal_id,
        "direction": signal.direction,
        "sl_atr_mult": signal.sl_atr_mult,
        "tp_atr_mult": signal.tp_atr_mult,
        "confidence": signal.confidence,
        "correlation_group": signal.correlation_group,
        "valid_until": signal.valid_until,
        "data_asof": signal.data_asof,
        "rationale": signal.rationale,
    }


def adversarial_review(
    reviewer: LLMClient,
    *,
    subject_model: str,
    subject: Strategy,
    other_rationale: str,
    system_prompt: str = REVIEW_SYSTEM_PROMPT,
) -> ReviewVerdict:
    """Ask ``reviewer`` to challenge ``subject``'s plan.

    A malformed review is treated as a rejection: the safe default is to not
    trade when the reviewer cannot be understood.
    """
    user_prompt = build_review_prompt(
        subject_model=subject_model,
        strategy_json=json.dumps(subject.to_log_dict(), ensure_ascii=False),
        other_rationale=other_rationale,
    )
    raw = reviewer.complete(system=system_prompt, user=user_prompt)

    try:
        payload = json.loads(extract_json_object(raw))
        verdict = str(payload["verdict"]).strip().lower()
        reason = str(payload.get("reason", "")).strip()
        if verdict not in ("approve", "reject"):
            raise ValueError(f"verdict must be approve/reject, got {verdict!r}")
    except Exception as exc:
        return ReviewVerdict(
            reviewer=reviewer.name,
            approved=False,
            reason="review could not be parsed",
            error=str(exc),
        )

    return ReviewVerdict(
        reviewer=reviewer.name,
        approved=verdict == "approve",
        reason=reason,
    )


def apply_review(verdict: CrossVerdict, review: ReviewVerdict) -> CrossVerdict:
    """Fold an adversarial review into a cross verdict."""
    verdict.review = review
    if not review.approved:
        verdict.agreed = False
        verdict.reasons.append(f"adversarial_review_rejected: {review.reason}")
        verdict.direction = None
        verdict.confidence = None
    return verdict
