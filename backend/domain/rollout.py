"""Weight-version trial rollout.

Protocol implemented here (see the museum's rollout rule):

* A trial runs the candidate weights as a shadow calculation over the plans
  still in ``review``.  The production planning path keeps using the active
  (legacy) profile until cutover, so accepting orders and booking confirmations
  continue normally and already-booked plans keep their own snapshot.
* Seat changes (booking or release) invalidate every trial on the same visit
  day that is still unfinished; those trials are recomputed from the latest
  remaining capacity by worker jobs.
* Cutover is a single transaction: it requires every plan currently in
  ``review`` to hold a fresh, complete candidate trial (fingerprint matches the
  current capacity).  The trial results are promoted onto those plans and the
  singleton rollout gate flips the active profile together.  If any group is
  not fully arrangable, or the trial is still interrupted, the gate stays on
  legacy.
* ``reconcile`` recreates missing trial rows and re-enqueues lost jobs; the
  worker runs it at startup and periodically, so a restarted trial resumes
  without ever switching early.
"""

import hashlib
import json
import secrets
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from core.errors import DomainError
from core.jobs import enqueue
from domain.catalog import slots_for_day
from domain.cohorts import by_code
from domain.contracts import PlanState
from domain.itinerary_search import plan_slots
from domain.plans import plan_record
from domain.weights import (
    CANDIDATE_LABEL,
    CANDIDATE_PROFILE_CODE,
    CANDIDATE_WEIGHTS,
    LEGACY_PROFILE_CODE,
    RecommendationWeights,
    weights_from_row,
)

TRIAL_JOB_KIND = "wild_weight_trial"
ROLLOUT_ROW_ID = 1
_TRIAL_STATES_OPEN = ("pending", "queued", "ready", "shortfall", "stale")
_TRIAL_STATES_NEED_COMPUTE = ("pending", "stale")


# ---------------------------------------------------------------------------
# Weight profiles and the singleton gate
# ---------------------------------------------------------------------------

def get_rollout(conn, *, lock: bool = False) -> dict:
    query = "SELECT * FROM wild_weight_rollout WHERE id=%s"
    if lock:
        query += " FOR UPDATE"
    row = conn.execute(query, (ROLLOUT_ROW_ID,)).fetchone()
    if row is None:  # pragma: no cover - migration always seeds the row
        raise DomainError(500, "权重切换状态未初始化")
    return row


def get_profile(conn, code: str) -> dict:
    row = conn.execute(
        "SELECT * FROM wild_weight_profiles WHERE code=%s", (code,),
    ).fetchone()
    if row is None:
        raise DomainError(404, f"权重版本不存在：{code}")
    return row


def get_profile_or_none(conn, code: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM wild_weight_profiles WHERE code=%s", (code,),
    ).fetchone()


def upsert_profile(
    conn, *, code: str, label: str | None, weights: RecommendationWeights,
    actor: int | None, origin: str = "submitted",
) -> dict:
    """Create or update a candidate weight profile without starting a trial."""
    rollout = get_rollout(conn)
    if rollout["phase"] == "trialing" and rollout["candidate_code"] == code:
        raise DomainError(409, "该权重版本正在试算中，不能修改系数；请新建版本或先中止试算")
    existing = get_profile_or_none(conn, code)
    profile_label = label or (existing["label"] if existing else f"权重版本 {code}")
    if existing is None:
        conn.execute(
            """INSERT INTO wild_weight_profiles(code, label, weights, origin, state, created_by)
               VALUES (%s, %s, %s, %s, 'candidate', %s)""",
            (code, profile_label, Jsonb(weights.as_dict()), origin, actor),
        )
    else:
        conn.execute(
            """UPDATE wild_weight_profiles
               SET label=%s, weights=%s, origin=%s,
                   created_by=COALESCE(created_by, %s)
               WHERE code=%s""",
            (profile_label, Jsonb(weights.as_dict()), origin, actor, code),
        )
    return profile_public(get_profile(conn, code))


