import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import sheets_sync as S

HERE = Path(__file__).resolve().parent


def fresh(league="main", proj=30.0, pid=1, date="2026-12-09"):
    return {"league": league, "team_id": 1, "team": "Mine", "matchup": "Mine vs Other", "quinn_matchup": "Yes", "player_id": pid, "player": f"P{pid}",
            "opp": "LAL", "date": date, "day": "Wed", "tip": "7:30 PM", "proj": proj, "inj": "ACTIVE"}


def sheet_from(rows):
    return [S.PLAYER_HEADERS] + [[("" if v is None else v) for v in r] for r in rows]


def test_user_edits_survive_resync():
    first = S.merge_players([], {"main": [fresh(pid=1), fresh(pid=2, proj=25)]})
    sheet = sheet_from(first)
    # user fills status/actual/override in the sheet (values come back as strings)
    for row in sheet[1:]:
        if str(row[S.PLAYER_HEADERS.index("player_id")]) == "1":
            row[S.PLAYER_HEADERS.index("status")] = "Final"
            row[S.PLAYER_HEADERS.index("actual")] = "41.5"
    again = S.merge_players(sheet, {"main": [fresh(pid=1, proj=31.0), fresh(pid=2, proj=26.0)]})
    d = {str(r[S.PLAYER_HEADERS.index("player_id")]): dict(zip(S.PLAYER_HEADERS, r)) for r in again}
    assert d["1"]["status"] == "Final" and d["1"]["actual"] == 41.5 and d["1"]["proj"] == 31.0  # kept + refreshed
    assert d["2"]["status"] == "" and d["2"]["actual"] == ""


def test_other_leagues_untouched_and_stale_rows_dropped():
    sheet = sheet_from(S.merge_players([], {"main": [fresh(pid=1)], "league2": [fresh("league2", pid=9)]}))
    # only 'main' refreshed, and player 1's game is gone (already tipped off)
    out = S.merge_players(sheet, {"main": [fresh(pid=2)]})
    pi = S.PLAYER_HEADERS.index("player_id")
    assert any(r[0] == "league2" and str(r[pi]) == "9" for r in out)
    assert not any(r[0] == "main" and str(r[pi]) == "1" for r in out)


def test_matchups_replace_only_refreshed_leagues():
    old = [S.MATCHUP_HEADERS,
           ["main", "Main", 5, "A", "B", 1, 2, "2026-12-13", 0.25, "remaining", 10, "x"],
           ["league2", "L2", 5, "C", "D", 1, 2, "2026-12-13", 0.25, "remaining", 10, "x"]]
    new = {"main": [{"league": "main", "league_name": "Main", "matchup_period": 5, "home_team": "A",
                     "away_team": "B", "home_banked": 99, "away_banked": 2, "matchup_end": "2026-12-13",
                     "sd_pct": 0.25, "sd_basis": "remaining", "max_per_day": 10, "updated_at": "y"}]}
    out = S.merge_matchups(old, new)
    assert len(out) == 2 and any(r[0] == "league2" for r in out) and any(r[5] == 99 for r in out)


# ---- the page's JavaScript must agree with model.py
def _model():
    for p in (HERE, Path("/mnt/user-data/uploads")):
        if (p / "model.py").exists():
            sys.path.insert(0, str(p))
            import model
            return model
    pytest.skip("model.py not found")


def _js(expr_rows, N, sd, basis, banked):
    src = (HERE / "fantasy-live-odds.html").read_text()
    js = re.search(r"// MODEL-START(.*?)// MODEL-END", src, re.S).group(1)
    prog = js + f"""
const A = teamTotals({json.dumps(expr_rows[0])}, {N}), B = teamTotals({json.dumps(expr_rows[1])}, {N});
console.log(JSON.stringify(winProb({banked[0]}, A, {banked[1]}, B, {sd}, "{basis}")));"""
    out = subprocess.run(["node", "-e", prog], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("basis", ["remaining", "total"])
def test_js_matches_python_model(basis):
    model = _model()
    base = datetime(2026, 12, 9, 19, 0)
    now = datetime(2026, 12, 9, 6, 0)

    def team(fppgs, offset):
        players, rows = [], []
        for i, f in enumerate(fppgs):
            days = [(i + offset + j) % 5 for j in range(3)]
            players.append({"fppg": f, "injury_status": "ACTIVE", "expected_return": None,
                            "schedule": {d + 1: {"date": base + timedelta(days=d)} for d in days}})
            rows += [{"date": (base + timedelta(days=d)).date().isoformat(), "proj": f, "status": "",
                      "actual": "", "override": ""} for d in days]
        return players, rows

    pa, ra = team([55, 48, 44, 41, 39, 37, 35, 33, 31, 30, 28, 27, 26], 0)
    pb, rb = team([60, 52, 47, 43, 40, 36, 34, 32, 31, 29, 27, 26, 25], 2)
    periods = list(range(1, 6))
    rem_a, _ = model.team_expected_remaining(pa, periods, now, 10)
    rem_b, _ = model.team_expected_remaining(pb, periods, now, 10)
    p_py, _, ea, eb = model.win_probability(120.0, rem_a, 150.0, rem_b, 0.25, basis)
    got = _js((ra, rb), 10, 0.25, basis, (120.0, 150.0))
    assert abs(got["p"] - p_py) < 1e-5
    assert abs(got["expA"] - ea) < 1e-6 and abs(got["expB"] - eb) < 1e-6


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_actual_dnp_and_override_rules():
    d = "2026-12-09"
    rows = [
        {"date": d, "proj": 40, "status": "Final", "actual": "55", "override": ""},   # actual wins
        {"date": d, "proj": 30, "status": "DNP", "actual": "", "override": ""},        # 0, frees slot
        {"date": d, "proj": 20, "status": "", "actual": "", "override": "35"},         # override
        {"date": d, "proj": 10, "status": "Playing", "actual": "", "override": ""},    # projection
    ]
    prog = (re.search(r"// MODEL-START(.*?)// MODEL-END", (HERE / "fantasy-live-odds.html").read_text(), re.S).group(1)
            + f"console.log(JSON.stringify(teamTotals({json.dumps(rows)}, 10)));")
    t = json.loads(subprocess.run(["node", "-e", prog], capture_output=True, text=True, check=True).stdout)
    assert t["total"] == 55 + 35 + 10 and t["proj"] == 45 and t["open"] == 2 and t["actualized"] == 1


def test_my_matchup_sorts_first():
    mine = fresh(pid=1)
    other = {**fresh(pid=2), "team": "Aardvarks", "matchup": "Aardvarks vs Zebras", "quinn_matchup": "No"}
    rows = S.merge_players([], {"main": [other, mine]})
    assert rows[0][S.PLAYER_HEADERS.index("quinn_matchup")] == "Yes"
