"""Extra Biwenger feed: market, activity, rosters, fixtures, player points."""

from __future__ import annotations

import re
import time
from typing import Any

import requests

CATALOG_URL = (
    "https://biwenger.as.com/api/v2/competitions/la-liga/data?lang=es&score=5"
)
MARKET_URL = "https://biwenger.as.com/api/v2/market"
USER_URL = (
    "https://biwenger.as.com/api/v2/user/{user_id}"
    "?fields=name,balance,points,players(id,owner),"
    "lineups(round,points,count,position,type,date,players)"
)

POS_LABEL = {1: "PT", 2: "DF", 3: "MC", 4: "DL"}

# Biwenger resta 4 puntos por cada hueco sin cubrir en el once.
EMPTY_SLOT_POINTS = -4
# Margen desde el inicio del partido hasta que `fitness` ya incluye sus puntos.
SCORED_AFTER_SECONDS = 3 * 3600


def last_fitness_points(fitness: Any) -> int | None:
    """Puntos de la jornada más reciente.

    En Biwenger, `fitness` va de más reciente a más antigua:
    fitness[0] = jornada activa / última puntuada, fitness[1] = anterior, …
    """
    if not isinstance(fitness, list) or not fitness:
        return None
    value = fitness[0]
    if isinstance(value, (int, float)):
        return int(value)
    return None


def team_scored_rounds(games: dict[int, dict], now: float) -> dict[int, list[int]]:
    """team_id -> jornadas ya puntuadas de ese equipo, de más reciente a más antigua.

    `fitness` avanza con cada partido del equipo, no con cada jornada: un partido
    aplazado o adelantado descoloca el índice respecto al número de jornada.
    Biwenger tarda en volcar los puntos tras el final, de ahí el margen.
    """
    played: dict[int, list[tuple[int, int]]] = {}
    for game in games.values():
        date = game.get("date")
        if game.get("status") != "finished" or date is None:
            continue
        if date + SCORED_AFTER_SECONDS > now:
            continue
        for side in ("home_id", "away_id"):
            if game.get(side) is not None:
                played.setdefault(int(game[side]), []).append((date, game["jornada"]))
    return {
        team: [jornada for _, jornada in sorted(rows, reverse=True)]
        for team, rows in played.items()
    }


def player_round_points(
    raw: dict, jornada: int | None, team_rounds: dict[int, list[int]]
) -> int | None:
    """Puntos de un jugador en una jornada; None si no jugó o aún no se sabe."""
    fitness = raw.get("fitness")
    rounds = team_rounds.get(raw.get("teamID")) or []
    if not isinstance(fitness, list) or jornada not in rounds:
        return None
    index = rounds.index(jornada)
    if index >= len(fitness):
        return None
    value = fitness[index]
    return int(value) if isinstance(value, (int, float)) else None


def fetch_competition_meta(session: requests.Session) -> dict:
    """Season rounds + raw catalog players (for gameweek points)."""
    res = session.get(CATALOG_URL, timeout=60)
    res.raise_for_status()
    data = res.json().get("data") or {}
    season = data.get("season") or {}
    return {
        "season_rounds": season.get("rounds") or [],
        "players": data.get("players") or {},
        "teams": {str(k): v for k, v in (data.get("teams") or {}).items()},
        "active_events": data.get("activeEvents") or [],
    }


def lineup_gameweek_points(
    lineup: dict | None,
    catalog_players: dict,
    jornada: int | None,
    team_rounds: dict[int, list[int]],
) -> int | None:
    """Suma los puntos del once en la jornada; None si nadie ha puntuado aún."""
    if not isinstance(lineup, dict):
        return None
    players = lineup.get("players") or []
    scores = [
        player_round_points(catalog_players.get(str(pid)) or {}, jornada, team_rounds)
        for pid in players
        if pid is not None
    ]
    known = [pts for pts in scores if pts is not None]
    if not known:
        return None
    return sum(known) + EMPTY_SLOT_POINTS * sum(pid is None for pid in players)


