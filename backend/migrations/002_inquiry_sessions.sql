-- Patrol inquiry sessions: decide an approved session profile from partial
-- category answers, reusing the approved prototypes and the original holdout
-- cards as the question-order sample.  Confirmed answers and venue stop
-- instructions are journaled so their application order is reproducible and
-- handed-off decisions stay readable.

CREATE TABLE inquiry_sessions (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    created_by uuid NOT NULL REFERENCES users(id),
    request_key text NOT NULL,
    question_limit integer NOT NULL CHECK (question_limit BETWEEN 0 AND 5),
    card_order jsonb NOT NULL CHECK (jsonb_typeof(card_order) = 'array'),
    plan jsonb NOT NULL CHECK (jsonb_typeof(plan) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (created_by, request_key)
);
CREATE INDEX inquiry_sessions_run ON inquiry_sessions (run_id, id DESC);

CREATE TABLE inquiry_cards (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES inquiry_sessions(id) ON DELETE CASCADE,
    card_id text NOT NULL,
    position integer NOT NULL,
    values jsonb NOT NULL CHECK (jsonb_typeof(values) = 'object'),
    answers jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(answers) = 'object'),
    spent jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(spent) = 'object'),
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open','finalised')),
    profile text,
    decision_answers jsonb,
    decided_at timestamptz,
    UNIQUE (session_id, card_id),
    UNIQUE (session_id, position),
    CHECK ((state = 'finalised') = (profile IS NOT NULL AND decided_at IS NOT NULL))
);
CREATE INDEX inquiry_cards_session ON inquiry_cards (session_id, position);

-- A venue stop: one category item may no longer be asked in this session.
CREATE TABLE inquiry_stops (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES inquiry_sessions(id) ON DELETE CASCADE,
    field text NOT NULL,
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_id, field)
);

-- Confirmation ledger: answers and stops take effect in this row order, and a
-- retried request key replays the same confirmation instead of spending again.
-- ``outcome`` snapshots the decision this confirmation produced (profile, the
-- answers used and the remaining budget) so a later stop cannot rewrite what
-- was already handed off.
CREATE TABLE inquiry_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES inquiry_sessions(id) ON DELETE CASCADE,
    event_type text NOT NULL CHECK (event_type IN ('answer','stop')),
    card_id text,
    request_key text,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    outcome jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(outcome) = 'object'),
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_id, request_key)
);
CREATE INDEX inquiry_events_session ON inquiry_events (session_id, id);
