"""Partial patrol inquiry over an approved run's prototypes and holdout cards.

``POST /api/inquiries`` snapshots an approved run's prototypes and its original
holdout cards, then chooses a question order that finishes as many holdout
cards as possible within the per-card question limit, breaking ties on the
fewest worst questions.  Each card's question budget is that limit.

``POST /api/inquiries/{id}/answers`` records answers a patrol has already
collected.  A card is finalised as soon as its answered fields pin every
possible completion to one approved profile.  Recording an answer spends one
question from that card's budget; the answer is kept even when it does not
finalise the card.

``POST /api/inquiries/{id}/stops`` records a venue instruction that a field may
not be asked.  Answers to that field leave the verdict immediately, but the
questions already spent stay charged; the remaining budget is re-planned over
the fields still askable.  Both answers and stops take effect in confirmation
order (their ledger row order), and repeated writes with the same
``Idempotency-Key`` replay without spending again.

``GET /api/inquiries/{id}/events`` reads back the confirmed writes and the
decisions they produced, so a handed-off verdict and the answers behind it stay
readable.
"""
from src.database import pool
from src.domain import algorithm, inquiry
from src.enums import CardState
from src.errors import Problem
from src.models import audit, inquiry as records, runs


def _profiles(report):
    return [
        {field: prototype[field] for field in inquiry.FIELDS} | {"session_pattern": prototype["session_pattern"]}
        for prototype in report["diagnostics"]["prototypes"]
    ]


def _holdout_cards(report):
    by_id = {record["id"]: record for record in report["artifact"]["records"]}
    holdout = report["diagnostics"].get("holdout_ids")
    if holdout is None:
        holdout = algorithm.holdout_ids(report["artifact"]["records"])
    return [
        {"id": card_id, **{field: by_id[card_id][field] for field in inquiry.FIELDS}}
        for card_id in holdout if card_id in by_id
    ]


def _approved_run(conn, run_id):
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    if run["state"] != "succeeded" or run["report"] is None:
        raise Problem(409, "run_not_complete", "Inquiry requires a successful run.")
    if runs.approved(conn, run_id) is None:
        raise Problem(409, "release_not_approved", "Inquiry requires an approved run.")
    return run


def open_session(run_id, question_limit, card_ids, actor_id, key):
    if key is None:
        raise Problem(400, "idempotency_key_required", "Opening an inquiry requires an Idempotency-Key.")
    with pool.connection() as conn:
        run = _approved_run(conn, run_id)
        existing = records.session_by_key(conn, actor_id, key)
        if existing is not None:
            if existing["run_id"] != run_id or existing["question_limit"] != question_limit:
                raise Problem(409, "request_key_conflict", "That Idempotency-Key already opened another inquiry.")
            return _detail(conn, existing["id"])
        report = run["report"]
        if card_ids is None:
            cards = _holdout_cards(report)
        else:
            known = {record["id"]: record for record in report["artifact"]["records"]}
            unknown = sorted(set(card_ids) - set(known))
            if unknown:
                raise Problem(422, "unknown_cards", "These cards are not part of the batch: " + ", ".join(unknown[:10]))
            cards = [
                {"id": card_id, **{field: known[card_id][field] for field in inquiry.FIELDS}}
                for card_id in card_ids
            ]
        plan = inquiry.plan(_profiles(report), cards, question_limit)
        session = records.create_session(
            conn, run_id=run_id, actor_id=actor_id, request_key=key,
            question_limit=question_limit, card_order=plan["order"], plan=plan,
        )
        if session is None:
            raise Problem(409, "request_key_conflict", "That Idempotency-Key already opened another inquiry.")
        records.insert_cards(conn, session["id"], cards)
        audit.record(conn, actor_id, "inquiry.opened", session["id"], {
            "run_id": str(run_id), "question_limit": question_limit, "order": plan["order"],
            "cards": len(cards), "holdout_sample": card_ids is None,
        })
        return _detail(conn, session["id"])


