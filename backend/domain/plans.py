"""Queue planning work and expose itinerary proceedings with slot details."""

from core.errors import DomainError
from core.jobs import enqueue
from domain.cohorts import by_code
from domain.weights import LEGACY_PROFILE_CODE, LEGACY_WEIGHTS


def queue_plan(conn, code):
    by_code(conn, code, lock=True)
    if conn.execute(
        "SELECT 1 FROM wild_plans WHERE cohort_code=%s AND state='booked'",
        (code,),
    ).fetchone():
        raise DomainError(409, "团体已有预订，请先释放原课单")
    plan = conn.execute(
        "INSERT INTO wild_plans(cohort_code) VALUES (%s) RETURNING id,state", (code,),
    ).fetchone()
    return {**plan, "job": enqueue(conn, "wild_itinerary", {"plan": plan["id"]})}


def plan_record(conn, plan_id, *, lock=False):
    query = "SELECT * FROM wild_plans WHERE id=%s"
    plan = conn.execute(query + (" FOR UPDATE" if lock else ""), (plan_id,)).fetchone()
    if plan is None:
        raise DomainError(404, "未找到课单")
    return plan


def plan_codes(conn, plan_id):
    return [
        row["slot_code"] for row in conn.execute(
            "SELECT slot_code FROM wild_plan_slots WHERE plan_id=%s ORDER BY position", (plan_id,),
        )
    ]


_TRIAL_VIEW_SQL = """
    SELECT t.id, t.profile_code, t.batch, t.status, t.complete,
           t.capacity_fingerprint, t.selected, t.ranking, t.job_id, t.attempts,
           t.error, t.created_at, t.updated_at, t.computed_at,
           wp.label AS profile_label, wp.weights AS profile_weights, wp.state AS profile_state
    FROM wild_plan_trials t
    JOIN wild_weight_profiles wp ON wp.code = t.profile_code
    WHERE t.plan_id = %s
    ORDER BY t.id DESC
    LIMIT 1
"""


def itinerary_view(conn, plan_id):
    plan = plan_record(conn, plan_id, lock=True)
    assigned = conn.execute(
        """SELECT ps.position,ps.relevance,s.code,l.title,l.venue,l.theme,s.starts,s.ends,
                  r.headcount AS reserved,r.released_at
           FROM wild_plan_slots ps
           JOIN wild_slots s ON s.code=ps.slot_code
           JOIN wild_lessons l ON l.code=s.lesson_code
           LEFT JOIN wild_reservations r ON r.plan_id=ps.plan_id AND r.slot_code=ps.slot_code
           WHERE ps.plan_id=%s ORDER BY ps.position""",
        (plan_id,),
    ).fetchall()
    trial = conn.execute(_TRIAL_VIEW_SQL, (plan_id,)).fetchone()

    # Plans written before the rollout (or rows without a snapshot) were
    # calculated with the historical coefficients.
    weight_code = plan["weight_profile_code"] or LEGACY_PROFILE_CODE
    weights = dict(plan["weights"]) if plan["weights"] is not None else LEGACY_WEIGHTS.as_dict()
    weight_profile = {"code": weight_code, "weights": weights}
    return {
        "plan": plan,
        "itinerary": assigned,
        "weight_profile_code": weight_code,
        "weight_version": weight_code,
        "weight_profile": weight_profile,
        "weights": weights,
        "recommendation_weights": weights,
        "trial": dict(trial) if trial is not None else None,
    }
