import argparse
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type


BASE_URL = "https://competitioncorner.net/ff/17882/results#team_116436"
USER_AGENT = "fitcoast-scraper/1.0 (+contact@example.com)"


def ensure_raw_dir() -> None:
    os.makedirs("raw", exist_ok=True)


def jitter_sleep(base_seconds: float) -> None:
    # 1 rps + jitter unless overridden
    jitter = random.uniform(0.15, 0.45)
    time.sleep(base_seconds + jitter)


def default_headers() -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "keep-alive",
        "Referer": BASE_URL,
    }


class RecoverableHttpError(Exception):
    pass


@retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=0.5, min=0.5, max=5), reraise=True, retry=retry_if_exception_type(RecoverableHttpError))
def get_json(url: str, session: requests.Session, params: Optional[Dict[str, Any]] = None, sleep_seconds: float = 1.0) -> Any:
    try:
        resp = session.get(url, params=params, timeout=20)
    except requests.RequestException as e:
        raise RecoverableHttpError(str(e)) from e
    if resp.status_code == 429 or 500 <= resp.status_code < 600:
        raise RecoverableHttpError(f"HTTP {resp.status_code} for {url}")
    resp.raise_for_status()
    jitter_sleep(sleep_seconds)
    return resp.json()


def write_raw(name: str, obj: Any) -> None:
    ensure_raw_dir()
    path = os.path.join("raw", name)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def save_text(name: str, text: str) -> None:
    ensure_raw_dir()
    path = os.path.join("raw", name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def discover_endpoints(headless: bool = True) -> Dict[str, Any]:
    """
    Open the target page with Playwright and capture XHR/Fetch network calls while:
    - Navigating to the Team PRO/RX Co-Ed tab (team_116436 anchor)
    - Clicking at least one team row, opening its modal
    - Expanding "View Individual Results"

    Returns a dictionary with any discovered endpoints:
    {
      "leaderboard": {"url": ..., "params": ...} | None,
      "team": [{"url": ..., "params": ..., "teamId": ...}, ...]
    }

    Note: We prefer to use these endpoints via requests afterwards.
    """
    logging.info("Discovering endpoints via Playwright network capture (one-time)")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        logging.warning("Playwright not available: %s", e)
        return {"leaderboard": None, "team": []}

    discovered: Dict[str, Any] = {"leaderboard": None, "team": []}
    captured: List[Dict[str, Any]] = []

    def _is_json_request(r) -> bool:
        try:
            ct = r.headers.get("content-type", "")
        except Exception:
            ct = ""
        return "application/json" in ct or r.url.endswith(".json")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context()
        page = ctx.new_page()

        page.on("response", lambda resp: captured.append({
            "url": resp.url,
            "status": resp.status,
            "headers": dict(resp.headers),
        }))

        page.goto(BASE_URL, wait_until="networkidle")
        time.sleep(1.0)

        # Try to ensure division tab is active by clicking the tab if present
        # The anchor already targets team_116436; still try clicking the tab text as a fallback.
        try:
            tab = page.locator("text=Team PRO/RX Co-Ed").first
            if tab.count() > 0:
                tab.click()
                page.wait_for_load_state("networkidle")
                time.sleep(0.5)
        except Exception:
            pass

        # Click first team row to open modal
        # Rows often have class like .cc-result-row or role="row"
        try:
            row = page.locator(".cc-result-row, tr[role=row]").first
            if row.count() > 0:
                row.click()
                page.wait_for_load_state("networkidle")
                time.sleep(0.5)
                # Expand View Individual Results
                try:
                    toggle = page.locator("text=View Individual Results").first
                    if toggle.count() > 0:
                        toggle.click()
                        page.wait_for_load_state("networkidle")
                        time.sleep(0.5)
                except Exception:
                    pass
        except Exception:
            pass

        # Give time to capture XHRs
        time.sleep(1.0)

        browser.close()

    # Persist raw capture
    write_raw("network_capture.json", captured)

    # Heuristics to identify endpoints
    # Look for paths containing 'results', 'leaderboard', 'teams', 'athlete', etc.
    lb_candidates: List[str] = []
    team_candidates: List[str] = []
    for entry in captured:
        url = entry.get("url", "")
        ul = url.lower()
        if "api" in ul:
            # Strong signal: the exact leaderboard tab endpoint for the division
            if "/api2/" in ul and "/leaderboard/17882/" in ul and "tab/team_116436" in ul:
                lb_candidates.append(url)
            elif any(k in ul for k in ["result", "leaderboard"]):
                lb_candidates.append(url)
            # Other api calls that mention team/athlete
            if any(k in ul for k in ["team", "athlete"]) and url not in lb_candidates:
                team_candidates.append(url)

    if lb_candidates:
        discovered["leaderboard"] = {"url": lb_candidates[0], "params": None}
    for u in team_candidates[:5]:
        discovered["team"].append({"url": u, "params": None})

    write_raw("discovered_endpoints.json", discovered)
    logging.info("Discovered endpoints: %s", json.dumps(discovered, indent=2))
    return discovered


def fetch_leaderboard_json(session: requests.Session, endpoints: Dict[str, Any], sleep_seconds: float = 1.0) -> Any:
    """Fetch leaderboard JSON for Team PRO/RX Co-Ed.
    Strategy:
      1) If discovery found an endpoint, use it.
      2) Else, try common public Competition Corner endpoints patterns (best-effort).
      3) If still not found, return None and rely on Playwright DOM fallback later.
    """
    # 1) From discovery
    lb = endpoints.get("leaderboard") if endpoints else None
    if lb and lb.get("url"):
        try:
            data = get_json(lb["url"], session, params=lb.get("params"), sleep_seconds=sleep_seconds)
            write_raw("teams.json", data)
            return data
        except Exception as e:
            logging.warning("Discovered leaderboard endpoint failed: %s", e)

    # 2) Try known Competition Corner API pattern for this division
    try:
        url = "https://competitioncorner.net/api2/v1/leaderboard/17882/tab/team_116436?start=0&end=500&athletesOnly=false"
        data = get_json(url, session, params=None, sleep_seconds=sleep_seconds)
        write_raw("teams.json", data)
        return data
    except Exception as e:
        logging.debug("Pattern leaderboard endpoint failed: %s", e)

    # 3) Best-effort: attempt to derive from page HTML embedded JSON if present
    try:
        html = session.get(BASE_URL, headers=default_headers(), timeout=20).text
        save_text("page.html", html)
        # Look for scripts with JSON; often a window.__INITIAL_STATE__-like pattern
        json_blocks = re.findall(r"\{\s*\"[\s\S]*?\}\s*</script>", html)
        if json_blocks:
            save_text("page_json_candidates.txt", "\n\n---\n\n".join(json_blocks[:3]))
    except Exception:
        pass

    logging.info("No leaderboard JSON endpoint resolved; will rely on Playwright DOM fallback if needed")
    return None


def fetch_team_json(session: requests.Session, endpoints: Dict[str, Any], team_id: str, sleep_seconds: float = 1.0) -> Optional[Any]:
    """Use any discovered team endpoint that includes or can be adapted to team_id."""
    if endpoints and endpoints.get("team"):
        for tpl in endpoints["team"]:
            url = tpl.get("url")
            if not url:
                continue
            if team_id and team_id in url:
                try:
                    data = get_json(url, session, params=tpl.get("params"), sleep_seconds=sleep_seconds)
                    write_raw(f"team_{team_id}.json", data)
                    return data
                except Exception as e:
                    logging.debug("Team endpoint failed for %s: %s", team_id, e)
                    continue
    return None


def parse_time_to_seconds(s: Optional[str]) -> Optional[int]:
    if not s:
        return None
    s = s.strip()
    if not s:
        return None
    # Accept M:SS or MM:SS, optionally with leading zeros
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m:
        return None
    minutes = int(m.group(1))
    seconds = int(m.group(2))
    if seconds >= 60:
        return None
    return minutes * 60 + seconds


@dataclass
class TeamRow:
    team_id: str
    team_name: str
    affiliate: Optional[str]
    overall_rank: Optional[int]
    total_points: Optional[int]
    event_wins: Optional[int]
    top5_finishes: Optional[int]
    # W1..W5
    team_workouts: List[Dict[str, Any]]
    # Athletes A1/A2 with their per-workout metrics
    athlete_names: Tuple[Optional[str], Optional[str]]
    athlete_workouts: Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]


