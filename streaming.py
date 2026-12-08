"""
Streaming digest: suggests drop/add swaps for YOUR team in each league, based on how many
usable games each side has left in the current matchup.

Called from pull.py (writes <league dir>/streaming.csv) and report.py (puts it in the email).

Rules
  * drop candidates : your players averaging < STREAM_DROP_PPG_MAX fantasy points per game (default 27)
  * add candidates  : healthy free agents averaging > STREAM_ADD_PPG_MIN (default 15)
  * a swap can start on any remaining day; the best start day is chosen. A drop who still has a
    game today is therefore kept until his games are done (dropping him early would cost a game).
  * only MAX_PER_DAY players count each day: on a day where your other healthy players already
    fill the cap, neither the dropped player's game nor the added player's game is worth anything.
  * an injured (OUT) drop candidate contributes no games, so he can be swapped immediately.
"""
import json
import os
from datetime import datetime
from html import escape
from pathlib import Path

import pandas as pd

DROP_PPG_MAX = float(os.environ.get("STREAM_DROP_PPG_MAX") or 27)
ADD_PPG_MIN = float(os.environ.get("STREAM_ADD_PPG_MIN") or 15)
MIN_GAIN = int(os.environ.get("STREAM_MIN_GAIN") or 1)
MAX_SUGGESTIONS = int(os.environ.get("STREAM_MAX") or 5)
FA_POOL = int(os.environ.get("STREAM_FA_POOL") or 200)

COLS = ["fantasy_team", "drop", "drop_ppg", "drop_games", "add", "add_ppg", "add_games",
        "gain", "start", "note"]


# ---------------------------------------------------------------- data helpers
def season_fppg(player, year):
    """This season's fantasy points per game under the league's scoring, or None if unavailable."""
    tot = (getattr(player, "stats", {}) or {}).get(f"{year}_total", {}) or {}
    v = tot.get("applied_avg")
    return float(v) if v else None


def game_days(schedule, remaining_periods, now):
    """Dates of this player's games that are still ahead in the current matchup."""
    out = set()
    for k, g in (schedule or {}).items():
        if int(k) in remaining_periods and g["date"] > now:
            out.add(g["date"].date())
    return out


def find_my_team(league, swid):
    """The team whose owner id matches the logged-in SWID cookie."""
    s = (swid or "").strip().lower()
    if not s:
        return None
    for t in league.teams:
        for o in getattr(t, "owners", None) or []:
            oid = o.get("id") if isinstance(o, dict) else o
            if oid and str(oid).strip().lower() == s:
                return t
    return None


# ---------------------------------------------------------------- core logic
def _open_slots(roster, exclude, days, cap):
    out = {}
    for d in days:
        playing = sum(1 for p in roster if p is not exclude and p["counts"] and d in p["games"])
        out[d] = max(0, cap - playing)
    return out


def best_swap(roster, drop, add, days, cap):
    """Best (net_gain, start_day, games_lost, games_gained) for dropping `drop` and adding `add`."""
    slots = _open_slots(roster, drop, days, cap)
    best = None
    for i, start in enumerate(days):
        tail = days[i:]
        lost = sum(1 for d in tail if drop["counts"] and d in drop["games"] and slots[d] > 0)
        gained = sum(1 for d in tail if d in add["games"] and slots[d] > 0)
        gain = gained - lost
        if best is None or gain > best[0] or (gain == best[0] and start > best[1]):
            best = (gain, start, lost, gained)
    return best


def suggest(roster, free_agents, cap, today):
    """roster / free_agents: dicts with name, ppg, games(set of dates), counts(bool), droppable(bool)."""
    days = sorted({d for p in roster + free_agents for d in p["games"]})
    if not days:
        return []
    drops = [p for p in roster if p["droppable"] and (p["ppg"] or 0) < DROP_PPG_MAX]
    adds = [p for p in free_agents if p["ppg"] is not None and p["ppg"] > ADD_PPG_MIN]
    cands = []
    for a in drops:
        for b in adds:
            gain, start, lost, gained = best_swap(roster, a, b, days, cap)
            if gain >= MIN_GAIN:
                cands.append({"drop": a, "add": b, "gain": gain, "start": start})
    cands.sort(key=lambda c: (-c["gain"], -c["add"]["ppg"]))
    used_d, used_a, picks = set(), set(), []
    for c in cands:
        if c["drop"]["name"] in used_d or c["add"]["name"] in used_a:
            continue
        used_d.add(c["drop"]["name"])
        used_a.add(c["add"]["name"])
        picks.append(c)
        if len(picks) >= MAX_SUGGESTIONS:
            break
    return picks


def _days_txt(games):
    return "/".join(d.strftime("%a") for d in sorted(games)) or "none"


