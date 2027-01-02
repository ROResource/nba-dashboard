#!/usr/bin/env python3
"""Build a durable, static NBA archive. No credentials or live browser requests."""
import argparse
import copy
import datetime as dt
import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
import re
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "site" / "data"
CHANNEL = "UCWJ2lWNubArHWmf3FIHbfcQ"
FEED = f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL}"
API = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
STANDINGS_API = "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"
PLAYER_API = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes"
PLAYER_REFRESH_SECONDS = 180
MVP_PLAYERS = {
    "5104157": "Victor Wembanyama",
    "3945274": "Luka Dončić",
    "4278073": "Shai Gilgeous-Alexander",
    "3112335": "Nikola Jokić",
    "3032977": "Giannis Antetokounmpo",
    "5041939": "Cooper Flagg",
}
MVP_FIELDS = ("PTS", "REB", "AST", "STL", "BLK")
EASTERN = ZoneInfo("America/New_York")
LOG = logging.getLogger("update")
NS = {"a": "http://www.w3.org/2005/Atom",
      "yt": "http://www.youtube.com/xml/schemas/2015",
      "m": "http://search.yahoo.com/mrss/"}


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def get(url, json_data=True):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (compatible; NBA-Daily-Personal-Dashboard/1.0)",
                "Accept-Language": "en-US,en;q=0.9"})
            with urllib.request.urlopen(req, timeout=25) as response:
                value = response.read().decode("utf-8")
            return json.loads(value) if json_data else value
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def load(path, default=None):
    return json.loads(path.read_text()) if path.exists() else copy.deepcopy(default)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
    tmp.replace(path)


def title_date(title):
    match = re.search(r"([A-Z][a-z]+ \d{1,2},? \d{4})", title)
    if match:
        try:
            return dt.datetime.strptime(match[1].replace(",", ""), "%B %d %Y").date().isoformat()
        except ValueError:
            pass
    return None


def video_kind(title):
    if re.search(r"\btop\s*(?:10|5)\s+plays\b", title, re.I):
        return "top_plays"
    if re.search(r"\bnightly\s+recap\b", title, re.I):
        return "recap"
    return None


def chapters(description):
    result = []
    for line in description.splitlines():
        match = re.match(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s+(.+?)\s*$", line)
        if match and not match[2].endswith(("...", "…")):
            parts = list(map(int, match[1].split(":")))
            seconds = sum(p * 60 ** i for i, p in enumerate(reversed(parts)))
            result.append({"label": match[2], "time": match[1], "seconds": seconds})
    return result


def video_record(video_id, title, description="", published=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Invalid YouTube video ID")
    return {"id": video_id, "title": title, "date": title_date(title),
            "kind": video_kind(title), "published": published,
            "source": f"https://www.youtube.com/watch?v={video_id}",
            "channel_id": CHANNEL, "chapters": chapters(description)}


def read_feed():
    root = ET.fromstring(get(FEED, False))
    # Atom feeds sometimes omit YouTube's "UC" channel prefix.
    if root.findtext("yt:channelId", namespaces=NS) not in (CHANNEL, CHANNEL[2:]):
        raise ValueError("Unexpected channel in NBA feed")
    return [video_record(e.findtext("yt:videoId", namespaces=NS),
                         e.findtext("a:title", "", NS),
                         e.findtext("m:group/m:description", "", NS),
                         e.findtext("a:published", namespaces=NS))
            for e in root.findall("a:entry", NS)]


def discover_videos(limit):
    """Official channel searches cover uploads that have fallen out of RSS."""
    result = []
    for query in ("nightly%20recap", "top%20plays"):
        process = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--playlist-end",
             str(limit), "--dump-json", "--skip-download", "--no-warnings",
             "--socket-timeout", "20", "--retries", "2",
             f"https://www.youtube.com/@NBA/search?query={query}"],
            capture_output=True, text=True, timeout=180)
        if process.returncode:
            LOG.warning("Channel discovery: %s", process.stderr[-400:])
        for line in process.stdout.splitlines():
            v = json.loads(line)
            if v.get("channel_id") == CHANNEL:
                result.append(video_record(v["id"], v.get("title", ""),
                                           v.get("description") or ""))
    return result