def active_season_round(season_rounds: list[dict], closed: set[int]) -> dict | None:
    """Jornada en juego, o ya terminada pero sin resultado aún en el tablón.

    Biwenger marca la jornada como terminada en el calendario un rato antes de
    publicar el cierre; mientras tanto sigue siendo la provisional en curso.
    """
    for status in ("active", "finished"):
        for row in season_rounds:
            if row.get("status") != status or row.get("part"):
                continue
            if _extract_round_number(row.get("name")) not in closed:
                return row
    return None


def next_season_round(season_rounds: list[dict], finished: set[int]) -> dict | None:
    """Primera jornada normal pendiente, en orden de calendario (no numérico)."""
    for row in season_rounds:
        if row.get("status") != "pending" or row.get("part"):
            continue
        if _extract_round_number(row.get("name")) not in finished:
            return row
    return None


def pending_postponed_rounds(season_rounds: list[dict]) -> list[dict]:
    """Partes aplazadas sin cerrar: su jornada todavía no es definitiva."""
    out = []
    for row in season_rounds:
        if row.get("status") != "finished" and row.get("part"):
            out.append(
                {
                    "id": row.get("id"),
                    "name": row.get("name"),
                    "short": row.get("short"),
                    "part": row.get("part"),
                    "status": row.get("status"),
                }
            )
    return out


def season_round_ids(season_rounds: list[dict]) -> set[int]:
    ids: set[int] = set()
    for row in season_rounds:
        rid = row.get("id")
        if rid is not None:
            ids.add(int(rid))
    return ids


def fetch_catalog(session: requests.Session) -> tuple[dict[str, dict], dict[str, dict]]:
    res = session.get(CATALOG_URL, timeout=60)
    res.raise_for_status()
    data = res.json().get("data") or {}
    players = data.get("players") or {}
    teams = {str(k): v for k, v in (data.get("teams") or {}).items()}
    return players, teams


def slim_player(pid: int | str | None, catalog: dict[str, dict], teams: dict[str, dict]) -> dict:
    if pid is None:
        return {
            "id": None,
            "name": "?",
            "position": None,
            "position_label": "?",
            "price": None,
            "points": None,
            "points_last": None,
            "fitness": [],
            "status": None,
            "team": None,
            "team_id": None,
        }
    raw = catalog.get(str(pid)) or {}
    team_id = raw.get("teamID") or raw.get("teamId") or raw.get("team")
    if isinstance(team_id, dict):
        team_id = team_id.get("id")
    team = teams.get(str(team_id)) or {}
    return {
        "id": int(pid),
        "name": raw.get("name") or f"#{pid}",
        "position": raw.get("position"),
        "position_label": POS_LABEL.get(raw.get("position"), "?"),
        "price": raw.get("price"),
        "points": raw.get("points"),
        "points_last": last_fitness_points(raw.get("fitness")),
        "fitness": raw.get("fitness") if isinstance(raw.get("fitness"), list) else [],
        "status": raw.get("status"),
        "team": team.get("name") or team.get("slug"),
        "team_id": int(team_id) if team_id is not None else None,
    }


def collect_ids(*groups) -> set[int]:
    ids: set[int] = set()
    for group in groups:
        for item in group or []:
            if isinstance(item, int):
                ids.add(item)
            elif isinstance(item, dict) and item.get("player") is not None:
                try:
                    ids.add(int(item["player"]))
                except (TypeError, ValueError):
                    pass
            elif isinstance(item, dict) and item.get("id") is not None:
                try:
                    ids.add(int(item["id"]))
                except (TypeError, ValueError):
                    pass
    return ids


def _game_from_pool_row(game: dict) -> dict | None:
    gid = game.get("id")
    if gid is None:
        return None
    home = game.get("home") or {}
    away = game.get("away") or {}
    return {
        "id": gid,
        "date": game.get("date"),
        "status": game.get("status"),
        "home": home.get("name"),
        "away": away.get("name"),
        "home_id": home.get("id"),
        "away_id": away.get("id"),
        "home_score": home.get("score"),
        "away_score": away.get("score"),
        "home_difficulty": (home.get("difficulty") or {}).get("rating"),
        "away_difficulty": (away.get("difficulty") or {}).get("rating"),
    }


