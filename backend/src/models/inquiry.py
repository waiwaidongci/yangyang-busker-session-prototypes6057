from uuid import uuid4

from psycopg.types.json import Jsonb


SESSION = "id, run_id, created_by, request_key, question_limit, card_order, plan, created_at"
CARD = (
    "id, session_id, card_id, position, values, answers, spent, state, profile, "
    "decision_answers, decided_at"
)


def create_session(conn, *, run_id, actor_id, request_key, question_limit, card_order, plan):
    return conn.execute(
        f"""INSERT INTO inquiry_sessions(
            id, run_id, created_by, request_key, question_limit, card_order, plan
        ) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(created_by, request_key) DO NOTHING
        RETURNING {SESSION}""",
        (uuid4(), run_id, actor_id, request_key, question_limit, Jsonb(card_order), Jsonb(plan)),
    ).fetchone()


def session_by_key(conn, actor_id, request_key):
    return conn.execute(
        f"SELECT {SESSION} FROM inquiry_sessions WHERE created_by=%s AND request_key=%s",
        (actor_id, request_key),
    ).fetchone()


def session(conn, session_id, lock=False):
    statement = "SELECT * FROM inquiry_sessions WHERE id=%s" + (" FOR UPDATE" if lock else "")
    return conn.execute(statement, (session_id,)).fetchone()


def update_plan(conn, session_id, order, plan):
    conn.execute(
        "UPDATE inquiry_sessions SET card_order=%s, plan=%s WHERE id=%s",
        (Jsonb(order), Jsonb(plan), session_id),
    )


def insert_cards(conn, session_id, cards):
    for position, card in enumerate(cards):
        conn.execute(
            "INSERT INTO inquiry_cards(id, session_id, card_id, position, values) VALUES (%s,%s,%s,%s,%s)",
            (uuid4(), session_id, card["id"], position,
             Jsonb({field: card[field] for field in card if field != "id"})),
        )


def cards_for(conn, session_id, lock=False):
    statement = f"SELECT {CARD} FROM inquiry_cards WHERE session_id=%s ORDER BY position"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (session_id,)).fetchall()


def card(conn, session_id, card_id, lock=False):
    statement = f"SELECT {CARD} FROM inquiry_cards WHERE session_id=%s AND card_id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (session_id, card_id)).fetchone()


def update_card_answers(conn, card_id, answers, spent):
    conn.execute(
        "UPDATE inquiry_cards SET answers=%s, spent=%s WHERE id=%s",
        (Jsonb(answers), Jsonb(spent), card_id),
    )


def save_card(conn, card_id, *, state, profile, decision_answers, decided):
    return conn.execute(
        """UPDATE inquiry_cards SET state=%s, profile=%s, decision_answers=%s,
        decided_at=CASE WHEN %s THEN COALESCE(decided_at, now()) ELSE NULL END
        WHERE id=%s RETURNING id""",
        (state, profile, Jsonb(decision_answers) if decision_answers is not None else None, decided, card_id),
    ).fetchone()


def active_stops(conn, session_id):
    return {row["field"] for row in conn.execute(
        "SELECT field FROM inquiry_stops WHERE session_id=%s", (session_id,),
    )}


def add_stop(conn, session_id, field, actor_id):
    return conn.execute(
        """INSERT INTO inquiry_stops(session_id, field, actor_id) VALUES (%s,%s,%s)
        ON CONFLICT(session_id, field) DO NOTHING RETURNING id""",
        (session_id, field, actor_id),
    ).fetchone()


def event_by_key(conn, session_id, request_key):
    if request_key is None:
        return None
    return conn.execute(
        "SELECT * FROM inquiry_events WHERE session_id=%s AND request_key=%s",
        (session_id, request_key),
    ).fetchone()


def record_event(conn, *, session_id, event_type, card_id, request_key, payload, actor_id, outcome=None):
    return conn.execute(
        """INSERT INTO inquiry_events(session_id, event_type, card_id, request_key, payload, outcome, actor_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
        (session_id, event_type, card_id, request_key, Jsonb(payload),
         Jsonb(outcome or {}), actor_id),
    ).fetchone()


def events(conn, session_id, limit, offset):
    return conn.execute(
        """SELECT e.id, e.event_type, e.card_id, e.request_key, e.payload, e.outcome,
            e.created_at, u.username AS actor
        FROM inquiry_events e LEFT JOIN users u ON u.id=e.actor_id
        WHERE e.session_id=%s ORDER BY e.id DESC LIMIT %s OFFSET %s""",
        (session_id, limit, offset),
    ).fetchall()
