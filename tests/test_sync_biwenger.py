import unittest

from sync_biwenger import board_rounds, rank_results, set_round
from biwenger_feed import (
    active_season_round,
    build_fixtures_by_round,
    build_lineup_from_history,
    collect_round_games,
    lineup_gameweek_points,
    next_season_round,
    parse_board_activity,
    team_scored_rounds,
)


def finished(rid, name, date, points, part=None):
    round_obj = {"id": rid, "name": name}
    if part:
        round_obj["part"] = part
    return {
        "type": "roundFinished",
        "date": date,
        "content": {
            "round": round_obj,
            "results": [{"user": {"name": "A"}, "points": points}],
        },
    }


def pool(round_obj, *games):
    return {"type": "bettingPool", "content": {"pool": {"round": round_obj, "games": games}}}


def game(gid, date, home, away, status="finished"):
    return {"id": gid, "date": date, "status": status, "home": home, "away": away}


class SyncBiwengerTests(unittest.TestCase):
    def test_board_rounds_keeps_dates_and_final_results(self):
        board = [
            {
                "type": "roundStarted",
                "date": 100,
                "content": {"round": {"id": 4900, "name": "Jornada 2"}},
            },
            {"type": "market", "content": []},
            {
                "type": "roundFinished",
                "date": 200,
                "content": {
                    "round": {"id": 4899, "name": "Jornada 1"},
                    "results": [{"user": {"name": "A"}, "points": 10}],
                },
            },
            {
                "type": "roundStarted",
                "date": 50,
                "content": {"round": {"id": 4484, "name": "Jornada 1"}},
            },
        ]

        rounds = board_rounds(board, allowed_ids={4899, 4900})

        self.assertEqual(rounds[4900]["number"], 2)
        self.assertEqual(rounds[4900]["started_at"], 100)
        self.assertFalse(rounds[4900]["finished"])
        self.assertEqual(rounds[4899]["finished_at"], 200)
        self.assertTrue(rounds[4899]["finished"])
        self.assertEqual(rounds[4899]["results"][0]["points"], 10)
        self.assertNotIn(4484, rounds)

    def test_rank_results_preserves_api_order_for_ties_and_bonus(self):
        results = [
            {"user": {"name": "A"}, "points": 35, "bonus": 1_750_000},
            {"user": {"name": "B"}, "points": 35, "bonus": 2_000_000},
            {"user": {"name": "C"}, "points": 20, "bonus": 1_000_000},
        ]

        ranked = rank_results(results)

        self.assertEqual([row["name"] for row in ranked], ["A", "B", "C"])
        self.assertEqual([row["position"] for row in ranked], [1, 2, 3])
        self.assertEqual(ranked[1]["bonus"], 2_000_000)

    def test_last_positions_can_replace_inferred_position_without_losing_bonus(self):
        player = {"positions": {}, "rounds": {}}
        set_round(player, 1, 2, "final", 35, bonus=2_000_000, round_id=4899)
        existing = player["rounds"]["1"]

        set_round(
            player,
            1,
            1,
            "final",
            existing["points"],
            bonus=existing["bonus"],
            round_id=existing["round_id"],
        )

        self.assertEqual(player["positions"]["1"], 1)
        self.assertEqual(player["rounds"]["1"]["bonus"], 2_000_000)

    def test_postponed_round_uses_last_cumulative_close(self):
        board = [
            finished(5176, "Jornada 6 (aplazada)", 300, 74, part=3),
            finished(5125, "Jornada 6 (aplazada)", 200, 70, part=2),
            finished(4904, "Jornada 6", 100, 3),
        ]
        for events in (board, board[::-1]):
            rounds = board_rounds(events)
            self.assertEqual(list(rounds), [4904])
            self.assertEqual(rounds[4904]["results"][0]["points"], 74)
            self.assertEqual(rounds[4904]["finished_at"], 300)

    def test_next_round_follows_calendar_not_number(self):
        calendar = [
            {"id": 1, "name": "Jornada 23", "status": "finished"},
            {"id": 2, "name": "Jornada 8 (aplazada)", "status": "active", "part": 2},
            {"id": 3, "name": "Jornada 16", "status": "pending"},
        ]
        self.assertEqual(next_season_round(calendar, {23, 8})["id"], 3)

    def test_round_stays_current_until_board_publishes_the_close(self):
        calendar = [
            {"id": 1, "name": "Jornada 15", "status": "finished"},
            {"id": 2, "name": "Jornada 16", "status": "finished"},
            {"id": 3, "name": "Jornada 17", "status": "pending"},
        ]
        self.assertEqual(active_season_round(calendar, {15})["id"], 2)
        self.assertIsNone(active_season_round(calendar, {15, 16}))

    def test_fixtures_use_pool_round_even_if_postponed(self):
        a, b = {"id": 1, "name": "A"}, {"id": 2, "name": "B"}
        board = [
            pool({"id": 11, "name": "Jornada 2"}, game(2, 200, a, b)),
            pool({"id": 12, "name": "Jornada 1 (aplazada)"}, game(1, 300, b, a)),
            pool({"id": 99, "name": "Jornada 1"}, game(3, 50, a, b)),
        ]
        by_round = build_fixtures_by_round(
            collect_round_games(board, allowed_ids={11, 12})
        )
        self.assertEqual([g["id"] for g in by_round["1"]], [1])
        self.assertEqual([g["id"] for g in by_round["2"]], [2])

    def test_gameweek_points_ignore_teams_that_have_not_played(self):
        hour = 3600
        a, b, c = {"id": 1}, {"id": 2}, {"id": 3}
        games = collect_round_games(
            [
                pool({"id": 1, "name": "Jornada 1"}, game(1, 0, a, b), game(2, 0, c, {"id": 4})),
                pool(
                    {"id": 2, "name": "Jornada 2"},
                    game(3, 100 * hour, a, {"id": 4}),
                    game(4, 120 * hour, b, c, status="pending"),
                ),
            ]
        )
        catalog = {
            "10": {"teamID": 1, "fitness": [7, 2]},
            "20": {"teamID": 2, "fitness": [9]},
            "30": {"teamID": 1, "fitness": ["injured", 1]},
        }
        lineup = {"players": [10, 20, 30]}

        during = team_scored_rounds(games, 101 * hour)
        self.assertIsNone(lineup_gameweek_points(lineup, catalog, 2, during))
        after = team_scored_rounds(games, 104 * hour)
        self.assertEqual(lineup_gameweek_points(lineup, catalog, 2, after), 7)
        self.assertEqual(lineup_gameweek_points({"players": [10, None]}, catalog, 2, after), 3)

    def test_verified_player_points_survive_fitness_window(self):
        entry = {
            "round": {"id": 1, "name": "Jornada 1"},
            "points": 12,
            "players": [{"id": 10, "name": "X"}],
        }
        stored = {
            "points_verified": True,
            "points_sum": 12,
            "starters": [{"id": 10, "points_jornada": 12}],
        }
        kept = build_lineup_from_history(entry, {}, {}, {}, stored)
        self.assertEqual(kept["starters"][0]["points_jornada"], 12)
        self.assertTrue(kept["points_verified"])
        # Si Biwenger corrige el total, lo guardado deja de valer
        entry["points"] = 11
        revised = build_lineup_from_history(entry, {}, {}, {}, stored)
        self.assertIsNone(revised["starters"][0]["points_jornada"])

    def test_transfer_kinds(self):
        seller, buyer = {"id": 1, "name": "A"}, {"id": 2, "name": "B"}
        board = [
            {
                "type": "transfer",
                "date": 1,
                "content": [
                    {"player": 1, "from": seller, "amount": 5},
                    {"player": 2, "from": seller, "to": buyer, "type": "clause", "amount": 5},
                    {"player": 3, "from": seller, "to": buyer, "amount": 5},
                ],
            }
        ]
        kinds = [t["kind"] for t in parse_board_activity(board)["transfers"]]
        self.assertEqual(kinds, ["venta", "clausulazo", "traspaso"])


if __name__ == "__main__":
    unittest.main()