def _empty_teamrow() -> TeamRow:
    return TeamRow(
        team_id="",
        team_name="",
        affiliate=None,
        overall_rank=None,
        total_points=None,
        event_wins=None,
        top5_finishes=None,
        team_workouts=[{} for _ in range(5)],
        athlete_names=(None, None),
        athlete_workouts=([{} for _ in range(5)], [{} for _ in range(5)]),
    )


def build_wide_df(teams: List[TeamRow]) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    for t in teams:
        base: Dict[str, Any] = {
            "team_id": t.team_id,
            "team_name": t.team_name,
            "affiliate": t.affiliate or "",
            "overall_rank": t.overall_rank,
            "total_points": t.total_points,
            "event_wins": t.event_wins,
            "top5_finishes": t.top5_finishes,
        }
        # Team workouts W1..W5
        for i in range(5):
            w = t.team_workouts[i] if i < len(t.team_workouts) else {}
            label = w.get("metric_label")
            display = w.get("metric_display")
            seconds = parse_time_to_seconds(display) if (label == "Time") else None
            base[f"w{i+1}_points"] = w.get("points")
            base[f"w{i+1}_metric_label"] = label
            base[f"w{i+1}_metric_display"] = display
            base[f"w{i+1}_metric_seconds"] = seconds

        a1_name, a2_name = t.athlete_names
        base["athlete1_name"] = a1_name or ""
        base["athlete2_name"] = a2_name or ""

        for i in range(5):
            a1w = t.athlete_workouts[0][i] if i < len(t.athlete_workouts[0]) else {}
            a2w = t.athlete_workouts[1][i] if i < len(t.athlete_workouts[1]) else {}
            for who, aw in [("athlete1", a1w), ("athlete2", a2w)]:
                alabel = aw.get("metric_label")
                adisp = aw.get("metric_display")
                asec = parse_time_to_seconds(adisp) if (alabel == "Time") else None
                base[f"{who}_w{i+1}_metric_label"] = alabel
                base[f"{who}_w{i+1}_metric_display"] = adisp
                base[f"{who}_w{i+1}_metric_seconds"] = asec

        rows.append(base)

    cols = [
        "team_id", "team_name", "affiliate", "overall_rank", "total_points", "event_wins", "top5_finishes",
    ]
    for i in range(1, 6):
        cols += [
            f"w{i}_points", f"w{i}_metric_label", f"w{i}_metric_display", f"w{i}_metric_seconds",
        ]
    cols += ["athlete1_name", "athlete2_name"]
    for i in range(1, 6):
        cols += [
            f"athlete1_w{i}_metric_label", f"athlete1_w{i}_metric_display", f"athlete1_w{i}_metric_seconds",
            f"athlete2_w{i}_metric_label", f"athlete2_w{i}_metric_display", f"athlete2_w{i}_metric_seconds",
        ]

    df = pd.DataFrame(rows)
    # Ensure all expected columns exist in correct order
    for c in cols:
        if c not in df.columns:
            df[c] = None
    df = df[cols]
    return df