def _prefer_game(prev: dict | None, cand: dict) -> dict:
    if not prev:
        return cand
    if prev.get("status") != "finished" and cand.get("status") == "finished":
        return cand
    if prev.get("home_score") is None and cand.get("home_score") is not None:
        return cand
    # Keep richer difficulty when scores already present
    if cand.get("home_difficulty") is not None and prev.get("home_difficulty") is None:
        merged = dict(prev)
        merged["home_difficulty"] = cand.get("home_difficulty")
        merged["away_difficulty"] = cand.get("away_difficulty")
        return merged
    return prev


def collect_round_games(
    board: list[dict],
    active_events: list[dict] | None = None,
    allowed_ids: set[int] | None = None,
) -> dict[int, dict]:
    """Partidos sin duplicar (id -> partido), con la jornada que indica Biwenger."""
    sources = []
    for event in board:
        content = event.get("content")
        if event.get("type") != "bettingPool" or not isinstance(content, dict):
            continue
        pool = content.get("pool") or {}
        sources.append((pool.get("round") or {}, pool.get("games")))
    for event in active_events or []:
        if event.get("type") in (None, "round"):
            sources.append((event, event.get("games")))

    games: dict[int, dict] = {}
    for round_obj, rows in sources:
        jornada = _extract_round_number(round_obj.get("name"))
        if jornada is None or round_obj.get("id") is None:
            continue
        if allowed_ids is not None and int(round_obj["id"]) not in allowed_ids:
            continue
        for row in rows or []:
            cand = _game_from_pool_row(row)
            if not cand:
                continue
            cand["jornada"] = jornada
            gid = int(cand["id"])
            games[gid] = _prefer_game(games.get(gid), cand)
    return games


def _extract_round_number(name: str | None) -> int | None:
    if not isinstance(name, str):
        return None
    m = re.search(r"(\d+)", name)
    return int(m.group(1)) if m else None


def build_fixtures_by_round(games: dict[int, dict]) -> dict[str, list[dict]]:
    """Agrupa los partidos por jornada, ordenados por fecha."""
    by_round: dict[str, list[dict]] = {}
    for game in games.values():
        by_round.setdefault(str(game["jornada"]), []).append(game)
    for rows in by_round.values():
        rows.sort(key=lambda g: (g.get("date") or 0, g.get("id") or 0))
    return by_round


def transfer_kind(row: dict) -> str:
    """Solo `type: clause` es un clausulazo; sin comprador es venta a la agencia."""
    if row.get("type") == "clause":
        return "clausulazo"
    return "traspaso" if row.get("to") else "venta"


def parse_board_activity(board: list[dict], limit: int = 40) -> dict:
    transfers: list[dict] = []
    market_deals: list[dict] = []
    clauses: list[dict] = []
    for event in board:
        typ = event.get("type")
        content = event.get("content")
        date = event.get("date")

        if not isinstance(content, list):
            continue

        if typ == "transfer" and len(transfers) < limit:
            for row in content:
                transfers.append(
                    {
                        "date": date,
                        "player_id": row.get("player"),
                        "amount": row.get("amount"),
                        "from": (row.get("from") or {}).get("name"),
                        "from_id": (row.get("from") or {}).get("id"),
                        "to": (row.get("to") or {}).get("name") if row.get("to") else None,
                        "to_id": (row.get("to") or {}).get("id") if row.get("to") else None,
                        "kind": transfer_kind(row),
                    }
                )
        if typ == "market" and len(market_deals) < limit:
            for row in content:
                bids = [
                    {
                        "manager": (b.get("user") or {}).get("name"),
                        "manager_id": (b.get("user") or {}).get("id"),
                        "amount": b.get("amount"),
                    }
                    for b in (row.get("bids") or [])
                ]
                market_deals.append(
                    {
                        "date": date,
                        "player_id": row.get("player"),
                        "amount": row.get("amount"),
                        "to": (row.get("to") or {}).get("name"),
                        "to_id": (row.get("to") or {}).get("id"),
                        "from": (row.get("from") or {}).get("name") if row.get("from") else None,
                        "bids": bids,
                    }
                )

        if typ == "clauseIncrement" and len(clauses) < limit:
            for row in content:
                clauses.append(
                    {
                        "date": date,
                        "player_id": row.get("player"),
                        "manager": (row.get("user") or {}).get("name"),
                        "manager_id": (row.get("user") or {}).get("id"),
                        "amount": row.get("amount"),
                        "release_clause": row.get("releaseClause"),
                    }
                )

        if (
            len(transfers) >= limit
            and len(market_deals) >= limit
            and len(clauses) >= limit
        ):
            break

    return {
        "transfers": transfers[:limit],
        "market_deals": market_deals[:limit],
        "clause_increments": clauses[:limit],
    }