def enrich_recap(video):
    """Read only public metadata; never download video/audio."""
    page = get(video["source"], False)
    marker = re.search(r"(?:var\s+)?ytInitialPlayerResponse\s*=\s*", page)
    if marker:
        player, _ = json.JSONDecoder().raw_decode(page[marker.end():])
        details = player.get("videoDetails", {})
        if not details:
            # Bot/login walls may omit player metadata but leave public
            # descriptions in the page's videoSecondaryInfoRenderer.
            data_marker = re.search(r"(?:var\s+)?ytInitialData\s*=\s*", page)
            if data_marker:
                data, _ = json.JSONDecoder().raw_decode(page[data_marker.end():])
                stack = [data]
                while stack:
                    node = stack.pop()
                    if isinstance(node, dict):
                        renderer = node.get("videoSecondaryInfoRenderer", {})
                        runs = renderer.get("description", {}).get("runs", [])
                        description = renderer.get("attributedDescription", {}).get("content", "")
                        if not description:
                            description = "".join(r.get("text", "") for r in runs)
                        found = chapters(description)
                        if found:
                            video["chapters"] = found
                            video["metadata_enriched"] = True
                            return video
                        stack.extend(node.values())
                    elif isinstance(node, list):
                        stack.extend(node)
            return video
        if details.get("channelId") != CHANNEL:
            raise ValueError("Unexpected video channel")
        found = chapters(details.get("shortDescription", ""))
        if found:
            video["chapters"] = found
        video["duration_seconds"] = int(details.get("lengthSeconds", 0))
    return video


def team_record(competitor):
    t = competitor["team"]
    return {"id": str(t["id"]), "name": t["displayName"],
            "short_name": t.get("name", t["displayName"]),
            "abbreviation": t["abbreviation"], "logo": t.get("logo", ""),
            "score": int(competitor["score"]),
            "periods": [int(p["value"]) for p in competitor.get("linescores", [])],
            "record": next((r["summary"] for r in competitor.get("records", [])
                            if r.get("type") == "total"), ""),
            "players": [], "totals": {}}


def boxscore(summary):
    result = {}
    for team in summary.get("boxscore", {}).get("players", []):
        players, totals = [], {}
        for group in team.get("statistics", []):
            labels = group.get("labels", [])
            totals.update(dict(zip(labels, group.get("totals", []))))
            for item in group.get("athletes", []):
                athlete = item.get("athlete", {})
                players.append({
                    "id": str(athlete["id"]), "name": athlete["displayName"],
                    "short_name": athlete.get("shortName", athlete["displayName"]),
                    "starter": bool(item.get("starter")), "dnp": bool(item.get("didNotPlay")),
                    "reason": item.get("reason", ""),
                    "stats": dict(zip(labels, item.get("stats", [])))})
        result[str(team["team"]["id"])] = {"players": players, "totals": totals}
    return result


def refresh_day(day, force=False):
    path = DATA / "days" / f"{day}.json"
    old = load(path, {"date": day, "games": [], "videos": {}})
    board = get(f"{API}/scoreboard?dates={day.replace('-', '')}&limit=100")
    if not isinstance(board.get("events"), list):
        raise ValueError("Scoreboard is missing its events array")
    old_games = {g["id"]: g for g in old.get("games", [])}
    games, failures = [], []
    for event in board["events"]:
        if not event.get("status", {}).get("type", {}).get("completed"):
            continue
        competition = event["competitions"][0]
        competitors = {c["homeAway"]: c for c in competition["competitors"]}
        game = {"id": event["id"], "name": event["name"],
                "season_year": event.get("season", {}).get("year") or board.get("season", {}).get("year"),
                "season_type": event.get("season", {}).get("type") or board.get("season", {}).get("type"),
                "status": event["status"]["type"].get("shortDetail", "Final"),
                "source": f"https://www.espn.com/nba/boxscore/_/gameId/{event['id']}",
                "observed_at": now(),
                "away": team_record(competitors["away"]),
                "home": team_record(competitors["home"])}
        previous = old_games.get(game["id"])
        for key in ("season_year", "season_type"):
            if not game[key] and previous:
                game[key] = previous.get(key)
        complete = previous and all(previous[s].get("players") for s in ("away", "home"))
        # Recheck yesterday/recent corrections even when archived.
        if complete and not force:
            for side in ("away", "home"):
                game[side].update({k: previous[side][k] for k in ("players", "totals")})
        else:
            try:
                boxes = boxscore(get(f"{API}/summary?event={game['id']}"))
                for side in ("away", "home"):
                    if not boxes.get(game[side]["id"], {}).get("players"):
                        raise ValueError("Player box score not available yet")
                    game[side].update(boxes[game[side]["id"]])
            except Exception as exc:
                failures.append(f"{day} {game['id']}: {exc}")
                if complete:
                    for side in ("away", "home"):
                        game[side].update({k: previous[side][k] for k in ("players", "totals")})
                else:
                    game["boxscore_status"] = "pending"
        games.append(game)
    # Preserve already archived finals if a temporary empty response arrives.
    merged = {g["id"]: g for g in old.get("games", [])}
    merged.update({g["id"]: g for g in games})
    old.update({"games": list(merged.values()), "scores_checked_at": now(),
                "scheduled_games": len(board["events"]),
                "pending_games": sum(not e.get("status", {}).get("type", {}).get("completed")
                                     for e in board["events"])})
    save(path, old)
    return failures