def active_weights(conn) -> tuple[str, RecommendationWeights]:
    """The profile every new planning job must use right now."""
    rollout = get_rollout(conn)
    profile = get_profile(conn, rollout["active_code"])
    return profile["code"], weights_from_row(profile["weights"])


def profile_public(row: dict) -> dict:
    return {
        "code": row["code"],
        "label": row["label"],
        "weights": dict(row["weights"]),
        "origin": row["origin"],
        "state": row["state"],
        "created_at": row["created_at"],
        "activated_at": row["activated_at"],
    }


# ---------------------------------------------------------------------------
# Capacity fingerprint
# ---------------------------------------------------------------------------

def fingerprint_from_slots(slots: list[dict]) -> str:
    """Stable hash of the capacity-relevant state of a day's slots."""
    payload = [
        {
            "code": slot["code"],
            "remaining": int(slot["remaining"]),
            "open": bool(slot["open"]),
        }
        for slot in sorted(slots, key=lambda item: item["code"])
    ]
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def day_fingerprint(conn, day) -> str:
    return fingerprint_from_slots(slots_for_day(conn, day))


# ---------------------------------------------------------------------------
# Gate evaluation
# ---------------------------------------------------------------------------

def evaluate_gate(conn, *, lock: bool = False) -> dict:
    """Check every plan currently awaiting review against the candidate trial."""
    rollout = get_rollout(conn)
    code = rollout["candidate_code"]

    sql = """
        SELECT p.id AS plan_id, p.cohort_code, p.state AS plan_state,
               c.session_day, c.lesson_count
        FROM wild_plans p
        JOIN wild_cohorts c ON c.code = p.cohort_code
        WHERE p.state = 'review'
        ORDER BY p.id
    """
    if lock:
        sql += " FOR UPDATE OF p"
    review_plans = conn.execute(sql).fetchall()

    fingerprints: dict = {}
    ready_plans: list[dict] = []
    blockers: list[dict] = []

    for plan in review_plans:
        day = plan["session_day"]
        if day not in fingerprints:
            fingerprints[day] = day_fingerprint(conn, day)
        current_fp = fingerprints[day]
        base = {"plan_id": plan["plan_id"], "cohort_code": plan["cohort_code"]}

        trial = None
        if code is not None:
            trial = conn.execute(
                "SELECT * FROM wild_plan_trials WHERE plan_id=%s AND profile_code=%s",
                (plan["plan_id"], code),
            ).fetchone()

        if trial is None:
            blockers.append({**base, "reason": "missing_trial",
                             "detail": "该待审课单尚未纳入本次新版试算"})
            continue
        if trial["status"] == "shortfall" or not trial["complete"]:
            ranking = trial["ranking"] if isinstance(trial["ranking"], dict) else {}
            blockers.append({
                **base, "trial_id": trial["id"], "reason": "shortfall",
                "detail": "按最新余位与新版权重排不满请求节数，不能切换",
                "instruction": ranking.get("instruction"),
            })
            continue
        if trial["status"] in ("pending", "queued", "stale"):
            blockers.append({
                **base, "trial_id": trial["id"], "reason": f"trial_{trial['status']}",
                "detail": "新版试算尚未在最新余位下完成",
            })
            continue
        if trial["status"] != "ready":
            blockers.append({**base, "trial_id": trial["id"], "reason": trial["status"],
                             "detail": "试算状态不满足切换条件"})
            continue
        if trial["capacity_fingerprint"] != current_fp:
            blockers.append({**base, "trial_id": trial["id"], "reason": "capacity_changed",
                             "detail": "试算后余位发生变化，受影响试算需按最新余位重算"})
            continue

        ready_plans.append({
            **base, "trial_id": trial["id"], "fingerprint": current_fp,
        })

    return {
        "all_ready": not blockers,
        "review_total": len(review_plans),
        "ready_total": len(ready_plans),
        "ready_plans": ready_plans,
        "blockers": blockers,
    }


