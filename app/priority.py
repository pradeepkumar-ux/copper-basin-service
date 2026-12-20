from datetime import datetime, timezone
from typing import Any


def score_member_for_outreach(
    member: dict[str, Any],
    reference_time: datetime | None = None,
) -> tuple[bool, float, list[str]]:
    """
    Returns (is_eligible, priority_score, reasons).
    Excludes deceased, non-active, do_not_contact, and members with 0 open gaps.
    """
    if member["enrollment_status"] != "active":
        return False, 0.0, [f"excluded:status_{member['enrollment_status']}"]
    if member["contact_prefs"]["do_not_contact"]:
        return False, 0.0, ["excluded:do_not_contact"]
    if not member["open_gaps"]:
        return False, 0.0, ["excluded:no_open_gaps"]

    ref = reference_time or datetime(2026, 12, 20, tzinfo=timezone.utc)
    risk = float(member.get("risk_score") or 0.0)
    gap_count = len(member["open_gaps"])

    score = risk * 10.0 + gap_count * 5.0
    reasons = [f"risk_score={risk}", f"open_gaps={gap_count}"]

    last_contact_at = member.get("last_contact_at")
    outcome = member.get("last_contact_outcome")

    if not last_contact_at:
        score += 8.0
        reasons.append("never_contacted")
    else:
        dt = datetime.fromisoformat(last_contact_at.replace("Z", "+00:00"))
        days_since = (ref - dt).days
        if days_since >= 60:
            score += 6.0
            reasons.append(f"stale_contact_{days_since}d")
        elif days_since >= 30:
            score += 3.0
            reasons.append(f"overdue_contact_{days_since}d")

    if outcome == "wrong_number":
        score -= 2.0
        reasons.append("flag:needs_phone_verification")
    elif outcome == "no_answer":
        score += 1.5
        reasons.append("retry:no_answer")

    return True, round(score, 2), reasons
