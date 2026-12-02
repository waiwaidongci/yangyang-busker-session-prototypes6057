"""Decide an approved session profile from only part of the five category fields.

A patrol card is finalised only when *every* way of completing the fields that
were never asked lands on the same approved profile.  For a candidate profile
``P`` to beat a rival ``Q`` under all completions, ``P`` must already agree with
strictly more answered fields than ``Q`` by more than the number of unasked
fields on which ``P`` and ``Q`` differ — a completion is free to match ``Q`` on
every one of those.  When no profile clears all rivals the card stays open.

The asking order is chosen against the approved run's original holdout cards.
Orders are ranked by the number of holdout cards they finalise within the
per-card question limit, then by the smallest worst number of questions spent
on a finalised card, then by total questions.  Questions already spent are
never refunded, so a re-plan after a venue stop keeps their cost.
"""
import itertools

FIELDS = ("site_class", "period", "duration_band", "audience_band", "turnover_band")


def agreements(profiles, answers):
    """Answered-field agreement count per profile label."""
    return {
        profile["session_pattern"]: sum(1 for field, value in answers.items() if profile[field] == value)
        for profile in profiles
    }


def decide(profiles, answers):
    """Unique profile label every completion must land on, or ``None``."""
    if not profiles:
        return None
    if len(profiles) == 1:
        return profiles[0]["session_pattern"]
    asked = set(answers)
    scores = agreements(profiles, answers)
    winners = []
    for candidate in profiles:
        label = candidate["session_pattern"]
        unbeaten = True
        for rival in profiles:
            if rival is candidate:
                continue
            unasked_differences = sum(
                1 for field in FIELDS if field not in asked and candidate[field] != rival[field]
            )
            if scores[label] - scores[rival["session_pattern"]] <= unasked_differences:
                unbeaten = False
                break
        if unbeaten:
            winners.append(label)
    return winners[0] if len(winners) == 1 else None


def ask(profiles, card, order, budget):
    """Ask fields in ``order`` until finalised or ``budget`` questions are spent."""
    known = {}
    for spent, field in enumerate(order, start=1):
        if spent > budget:
            break
        known[field] = card[field]
        label = decide(profiles, known)
        if label is not None:
            return label, spent, list(known)
    return None, min(budget, len(order)), [field for field in order[:min(budget, len(order))]]


def _simulate(profiles, card, order, limit, stops, history):
    """Continue one card from its already-asked history under a new order."""
    known = {}
    spent = 0
    if history:
        asked, spent = history
        for field in asked:
            if field not in stops:
                known[field] = card[field]
    label = decide(profiles, known)
    for field in order:
        if label is not None or spent >= limit:
            break
        if field in known or field in stops:
            continue
        known[field] = card[field]
        spent += 1
        label = decide(profiles, known)
    return label, spent


def plan(profiles, cards, limit, stops=(), history=None, fields=FIELDS):
    """Rank every order over the fields still askable and pick the best.

    ``history`` maps card id to ``(asked_fields, spent)`` from an earlier plan,
    so a re-plan keeps the questions already charged and drops the answers the
    venue has stopped.  The ranking key is (most finalised, smallest worst
    spend, smallest total spend, canonical order).
    """
    stops = set(stops)
    history = history or {}
    askable = tuple(field for field in fields if field not in stops)
    limit = max(0, min(int(limit), len(FIELDS)))
    evaluated = 0
    best = None
    if profiles and askable and limit:
        for rank, order in enumerate(itertools.permutations(askable)):
            evaluated += 1
            decided = undecided = worst = total = 0
            for card in cards:
                label, spent = _simulate(profiles, card, order, limit, stops, history.get(card["id"]))
                total += spent
                if label is None:
                    undecided += 1
                else:
                    decided += 1
                    worst = max(worst, spent)
            key = (-decided, worst, total, rank)
            if best is None or key < best[0]:
                best = (key, order, decided, undecided, worst, total)
    if best is None:
        return {
            "order": list(askable), "decided": 0, "undecided": len(cards),
            "worst_questions": 0, "total_questions": 0,
            "question_limit": limit, "stopped_fields": sorted(stops),
            "candidates_evaluated": 0,
        }
    _key, order, decided, undecided, worst, total = best
    return {
        "order": list(order), "decided": decided, "undecided": undecided,
        "worst_questions": worst, "total_questions": total,
        "question_limit": limit, "stopped_fields": sorted(stops),
        "candidates_evaluated": evaluated,
    }