def trial_counts(conn, profile_code: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, count(*) AS n FROM wild_plan_trials WHERE profile_code=%s GROUP BY status",
        (profile_code,),
    ).fetchall()
    return {row["status"]: int(row["n"]) for row in rows}


def rollout_status(conn) -> dict:
    rollout = get_rollout(conn)
    active = get_profile(conn, rollout["active_code"])
    candidate = (
        get_profile(conn, rollout["candidate_code"])
        if rollout["candidate_code"] is not None else None
    )
    profiles = [
        profile_public(row)
        for row in conn.execute(
            "SELECT * FROM wild_weight_profiles ORDER BY created_at, code",
        ).fetchall()
    ]
    gate = evaluate_gate(conn) if rollout["phase"] == "trialing" else None
    counts = trial_counts(conn, rollout["candidate_code"]) if candidate else {}
    return {
        "phase": rollout["phase"],
        "active": profile_public(active),
        "candidate": profile_public(candidate) if candidate else None,
        "batch": rollout["trial_batch"],
        "started_at": rollout["started_at"],
        "cutover_at": rollout["cutover_at"],
        "aborted_at": rollout["aborted_at"],
        "trial_counts": counts,
        "gate": gate,
        "profiles": profiles,
    }


# ---------------------------------------------------------------------------
# Starting a trial batch
# ---------------------------------------------------------------------------

def _target_review_plans(conn, plan_ids: list[int] | None) -> list[dict]:
    if plan_ids:
        plans = conn.execute(
            "SELECT id, cohort_code, state FROM wild_plans WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
            (list(plan_ids),),
        ).fetchall()
        found = {row["id"] for row in plans}
        missing = [pid for pid in plan_ids if pid not in found]
        if missing:
            raise DomainError(404, f"未找到课单：{missing}")
        not_review = [row["id"] for row in plans if row["state"] != PlanState.REVIEW.value]
        if not_review:
            raise DomainError(
                409, f"只有待审(review)课单可以试算，以下课单不是待审状态：{not_review}",
            )
        return plans

    return conn.execute(
        "SELECT id, cohort_code, state FROM wild_plans WHERE state = 'review' ORDER BY id FOR UPDATE",
    ).fetchall()


