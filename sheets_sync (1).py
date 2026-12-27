"""
Two-way-ish Google Sheet bridge.

  GitHub Action  --writes-->  Sheet  --read live by-->  the "Fantasy live odds" Claude artifact
                              ^
                              you edit status / actual / override during the day

Tabs
  Players   one row per rostered player per UPCOMING game (games already tipped off when the
            Action ran are in ESPN's banked score, so they are not listed).
            Auto columns are overwritten each run. YOUR columns (status, actual, override)
            are kept: rows are matched on league + team + player + date.
  Matchups  one row per matchup: ESPN's banked scores, matchup end, model settings.

Needs (set in GitHub): secret GOOGLE_SERVICE_ACCOUNT_JSON, variable GOOGLE_SHEET_ID.
The sheet must be shared with the service account (Editor). It does NOT need to be public:
the artifact reads it through your own Google Sheets connector in Claude.
"""
import json
from datetime import datetime
from pathlib import Path

import pandas as pd

PLAYER_HEADERS = ["league", "team_id", "team", "matchup", "quinn_matchup", "player_id", "player",
                  "opp", "date", "day", "tip", "proj", "inj", "status", "actual", "override"]
USER_COLS = ["status", "actual", "override"]
NUMERIC = {"proj", "actual", "override"}
MATCHUP_HEADERS = ["league", "league_name", "matchup_period", "home_team", "away_team",
                   "home_banked", "away_banked", "matchup_end", "sd_pct", "sd_basis",
                   "max_per_day", "updated_at"]
STATUS_OPTIONS = ["Scheduled", "Playing", "Final", "DNP"]


# ---------------------------------------------------------------- pure helpers (tested)
def _coerce(col, v):
    """Sheet values come back as strings; keep numeric columns numeric so they stay numbers."""
    if v is None or v == "":
        return ""
    if col in NUMERIC:
        try:
            return float(v)
        except (TypeError, ValueError):
            return str(v)
    return str(v)


def _key(d):
    return (str(d["league"]), str(d["team_id"]), str(d["player_id"]), str(d["date"]))


def _sort_key(row):
    d = dict(zip(PLAYER_HEADERS, row))
    proj = d["proj"] if isinstance(d["proj"], float) else 0.0
    # your own matchup first, then by matchup, team, date, projection
    return (d["league"], d["quinn_matchup"] != "Yes", d["matchup"], d["team"], d["date"], -proj, d["player"])


def merge_players(existing_values, fresh_by_league):
    """
    existing_values: sheet contents as list of lists (header first), or [].
    fresh_by_league: {league_slug: [row dicts with the auto columns]}.
    Rows of leagues not in fresh_by_league are kept untouched; rows of refreshed leagues are
    rebuilt from fresh data with the user's status/actual/override carried over.
    """
    header = existing_values[0] if existing_values else []
    kept, preserved = [], {}
    for raw in existing_values[1:]:
        d = {h: (raw[i] if i < len(raw) else "") for i, h in enumerate(header)}
        if not any(str(v).strip() for v in d.values()):
            continue
        if d.get("league") in fresh_by_league:
            preserved[_key(d)] = {c: d.get(c, "") for c in USER_COLS}
        else:
            kept.append([_coerce(h, d.get(h, "")) for h in PLAYER_HEADERS])
    new_rows = []
    for rows in fresh_by_league.values():
        for r in rows:
            user = preserved.get(_key(r), {})
            full = {**r, **{c: user.get(c, "") for c in USER_COLS}}
            new_rows.append([_coerce(h, full.get(h, "")) for h in PLAYER_HEADERS])
    out = kept + new_rows
    out.sort(key=_sort_key)
    return out


def merge_matchups(existing_values, fresh_by_league):
    header = existing_values[0] if existing_values else []
    kept = []
    for raw in existing_values[1:]:
        d = {h: (raw[i] if i < len(raw) else "") for i, h in enumerate(header)}
        if d.get("league") and d["league"] not in fresh_by_league:
            kept.append([d.get(h, "") for h in MATCHUP_HEADERS])
    new = [[r.get(h, "") for h in MATCHUP_HEADERS] for rows in fresh_by_league.values() for r in rows]
    return kept + new


# ---------------------------------------------------------------- reading the pull output
def _read_csv(path):
    try:
        return pd.read_csv(path)
    except (FileNotFoundError, pd.errors.EmptyDataError):
        return pd.DataFrame()


def _clean(v):
    return "" if pd.isna(v) else v


