"""Recommendation weight profiles.

The scoring formulas live in ``domain.relevance`` (per-slot educational fit)
and ``domain.itinerary_search`` (feasible-timetable rerank).  The museum can
trial a new coefficient set against the pending-review orders and only promote
it once every pending order has a complete new-version arrangement.

``LEGACY_WEIGHTS`` must reproduce the historical hard-coded coefficients so
that plans calculated before the rollout keep their exact scores.
"""

from pydantic import BaseModel, Field


class RecommendationWeights(BaseModel):
    """Coefficients of the recommendation scoring formulas.

    ``interest`` multiplies the covered-tag ratio (0..1).
    ``age`` is the numerator of the age-midpoint distance term.
    ``theme`` is the bonus per distinct theme in a timetable.
    ``wait`` is the penalty per unused transition/idle minute.
    """

    interest: float = Field(gt=0, le=100)
    age: float = Field(ge=0, le=10)
    theme: float = Field(ge=0, le=100)
    wait: float = Field(ge=0, le=1)

    def as_dict(self) -> dict[str, float]:
        return {
            "interest": float(self.interest),
            "age": float(self.age),
            "theme": float(self.theme),
            "wait": float(self.wait),
        }


LEGACY_PROFILE_CODE = "legacy"
LEGACY_LABEL = "现行权重（兴趣覆盖 8 / 年龄 0.6；主题 5 / 等候 0.035）"

# The built-in candidate the museum trials when no explicit coefficient set is
# submitted.  It leans harder on tag coverage and softens the theme-variety
# bonus and the waiting penalty, which can reorder the water-themed pair.
CANDIDATE_PROFILE_CODE = "v2"
CANDIDATE_LABEL = "新版权重（兴趣覆盖 10 / 年龄 0.6；主题 2 / 等候 0.02）"

LEGACY_WEIGHTS = RecommendationWeights(interest=8.0, age=0.6, theme=5.0, wait=0.035)
CANDIDATE_WEIGHTS = RecommendationWeights(interest=10.0, age=0.6, theme=2.0, wait=0.02)


def weights_from_row(raw) -> RecommendationWeights:
    """Decode a ``wild_weight_profiles.weights`` jsonb value."""
    if isinstance(raw, RecommendationWeights):
        return raw
    return RecommendationWeights(**dict(raw))


def legacy_snapshot() -> dict[str, float]:
    return LEGACY_WEIGHTS.as_dict()
