"""USGS Hydrograph regional PREVIEW v0.13 — read-only audit; no hosted edits or cache publication."""
import argparse
import csv
import datetime as dt
import io
import json
import math
import re
import zipfile
from collections import Counter
from pathlib import Path
from urllib.parse import quote, parse_qs, urlsplit

VERSION = "0.13"
UTC = dt.timezone.utc
STATES = {"CT": "Connecticut", "MA": "Massachusetts", "RI": "Rhode Island"}
BASE = "https://depicted-maps.github.io/USGS-Hydrograph/"
UNITS = {"00065": "ft", "00060": "ft^3/s"}
CACHE_MAX_MIN = 90
OBS_MAX_MIN = 180
# Documented SOURCE export conflict. Keep it held in repository-only previews
# until a fresh SOURCE export or explicit review establishes the correct state.
KNOWN_STATE_CONFLICTS = {"01100561": "NH"}

def parse_date(value):
    d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("Timestamp lacks timezone")
    return d.astimezone(UTC)

def clean_title(value, fallback, state):
    original = re.sub(r"^USGS\s*[-–—]\s*", "", value or "", flags=re.I).strip()
    origin = "PUBLIC_FACING_NAME"
    if not original:
        original = fallback.strip()
        origin = "LOCATION_NAME_FALLBACK"
    full = STATES[state]
    # Only normalize a trailing, verified state suffix, not the station name.
    original = re.sub(r"[,\s]+" + re.escape(full) + r"$", "", original, flags=re.I)
    original = re.sub(r"[,\s]+" + state + r"$", "", original, flags=re.I)
    return original.rstrip(", ") + ", " + full, origin

def source_rows(path):
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            candidates = [i for i in z.namelist() if i.lower().endswith(".csv")]
            if len(candidates) != 1:
                raise ValueError("Expected a single SOURCE CSV in the export ZIP")
            rows = list(csv.DictReader(io.StringIO(z.read(candidates[0]).decode("utf-8-sig"))))
    else:
        with path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    if len(rows) != 388 or Counter(r["Organization"] for r in rows) != {"USGS": 243, "NOAA": 145}:
        raise ValueError("SOURCE export is not the expected 388-gauge inventory")
    usgs = {}
    for row in rows:
        if row["Organization"] != "USGS":
            continue
        station = row["Station ID"]
        if not re.fullmatch(r"US[0-9]{8,15}", station) or station[2:] in usgs:
            raise ValueError("Invalid or duplicate SOURCE station identity")
        usgs[station[2:]] = row
    return usgs

def parameter(p, code, as_of):
    result = {"state": "MISSING_PARAMETER", "series_count": 0, "points": 0,
              "retrieved_utc": "", "latest_utc": "", "cache_age_min": "",
              "observation_age_min": "", "error": ""}
    if not isinstance(p, dict):
        return result
    result["error"] = str(p.get("error") or "")
    series = p.get("series")
    if not isinstance(series, list) or not series:
        result["state"] = "NO_OBSERVATIONS"
        return result
    try:
        retrieved = parse_date(p["retrieved_at"])
        ids, latest, total = set(), [], 0
        for g in series:
            gid, points = g["id"], g["points"]
            if not isinstance(gid, str) or not gid or gid in ids or g["unit"] != UNITS[code] or not isinstance(points, list) or not points:
                raise ValueError("Series ID, unit, or points invalid")
            ids.add(gid)
            previous = -math.inf
            for pair in points:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    raise ValueError("Invalid point")
                t, v = pair
                if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in (t, v)) or t <= previous:
                    raise ValueError("Invalid number or non-increasing timestamp")
                previous = t
            latest.append(dt.datetime.fromtimestamp(previous / 1000, UTC))
            total += len(points)
        newest = max(latest)
        ca = (as_of - retrieved).total_seconds() / 60
        oa = (as_of - newest).total_seconds() / 60
        result.update(series_count=len(ids), points=total, retrieved_utc=retrieved.isoformat(),
                      latest_utc=newest.isoformat(), cache_age_min=round(ca, 2),
                      observation_age_min=round(oa, 2))
        if ca < -1 or oa < -1:
            result["state"] = "FUTURE_TIMESTAMP"
        elif len(ids) > 1:
            result["state"] = "MULTIPLE_SERIES_REVIEW"
        elif result["error"]:
            result["state"] = "PROVIDER_GAP_REVIEW"
        elif ca > CACHE_MAX_MIN or oa > OBS_MAX_MIN:
            result["state"] = "STALE_REVIEW"
        else:
            result["state"] = "VALID_SINGLE_SERIES"
    except (ValueError, TypeError, KeyError, OverflowError, OSError) as e:
        result["state"] = "INVALID_CACHE"
        result["error"] = str(e)
    return result