def fetch_market(session: requests.Session) -> dict:
    res = session.get(MARKET_URL, timeout=30)
    res.raise_for_status()
    data = res.json().get("data") or {}
    sales = []
    for row in data.get("sales") or []:
        sales.append(
            {
                "player_id": row.get("player") if not isinstance(row.get("player"), dict) else row["player"].get("id"),
                "price": row.get("price"),
                "date": row.get("date"),
                "until": row.get("until"),
                "seller": (row.get("user") or {}).get("name"),
                "seller_id": (row.get("user") or {}).get("id"),
            }
        )
    # player may be int id
    for row in sales:
        if isinstance(row["player_id"], dict):
            row["player_id"] = row["player_id"].get("id")
    # `offers` y `status` (saldo y puja máxima) son privados de la cuenta que
    # sincroniza y este JSON es público: no se exportan.
    return {"sales": sales}


def fetch_user_detail(session: requests.Session, user_id: int) -> dict:
    res = session.get(USER_URL.format(user_id=user_id), timeout=30)
    if res.status_code != 200:
        return {}
    return res.json().get("data") or {}


def extract_round_number(round_obj: dict | None) -> int | None:
    if not isinstance(round_obj, dict):
        return None
    name = round_obj.get("name") or round_obj.get("short") or ""
    if isinstance(name, str):
        m = re.search(r"(\d+)", name)
        if m:
            return int(m.group(1))
    short = round_obj.get("shortName")
    if isinstance(short, int):
        return short
    return None


def empty_slot() -> dict:
    return {
        **slim_player(None, {}, {}),
        "name": "Hueco sin cubrir",
        "points_jornada": EMPTY_SLOT_POINTS,
    }


def build_lineup_detail(
    lineup: dict | None,
    catalog: dict[str, dict],
    teams: dict[str, dict],
    jornada: int | None,
    team_rounds: dict[int, list[int]],
) -> dict | None:
    if not isinstance(lineup, dict):
        return None

    def describe(pid) -> dict:
        info = slim_player(pid, catalog, teams)
        info["points_jornada"] = player_round_points(
            catalog.get(str(pid)) or {}, jornada, team_rounds
        )
        return info

    starters = [
        empty_slot() if pid is None else describe(pid)
        for pid in lineup.get("players") or []
    ]
    bench = [describe(pid) for pid in lineup.get("discarded") or [] if pid is not None]
    return {
        "formation": lineup.get("type"),
        "counting": lineup.get("count"),
        "updated_at": lineup.get("date"),
        "starters": starters,
        "bench": bench,
        "points_sum": lineup_gameweek_points(lineup, catalog, jornada, team_rounds),
    }