def schedule_game(event):
    """Keep only fixture metadata; never publish live scores in this panel."""
    competition = event["competitions"][0]
    competitors = {c["homeAway"]: c["team"] for c in competition["competitors"]}
    status = event["status"]["type"]
    start = event.get("date") or competition.get("date")
    if not start or dt.datetime.fromisoformat(start.replace("Z", "+00:00")).tzinfo is None:
        raise ValueError("Fixture start time must include a timezone")
    return {
        "id": str(event["id"]), "start_time": start,
        "time_tbd": bool(competition.get("timeValid") is False or
                         status.get("name") == "STATUS_TIME_TBD"),
        "state": status.get("state", "pre"),
        "status_name": status.get("name", ""),
        "status": status.get("description", "Scheduled"),
        "completed": bool(status.get("completed")),
        **{side: {"id": str(competitors[side]["id"]),
                  "name": competitors[side]["displayName"],
                  "abbreviation": competitors[side].get("abbreviation", "")}
           for side in ("away", "home")}}


def refresh_schedule(today):
    """Today plus seven days, with independent last-good fallback per date."""
    previous = load(DATA / "schedule.json", {})
    saved_days = {d["date"]: d for d in previous.get("days", [])}
    days, failures = [], []
    for offset in range(8):
        date = (today + dt.timedelta(days=offset)).isoformat()
        previous_day = saved_days.get(date, {})
        try:
            board = get(f"{API}/scoreboard?dates={date.replace('-', '')}&limit=100")
            if not isinstance(board.get("events"), list):
                raise ValueError("Scoreboard is missing its events array")
            games = [schedule_game(event) for event in board["events"]]
            if len({g["id"] for g in games}) != len(games):
                raise ValueError("Duplicate fixture IDs")
            if not games and previous_day.get("games"):
                raise ValueError("Unexpected empty response; keeping saved fixtures")
            days.append({"date": date, "checked_at": now(), "status": "ok",
                         "games": sorted(games, key=lambda g: (g["start_time"], g["id"]))})
        except Exception as exc:
            failures.append(f"Schedule {date}: {exc}")
            has_saved = isinstance(previous_day.get("games"), list)
            days.append({"date": date, "checked_at": previous_day.get("checked_at"),
                         "status": "stale" if has_saved else "unavailable",
                         "games": previous_day.get("games") if has_saved else None})
    save(DATA / "schedule.json", {
        "schema_version": 1, "generated_at": now(), "from_date": today.isoformat(),
        "through_date": days[-1]["date"], "game_date_timezone": "America/New_York",
        "source": "https://www.espn.com/nba/schedule", "days": days})
    return failures


