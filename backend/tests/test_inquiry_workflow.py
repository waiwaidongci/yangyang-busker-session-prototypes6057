import itertools

from conftest import approved_run, dataset_id, drain


def test_arbitrary_completion_must_agree(clean, auth):
    from src.domain import inquiry

    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 5},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    profiles = _profiles(client, tokens, session)
    card = _card_row(client, session, session["cards"][0]["card_id"])

    # An answer that still leaves two profiles able to win under some completion
    # must not finalise the card.
    partial = {session["order"][0]: card[session["order"][0]]}
    assert inquiry.decide(profiles, partial) is None

    # Filling in every field pins exactly one profile.
    complete = {field: card[field] for field in inquiry.FIELDS}
    assert inquiry.decide(profiles, complete) is not None


def test_question_order_maximises_finalised_then_worst(clean, auth):
    from src.domain import inquiry

    client, tokens = auth
    run_id = approved_run(client, tokens)
    response = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 3},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    )
    assert response.status_code == 201, response.text
    session = response.json()
    profiles = _profiles(client, tokens, session)
    cards = [_card_row(client, session, card["card_id"]) for card in session["cards"]]

    best_decided = -1
    best_worst = None
    for order in itertools.permutations(session["order"]):
        decided = worst = 0
        for card in cards:
            label, spent, _asked = inquiry.ask(profiles, card, order, session["question_limit"])
            if label is not None:
                decided += 1
                worst = max(worst, spent)
        if decided > best_decided:
            best_decided, best_worst = decided, worst
        elif decided == best_decided:
            best_worst = min(best_worst, worst)

    assert session["plan"]["decided"] == best_decided
    assert session["plan"]["worst_questions"] == best_worst


def test_held_out_cards_are_the_sample(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    detail = client.get(
        f"/api/runs/{run_id}", headers={"Authorization": f"Bearer {tokens.analyst}"},
    ).json()
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 4},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    assert {card["card_id"] for card in session["cards"]} == set(detail["report"]["diagnostics"]["holdout_ids"])


def test_answers_finalise_and_reject_contradictions(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 5},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)

    wrong = "not-" + card[session["order"][0]]
    rejected = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {session["order"][0]: wrong}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "wrong"},
    )
    assert rejected.status_code == 422
    assert rejected.json()["code"] == "answer_mismatch"

    final = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {field: card[field] for field in card}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "final"},
    )
    assert final.status_code == 200, final.text
    updated = next(item for item in final.json()["cards"] if item["card_id"] == card_id)
    assert updated["state"] == "finalised"
    assert updated["profile"] is not None


def test_question_limit_is_per_card(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 2},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)
    over = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {field: card[field] for field in session["order"][:3]}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "over"},
    )
    assert over.status_code == 409
    assert over.json()["code"] == "question_limit_reached"


def test_stop_withdraws_old_answers_but_keeps_spend(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 4},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)
    first, second = session["order"][0], session["order"][1]

    answered = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {first: card[first], second: card[second]}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "two"},
    ).json()
    before = next(item for item in answered["cards"] if item["card_id"] == card_id)
    assert before["spent_questions"] == 2

    stopped = client.post(
        f"/api/inquiries/{session['id']}/stops", json={"field": first},
        headers={"Authorization": f"Bearer {tokens.reviewer}", "Idempotency-Key": "stop"},
    )
    assert stopped.status_code == 200, stopped.text
    body = stopped.json()
    after = next(item for item in body["cards"] if item["card_id"] == card_id)
    # The answered field leaves the verdict but the two questions stay charged.
    assert after["spent_questions"] == 2
    assert first not in after["answers"]
    assert first in after["stopped_answers"]
    assert first in body["stopped_fields"]
    # The order is re-planned over the fields still askable.
    assert first not in body["order"]


def test_backfill_retry_does_not_spend_twice(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 4},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)
    payload = {"answers": {session["order"][0]: card[session["order"][0]]}}
    headers = {"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "same"}

    first = client.post(f"/api/inquiries/{session['id']}/cards/{card_id}/answers", json=payload, headers=headers)
    second = client.post(f"/api/inquiries/{session['id']}/cards/{card_id}/answers", json=payload, headers=headers)
    assert first.status_code == second.status_code == 200
    assert (
        next(item for item in first.json()["cards"] if item["card_id"] == card_id)["spent_questions"]
        == next(item for item in second.json()["cards"] if item["card_id"] == card_id)["spent_questions"]
        == 1
    )

    conflict = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {session["order"][1]: card[session["order"][1]]}}, headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "request_key_conflict"


def test_ledger_keeps_past_decisions_and_answers(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 5},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)
    answered = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {field: card[field] for field in card}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "all"},
    ).json()
    decision = next(item for item in answered["cards"] if item["card_id"] == card_id)
    assert decision["state"] == "finalised"

    client.post(
        f"/api/inquiries/{session['id']}/stops", json={"field": session["order"][0]},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "stop"},
    )
    events = client.get(
        f"/api/inquiries/{session['id']}/events", headers={"Authorization": f"Bearer {tokens.reviewer}"},
    ).json()
    handed_off = next(event for event in events if event["event_type"] == "answer")
    assert handed_off["outcome"]["profile"] == decision["profile"]
    assert handed_off["outcome"]["answers"] == decision["answers"]