def _session(conn, session_id, lock=False):
    session = records.session(conn, session_id, lock=lock)
    if session is None:
        raise Problem(404, "inquiry_missing", "Inquiry session was not found.")
    return session


def _detail(conn, session_id):
    session = _session(conn, session_id)
    stops = records.active_stops(conn, session_id)
    cards = []
    for row in records.cards_for(conn, session_id):
        spent = sum(row["spent"].values())
        cards.append({
            "card_id": row["card_id"], "position": row["position"],
            "state": row["state"], "profile": row["profile"],
            "answers": {field: value for field, value in row["answers"].items() if field not in stops},
            "stopped_answers": {field: value for field, value in row["answers"].items() if field in stops},
            "spent_questions": spent,
            "remaining_questions": max(0, session["question_limit"] - spent),
        })
    return {
        "id": session["id"], "run_id": session["run_id"],
        "question_limit": session["question_limit"], "order": session["card_order"],
        "plan": session["plan"], "stopped_fields": sorted(stops),
        "decided": sum(1 for card in cards if card["state"] == CardState.FINALISED.value),
        "open": sum(1 for card in cards if card["state"] == CardState.OPEN.value),
        "cards": cards, "created_at": session["created_at"],
    }


def detail(session_id):
    with pool.connection() as conn:
        return _detail(conn, session_id)


def _rebuild(conn, session, card, stops):
    """Re-derive a card's verdict from its stored answers minus stopped fields.

    Stopped answers leave the verdict but their spend stays charged, so the
    card's remaining budget does not grow when a field is stopped.
    """
    profiles = _profiles(runs.retrieve(conn, session["run_id"])["report"])
    spent = dict(card["spent"])
    live = {field: card["values"][field] for field in card["answers"] if field not in stops}
    label = inquiry.decide(profiles, live)
    return {
        "state": CardState.FINALISED.value if label else CardState.OPEN.value,
        "profile": label, "spent": spent, "live_answers": live,
        "remaining": max(0, session["question_limit"] - sum(spent.values())),
    }


def _store(conn, card, rebuilt):
    return records.save_card(
        conn, card["id"],
        state=rebuilt["state"], profile=rebuilt["profile"],
        decision_answers=rebuilt["live_answers"] if rebuilt["profile"] else None,
        decided=rebuilt["state"] == CardState.FINALISED.value,
    )


def _snapshot(conn, session_id, stops):
    """Decisions (and the live answers behind them) as they stand right now."""
    snapshot = []
    for row in records.cards_for(conn, session_id):
        live = {field: row["values"][field] for field in row["answers"] if field not in stops}
        if row["profile"] is not None:
            snapshot.append({
                "card_id": row["card_id"], "profile": row["profile"],
                "answers": live, "spent_questions": sum(row["spent"].values()),
            })
    return snapshot