def standings_stats(entry):
    stats = {s["name"]: s for s in entry.get("stats", [])}

    def number(name, required=False):
        value = stats.get(name, {}).get("value")
        valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        if not valid and required:
            raise ValueError(f"Missing standings statistic: {name}")
        return value if valid else None

    def text(name):
        return stats.get(name, {}).get("displayValue") or None

    wins, losses = number("wins", True), number("losses", True)
    pct, rank = number("winPercent", True), number("playoffSeed", True)
    if (wins < 0 or losses < 0 or wins != int(wins) or losses != int(losses)
            or not 0 <= pct <= 1 or not 1 <= rank <= 15 or rank != int(rank)):
        raise ValueError("Invalid standings record or conference rank")
    if wins + losses and abs(pct - wins / (wins + losses)) > .001:
        raise ValueError("Record and win percentage disagree")
    return {"wins": int(wins), "losses": int(losses), "win_pct": pct,
            "conference_rank": int(rank), "conference_gb": number("gamesBehind"),
            "last_ten": text("Last Ten Games"), "streak": text("streak"),
            "home_record": text("Home"), "away_record": text("Road"),
            "points_for": number("avgPointsFor"),
            "points_against": number("avgPointsAgainst"),
            "point_diff": number("differential")}


def build_standings(conference_data, division_data):
    """Use provider grouping/ranks, never infer divisions from team names."""
    season = conference_data["season"]
    year = season["year"]
    if division_data["season"]["year"] != year:
        raise ValueError("Standings seasons disagree")
    conferences, divisions, teams, memberships = [], [], [], {}
    for conference in division_data["children"]:
        for division in conference["children"]:
            table = division["standings"]
            if table["season"] != year or table["seasonType"] != 2:
                raise ValueError("Division table is not the requested regular season")
            entries = table["entries"]
            if len(entries) != 5:
                raise ValueError("Incomplete division standings")
            divisions.append({"id": str(division["id"]), "name": division["name"],
                              "conference_id": str(conference["id"])})
            for entry in entries:
                team_id = str(entry["team"]["id"])
                if team_id in memberships:
                    raise ValueError("Duplicate division membership")
                memberships[team_id] = (str(conference["id"]), str(division["id"]),
                                        standings_stats(entry))
    for conference in conference_data["children"]:
        conf_id = str(conference["id"])
        table = conference["standings"]
        if table["season"] != year or table["seasonType"] != 2 or len(table["entries"]) != 15:
            raise ValueError("Incomplete or wrong-season conference standings")
        conferences.append({"id": conf_id, "name": conference["name"]})
        ranks = set()
        for entry in table["entries"]:
            team = entry["team"]
            team_id, stats = str(team["id"]), standings_stats(entry)
            membership = memberships.get(team_id)
            if not membership or membership[0] != conf_id:
                raise ValueError("Conference/division membership mismatch")
            # The two requests must describe one consistent observation.
            if any(stats[key] != membership[2][key] for key in ("wins", "losses", "conference_rank")):
                raise ValueError("Standings changed between source requests")
            if stats["conference_rank"] in ranks:
                raise ValueError("Duplicate conference rank")
            ranks.add(stats["conference_rank"])
            teams.append({"id": team_id, "name": team["displayName"],
                          "short_name": team.get("shortDisplayName") or team["displayName"],
                          "abbreviation": team["abbreviation"], "conference_id": conf_id,
                          "division_id": membership[1], "stats": stats})
    if (len(conferences) != 2 or len({c["id"] for c in conferences}) != 2
            or len(divisions) != 6 or len(teams) != 30
            or len({t["id"] for t in teams}) != 30 or set(memberships) != {t["id"] for t in teams}
            or len({d["id"] for d in divisions}) != 6):
        raise ValueError("Incomplete or duplicate NBA standings")
    return {"season": {"year": year, "label": season["displayName"], "type": 2},
            "conferences": conferences, "divisions": divisions, "teams": teams}


def refresh_standings():
    path = DATA / "standings.json"
    previous = load(path, {})
    checked = now()
    try:
        conference = get(f"{STANDINGS_API}?seasontype=2")
        year = int(conference["season"]["year"])
        division = get(f"{STANDINGS_API}?season={year}&seasontype=2&type=0&level=3")
        result = build_standings(conference, division)
        save(path, {"schema_version": 1, "generated_at": checked, "checked_at": checked,
                    "status": "ok", "source": "https://www.espn.com/nba/standings", **result})
        return []
    except Exception as exc:
        if previous.get("teams"):
            result = {**previous, "status": "stale", "generated_at": checked}
        else:
            result = {"schema_version": 1, "generated_at": checked, "checked_at": None,
                      "status": "unavailable", "source": "https://www.espn.com/nba/standings",
                      "season": None, "conferences": [], "divisions": [], "teams": []}
        save(path, result)
        return [f"Standings: {exc}"]