def start_trial(
    conn,
    *,
    weights: RecommendationWeights | None,
    profile_code: str | None,
    label: str | None,
    plan_ids: list[int] | None,
    actor: int | None,
) -> dict:
    rollout = get_rollout(conn, lock=True)
    if rollout["phase"] == "trialing":
        raise DomainError(409, "新版权重试算正在进行；请等待全部待审课单算齐，或先中止本次试算")
    if rollout["phase"] == "switched":
        raise DomainError(409, "新版权重已经切换生效；如需再次调整请另建权重版本")

    code = profile_code or CANDIDATE_PROFILE_CODE
    if code == rollout["active_code"] and rollout["phase"] == "stable":
        raise DomainError(409, "不能对当前生效的权重版本本身启动试算；请提交新权重或使用新的版本编号")

    existing = get_profile_or_none(conn, code)
    if weights is not None:
        # Explicit coefficients win and define (or replace) the candidate.
        chosen = weights
        profile_label = label or (existing["label"] if existing else CANDIDATE_LABEL)
        origin = "submitted"
    elif existing is not None:
        # Reference a profile configured earlier (or reuse an aborted batch):
        # keep its stored coefficients instead of overwriting them.
        chosen = weights_from_row(existing["weights"])
        profile_label = label or existing["label"]
        origin = existing["origin"]
    else:
        chosen = CANDIDATE_WEIGHTS
        profile_label = label or CANDIDATE_LABEL
        origin = "builtin"

    if existing is None:
        conn.execute(
            """INSERT INTO wild_weight_profiles(code, label, weights, origin, state, created_by)
               VALUES (%s, %s, %s, %s, 'candidate', %s)""",
            (code, profile_label, Jsonb(chosen.as_dict()), origin, actor),
        )
    else:
        conn.execute(
            """UPDATE wild_weight_profiles
               SET label=%s, weights=%s, origin=%s, state='candidate',
                   created_by=COALESCE(created_by, %s), activated_at=NULL
               WHERE code=%s""",
            (profile_label, Jsonb(chosen.as_dict()), origin, actor, code),
        )

    plans = _target_review_plans(conn, plan_ids)
    if not plans:
        raise DomainError(409, "当前没有待审(review)课单，无法开始权重试算")

    batch = (
        "trial-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        + "-" + secrets.token_hex(3)
    )
    conn.execute(
        """UPDATE wild_weight_rollout
           SET phase='trialing', candidate_code=%s, trial_batch=%s,
               started_at=now(), cutover_at=NULL, aborted_at=NULL, updated_at=now()
           WHERE id=%s""",
        (code, batch, ROLLOUT_ROW_ID),
    )

    trials = []
    for plan in plans:
        trial = conn.execute(
            "SELECT id FROM wild_plan_trials WHERE plan_id=%s AND profile_code=%s",
            (plan["id"], code),
        ).fetchone()
        if trial is not None:
            trial_id = trial["id"]
            conn.execute(
                """UPDATE wild_plan_trials
                   SET batch=%s, status='pending', complete=false,
                       capacity_fingerprint=NULL, selected='[]'::jsonb, ranking=NULL,
                       job_id=NULL, attempts=0, error=NULL, computed_at=NULL, updated_at=now()
                   WHERE id=%s""",
                (batch, trial_id),
            )
        else:
            trial_id = conn.execute(
                """INSERT INTO wild_plan_trials(plan_id, profile_code, batch, status)
                   VALUES (%s, %s, %s, 'pending') RETURNING id""",
                (plan["id"], code, batch),
            ).fetchone()["id"]

        job = enqueue(conn, TRIAL_JOB_KIND, {"trial_id": trial_id})
        conn.execute(
            "UPDATE wild_plan_trials SET job_id=%s, updated_at=now() WHERE id=%s",
            (job["id"], trial_id),
        )
        trials.append({
            "plan_id": plan["id"],
            "cohort_code": plan["cohort_code"],
            "trial_id": trial_id,
            "job": {"id": job["id"], "kind": job["kind"], "status": job["status"]},
        })

    return {
        "phase": "trialing",
        "batch": batch,
        "profile": profile_public(get_profile(conn, code)),
        "trial_count": len(trials),
        "trials": trials,
        "message": "试算已排队；算齐前编排与确认仍使用旧版权重",
    }


# ---------------------------------------------------------------------------
# Worker calculation
# ---------------------------------------------------------------------------

def run_trial(conn, payload: dict) -> dict:
    trial_id = payload["trial_id"]
    trial = conn.execute(
        "SELECT * FROM wild_plan_trials WHERE id=%s FOR UPDATE", (trial_id,),
    ).fetchone()
    if trial is None:
        raise DomainError(404, f"试算记录不存在：{trial_id}")
    if trial["status"] in ("promoted", "superseded"):
        return {"trial_id": trial_id, "status": trial["status"], "skipped": True}

    profile = get_profile(conn, trial["profile_code"])
    weights = weights_from_row(profile["weights"])

    plan = plan_record(conn, trial["plan_id"], lock=True)
    group = by_code(conn, plan["cohort_code"])
    slots = slots_for_day(conn, group["session_day"])
    fingerprint = fingerprint_from_slots(slots)

    path, summary = plan_slots(slots, group, weights)
    complete = len(path) == group["lesson_count"]
    selected = [
        {"code": slot["code"], "position": position, "relevance": slot["relevance"]}
        for position, slot in enumerate(path, start=1)
    ]
    status = "ready" if complete else "shortfall"

    conn.execute(
        """UPDATE wild_plan_trials
           SET status=%s, complete=%s, capacity_fingerprint=%s, selected=%s, ranking=%s,
               attempts=attempts+1, error=NULL, computed_at=now(), updated_at=now()
           WHERE id=%s""",
        (status, complete, fingerprint, Jsonb(selected), Jsonb(summary), trial_id),
    )
    return {
        "trial_id": trial_id,
        "plan_id": plan["id"],
        "profile_code": profile["code"],
        "state": status,
        "complete": complete,
        "selected": [item["code"] for item in selected],
    }


