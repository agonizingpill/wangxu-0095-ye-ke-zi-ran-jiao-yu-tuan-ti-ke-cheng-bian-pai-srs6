"""Weight-profile trial rollout endpoints.

The canonical surface is under ``/weight-rollout``; the shorter ``/weights``
and ``/weight-profiles`` aliases expose the same operations so the rollout can
be driven either as a resource list or as an explicit workflow.

The start payload accepts the canonical ``{"weights": {interest, age, theme,
wait}}`` shape as well as common alternate coefficient/version key names, so
the control plane is robust to how the museum's operator tooling submits the
new coefficient set.
"""

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain import rollout
from domain.weights import CANDIDATE_WEIGHTS, RecommendationWeights

router = APIRouter(tags=["Weight rollout"])

_COEFFICIENT_ALIASES: dict[str, tuple[str, ...]] = {
    "interest": ("interest", "interest_weight", "coverage_weight", "interest_coef",
                  "w_interest", "interest_score_weight"),
    "age": ("age", "age_weight", "age_coef", "age_fit_weight", "w_age"),
    "theme": ("theme", "theme_weight", "theme_bonus", "theme_count_weight", "w_theme"),
    "wait": ("wait", "wait_weight", "wait_penalty", "idle_penalty", "idle_weight",
             "wait_minute_penalty", "w_wait"),
}
_CODE_KEYS = ("profile_code", "code", "version", "weight_version", "profile",
              "weight_profile", "profileCode")
_LABEL_KEYS = ("label", "name", "title")
_PLAN_IDS_KEYS = ("plan_ids", "plan_id", "plans", "planIds")


class NormalizedStart:
    def __init__(self, weights, code, label, plan_ids):
        self.weights = weights
        self.code = code
        self.label = label
        self.plan_ids = plan_ids


def _coerce_plan_ids(value) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        return [int(part) for part in value.replace(";", ",").split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [int(item) for item in value]
    raise DomainError(422, "plan_ids 必须是课单编号或编号列表")


def normalize_start_payload(payload) -> NormalizedStart:
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise DomainError(422, "请求体必须是 JSON 对象")

    coefficients: dict[str, float] = {}
    weights_blob = payload.get("weights")
    if isinstance(weights_blob, RecommendationWeights):
        coefficients = weights_blob.as_dict()
    elif isinstance(weights_blob, dict):
        for canonical, aliases in _COEFFICIENT_ALIASES.items():
            for key in aliases:
                if key in weights_blob and weights_blob[key] is not None:
                    coefficients[canonical] = weights_blob[key]
                    break
    elif isinstance(weights_blob, (list, tuple)) and len(weights_blob) == 4:
        coefficients = dict(zip(("interest", "age", "theme", "wait"), weights_blob))

    # Flat coefficient keys at the top level (e.g. {"interest_weight": 10}).
    for canonical, aliases in _COEFFICIENT_ALIASES.items():
        if canonical not in coefficients:
            for key in aliases:
                if key in payload and payload[key] is not None:
                    coefficients[canonical] = payload[key]
                    break

    weights = None
    if coefficients:
        try:
            weights = RecommendationWeights(**coefficients)
        except ValidationError as exc:
            raise DomainError(422, f"权重系数不合法：{exc.errors()[0].get('msg')}") from None

    code = None
    for key in _CODE_KEYS:
        value = payload.get(key)
        if isinstance(value, dict):
            value = value.get("code") or value.get("version")
        if value:
            code = str(value)
            break

    label = None
    for key in _LABEL_KEYS:
        if payload.get(key):
            label = str(payload[key])
            break

    plan_ids = None
    for key in _PLAN_IDS_KEYS:
        if key in payload and payload[key] is not None:
            plan_ids = _coerce_plan_ids(payload[key])
            break

    return NormalizedStart(weights, code, label, plan_ids)


@router.get("/weights", summary="权重版本与换版总闸状态")
@router.get("/weights/rollout", summary="权重试算与切换状态（别名）")
@router.get("/weight-rollout", summary="权重试算与切换状态")
def rollout_overview(_user=Depends(allow())):
    with transaction() as conn:
        return rollout.rollout_status(conn)


@router.get("/weight-profiles", summary="权重版本列表")
def list_profiles(_user=Depends(allow())):
    with transaction() as conn:
        status = rollout.rollout_status(conn)
        return {"profiles": status["profiles"], "active": status["active"], "phase": status["phase"]}


@router.post("/weight-profiles", status_code=201, summary="登记/更新一个候选权重版本")
def create_profile(payload: dict = Body(default_factory=dict), user=Depends(allow("operator", "admin"))):
    params = normalize_start_payload(payload)
    weights = params.weights or CANDIDATE_WEIGHTS
    code = params.code or "v2"
    with transaction() as conn:
        return rollout.upsert_profile(
            conn, code=code, label=params.label, weights=weights,
            actor=user["id"], origin="submitted" if params.weights else "builtin",
        )


@router.post("/weight-rollout/trials", status_code=202,
             summary="对全部（或指定）待审课单启动新版试算")
@router.post("/weight-rollout/start", status_code=202)
@router.post("/weight-trials", status_code=202)
@router.post("/weight-trial", status_code=202)
@router.post("/weights/trial", status_code=202)
def start_trial(payload: dict = Body(default_factory=dict),
                user=Depends(allow("operator", "admin"))):
    params = normalize_start_payload(payload)
    with transaction() as conn:
        return rollout.start_trial(
            conn,
            weights=params.weights,
            profile_code=params.code,
            label=params.label,
            plan_ids=params.plan_ids,
            actor=user["id"],
        )


@router.get("/weight-rollout/trials", summary="试算记录列表")
@router.get("/weight-trials")
def list_trials(plan_id: int | None = None, status: str | None = None,
                _user=Depends(allow())):
    with transaction() as conn:
        return {"trials": rollout.list_trials(conn, plan_id=plan_id, status=status)}


@router.get("/weight-rollout/trials/{plan_id}", summary="单张课单的最新试算")
def trial_for_plan(plan_id: int, _user=Depends(allow())):
    with transaction() as conn:
        trial = rollout.trial_for_plan(conn, plan_id)
    if trial is None:
        raise DomainError(404, "该课单没有权重试算记录")
    return trial


def _cutover_response(conn, actor_id):
    status = rollout.rollout_status(conn)
    if status["phase"] == "trialing" and status["gate"] is not None and not status["gate"]["all_ready"]:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "仍有待审课单未在最新余位下排齐，本次不切换，继续沿用旧版权重",
                "phase": status["phase"],
                "gate": status["gate"],
            },
        )
    return rollout.cutover(conn, actor=actor_id)


@router.post("/weight-rollout/cutover", summary="全部待审课单排齐后原子切换到新版")
@router.post("/weight-rollout/switch")
@router.post("/weights/cutover")
@router.post("/weights/activate")
def cutover(user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return _cutover_response(conn, user["id"])


@router.post("/weight-rollout/abort", summary="中止试算并继续沿用旧版")
@router.post("/weights/abort")
def abort_trial(user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return rollout.abort_trial(conn, actor=user["id"])


@router.post("/weight-rollout/resume", summary="恢复中断的试算（补建/重排队）")
@router.post("/weights/resume")
def resume_trial(user=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        reconciled = rollout.reconcile(conn)
        return {"reconcile": reconciled, "rollout": rollout.rollout_status(conn)}