def build_long_df(teams: List[TeamRow]) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    for t in teams:
        for i in range(5):
            for idx, who in enumerate(["athlete1", "athlete2"]):
                name = t.athlete_names[idx] or ""
                aw = t.athlete_workouts[idx][i] if i < len(t.athlete_workouts[idx]) else {}
                label = aw.get("metric_label")
                disp = aw.get("metric_display")
                sec = parse_time_to_seconds(disp) if (label == "Time") else None
                rows.append({
                    "team_id": t.team_id,
                    "team_name": t.team_name,
                    "workout": i + 1,
                    "athlete_name": name,
                    "metric_label": label,
                    "metric_display": disp,
                    "metric_seconds": sec,
                })
    df = pd.DataFrame(rows, columns=[
        "team_id", "team_name", "workout", "athlete_name", "metric_label", "metric_display", "metric_seconds"
    ])
    return df


def _extract_minimal_from_dom(headless: bool, limit: Optional[int]) -> List[TeamRow]:
    """Deterministic DOM scrape fallback using Playwright if JSON endpoints are not usable.
    Extracts minimal required fields for the specified division.
    """
    logging.info("Falling back to DOM scraping via Playwright")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        logging.error("Playwright not available for fallback: %s", e)
        return []

    teams: List[TeamRow] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(BASE_URL, wait_until="networkidle")
        time.sleep(1.0)

        try:
            tab = page.locator("text=Team PRO/RX Co-Ed").first
            if tab.count() > 0:
                tab.click()
                page.wait_for_load_state("networkidle")
                time.sleep(0.4)
        except Exception:
            pass

        rows = page.locator(".cc-result-row, tr[role=row]")
        row_count = rows.count()
        max_rows = min(limit, row_count) if (limit is not None) else row_count
        for i in range(max_rows):
            row = rows.nth(i)
            tr = _empty_teamrow()
            try:
                # Common structure: rank, team name, affiliate, then W1..W4 metrics and points
                # We capture text and parse best-effort.
                tr.team_name = row.locator(".cc-result-team-name").inner_text().strip()
            except Exception:
                try:
                    tr.team_name = row.inner_text().split("\n")[0].strip()
                except Exception:
                    tr.team_name = f"Team {i+1}"
            try:
                rank_text = row.locator(".cc-result-rank").inner_text().strip()
                tr.overall_rank = int(re.sub(r"[^0-9]", "", rank_text) or 0) or None
            except Exception:
                tr.overall_rank = None
            try:
                affiliate = row.locator(".cc-result-affiliate").first.inner_text().strip()
                tr.affiliate = affiliate
            except Exception:
                tr.affiliate = None

            # Open modal for athlete metrics
            try:
                row.click()
                page.wait_for_load_state("networkidle")
                time.sleep(0.3)
                # Find modal content
                # Parse team id if present in data attributes or text
                try:
                    modal = page.locator(".modal.show, .cc-modal.show").first
                except Exception:
                    modal = page
                # Assign a pseudo ID from name since JSON not available
                tr.team_id = re.sub(r"[^A-Za-z0-9]+", "_", tr.team_name).strip("_")

                # Team workouts (points + metric display). Heuristic selectors
                for wi in range(5):
                    w = {}
                    try:
                        wrow = modal.locator(f".cc-workout-row >> nth={wi}")
                        disp = wrow.locator(".cc-metric-value").first.inner_text().strip()
                        pts_text = wrow.locator(".cc-points").first.inner_text().strip()
                        pts = int(re.sub(r"[^0-9]", "", pts_text) or 0)
                        w["metric_display"] = disp
                        # Infer labels: W2 and W5 are Time (per API), others Reps
                        w["metric_label"] = "Time" if wi in (1, 4) else "Reps"
                        w["points"] = pts
                    except Exception:
                        w = {"metric_display": None, "metric_label": None, "points": None}
                    tr.team_workouts[wi] = w

                # Expand individual results
                try:
                    toggle = modal.locator("text=View Individual Results").first
                    if toggle.count() > 0:
                        toggle.click()
                        time.sleep(0.3)
                except Exception:
                    pass

                # Athlete blocks
                a_cards = modal.locator(".cc-athlete-card, .cc-individual-result").all()
                a_names: List[str] = []
                a_workouts: List[List[Dict[str, Any]]] = []
                for ac in a_cards[:2]:
                    try:
                        name = ac.locator(".cc-athlete-name").first.inner_text().strip()
                    except Exception:
                        try:
                            name = ac.inner_text().split("\n")[0].strip()
                        except Exception:
                            name = ""
                    a_names.append(name)
                    w_list: List[Dict[str, Any]] = []
                    for wi in range(5):
                        try:
                            wrow = ac.locator(f".cc-workout-row >> nth={wi}")
                            disp = wrow.locator(".cc-metric-value").first.inner_text().strip()
                            w_list.append({
                                "metric_label": "Time" if wi in (1, 4) else "Reps",
                                "metric_display": disp,
                            })
                        except Exception:
                            w_list.append({"metric_label": None, "metric_display": None})
                    a_workouts.append(w_list)

                # Normalize two athletes
                a1 = a_names[0] if len(a_names) > 0 else ""
                a2 = a_names[1] if len(a_names) > 1 else ""
                tr.athlete_names = (a1, a2)
                aw1 = a_workouts[0] if len(a_workouts) > 0 else [{} for _ in range(5)]
                aw2 = a_workouts[1] if len(a_workouts) > 1 else [{} for _ in range(5)]
                tr.athlete_workouts = (aw1, aw2)

                # Close modal
                try:
                    close_btn = page.locator(".modal.show .close, .cc-modal.show .close, button[aria-label=Close]").first
                    if close_btn.count() > 0:
                        close_btn.click()
                        time.sleep(0.2)
                    else:
                        page.keyboard.press("Escape")
                        time.sleep(0.2)
                except Exception:
                    pass
            except Exception as e:
                logging.debug("Modal scrape failed for row %d: %s", i, e)

            teams.append(tr)

        browser.close()

    return teams


