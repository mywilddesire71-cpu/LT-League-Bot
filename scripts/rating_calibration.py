"""Reproduce the Phase 05 synthetic rating check without accessing the bot database."""

from __future__ import annotations

from collections import Counter
from random import Random
from statistics import mean, median

from services.ratings import DEFAULT_FORMULA, POSITION_LABELS, POSITIONS, RatingFormula, match_ratings
from services.result_models import (
    HALVES,
    SIDES,
    PlayerDraft,
    SubstitutionDraft,
    new_draft_payload,
    position_group,
)


def simulate(matches: int = 600, seed: int = 5405) -> dict:
    rng = Random(seed)
    formula = RatingFormula(1, DEFAULT_FORMULA)
    distributions: dict[str, list[int]] = {role: [] for role in POSITIONS}
    mvps: Counter[str] = Counter()
    goals_per_match: list[int] = []
    for match_id in range(matches):
        payload = new_draft_payload(match_id, home_label="H", away_label="A")
        documented = rng.random() >= .30
        teams: dict[str, list[PlayerDraft]] = {}
        for side in SIDES:
            players = [
                PlayerDraft(f"{side}{index}", f"{side}{index}", side, POSITION_LABELS[role],
                            confirmed_halves=HALVES if documented else ())
                for index, role in enumerate(("GK", "CM", "ST", "ST"))
            ]
            if documented and rng.random() < .18:
                replaced = rng.choice(players)
                replaced.confirmed_halves = (1,)
                reserve = PlayerDraft(f"{side}4", f"{side}4", side, replaced.position, confirmed_halves=(2,))
                players.append(reserve)
                payload.substitutions.append(SubstitutionDraft(side, 2, replaced.nickname, reserve.nickname))
            teams[side] = players
            payload.players.extend(players)
        for half in HALVES:
            for side, enemy in (("home", "away"), ("away", "home")):
                attackers = [player for player in teams[side] if not documented or half in player.confirmed_halves]
                defenders = [player for player in teams[enemy] if not documented or half in player.confirmed_halves]
                shots_on_target = rng.choices(range(1, 16), (1, 2, 4, 5, 6, 6, 6, 5, 4, 3, 2, 2, 1, 1, 1))[0]
                conversion = rng.uniform(.14, .45)
                goals = 0
                for _ in range(shots_on_target):
                    if rng.random() < conversion:
                        scorer = rng.choices(attackers, [
                            {"GK": 1, "CM": 18, "ST": 40}[position_group(player.position)] for player in attackers
                        ])[0]
                        scorer.goals += 1
                        goals += 1
                        if rng.random() < .37:
                            teammates = [player for player in attackers if player.key != scorer.key]
                            helper = rng.choices(teammates, [
                                {"GK": 6, "CM": 46, "ST": 24}[position_group(player.position)] for player in teammates
                            ])[0]
                            helper.assists += 1
                    else:
                        saver = rng.choices(defenders, [
                            {"GK": 87, "CM": 8, "ST": 3}[position_group(player.position)] for player in defenders
                        ])[0]
                        saver.saves += 1
                if side == "home":
                    payload.half(half).home_score = goals
                else:
                    payload.half(half).away_score = goals
        goals_per_match.append(sum(score or 0 for score in payload.total_score()))
        snapshot = match_ratings(payload, formula)
        for player in payload.players:
            distributions[position_group(player.position)].append(snapshot["players"][player.key]["value"])
        winner = payload.player(snapshot["mvp"]) if snapshot["mvp"] else None
        mvps[position_group(winner.position) if winner else "tie"] += 1
    return {
        "matches": matches, "seed": seed, "average_goals": round(mean(goals_per_match), 2),
        "positions": {
            POSITION_LABELS[role]: {
                "count": len(values), "average": round(mean(values) / 10, 2), "median": median(values) / 10,
                "below_6": sum(value < 60 for value in values),
                "6_to_7_9": sum(60 <= value < 80 for value in values),
                "8_to_9_9": sum(80 <= value < 100 for value in values),
                "10": values.count(100), "mvp": mvps[role],
            }
            for role, values in distributions.items()
        },
        "mvp_ties": mvps["tie"],
    }


if __name__ == "__main__":
    import json

    print(json.dumps(simulate(), ensure_ascii=False, indent=2))