# ---------------------------------------------------------------------------
# Capacity-change invalidation and recovery reconciliation
# ---------------------------------------------------------------------------

def _queued_trial_job(conn, trial_id: int) -> dict | None:
    return conn.execute(
        """SELECT id FROM jobs
           WHERE kind=%s AND status='queued' AND payload->>'trial_id' = %s
           ORDER BY id DESC LIMIT 1""",
        (TRIAL_JOB_KIND, str(trial_id)),
    ).fetchone()


def _enqueue_trial_job(conn, trial_id: int) -> dict:
    job = enqueue(conn, TRIAL_JOB_KIND, {"trial_id": trial_id})
    conn.execute(
        "UPDATE wild_plan_trials SET job_id=%s, updated_at=now() WHERE id=%s",
        (job["id"], trial_id),
    )
    return job


def invalidate_for_slot_codes(conn, codes: list[str]) -> int:
    """Mark trials on the affected visit days stale and queue recomputation."""
    if not codes:
        return 0
    rollout = conn.execute("SELECT * FROM wild_weight_rollout WHERE id=%s", (ROLLOUT_ROW_ID,)).fetchone()
    if rollout is None or rollout["phase"] != "trialing" or rollout["candidate_code"] is None:
        return 0

    days = [
        row["session_day"]
        for row in conn.execute(
            "SELECT DISTINCT session_day FROM wild_slots WHERE code = ANY(%s)",
            (list(codes),),
        ).fetchall()
    ]
    if not days:
        return 0

    affected = conn.execute(
        """SELECT t.id
           FROM wild_plan_trials t
           JOIN wild_plans p ON p.id = t.plan_id
           JOIN wild_cohorts c ON c.code = p.cohort_code
           WHERE t.profile_code = %s
             AND t.status = ANY(%s)
             AND c.session_day = ANY(%s)
           FOR UPDATE OF t""",
        (rollout["candidate_code"], list(_TRIAL_STATES_OPEN), days),
    ).fetchall()

    count = 0
    for row in affected:
        trial_id = row["id"]
        conn.execute(
            "UPDATE wild_plan_trials SET status='stale', error=NULL, updated_at=now() WHERE id=%s",
            (trial_id,),
        )
        if _queued_trial_job(conn, trial_id) is None:
            _enqueue_trial_job(conn, trial_id)
        count += 1
    return count


def reconcile(conn) -> dict:
    """Resume interrupted trials: backfill missing rows and lost jobs."""
    rollout = get_rollout(conn)
    if rollout["phase"] != "trialing" or rollout["candidate_code"] is None:
        return {"created": 0, "enqueued": 0, "unfinished": 0}

    code = rollout["candidate_code"]
    batch = rollout["trial_batch"] or "trial-recovered"

    # Plans that reached review after the batch started (e.g. queued jobs that
    # finished while the trial was running) join the same gate.
    review_plans = conn.execute(
        "SELECT id FROM wild_plans WHERE state='review' ORDER BY id",
    ).fetchall()
    created = 0
    for plan in review_plans:
        exists = conn.execute(
            "SELECT 1 FROM wild_plan_trials WHERE plan_id=%s AND profile_code=%s",
            (plan["id"], code),
        ).fetchone()
        if exists is None:
            conn.execute(
                """INSERT INTO wild_plan_trials(plan_id, profile_code, batch, status)
                   VALUES (%s, %s, %s, 'pending')""",
                (plan["id"], code, batch),
            )
            created += 1

    unfinished = conn.execute(
        "SELECT id FROM wild_plan_trials WHERE profile_code=%s AND status = ANY(%s)",
        (code, list(_TRIAL_STATES_NEED_COMPUTE)),
    ).fetchall()
    enqueued = 0
    for row in unfinished:
        trial_id = row["id"]
        if _queued_trial_job(conn, trial_id) is None:
            _enqueue_trial_job(conn, trial_id)
            enqueued += 1

    return {"created": created, "enqueued": enqueued, "unfinished": len(unfinished)}