def player_season_path(year, season_type, player_id):
    label = f"{year - 1}-{str(year)[-2:]}"
    return DATA / "players" / label / ("playoffs" if season_type == 3 else "regular") / f"{player_id}.json"


def player_season_stats(payload, year, season_type):
    """Select a season's per-game row; never use career or one-team splits."""
    categories = payload.get("categories")
    if categories is None and any(f.get("name") == "league" and f.get("value") == "nba"
                                  for f in payload.get("filters", [])):
        # ESPN's valid empty NBA response for players with no published NBA row.
        return None
    if not isinstance(categories, list):
        raise ValueError("Player statistics categories are missing")
    expected = "Postseason Averages" if season_type == 3 else "Regular Season Averages"
    average = [c for c in categories if c.get("displayName") == expected]
    if not categories:
        return None
    if len(average) != 1:
        raise ValueError("Expected player averages category is missing or duplicated")
    category = average[0]
    rows = [r for r in category["statistics"] if r.get("season", {}).get("year") == year]
    if not rows:
        return None
    if len(rows) > 1:
        combined = [r for r in rows if not r.get("teamId") and "Totals" in r.get("teamSlug", "")]
        if len(combined) != 1:
            raise ValueError("Traded player has no unambiguous combined season row")
        row = combined[0]
    else:
        row = rows[0]
    if len(category["names"]) != len(row["stats"]):
        raise ValueError("Player statistic labels and values disagree")
    raw = dict(zip(category["names"], row["stats"]))
    fields = {"gp": "gamesPlayed", "mpg": "avgMinutes", "ppg": "avgPoints",
              "rpg": "avgRebounds", "apg": "avgAssists", "spg": "avgSteals",
              "bpg": "avgBlocks", "tov": "avgTurnovers", "fg_pct": "fieldGoalPct",
              "three_pct": "threePointFieldGoalPct", "ft_pct": "freeThrowPct"}
    stats = {}
    for key, field in fields.items():
        value = raw.get(field)
        if value in (None, "", "-", "--"):
            stats[key] = None
            continue
        if isinstance(value, bool):
            raise ValueError("Boolean player statistic")
        value = float(value)
        if not math.isfinite(value) or value < 0 or (key.endswith("_pct") and value > 100):
            raise ValueError("Invalid player statistic")
        stats[key] = value
    gp = stats["gp"]
    if gp is None or gp != int(gp):
        raise ValueError("Player games played is missing or non-integer")
    if not gp:
        return None
    stats["gp"] = int(gp)
    return stats


def player_targets(days):
    targets = {}
    for day in days:
        date = dt.date.fromisoformat(day["date"])
        for game in day["games"]:
            year = game.get("season_year") or date.year + (date.month >= 7)
            phase = 3 if game.get("season_type") == 3 else 2
            for side in ("away", "home"):
                for player in game[side].get("players", []):
                    player_id = str(player["id"])
                    if not re.fullmatch(r"\d+", player_id):
                        raise ValueError("Player ID must be numeric")
                    key = (year, phase, player_id)
                    target = targets.setdefault(key, {
                        "year": year, "type": phase, "id": player_id,
                        "name": player["name"], "through": day["date"], "played": {}})
                    target["through"] = max(target["through"], day["date"])
                    if (game.get("season_type") != 1 and not player.get("dnp")
                            and player.get("stats", {}).get("MIN") not in (None, "", "--", "DNP")):
                        target["played"][game["id"]] = day["date"]
    return targets.values()


def player_failure(target, previous, attempt, reason):
    year, phase, player_id = target["year"], target["type"], target["id"]
    if previous.get("stats"):
        saved = {**previous, "status": "stale", "generated_at": attempt,
                 "attempted_archive_through": target["through"],
                 "attempted_archive_gp": len(target["played"])}
    else:
        saved = {"schema_version": 1, "id": player_id, "name": target["name"],
                 "season": {"year": year, "label": f"{year - 1}-{str(year)[-2:]}", "type": phase},
                 "scope": "all_teams", "generated_at": attempt, "checked_at": None,
                 "status": "unavailable", "stats": None,
                 "archive_through": target["through"], "archive_gp": len(target["played"]),
                 "source": f"https://www.espn.com/nba/player/stats/_/id/{player_id}"}
    save(player_season_path(year, phase, player_id), saved)
    return f"Player {player_id} ({year}/{phase}): {reason}"