def fresh_for_league(data_dir: Path, slug: str):
    d = Path(data_dir) / slug
    meta = json.loads((d / "meta.json").read_text())
    players = _read_csv(d / "sheet_players.csv")
    prow = []
    for r in players.to_dict("records"):
        prow.append({"league": slug, **{k: _clean(v) for k, v in r.items()}})
    wp = _read_csv(d / "win_probability.csv")
    mrow = []
    for r in wp.to_dict("records"):
        mrow.append({
            "league": slug, "league_name": meta["league_name"], "matchup_period": r["matchup_period"],
            "home_team": r["home_team"], "away_team": r["away_team"],
            "home_banked": r["home_banked"], "away_banked": r["away_banked"],
            "matchup_end": r["matchup_end"], "sd_pct": r["sd_pct"], "sd_basis": r["sd_basis"],
            "max_per_day": meta.get("max_per_day", 10), "updated_at": meta["updated_at"]})
    return prow, mrow


# ---------------------------------------------------------------- Google Sheets I/O
def _get_ws(sh, title, headers):
    import gspread
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=title, rows=2000, cols=len(headers))


def _style_players(sh, ws):
    """Freeze header, bold it, tint your columns, add the status dropdown. Cosmetic: never fatal."""
    try:
        col = PLAYER_HEADERS.index("status")
        n = len(PLAYER_HEADERS)
        sh.batch_update({"requests": [
            {"updateSheetProperties": {"properties": {"sheetId": ws.id,
                                                      "gridProperties": {"frozenRowCount": 1}},
                                       "fields": "gridProperties.frozenRowCount"}},
            {"repeatCell": {"range": {"sheetId": ws.id, "startRowIndex": 0, "endRowIndex": 1},
                            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                            "fields": "userEnteredFormat.textFormat.bold"}},
            {"repeatCell": {"range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": 5000,
                                      "startColumnIndex": col, "endColumnIndex": n},
                            "cell": {"userEnteredFormat": {"backgroundColor":
                                     {"red": 1.0, "green": 0.97, "blue": 0.8}}},
                            "fields": "userEnteredFormat.backgroundColor"}},
            {"setBasicFilter": {"filter": {"range": {"sheetId": ws.id, "startRowIndex": 0,
                                                     "startColumnIndex": 0, "endColumnIndex": n}}}},
            {"setDataValidation": {
                "range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": 5000,
                          "startColumnIndex": col, "endColumnIndex": col + 1},
                "rule": {"condition": {"type": "ONE_OF_LIST",
                                       "values": [{"userEnteredValue": v} for v in STATUS_OPTIONS]},
                         "showCustomUi": True, "strict": False}}},
        ]})
    except Exception as e:
        print(f"Sheet styling skipped ({e})")


def _write(ws, headers, rows):
    ws.clear()
    need = len(rows) + 1
    if need > ws.row_count:
        ws.add_rows(need - ws.row_count + 50)
    ws.update(range_name="A1", values=[headers] + rows, value_input_option="RAW")


def push(data_dir, leagues, sheet_id, creds_json):
    """Sync every successfully pulled league into the sheet. Returns a status string."""
    import gspread
    gc = gspread.service_account_from_dict(json.loads(creds_json))
    sh = gc.open_by_key(sheet_id)

    fresh_p, fresh_m = {}, {}
    for L in leagues:
        p, m = fresh_for_league(data_dir, L["slug"])
        fresh_p[L["slug"]], fresh_m[L["slug"]] = p, m

    ws_p = _get_ws(sh, "Players", PLAYER_HEADERS)
    rows_p = merge_players(ws_p.get_all_values(), fresh_p)
    _write(ws_p, PLAYER_HEADERS, rows_p)
    _style_players(sh, ws_p)

    ws_m = _get_ws(sh, "Matchups", MATCHUP_HEADERS)
    rows_m = merge_matchups(ws_m.get_all_values(), fresh_m)
    _write(ws_m, MATCHUP_HEADERS, rows_m)
    try:
        sh.batch_update({"requests": [{"setBasicFilter": {"filter": {"range": {
            "sheetId": ws_m.id, "startRowIndex": 0, "startColumnIndex": 0,
            "endColumnIndex": len(MATCHUP_HEADERS)}}}}]})
    except Exception as e:
        print(f"Matchups filter skipped ({e})")
    return f"Sheet synced: {len(rows_p)} player-game rows, {len(rows_m)} matchups"