# ---------------------------------------------------------------------------
# Cutover and abort
# ---------------------------------------------------------------------------

def cutover(conn, *, actor: int | None = None) -> dict:
    rollout = get_rollout(conn, lock=True)
    if rollout["phase"] != "trialing":
        raise DomainError(409, f"当前权重阶段为 {rollout['phase']}，只有进行中的试算可以切换到新版")

    gate = evaluate_gate(conn, lock=True)
    if not gate["all_ready"]:
        raise DomainError(409, "仍有待审课单未在最新余位下排齐，本次不切换，继续沿用旧版权重")

    code = rollout["candidate_code"]
    profile = get_profile(conn, code)
    days = sorted({_day_for(conn, item["cohort_code"]) for item in gate["ready_plans"]})

    # Serialize against booking/release capacity writes on the affected days.
    if days:
        conn.execute(
            "SELECT code FROM wild_slots WHERE session_day = ANY(%s) ORDER BY code FOR UPDATE",
            (days,),
        )

    promoted = []
    for item in gate["ready_plans"]:
        plan_id = item["plan_id"]
        trial = conn.execute(
            "SELECT * FROM wild_plan_trials WHERE id=%s FOR UPDATE", (item["trial_id"],),
        ).fetchone()
        plan = plan_record(conn, plan_id, lock=True)
        if plan["state"] != PlanState.REVIEW.value:
            raise DomainError(409, f"课单 {plan_id} 已离开待审状态，切换中止")
        # The state machine only writes reservations together with the
        # review->booked transition (release keeps the rows but moves the plan
        # to 'released'), so a review plan must have none.  Checking the
        # history also keeps the slot replacement clear of the reservation FK.
        reservation_count = conn.execute(
            "SELECT count(*) AS n FROM wild_reservations WHERE plan_id=%s",
            (plan_id,),
        ).fetchone()["n"]
        if reservation_count:
            raise DomainError(409, f"课单 {plan_id} 存在占位记录，不能替换推荐班次，切换中止")
        if trial["status"] != "ready":
            raise DomainError(409, f"课单 {plan_id} 的试算状态为 {trial['status']}，切换中止")
        current_fp = day_fingerprint(conn, _day_for(conn, plan["cohort_code"]))
        if trial["capacity_fingerprint"] != current_fp:
            conn.execute(
                "UPDATE wild_plan_trials SET status='stale', updated_at=now() WHERE id=%s",
                (trial["id"],),
            )
            if _queued_trial_job(conn, trial["id"]) is None:
                _enqueue_trial_job(conn, trial["id"])
            raise DomainError(409, f"课单 {plan_id} 的余位在切换前发生变化，已按最新余位重新试算")

        selected = trial["selected"]
        if not isinstance(selected, list):
            selected = json.loads(selected)

        # Review plans never hold reservations, so replacing their shadow slots
        # is safe; delete/insert keeps position and per-slot fit scores.
        conn.execute("DELETE FROM wild_plan_slots WHERE plan_id=%s", (plan_id,))
        for slot in selected:
            conn.execute(
                """INSERT INTO wild_plan_slots(plan_id, slot_code, position, relevance)
                   VALUES (%s, %s, %s, %s)""",
                (plan_id, slot["code"], slot["position"], slot["relevance"]),
            )
        conn.execute(
            """UPDATE wild_plans
               SET ranking=%s, weight_profile_code=%s, weights=%s
               WHERE id=%s""",
            (Jsonb(trial["ranking"]), code, Jsonb(dict(profile["weights"])), plan_id),
        )
        conn.execute(
            "UPDATE wild_plan_trials SET status='promoted', updated_at=now() WHERE id=%s",
            (trial["id"],),
        )
        promoted.append({
            "plan_id": plan_id,
            "cohort_code": plan["cohort_code"],
            "trial_id": trial["id"],
            "selected": [slot["code"] for slot in selected],
        })

    conn.execute(
        "UPDATE wild_weight_profiles SET state='active', activated_at=now() WHERE code=%s",
        (code,),
    )
    conn.execute(
        "UPDATE wild_weight_profiles SET state='retired' WHERE code=%s AND code <> %s",
        (LEGACY_PROFILE_CODE, code),
    )
    conn.execute(
        """UPDATE wild_weight_rollout
           SET phase='switched', active_code=%s, cutover_at=now(), updated_at=now()
           WHERE id=%s""",
        (code, ROLLOUT_ROW_ID),
    )
    return {
        "phase": "switched",
        "active_code": code,
        "cutover_at": conn.execute("SELECT now() AS t").fetchone()["t"],
        "promoted_count": len(promoted),
        "promoted": promoted,
        "message": "待审课单已一起切换到新版权重；排队与新接团体自此刻起使用新版",
    }