def build_lineup_from_history(
    entry: dict,
    catalog: dict[str, dict],
    teams: dict[str, dict],
    team_rounds: dict[int, list[int]],
    stored: dict | None = None,
) -> dict | None:
    """Once de una jornada cerrada.

    `fitness` solo guarda los 5 últimos partidos, así que los puntos por jugador
    ya comprobados en un sync anterior (`stored`) se conservan.
    """
    rnd = entry.get("round") or {}
    jornada = extract_round_number(rnd)
    if jornada is None:
        return None
    official = entry.get("points")
    stored = stored or {}
    kept = {}
    if stored.get("points_verified") and stored.get("points_sum") == official:
        kept = {p.get("id"): p.get("points_jornada") for p in stored.get("starters") or []}

    starters = []
    for row in entry.get("players") or []:
        pid = row.get("id") if isinstance(row, dict) else row
        if pid is None:
            starters.append(empty_slot())
            continue
        info = slim_player(pid, catalog, teams)
        if isinstance(row, dict):
            if row.get("name"):
                info["name"] = row["name"]
            team = row.get("team")
            if isinstance(team, dict) and team.get("name"):
                info["team"] = team["name"]
            if row.get("position") is not None:
                info["position"] = row["position"]
                info["position_label"] = POS_LABEL.get(
                    row["position"], info.get("position_label")
                )
        info["points_jornada"] = (
            kept[pid]
            if pid in kept
            else player_round_points(catalog.get(str(pid)) or {}, jornada, team_rounds)
        )
        starters.append(info)

    total = sum(p["points_jornada"] or 0 for p in starters)
    return {
        "formation": entry.get("type"),
        "counting": entry.get("count"),
        "updated_at": entry.get("date"),
        "round_id": rnd.get("id"),
        "jornada": jornada,
        "league_position": entry.get("position"),
        "starters": starters,
        "bench": [],
        "points_sum": official if official is not None else total,
        "points_verified": official is not None and total == official,
    }


def slim_lineup_public(lineup: dict | None) -> dict | None:
    """Drop heavy fields before writing liga.json."""
    if not isinstance(lineup, dict):
        return None
    return {
        "formation": lineup.get("formation"),
        "counting": lineup.get("counting"),
        "updated_at": lineup.get("updated_at"),
        "round_id": lineup.get("round_id"),
        "league_position": lineup.get("league_position"),
        "points_sum": lineup.get("points_sum"),
        "points_verified": lineup.get("points_verified"),
        "starters": [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "position_label": p.get("position_label"),
                "team": p.get("team"),
                "points_jornada": p.get("points_jornada"),
                "price": p.get("price"),
            }
            for p in (lineup.get("starters") or [])
        ],
        "bench": [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "position_label": p.get("position_label"),
                "team": p.get("team"),
                "points_jornada": p.get("points_jornada"),
                "price": p.get("price"),
            }
            for p in (lineup.get("bench") or [])
        ],
    }


def build_lineups_by_round(
    history: list,
    catalog: dict[str, dict],
    teams: dict[str, dict],
    team_rounds: dict[int, list[int]],
    stored: dict[str, dict] | None = None,
) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        jornada = extract_round_number(entry.get("round"))
        detail = build_lineup_from_history(
            entry, catalog, teams, team_rounds, (stored or {}).get(str(jornada))
        )
        if not detail or detail.get("jornada") is None:
            continue
        public = slim_lineup_public(detail)
        if public:
            out[str(detail["jornada"])] = public
    return out


def build_roster(
    user_data: dict,
    catalog: dict[str, dict],
    teams: dict[str, dict],
    lineup_ids: set[int],
    bench_ids: set[int],
) -> list[dict]:
    roster = []
    for row in user_data.get("players") or []:
        pid = row.get("id")
        if pid is None:
            continue
        owner = row.get("owner") or {}
        info = slim_player(pid, catalog, teams)
        info.update(
            {
                "clause": owner.get("clause"),
                "bought_price": owner.get("price"),
                "owned_since": owner.get("date"),
                "in_xi": int(pid) in lineup_ids,
                "on_bench": int(pid) in bench_ids,
            }
        )
        roster.append(info)
    roster.sort(
        key=lambda p: (
            0 if p.get("in_xi") else 1 if p.get("on_bench") else 2,
            p.get("position") or 9,
            -(p.get("points") or 0),
        )
    )
    return roster