def _rows(team_name, picks, today):
    rows = []
    for c in picks:
        a, b = c["drop"], c["add"]
        start = "today" if c["start"] == today else f"{c['start']:%a}"
        note = ""
        if a["games"] and c["start"] != today and any(d < c["start"] for d in a["games"]):
            note = f"keep {a['name']} until his earlier game(s) are done"
        elif not a["counts"]:
            note = f"{a['name']} is hurt"
        rows.append({"fantasy_team": team_name, "drop": a["name"], "drop_ppg": round(a["ppg"] or 0, 1),
                     "drop_games": _days_txt(a["games"]), "add": b["name"],
                     "add_ppg": round(b["ppg"], 1), "add_games": _days_txt(b["games"]),
                     "gain": c["gain"], "start": start, "note": note})
    return rows


# ---------------------------------------------------------------- pull.py hook
def run(league, out_dir, swid, year, remaining_periods, now, max_per_day):
    """Compute suggestions for the logged-in user's team and write streaming.csv. Never raises."""
    out = Path(out_dir) / "streaming.csv"
    try:
        team = find_my_team(league, swid)
        if team is None:
            print("Streaming: couldn't match your SWID to a team in this league; skipping digest")
            if out.exists():
                out.unlink()
            return None

        team_sched = {}
        for t in league.teams:
            for p in t.roster:
                team_sched.setdefault(p.proTeam, {}).update({int(k): v for k, v in p.schedule.items()})

        roster = []
        for p in team.roster:
            status = getattr(p, "injuryStatus", "ACTIVE")
            slot = getattr(p, "lineupSlot", "")
            roster.append({
                "name": p.name, "ppg": season_fppg(p, year) or 0.0,
                "games": game_days(p.schedule, remaining_periods, now),
                "counts": status not in ("OUT", "SUSPENSION") and slot != "IR",
                "droppable": slot != "IR",
            })

        fas = []
        for p in league.free_agents(size=FA_POOL):
            if getattr(p, "injuryStatus", "ACTIVE") not in ("ACTIVE", "NORMAL"):
                continue
            ppg = season_fppg(p, year)
            if ppg is None or ppg <= ADD_PPG_MIN:
                continue
            sched = getattr(p, "schedule", None) or team_sched.get(p.proTeam, {})
            fas.append({"name": p.name, "ppg": ppg, "games": game_days(sched, remaining_periods, now),
                        "counts": True, "droppable": False})

        picks = suggest(roster, fas, max_per_day, now.date())
        rows = _rows(team.team_name, picks, now.date())
        pd.DataFrame(rows, columns=COLS).to_csv(out, index=False)
        print(f"Streaming: {len(rows)} suggestion(s) for {team.team_name}")
        return rows
    except Exception as e:  # never let the digest break the daily run
        print(f"Streaming digest failed ({e!r}); continuing without it")
        return None


# ---------------------------------------------------------------- report.py hooks
def _load(league_dir):
    f = Path(league_dir) / "streaming.csv"
    if not f.exists():
        return None
    try:
        return pd.read_csv(f).fillna("")
    except pd.errors.EmptyDataError:
        return None


def email_html(league_dir) -> str:
    df = _load(league_dir)
    if df is None:
        return ""
    team = escape(str(df["fantasy_team"].iloc[0])) if len(df) else ""
    head = ('<h3 style="font-size:17px;margin:26px 0 4px">Streaming digest'
            + (f' <span style="font-weight:400;color:#52514e;font-size:13px">· {team}</span>' if team else "")
            + "</h3>")
    if df.empty:
        return head + '<p style="color:#52514e;font-size:13px;margin:0">No worthwhile swaps this week.</p>'
    rows = []
    for r in df.itertuples():
        when = f" · start {escape(str(r.start))}" if str(r.start) else ""
        note = (f'<div style="color:#52514e;font-size:12px">{escape(str(r.note))}</div>' if r.note else "")
        rows.append(
            '<div style="border:1px solid #e4e2dc;border-radius:8px;padding:8px 12px;margin:6px 0">'
            f'<div><b>+{int(r.gain)} games</b>{when}</div>'
            f'<div style="font-size:14px">Drop <b>{escape(str(r.drop))}</b> '
            f'({float(r.drop_ppg):.1f} ppg · {escape(str(r.drop_games))}) → '
            f'Add <b>{escape(str(r.add))}</b> ({float(r.add_ppg):.1f} ppg · {escape(str(r.add_games))})</div>'
            f'{note}</div>')
    return head + "".join(rows)


def email_text(league_dir) -> str:
    df = _load(league_dir)
    if df is None:
        return ""
    if df.empty:
        return "Streaming digest: no worthwhile swaps this week."
    lines = ["Streaming digest:"]
    for r in df.itertuples():
        lines.append(f"  +{int(r.gain)} games ({r.start}): drop {r.drop} ({r.drop_games}) -> "
                     f"add {r.add} ({r.add_games})")
    return "\n".join(lines)