def test_writes_require_authorised_roles(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 3},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    reader_headers = {"Authorization": f"Bearer {tokens.reader}", "Idempotency-Key": "r"}
    assert client.post(
        f"/api/inquiries/{session['id']}/stops", json={"field": session["order"][0]}, headers=reader_headers,
    ).status_code == 403
    assert client.get(
        f"/api/inquiries/{session['id']}/events", headers={"Authorization": f"Bearer {tokens.reader}"},
    ).status_code == 200


def test_inquiry_requires_an_approved_run(clean, auth):
    client, tokens = auth
    token = tokens.analyst
    dataset = dataset_id(client, token)
    run = client.post(
        "/api/runs", json={"dataset_id": dataset},
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "unapproved"},
    )
    drain()
    response = client.post(
        "/api/inquiries", json={"run_id": run.json()["id"], "question_limit": 3},
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "open"},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "release_not_approved"


def _profiles(client, tokens, session):
    detail = client.get(
        f"/api/runs/{session['run_id']}", headers={"Authorization": f"Bearer {tokens.analyst}"},
    ).json()
    return [
        {field: prototype[field] for field in prototype if field != "session_pattern"}
        | {"session_pattern": prototype["session_pattern"]}
        for prototype in detail["report"]["diagnostics"]["prototypes"]
    ]


def _card_row(client, session, card_id):
    from src.database import pool
    from src.models import inquiry as records

    with pool.connection() as conn:
        row = records.card(conn, session["id"], card_id)
    return row["values"]


def test_replan_after_stop_respects_spent(clean, auth):
    from src.domain import inquiry

    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 3},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)
    first = session["order"][0]
    client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {first: card[first]}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "one"},
    )
    stopped = client.post(
        f"/api/inquiries/{session['id']}/stops", json={"field": first},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "stop"},
    ).json()

    profiles = _profiles(client, tokens, stopped)
    sample = [{"id": item["card_id"], **_card_row(client, stopped, item["card_id"])} for item in stopped["cards"]]
    history = {}
    for item in stopped["cards"]:
        if item["answers"]:
            history[item["card_id"]] = (list(item["answers"]), item["spent_questions"])

    # Re-derive the best order under the same spent/questions rule.
    best = None
    for order in itertools.permutations(stopped["order"]):
        decided = worst = 0
        for row in sample:
            label, spent = inquiry._simulate(
                profiles, row, order, stopped["question_limit"], set(stopped["stopped_fields"]),
                history.get(row["id"]),
            )
            if label is not None:
                decided += 1
                worst = max(worst, spent)
        key = (-decided, worst)
        if best is None or key < best[0]:
            best = (key, order)
    assert stopped["order"] == list(best[1])


def test_stop_after_finalise_keeps_handoff_readable(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 5},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)
    finalised = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {field: card[field] for field in card}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "all"},
    ).json()
    profile = next(item for item in finalised["cards"] if item["card_id"] == card_id)["profile"]

    client.post(
        f"/api/inquiries/{session['id']}/stops", json={"field": session["order"][0]},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "stop"},
    )
    events = client.get(
        f"/api/inquiries/{session['id']}/events", headers={"Authorization": f"Bearer {tokens.reviewer}"},
    ).json()
    stop_event = next(event for event in events if event["event_type"] == "stop")
    assert stop_event["outcome"]["field"] == session["order"][0]
    # The decision from before the stop is still recorded in the answer event.
    answer_event = next(event for event in events if event["event_type"] == "answer")
    assert answer_event["outcome"]["profile"] == profile


def test_zero_limit_finalises_nothing(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 0},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    )
    assert session.status_code == 201, session.text
    body = session.json()
    assert body["plan"]["decided"] == 0
    assert all(card["state"] == "open" for card in body["cards"])


def test_stop_is_idempotent_by_key(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 3},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    headers = {"Authorization": f"Bearer {tokens.reviewer}", "Idempotency-Key": "stop"}
    first = client.post(f"/api/inquiries/{session['id']}/stops", json={"field": session["order"][0]}, headers=headers)
    second = client.post(f"/api/inquiries/{session['id']}/stops", json={"field": session["order"][0]}, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json()["stopped_fields"] == second.json()["stopped_fields"]

    different = client.post(f"/api/inquiries/{session['id']}/stops", json={"field": session["order"][1]}, headers=headers)
    assert different.status_code == 409
    no_key = client.post(
        f"/api/inquiries/{session['id']}/stops", json={"field": session["order"][1]},
        headers={"Authorization": f"Bearer {tokens.reviewer}"},
    )
    assert no_key.status_code == 400


def test_answer_then_stop_order_is_preserved(clean, auth):
    client, tokens = auth
    run_id = approved_run(client, tokens)
    session = client.post(
        "/api/inquiries", json={"run_id": run_id, "question_limit": 5},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "open"},
    ).json()
    card_id = session["cards"][0]["card_id"]
    card = _card_row(client, session, card_id)
    first = session["order"][0]

    client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {field: card[field] for field in card}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "all"},
    )
    client.post(
        f"/api/inquiries/{session['id']}/stops", json={"field": first},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "stop"},
    )
    events = client.get(
        f"/api/inquiries/{session['id']}/events", headers={"Authorization": f"Bearer {tokens.analyst}"},
    ).json()
    ordered = [event["event_type"] for event in reversed(events)]
    assert ordered == ["answer", "stop"]
    # The stop can no longer add answers for the retired field.
    rejected = client.post(
        f"/api/inquiries/{session['id']}/cards/{card_id}/answers",
        json={"answers": {first: card[first]}},
        headers={"Authorization": f"Bearer {tokens.analyst}", "Idempotency-Key": "again"},
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] in {"field_stopped", "card_finalised"}