def record_answers(session_id, card_id, answers: dict, actor_id, key):
    if key is None:
        raise Problem(400, "idempotency_key_required", "Recording answers requires an Idempotency-Key so a retry does not spend twice.")
    payload = {"answers": dict(sorted(answers.items()))}
    with pool.connection() as conn:
        session = _session(conn, session_id, lock=True)
        existing = records.event_by_key(conn, session_id, key)
        if existing is not None:
            if existing["event_type"] != "answer" or existing["card_id"] != card_id or existing["payload"] != payload:
                raise Problem(409, "request_key_conflict", "That Idempotency-Key already confirmed a different write.")
            return _detail(conn, session_id)
        card = records.card(conn, session_id, card_id, lock=True)
        if card is None:
            raise Problem(404, "card_missing", "That card is not part of this inquiry.")
        if card["state"] == CardState.FINALISED.value:
            raise Problem(409, "card_finalised", "A finalised card no longer accepts answers.")
        stops = records.active_stops(conn, session_id)
        blocked = sorted(set(answers) & stops)
        if blocked:
            raise Problem(409, "field_stopped", "These fields are stopped at this venue: " + ", ".join(blocked))
        conflicting = sorted(field for field, value in answers.items() if card["values"][field] != value)
        if conflicting:
            raise Problem(422, "answer_mismatch", "Answers contradict the recorded card: " + ", ".join(conflicting))
        spent = dict(card["spent"])
        fresh = sorted(field for field in answers if field not in spent)
        if sum(spent.values()) + len(fresh) > session["question_limit"]:
            raise Problem(409, "question_limit_reached", "This card has no questions left in its limit.")
        for field in fresh:
            spent[field] = 1
        stored_answers = {**card["answers"], **{field: card["values"][field] for field in answers}}
        records.update_card_answers(conn, card["id"], stored_answers, spent)
        updated = records.card(conn, session_id, card_id)
        rebuilt = _rebuild(conn, session, updated, stops)
        _store(conn, updated, rebuilt)
        records.record_event(
            conn, session_id=session_id, event_type="answer", card_id=card_id,
            request_key=key, payload=payload, actor_id=actor_id,
            outcome={"card_id": card_id, "profile": rebuilt["profile"], "state": rebuilt["state"],
                     "answers": rebuilt["live_answers"], "remaining_questions": rebuilt["remaining"]},
        )
        audit.record(conn, actor_id, "inquiry.answered", session_id, {
            "card_id": card_id, "fields": fresh, "state": rebuilt["state"], "profile": rebuilt["profile"],
        })
        return _detail(conn, session_id)


def stop_field(session_id, field, actor_id, key):
    if field not in inquiry.FIELDS:
        raise Problem(422, "unknown_field", "That field is not part of a patrol card.")
    if key is None:
        raise Problem(400, "idempotency_key_required", "A venue stop requires an Idempotency-Key so a retry replays the same confirmation.")
    with pool.connection() as conn:
        session = _session(conn, session_id, lock=True)
        existing = records.event_by_key(conn, session_id, key)
        if existing is not None:
            if existing["event_type"] != "stop" or existing["payload"].get("field") != field:
                raise Problem(409, "request_key_conflict", "That Idempotency-Key already confirmed a different write.")
            return _detail(conn, session_id)
        created = records.add_stop(conn, session_id, field, actor_id)
        if created is None:
            raise Problem(409, "field_already_stopped", "That field is already stopped for this inquiry.")
        stops = records.active_stops(conn, session_id)
        cards = records.cards_for(conn, session_id, lock=True)
        before = {row["card_id"]: row["profile"] for row in cards}
        for card in cards:
            rebuilt = _rebuild(conn, session, card, stops)
            _store(conn, card, rebuilt)
        remaining = [
            {
                "id": card["card_id"],
                **{field_name: card["values"][field_name] for field_name in inquiry.FIELDS},
                "_history": (list(card["answers"]), sum(card["spent"].values())),
            }
            for card in cards
        ]
        plan = inquiry.plan(
            _profiles(runs.retrieve(conn, session["run_id"])["report"]), remaining,
            session["question_limit"], stops=stops,
            history={card["id"]: card["_history"] for card in remaining},
        )
        records.update_plan(conn, session_id, plan["order"], plan)
        after = {row["card_id"]: row["profile"] for row in records.cards_for(conn, session_id)}
        records.record_event(
            conn, session_id=session_id, event_type="stop", card_id=None,
            request_key=key, payload={"field": field}, actor_id=actor_id,
            outcome={
                "field": field, "order": plan["order"], "decided": plan["decided"],
                "withdrawn_decisions": [
                    {"card_id": card_id, "profile": profile}
                    for card_id, profile in before.items() if profile is not None and after.get(card_id) != profile
                ],
                "decisions": _snapshot(conn, session_id, stops),
            },
        )
        audit.record(conn, actor_id, "inquiry.stopped", session_id, {
            "field": field, "order": plan["order"], "decided": plan["decided"],
        })
        return _detail(conn, session_id)


def ledger(session_id, limit, offset):
    with pool.connection() as conn:
        _session(conn, session_id)
        return records.events(conn, session_id, limit, offset)