def refresh_player(target):
    year, phase, player_id = target["year"], target["type"], target["id"]
    path = player_season_path(year, phase, player_id)
    previous = load(path, {})
    attempt = now()
    try:
        payload = get(f"{PLAYER_API}/{player_id}/stats?season={year}&seasontype={phase}")
        stats = player_season_stats(payload, year, phase)
        minimum = len(target["played"])
        if previous.get("stats"):
            new_games = sum(date > previous["archive_through"] for date in target["played"].values())
            if new_games:
                minimum = max(minimum, previous["stats"]["gp"] + new_games)
        if stats is None and previous.get("stats"):
            raise ValueError("Unexpected empty season response; keeping last-good averages")
        if stats is not None and stats["gp"] < minimum:
            raise ValueError("Season statistics have not caught up with completed archived games")
        save(path, {
            "schema_version": 1, "id": player_id, "name": target["name"],
            "season": {"year": year, "label": f"{year - 1}-{str(year)[-2:]}", "type": phase},
            "scope": "all_teams", "generated_at": attempt, "checked_at": attempt,
            "status": "ok" if stats else "no_stats", "stats": stats,
            "archive_through": target["through"], "archive_gp": len(target["played"]),
            "source": f"https://www.espn.com/nba/player/stats/_/id/{player_id}"})
        return None
    except Exception as exc:
        return player_failure(target, previous, attempt, exc)


def refresh_players(days):
    targets = list(player_targets(days))
    if not targets:
        return []
    current_year = max(t["year"] for t in targets)
    stamp = dt.datetime.fromisoformat(now())
    due = []
    for target in targets:
        previous = load(player_season_path(target["year"], target["type"], target["id"]), {})
        changed = (previous.get("attempted_archive_through", previous.get("archive_through")) != target["through"]
                   or previous.get("attempted_archive_gp", previous.get("archive_gp")) != len(target["played"]))
        observed = previous.get("checked_at") if previous.get("status") == "ok" else previous.get("generated_at")
        age = (stamp - dt.datetime.fromisoformat(observed)).total_seconds() if observed else math.inf
        retry = previous.get("status") in ("stale", "unavailable", "no_stats") and age >= 3600
        weekly = target["year"] == current_year and age >= 7 * 86400
        if not previous or changed or retry or weekly:
            due.append(target)
    LOG.info("Player season snapshots: %d due of %d contexts", len(due), len(targets))
    deadline = time.monotonic() + PLAYER_REFRESH_SECONDS

    def bounded_refresh(target):
        if time.monotonic() > deadline:
            previous = load(player_season_path(target["year"], target["type"], target["id"]), {})
            return player_failure(target, previous, now(), "Refresh time budget reached; deferred")
        return refresh_player(target)

    with ThreadPoolExecutor(max_workers=4) as pool:
        failures = [problem for problem in pool.map(bounded_refresh, due) if problem]
    if not failures:
        pending = sum(load(player_season_path(t["year"], t["type"], t["id"])).get("status")
                      in ("stale", "unavailable") for t in targets)
        if pending:
            failures.append(f"{pending} player season snapshots remain stale/unavailable; retry cooldown active")
    return failures if len(failures) <= 10 else failures[:10] + [f"{len(failures) - 10} additional player refresh failures"]