def enrich_league_feed(
    session: requests.Session,
    *,
    aliases: dict[str, str],
    normalize_name,
    by_name: dict[str, dict],
    standings: list[dict],
    live_standings: list[dict],
    board: list[dict],
    accept_all_new: bool,
    catalog: dict[str, dict] | None = None,
    teams: dict[str, dict] | None = None,
    current_jornada: int | None = None,
    team_rounds: dict[int, list[int]] | None = None,
    stored_lineups: dict[str, dict] | None = None,
) -> dict:
    team_rounds = team_rounds or {}
    stored_lineups = stored_lineups or {}
    print("Descargando mercado y plantillas…")
    if catalog is None or teams is None:
        catalog, teams = fetch_catalog(session)
    market = fetch_market(session)
    activity = parse_board_activity(board)
    live_by_id = {row.get("id"): row for row in live_standings}

    used_ids: set[int] = set()
    managers_extra: dict[str, dict] = {}

    for row in standings:
        remote_name = (row.get("name") or "").strip()
        web_name = normalize_name(remote_name, aliases)
        if web_name.lower() == "bonilla":
            continue
        if not accept_all_new and web_name not in by_name:
            continue
        user_id = row.get("id")
        detail = fetch_user_detail(session, int(user_id))
        time.sleep(0.05)
        live = live_by_id.get(user_id) or {}
        lineup = live.get("lineup") if isinstance(live.get("lineup"), dict) else {}
        starter_ids = {int(x) for x in (lineup.get("players") or []) if x is not None}
        bench_ids = {int(x) for x in (lineup.get("discarded") or []) if x is not None}
        history = detail.get("lineups") or []
        lineups_by_round = build_lineups_by_round(
            history, catalog, teams, team_rounds, stored_lineups.get(web_name)
        )
        live_detail = slim_lineup_public(
            build_lineup_detail(
                lineup,
                catalog,
                teams,
                current_jornada,
                team_rounds,
            )
        )
        if (
            current_jornada
            and live_detail
            and live_detail.get("starters")
            and str(current_jornada) not in lineups_by_round
        ):
            lineups_by_round[str(current_jornada)] = live_detail
        roster = build_roster(detail, catalog, teams, starter_ids, bench_ids)
        # Slim roster for public JSON
        roster_public = [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "position_label": p.get("position_label"),
                "team": p.get("team"),
                "points": p.get("points"),
                "points_last": p.get("points_last"),
                "price": p.get("price"),
                "clause": p.get("clause"),
                "in_xi": p.get("in_xi"),
                "on_bench": p.get("on_bench"),
            }
            for p in roster
        ]
        used_ids |= starter_ids | bench_ids
        used_ids |= {int(p["id"]) for p in roster if p.get("id") is not None}
        for lu in lineups_by_round.values():
            for p in lu.get("starters") or []:
                if p.get("id") is not None:
                    used_ids.add(int(p["id"]))

        managers_extra[web_name] = {
            "lineup": live_detail,
            "roster": roster_public,
            "lineups_by_round": lineups_by_round,
        }

        player = by_name.get(web_name)
        if player is not None:
            player["lineup"] = live_detail
            player["roster"] = roster_public
            player["lineups_by_round"] = lineups_by_round

    # Enrich market/activity with names
    for sale in market.get("sales") or []:
        pid = sale.get("player_id")
        if pid is not None:
            used_ids.add(int(pid))
            info = slim_player(pid, catalog, teams)
            sale["player"] = info["name"]
            sale["position_label"] = info["position_label"]
            sale["team"] = info["team"]
            sale["points_last"] = info["points_last"]

    for bucket in ("transfers", "market_deals", "clause_increments"):
        for row in activity.get(bucket) or []:
            pid = row.get("player_id")
            if pid is None:
                continue
            used_ids.add(int(pid))
            info = slim_player(pid, catalog, teams)
            row["player"] = info["name"]
            row["position_label"] = info["position_label"]
            row["team"] = info["team"]

    # Mismos nombres cortos que en el resto de la web
    def short(name: str | None) -> str | None:
        return normalize_name(name, aliases) if name else name

    for sale in market.get("sales") or []:
        sale["seller"] = short(sale.get("seller"))
    for bucket in ("transfers", "market_deals", "clause_increments"):
        for row in activity.get(bucket) or []:
            for key in ("from", "to", "manager"):
                if key in row:
                    row[key] = short(row[key])
            for bid in row.get("bids") or []:
                bid["manager"] = short(bid.get("manager"))

    players_index = {
        str(pid): slim_player(pid, catalog, teams) for pid in sorted(used_ids)
    }

    return {
        "market": market,
        "activity": activity,
        "players_index": players_index,
        "managers_extra": managers_extra,
    }