def _parse_teams_from_leaderboard_json(data: Any, limit: Optional[int]) -> List[TeamRow]:
    """Attempt to parse a flexible leaderboard JSON into TeamRow objects.
    This is schema-flexible and best-effort.
    """
    teams: List[TeamRow] = []
    if data is None:
        return teams

    # Heuristic: find a list of teams in data
    candidates: List[Any] = []
    if isinstance(data, dict) and "athletes" in data and isinstance(data["athletes"], list):
        # Competition Corner leaderboard API shape
        workout_defs = data.get("workouts", [])
        # Take first 5 workouts
        workout_keys = [w.get("key") for w in workout_defs][:5]
        workout_captions = {w.get("key"): (w.get("caption") or "") for w in workout_defs}
        candidates = data["athletes"]
        take = candidates[:limit] if (limit is not None) else candidates
        teams: List[TeamRow] = []
        for item in take:
            tr = _empty_teamrow()
            tr.team_id = str(item.get("teamId") or item.get("ptcpID") or item.get("metaParticipantId") or "")
            tr.team_name = str(item.get("name") or "").strip()
            tr.affiliate = (item.get("affiliate") or "") or None
            tr.overall_rank = _safe_int(item.get("place"))
            tr.total_points = _safe_int(item.get("totalPoints"))
            tr.event_wins = _safe_int(item.get("totalWins"))
            tr.top5_finishes = _safe_int(item.get("topFiveFinishes"))

            ws = item.get("workoutScores", {})
            tr.team_workouts = []
            for i, key in enumerate(workout_keys):
                wsrc = ws.get(key, {}) if isinstance(ws, dict) else {}
                disp = wsrc.get("res")
                pts = _safe_int(wsrc.get("points"))
                label = wsrc.get("caption") or workout_captions.get(key) or ("Time" if i in (1, 4) else "Reps")
                tr.team_workouts.append({
                    "points": pts,
                    "metric_label": label,
                    "metric_display": disp,
                })
            # Ensure length 5
            while len(tr.team_workouts) < 5:
                tr.team_workouts.append({})

            # Teammates and their per-workout metrics
            teammates = item.get("teammates", [])
            names: List[str] = []
            a_workouts: List[List[Dict[str, Any]]] = []
            for tm in teammates[:2]:
                names.append(str(tm.get("athleteName") or (f"{tm.get('firstName','')} {tm.get('lastName','')}").strip()).strip())
                t_ws = tm.get("workoutScores", {})
                t_list: List[Dict[str, Any]] = []
                for i, key in enumerate(workout_keys):
                    tws = t_ws.get(key, {}) if isinstance(t_ws, dict) else {}
                    t_list.append({
                        "metric_label": tws.get("caption") or workout_captions.get(key) or ("Time" if i in (1, 4) else "Reps"),
                        "metric_display": tws.get("res"),
                    })
                a_workouts.append(t_list)

            a1 = names[0] if len(names) > 0 else ""
            a2 = names[1] if len(names) > 1 else ""
            tr.athlete_names = (a1, a2)
            aw1 = a_workouts[0] if len(a_workouts) > 0 else [{} for _ in range(5)]
            aw2 = a_workouts[1] if len(a_workouts) > 1 else [{} for _ in range(5)]
            tr.athlete_workouts = (aw1, aw2)

            teams.append(tr)

        return teams

    # Generic fallbacks
    if isinstance(data, list):
        candidates = data
    elif isinstance(data, dict):
        for key in ["teams", "results", "data", "items"]:
            if key in data and isinstance(data[key], list):
                candidates = data[key]
                break
        if not candidates:
            for v in data.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    candidates = v
                    break

    take = candidates[:limit] if (limit is not None) else candidates
    for item in take:
        tr = _empty_teamrow()
        # IDs/names
        tr.team_id = str(item.get("teamId") or item.get("id") or item.get("team_id") or "")
        tr.team_name = str(item.get("teamName") or item.get("name") or item.get("team_name") or "").strip()
        tr.affiliate = (item.get("affiliate") or item.get("box") or "") or None
        tr.overall_rank = _safe_int(item.get("rank") or item.get("overall_rank"))
        tr.total_points = _safe_int(item.get("pointsTotal") or item.get("total_points"))
        tr.event_wins = _safe_int(item.get("eventWins") or item.get("wins"))
        tr.top5_finishes = _safe_int(item.get("top5") or item.get("topFive"))

        # Team workouts
        workouts = item.get("workouts") or item.get("events") or []
        for wi in range(4):
            wsrc = workouts[wi] if wi < len(workouts) else {}
            w = {
                "points": _safe_int(wsrc.get("points") or wsrc.get("rankPoints")),
                "metric_label": wsrc.get("metricLabel") or ("Time" if wi == 1 else "Reps"),
                "metric_display": wsrc.get("display") or wsrc.get("score") or wsrc.get("result") or None,
            }
            tr.team_workouts[wi] = w

        # Athletes might be present in team-level JSON
        athletes = item.get("athletes") or item.get("members") or []
        a_names: List[str] = []
        a_workouts: List[List[Dict[str, Any]]] = []
        for a in athletes[:2]:
            a_names.append(str(a.get("name") or a.get("athleteName") or "").strip())
            aw_list: List[Dict[str, Any]] = []
            aw_src = a.get("workouts") or a.get("events") or []
            for wi in range(4):
                aws = aw_src[wi] if wi < len(aw_src) else {}
                aw_list.append({
                    "metric_label": aws.get("metricLabel") or ("Time" if wi == 1 else "Reps"),
                    "metric_display": aws.get("display") or aws.get("score") or aws.get("result") or None,
                })
            a_workouts.append(aw_list)

        a1 = a_names[0] if len(a_names) > 0 else ""
        a2 = a_names[1] if len(a_names) > 1 else ""
        tr.athlete_names = (a1, a2)
        aw1 = a_workouts[0] if len(a_workouts) > 0 else [{} for _ in range(4)]
        aw2 = a_workouts[1] if len(a_workouts) > 1 else [{} for _ in range(4)]
        tr.athlete_workouts = (aw1, aw2)

        teams.append(tr)

    return teams


