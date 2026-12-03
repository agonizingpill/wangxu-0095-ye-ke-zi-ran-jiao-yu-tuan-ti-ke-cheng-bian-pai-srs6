-- 课程推荐权重换版：权重版本、切换总闸与待审课单的新版试算。

CREATE TABLE wild_weight_profiles (
    code text PRIMARY KEY CHECK (code ~ '^[a-z0-9][a-z0-9_-]{0,31}$'),
    label text NOT NULL CHECK (char_length(label) BETWEEN 1 AND 80),
    weights jsonb NOT NULL,
    origin text NOT NULL DEFAULT 'submitted'
        CHECK (origin IN ('builtin', 'submitted')),
    state text NOT NULL DEFAULT 'candidate'
        CHECK (state IN ('active', 'candidate', 'retired')),
    created_by bigint REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz
);

-- 单行总闸：active_code 是当前编排任务实际使用的权重；
-- phase 描述试算生命周期，只有 switched 之后候选版本才成为 active。
CREATE TABLE wild_weight_rollout (
    id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    phase text NOT NULL DEFAULT 'stable'
        CHECK (phase IN ('stable', 'trialing', 'switched', 'aborted')),
    active_code text NOT NULL REFERENCES wild_weight_profiles(code),
    candidate_code text REFERENCES wild_weight_profiles(code),
    trial_batch text,
    started_at timestamptz,
    cutover_at timestamptz,
    aborted_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (phase <> 'trialing' OR candidate_code IS NOT NULL),
    CHECK (phase <> 'switched' OR candidate_code IS NOT NULL)
);

INSERT INTO wild_weight_profiles(code, label, weights, origin, state)
VALUES (
    'legacy',
    '现行权重（兴趣覆盖 8 / 年龄 0.6；主题 5 / 等候 0.035）',
    '{"interest": 8.0, "age": 0.6, "theme": 5.0, "wait": 0.035}'::jsonb,
    'builtin',
    'active'
);

INSERT INTO wild_weight_rollout(id, phase, active_code)
VALUES (1, 'stable', 'legacy');

-- 每张课单定格自己计算时使用的权重版本与系数，保证已确认课单照旧可核对。
ALTER TABLE wild_plans
    ADD COLUMN weight_profile_code text REFERENCES wild_weight_profiles(code),
    ADD COLUMN weights jsonb;

-- 待审课单在候选权重下的影子试算；余位变化会把结果置为 stale 并重算。
CREATE TABLE wild_plan_trials (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id bigint NOT NULL REFERENCES wild_plans(id) ON DELETE CASCADE,
    profile_code text NOT NULL REFERENCES wild_weight_profiles(code),
    batch text NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'queued', 'ready', 'shortfall', 'stale', 'promoted', 'superseded')),
    complete boolean NOT NULL DEFAULT false,
    capacity_fingerprint text,
    selected jsonb NOT NULL DEFAULT '[]'::jsonb,
    ranking jsonb,
    job_id bigint REFERENCES jobs(id),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    computed_at timestamptz,
    UNIQUE (plan_id, profile_code)
);

CREATE INDEX wild_plan_trials_batch ON wild_plan_trials(batch);
CREATE INDEX wild_plan_trials_status ON wild_plan_trials(status);
CREATE INDEX wild_plan_trials_profile ON wild_plan_trials(profile_code, status);