def audit(root, output, source=None, as_of=None):
    as_of = as_of or dt.datetime.now(UTC)
    inventory = json.loads((root / "scripts/regional_stations.json").read_text(encoding="utf-8"))
    names = json.loads((root / "stations.json").read_text(encoding="utf-8"))
    if len(inventory) != 243 or set(inventory) != set(names):
        raise ValueError("Repository must contain the same 243 unique IDs in both inventories")
    if any(not re.fullmatch(r"[0-9]{8,15}", s) or v["state"] not in STATES for s,v in inventory.items()):
        raise ValueError("Invalid repository station ID or state")
    records = source_rows(source) if source else None
    if records is not None and set(records) != set(inventory):
        raise ValueError("SOURCE and repository station inventories differ")
    rows = []
    for s, v in sorted(inventory.items()):
        state = v["state"]
        record = records[s] if records is not None else None
        source_state = record["Governing Location"].split(",")[0].strip() if record else ""
        if record is None:
            source_state = KNOWN_STATE_CONFLICTS.get(s, "")
        state_conflict = (source_state != state) if record is not None else bool(source_state and source_state != state)
        title, title_origin = clean_title(record["Public-Facing Gauge Name"] if record else "",
                                           record["Location Name"] if record else names[s], state)
        if record is None:
            title_origin = "REPOSITORY_STATION_NAME"
        url = BASE + "?station=" + s + "&embed=1&name=" + quote(title, safe="")
        parsed = parse_qs(urlsplit(url).query)
        assert parsed == {"station": [s], "embed": ["1"], "name": [title]}
        path = root / "cache" / (s + ".json")
        cache_status = "MISSING_CACHE"
        data = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("schema") != 1 or data.get("station") != s or not isinstance(data.get("parameters"), dict):
                    raise ValueError("Cache identity/schema mismatch")
                cache_status = "CACHE_PRESENT"
            except (ValueError, TypeError, AttributeError, OSError):
                cache_status = "INVALID_CACHE"
                data = {}
        stage = parameter(data.get("parameters", {}).get("00065"), "00065", as_of)
        flow = parameter(data.get("parameters", {}).get("00060"), "00060", as_of)
        if state_conflict:
            disposition = "HOLD_STATE_METADATA_CONFLICT"
        elif cache_status != "CACHE_PRESENT":
            disposition = "HOLD_" + cache_status
        elif stage["state"] != "VALID_SINGLE_SERIES" or flow["state"] != "VALID_SINGLE_SERIES":
            disposition = "HOLD_PARAMETER_REVIEW"
        elif not v.get("migration_candidate"):
            disposition = "HOLD_PRIOR_INVENTORY_REVIEW"
        elif not data.get("history_completed_at"):
            disposition = "HOLD_HISTORY_INCOMPLETE"
        else:
            disposition = "CANDIDATE_FOR_GRAPH_TEST_NOT_APPROVED"
        row = {"station_id": "US"+s, "usgs_site_number": s, "objectid": record["OBJECTID"] if record else "",
               "state": state, "source_governing_state": source_state, "state_metadata_conflict": state_conflict,
               "public_facing_name": record["Public-Facing Gauge Name"] if record else "",
               "preview_display_title": title, "title_source": title_origin,
               "existing_interactive_graph_url": record["Interactive Graph URL"] if record else "",
               "proposed_interactive_graph_url": url, "cache_status": cache_status,
               "prior_migration_candidate": v.get("migration_candidate"),
               "prior_stage_status": v.get("prior_stage_status"),
               "prior_flow_status": v.get("prior_flow_status"),
               "history_completed_utc": data.get("history_completed_at", ""),
               "disposition": disposition, "approved_for_hosted_update": False}
        for prefix, result in (("stage", stage), ("flow", flow)):
            row.update({prefix+"_"+k:val for k,val in result.items()})
        rows.append(row)
    output.mkdir(parents=True, exist_ok=True)
    with (output/"USGS_243_Hydrograph_URL_PREVIEW.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    qa = {"version": VERSION, "mode": "READ_ONLY_PREVIEW", "as_of_utc": as_of.isoformat(),
          "scope": "SOURCE export and checked-out repository snapshot" if records is not None else "Checked-out repository and runner-local cache; not deployed Pages",
          "inventory": len(rows), "source_identity_match": True if records is not None else None,
          "state_counts": dict(Counter(r["state"] for r in rows)),
          "cache_counts": dict(Counter(r["cache_status"] for r in rows)),
          "stage_counts": dict(Counter(r["stage_state"] for r in rows)),
          "flow_counts": dict(Counter(r["flow_state"] for r in rows)),
          "prior_migration_candidate_counts": dict(Counter(str(r["prior_migration_candidate"]) for r in rows)),
          "disposition_counts": dict(Counter(r["disposition"] for r in rows)),
          "state_metadata_conflicts": [r["station_id"] for r in rows if r["state_metadata_conflict"]],
          "title_fallbacks": [r["station_id"] for r in rows if r["title_source"] == "LOCATION_NAME_FALLBACK"],
          "ids_longer_than_8_digits": sum(len(r["usgs_site_number"]) > 8 for r in rows),
          "freshness_policy_minutes": {"cache_retrieval": CACHE_MAX_MIN, "observation": OBS_MAX_MIN},
          "graph_rendering_tested_by_this_script": False, "hosted_writes": 0, "cache_publication": False,
          "approved_for_hosted_update": False,
          "notes": ["A proposed URL is not evidence of available observations.",
                    "History marker is retained collector evidence, not proof of continuous data.",
                    "A runner-local result does not establish public cache availability."]}
    (output/"USGS_243_PREVIEW_QA.json").write_text(json.dumps(qa, indent=2)+"\n", encoding="utf-8")
    print(json.dumps(qa, indent=2))
    return qa

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument("--output", type=Path, default=Path("regional_preview"))
    p.add_argument("--source", type=Path, help="Optional 388-row SOURCE CSV or its ZIP")
    p.add_argument("--as-of", help="Optional ISO timestamp for historical snapshot review; omit for live-run review")
    a = p.parse_args()
    audit(a.root, a.output, a.source, parse_date(a.as_of) if a.as_of else None)

if __name__ == "__main__":
    main()
