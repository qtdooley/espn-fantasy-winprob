from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import streaming

MON = datetime(2026, 12, 7)                 # Monday 00:00
WED = MON + timedelta(days=2, hours=6)      # "today", 6am Wednesday


def sched(*day_offsets):
    return {i + 1: {"date": MON + timedelta(days=d, hours=19), "team": "X"}
            for i, d in enumerate(day_offsets)}


def pl(name, ppg, days, status="ACTIVE", slot="BE", team="AAA", owners=None):
    return NS(name=name, playerId=hash(name), proTeam=team, injuryStatus=status, lineupSlot=slot,
              schedule=sched(*days), stats={"2027_total": {"applied_avg": ppg}})


def league(roster, fas, swid="{ME}"):
    me = NS(team_id=1, team_name="Mine", roster=roster, owners=[{"id": swid}])
    return NS(teams=[me], free_agents=lambda size=200: fas)


def test_user_example(tmp_path):
    # Wed: A plays only Sat; FA B plays Wed/Thu/Sat/Sun -> +3
    core = [pl(f"core{i}", 30, [i % 7]) for i in range(8)]
    a = pl("A", 20, [5])
    b = pl("B", 18, [2, 3, 5, 6], team="BBB")
    rows = streaming.run(league(core + [a], [b]), tmp_path, "{me}", 2027,
                         set(range(1, 8)), WED, 10)
    assert rows and rows[0]["drop"] == "A" and rows[0]["add"] == "B"
    assert rows[0]["gain"] == 3 and rows[0]["start"] == "today"


def test_keeps_player_with_game_today(tmp_path):
    # A plays Wed (today) and Sat; B plays Thu/Fri/Sun. Swapping today would lose Wed,
    # so the swap starts Thursday and nets +2 (B: Thu,Fri,Sun = 3, A: Sat = 1).
    core = [pl(f"core{i}", 30, [i % 7]) for i in range(8)]
    a = pl("A", 20, [2, 5])
    b = pl("B", 18, [3, 4, 6], team="BBB")
    rows = streaming.run(league(core + [a], [b]), tmp_path, "{me}", 2027,
                         set(range(1, 8)), WED, 10)
    assert rows[0]["gain"] == 2 and rows[0]["start"] == "Thu"


def test_cap_makes_extra_games_worthless(tmp_path):
    # 10 other healthy players all play every remaining day -> no open slots -> no suggestion
    everyone = [pl(f"core{i}", 30, [2, 3, 4, 5, 6]) for i in range(10)]
    a = pl("A", 20, [5])
    b = pl("B", 18, [2, 3, 5, 6], team="BBB")
    rows = streaming.run(league(everyone + [a], [b]), tmp_path, "{me}", 2027,
                         set(range(1, 8)), WED, 10)
    assert rows == []


def test_filters(tmp_path):
    core = [pl(f"core{i}", 30, [i % 7]) for i in range(8)]
    a = pl("A", 20, [5])
    fas = [pl("hurt", 18, [2, 3, 5, 6], status="OUT", team="B1"),
           pl("scrub", 10, [2, 3, 5, 6], team="B2")]
    rows = streaming.run(league(core + [a], fas), tmp_path, "{me}", 2027,
                         set(range(1, 8)), WED, 10)
    assert rows == []


def test_injured_drop_is_swapped_immediately(tmp_path):
    core = [pl(f"core{i}", 30, [i % 7]) for i in range(8)]
    a = pl("A", 20, [2, 3, 5, 6], status="OUT")
    b = pl("B", 18, [2, 3], team="BBB")
    rows = streaming.run(league(core + [a], [b]), tmp_path, "{me}", 2027,
                         set(range(1, 8)), WED, 10)
    assert rows[0]["gain"] == 2 and rows[0]["start"] == "today"


def test_email_snippets(tmp_path):
    core = [pl(f"core{i}", 30, [i % 7]) for i in range(8)]
    streaming.run(league(core + [pl("A", 20, [5])], [pl("B", 18, [2, 3, 5, 6], team="BBB")]),
                  tmp_path, "{ME}", 2027, set(range(1, 8)), WED, 10)
    assert "Add <b>B</b>" in streaming.email_html(tmp_path)
    assert "drop A" in streaming.email_text(tmp_path)