def mvp_lines(payload, year):
    """Use ESPN's regular-season averages and most recent completed appearance."""
    label = f"{year - 1}-{str(year)[-2:]}"
    if not any(f.get("name") == "season" and str(f.get("value")) == str(year)
               for f in payload["filters"]):
        raise ValueError("Unexpected game log season")
    regular = next((s for s in payload["seasonTypes"]
                    if s["displayName"] == f"{label} Regular Season"), None)
    if regular is None:
        return None, None
    labels = payload["labels"]

    def stats(values, cast, fields=MVP_FIELDS):
        if len(values) != len(labels):
            raise ValueError("Incomplete game log stat line")
        row = dict(zip(labels, values))
        result = {field: cast(row[field]) for field in fields}
        if any(not math.isfinite(n) or n < 0 for n in result.values()):
            raise ValueError("Invalid game log statistic")
        return result

    appearances = {}
    for category in regular["categories"]:
        for entry in category["events"]:
            event_id = entry["eventId"]
            event = payload["events"][event_id]
            values = entry.get("stats") or []
            if event.get("gameResult") not in ("W", "L") or not values:
                continue
            minutes = dict(zip(labels, values)).get("MIN")
            if minutes in (None, "", "-", "--", "DNP"):
                continue
            start = dt.datetime.fromisoformat(event["gameDate"]).astimezone(EASTERN)
            appearances[event_id] = (start, event, stats(values, int))
    if not appearances and not regular["categories"]:
        return None, None
    summary = {row["type"]: row["stats"] for row in regular["summary"]["stats"]}
    # Rebounds and other counting stats may receive corrections at different times.
    # Use scoring totals as a completeness check, not to recalculate the averages.
    total_points = stats(summary["total"], int, ("PTS",))["PTS"]
    if not appearances:
        raise ValueError("Regular-season log has no completed appearances")
    if total_points == sum(row[2]["PTS"] for row in appearances.values()):
        averages = {"gp": len(appearances), **stats(summary["avg"], float)}
    else:
        # ESPN's season summary can lag the game log by hours. Keep the newest game
        # and derive averages from the same log so both tables stay consistent.
        count = len(appearances)
        averages = {"gp": count, **{f: round(sum(r[2][f] for r in appearances.values()) / count + 1e-9, 1)
                                    for f in MVP_FIELDS}}
    game_id, (start, event, line) = max(appearances.items(), key=lambda item: item[1][0])
    if not re.fullmatch(r"\d+", game_id) or event["atVs"] not in ("@", "vs"):
        raise ValueError("Invalid game log matchup")
    return averages, {
        "id": game_id, "date": start.date().isoformat(), "team": event["team"]["abbreviation"],
        "opponent": event["opponent"]["abbreviation"], "venue": event["atVs"], "stats": line,
    }


def refresh_mvp(year):
    path = DATA / "mvp.json"
    previous = load(path, {})
    saved = {p["id"]: p for p in previous.get("players", [])} if previous.get("season_year") == year else {}
    checked = now()

    def refresh(candidate):
        player_id, name = candidate
        row = {"id": player_id, "name": name}
        old = saved.get(player_id, {})
        try:
            payload = get(f"{PLAYER_API}/{player_id}/gamelog?season={year}")
            averages, last_game = mvp_lines(payload, year)
            if old.get("last_game") and (not last_game
                    or last_game["date"] < old["last_game"]["date"]
                    or averages["gp"] < old["averages"]["gp"]):
                raise ValueError("Provider returned an older game log")
            return {**row, "averages": averages, "last_game": last_game, "checked_at": checked,
                    "status": "ok" if last_game else "no_stats"}, None
        except Exception as exc:
            if old.get("last_game"):
                return {**old, **row, "status": "stale"}, f"MVP tracker {name}: {exc}"
            return {**row, "averages": None, "last_game": None, "checked_at": None,
                    "status": "unavailable"}, f"MVP tracker {name}: {exc}"

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(refresh, MVP_PLAYERS.items()))
    save(path, {"schema_version": 1, "generated_at": checked, "season_year": year,
                "season_label": f"{year - 1}-{str(year)[-2:]}",
                "players": [row for row, _ in results]})
    return [problem for _, problem in results if problem]