def _safe_int(x: Any) -> Optional[int]:
    try:
        if x is None:
            return None
        s = str(x)
        s = re.sub(r"[^0-9-]", "", s)
        if s == "":
            return None
        return int(s)
    except Exception:
        return None


def run_sample(limit: int, headless: bool, sleep_ms: int) -> Tuple[pd.DataFrame, pd.DataFrame]:
    session = requests.Session()
    session.headers.update(default_headers())
    sleep_seconds = max(0, sleep_ms) / 1000.0 if sleep_ms is not None else 1.0

    endpoints = discover_endpoints(headless=headless)
    lb_json = fetch_leaderboard_json(session, endpoints, sleep_seconds=sleep_seconds)

    if lb_json is not None:
        teams = _parse_teams_from_leaderboard_json(lb_json, limit=limit)
        if not teams:
            logging.info("Parsed 0 teams from JSON; falling back to DOM scrape")
            teams = _extract_minimal_from_dom(headless=headless, limit=limit)
    else:
        teams = _extract_minimal_from_dom(headless=headless, limit=limit)

    logging.info("Collected %d teams", len(teams))
    wide = build_wide_df(teams)
    long = build_long_df(teams)

    # Idempotent writes with Windows-friendly fallback if file is locked
    try:
        wide.to_csv("leaderboard_wide.csv", index=False)
    except PermissionError:
        logging.warning("leaderboard_wide.csv is locked; writing to leaderboard_wide.tmp.csv")
        wide.to_csv("leaderboard_wide.tmp.csv", index=False)
    try:
        long.to_csv("individuals_long.csv", index=False)
    except PermissionError:
        logging.warning("individuals_long.csv is locked; writing to individuals_long.tmp.csv")
        long.to_csv("individuals_long.tmp.csv", index=False)

    return wide, long