def _day_for(conn, cohort_code: str):
    return conn.execute(
        "SELECT session_day FROM wild_cohorts WHERE code=%s", (cohort_code,),
    ).fetchone()["session_day"]


def abort_trial(conn, *, actor: int | None = None) -> dict:
    rollout = get_rollout(conn, lock=True)
    if rollout["phase"] != "trialing":
        raise DomainError(409, f"当前权重阶段为 {rollout['phase']}，没有进行中的试算可中止")
    code = rollout["candidate_code"]
    conn.execute(
        """UPDATE wild_plan_trials SET status='superseded', updated_at=now()
           WHERE profile_code=%s AND status = ANY(%s)""",
        (code, list(_TRIAL_STATES_OPEN)),
    )
    conn.execute(
        """UPDATE wild_weight_rollout
           SET phase='aborted', aborted_at=now(), updated_at=now() WHERE id=%s""",
        (ROLLOUT_ROW_ID,),
    )
    return {
        "phase": "aborted",
        "active_code": rollout["active_code"],
        "candidate_code": code,
        "message": "试算已中止，编排与确认继续使用旧版权重",
    }


# ---------------------------------------------------------------------------
# Read models
# ---------------------------------------------------------------------------

_TRIAL_DETAIL_SQL = """
    SELECT t.id, t.plan_id, t.profile_code, t.batch, t.status, t.complete,
           t.capacity_fingerprint, t.selected, t.ranking, t.job_id, t.attempts,
           t.error, t.created_at, t.updated_at, t.computed_at,
           p.cohort_code, p.state AS plan_state, c.session_day,
           wp.label AS profile_label, wp.weights AS profile_weights, wp.state AS profile_state
    FROM wild_plan_trials t
    JOIN wild_plans p ON p.id = t.plan_id
    JOIN wild_cohorts c ON c.code = p.cohort_code
    JOIN wild_weight_profiles wp ON wp.code = t.profile_code
"""


def list_trials(conn, *, plan_id: int | None = None, status: str | None = None,
                limit: int = 200) -> list[dict]:
    rows = conn.execute(
        _TRIAL_DETAIL_SQL
        + " WHERE (%s::bigint IS NULL OR t.plan_id = %s)"
        + " AND (%s::text IS NULL OR t.status = %s)"
        + " ORDER BY t.id DESC LIMIT %s",
        (plan_id, plan_id, status, status, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def trial_for_plan(conn, plan_id: int) -> dict | None:
    row = conn.execute(
        _TRIAL_DETAIL_SQL + " WHERE t.plan_id = %s ORDER BY t.id DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    return dict(row) if row is not None else None