def run(args):
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "days").mkdir(exist_ok=True)
    today = dt.datetime.now(ZoneInfo("America/New_York")).date()
    end = dt.date.fromisoformat(args.to_date) if args.to_date else today - dt.timedelta(days=1)
    start = dt.date.fromisoformat(args.from_date) if args.from_date else end - dt.timedelta(days=args.days - 1)
    if end < start:
        raise ValueError("--to must not precede --from")
    problems, score_success = [], 0
    # Schedule is always relative to today, even during an archive backfill.
    schedule_problems = refresh_schedule(today)
    problems.extend(schedule_problems)
    standings_problems = refresh_standings()
    problems.extend(standings_problems)
    # Use the provider's regular season, not the selected archive/backfill date.
    standings = load(DATA / "standings.json", {})
    fallback_year = today.year + (today.month >= 10)
    mvp_problems = refresh_mvp((standings.get("season") or {}).get("year") or fallback_year)
    problems.extend(mvp_problems)
    current = start
    while current <= end:
        day = current.isoformat()
        try:
            problems.extend(refresh_day(day, force=current >= end - dt.timedelta(days=1)))
            score_success += 1
            LOG.info("Scores: %s", day)
        except Exception as exc:
            problems.append(f"Scores {day}: {exc}")
        current += dt.timedelta(days=1)
    videos, video_success = [], False
    try:
        videos = read_feed()
        video_success = True
    except Exception as exc:
        problems.append(f"YouTube RSS: {exc}")
    if not args.skip_discovery:
        try:
            discovered = discover_videos(args.video_limit)
            # RSS has complete descriptions; prefer it over search snippets.
            ids = {v["id"] for v in videos}
            videos.extend(v for v in discovered if v["id"] not in ids)
            video_success = video_success or bool(discovered)
        except Exception as exc:
            problems.append(f"YouTube channel search: {exc}")
    for v in videos:
        if not v["date"] or not v["kind"]:
            continue
        # Don't create sparse older archive entries outside the requested backfill.
        path = DATA / "days" / f"{v['date']}.json"
        if not path.exists() and not (start.isoformat() <= v["date"] <= end.isoformat()):
            continue
        day = load(path, {"date": v["date"], "games": [], "videos": {}})
        previous = day["videos"].get(v["kind"], {})
        if previous.get("id") == v["id"]:
            v["chapters"] = max((v["chapters"], previous.get("chapters", [])), key=len)
        if v["kind"] == "recap" and not previous.get("metadata_enriched"):
            try:
                v = enrich_recap(v)
                v["metadata_enriched"] = v.get("metadata_enriched", False) or bool(v.get("duration_seconds"))
            except Exception as exc:
                LOG.warning("Recap metadata %s: %s", v["id"], exc)
        else:
            for key in ("metadata_enriched", "duration_seconds"):
                if key in previous:
                    v[key] = previous[key]
        day["videos"][v["kind"]] = v
        day["videos_checked_at"] = now()
        save(path, day)
    manifest = []
    for path in sorted((DATA / "days").glob("*.json"), reverse=True):
        day = load(path)
        date = dt.date.fromisoformat(day["date"])
        season_start = date.year if date.month >= 7 else date.year - 1
        manifest.append({"date": day["date"], "games": len(day.get("games", [])),
                         "scheduled_games": day.get("scheduled_games"),
                         "pending_games": day.get("pending_games", 0),
                         "season": f"{season_start}-{str(season_start + 1)[2:]}",
                         "top_plays": bool(day.get("videos", {}).get("top_plays")),
                         "recap": bool(day.get("videos", {}).get("recap"))})
    previous_index = load(DATA / "index.json", {})
    player_problems = refresh_players([load(p) for p in sorted((DATA / "days").glob("*.json"))])
    problems.extend(player_problems)
    status = {"updated_at": now(), "days": manifest,
              "sources": {"videos": FEED, "scores": f"{API}/scoreboard"},
              "health": {"scores": "ok" if score_success else "error",
                         "videos": "ok" if video_success else "error",
                         "schedule": "error" if schedule_problems else "ok",
                         "standings": "error" if standings_problems else "ok",
                         "mvp": "error" if mvp_problems else "ok",
                         "players": "error" if player_problems else "ok",
                         "warnings": problems},
              "last_successful_scores_at": now() if score_success else previous_index.get("last_successful_scores_at"),
              "last_successful_videos_at": now() if video_success else previous_index.get("last_successful_videos_at")}
    save(DATA / "index.json", status)
    for problem in problems:
        LOG.warning(problem)
    LOG.info("Archived %d dates; %d warnings", len(manifest), len(problems))
    # A partial source outage retains useful data but fails the Action visibly.
    return 1 if problems or not score_success or not video_success else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--from", dest="from_date")
    parser.add_argument("--to", dest="to_date")
    parser.add_argument("--video-limit", type=int, default=20)
    parser.add_argument("--skip-discovery", action="store_true")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(run(parser.parse_args()))