def main() -> None:
    parser = argparse.ArgumentParser(description="Fittest of the Coast 2025 Team PRO/RX Co-Ed scraper")
    parser.add_argument("--limit", type=int, default=5, help="Limit number of teams (default 5 for phase 1)")
    parser.add_argument("--headless", dest="headless", action="store_true", help="Run Playwright headless (default)")
    parser.add_argument("--headed", dest="headed", action="store_true", help="Run Playwright headed (overrides headless)")
    parser.add_argument("--sleep", type=int, default=0, help="Additional jitter ms per request (optional)")
    args = parser.parse_args()

    headless = True
    if args.headed:
        headless = False

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )

    logging.info("Starting scraper (limit=%s, headless=%s)", args.limit, headless)
    wide, long = run_sample(limit=args.limit, headless=headless, sleep_ms=args.sleep)

    # Print compact previews (first 3 rows) and stop for confirmation
    pd.set_option("display.max_columns", None)
    print("\n=== leaderboard_wide.csv (preview) ===")
    print(wide.head(3))
    print("\n=== individuals_long.csv (preview) ===")
    print(long.head(6))

    print("\nPhase 1 complete. Please confirm schema & sample values look correct before full run.")

    # Inline quick checks for helpers
    assert parse_time_to_seconds("0:59") == 59
    assert parse_time_to_seconds("10:26") == 626
    assert parse_time_to_seconds("10:60") is None
    assert parse_time_to_seconds(None) is None


if __name__ == "__main__":
    main()


