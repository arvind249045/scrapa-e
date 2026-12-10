"""One fare quotation from coordinates, sampling a configured team session per run."""
import csv
import datetime
import hashlib
import io
import json
import math
import os
import secrets
import tempfile
import time
import uuid
from pathlib import Path

import requests

QUOTE_URL = "https://porter.in/customers/on_demand/quotations"
VEHICLE_IDS = [2170, 2171, 2168, 2169, 2167, 2161, 1159, 1153, 133, 103,
               1144, 1149, 1147, 1148, 1139, 1150, 1151, 4, 1, 126, 91,
               97, 7, 104, 100, 8, 101, 2173]
VEHICLES = {97: "2 Wheeler", 1: "Tata Ace", 8: "Pickup 8ft", 7: "3 Wheeler"}
ALIASES = {"2 wheeler": 97, "two wheeler": 97, "bike": 97,
           "tata ace": 1, "pickup 8ft": 8, "3 wheeler": 7, "three wheeler": 7}


def coordinate(params, name, minimum, maximum):
    try:
        value = float(params[name])
    except (KeyError, TypeError, ValueError):
        raise ValueError(name + " must be a number") from None
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(name + " is outside the valid coordinate range")
    return value


def vehicle_id(value):
    key = " ".join(str(value).strip().lower().replace("-", " ").split())
    if key in ALIASES:
        return ALIASES[key]
    if key.isdecimal() and int(key) in VEHICLE_IDS:
        return int(key)
    raise ValueError("vehicle_type must be a supported name or Porter vehicle ID")


def parse_sessions(csv_text):
    rows = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    if not rows.fieldnames or "TOKEN" not in rows.fieldnames:
        raise RuntimeError("Token sheet must have a TOKEN column")
    sessions = {}
    for row in rows:
        try:
            customer = json.loads(row["TOKEN"])["customer"]
            token = customer["auth_token"].strip()
            mobile = str(customer["mobile"]).strip()
            account_uuid = str(customer["uuid"]).strip()
            if not token or not mobile.isdecimal() or len(mobile) != 10:
                continue
            uuid.UUID(account_uuid)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        token_id = hashlib.sha256(account_uuid.encode("utf-8")).hexdigest()[:12]
        sessions[token_id] = {
            "auth_token": token,
            "mobile": mobile,
            "token_id": token_id,
            "platform": (row.get("platform") or row.get("Platform") or "unknown").strip() or "unknown",
        }
    if not sessions:
        raise RuntimeError("Token sheet contains no valid sessions")
    return list(sessions.values())


def load_sessions():
    sheet_url = os.environ.get("PORTER_TOKEN_SHEET_URL", "").strip()
    if not sheet_url:
        raise RuntimeError("PORTER_TOKEN_SHEET_URL must be configured")
    cache_path = Path(os.environ.get("PORTER_TOKEN_CACHE_PATH") or
                      Path(tempfile.gettempdir()) / "scrapa_porter_sessions_cache.json")
    url_hash = hashlib.sha256(sheet_url.encode("utf-8")).hexdigest()
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if (cached["url_hash"] == url_hash and
                0 <= time.time() - cached["fetched_at"] < 60):
            return parse_sessions(cached["csv"])
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        pass
    response = requests.get(sheet_url, timeout=15)
    response.raise_for_status()
    sessions = parse_sessions(response.text)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = cache_path.with_name(cache_path.name + "." + uuid.uuid4().hex)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"url_hash": url_hash, "fetched_at": time.time(),
                       "csv": response.text}, handle)
        os.replace(temporary, cache_path)
    except OSError:
        pass
    return sessions

def quote_headers(session, geo_region_id):
    return {
        "host_type": "OMS", "mobile": session["mobile"],
        "auth-token": session["auth_token"], "country": "in",
        "preferred-languages": json.dumps({"app_language": "en"}),
        "brand": "porter", "source": "android", "version-name": "6.91.0",
        "custom-app-version-code": "840", "client-request-uuid": str(uuid.uuid4()),
        "installation-id": str(uuid.uuid4()), "app-session-id": str(uuid.uuid4()),
        "login-id": str(uuid.uuid4()), "booking-session-id": str(uuid.uuid4()),
        "geo-region-id": str(geo_region_id), "content-type": "application/json",
        "accept": "*/*", "accept-charset": "UTF-8",
        "user-agent": "com.theporter.android.customerapp/6.91.0 Dalvik/2.1.0 (Linux; U; Android 12; redroid12_x86_64 Build/SP1A.210812.016.C2)",
    }


def run(params):
    origin = {"lat": coordinate(params, "from_lat", -90, 90),
              "lng": coordinate(params, "from_lng", -180, 180)}
    destination = {"lat": coordinate(params, "to_lat", -90, 90),
                   "lng": coordinate(params, "to_lng", -180, 180)}
    requested_vehicle = params.get("vehicle_type")
    selected_id = vehicle_id(requested_vehicle) if requested_vehicle not in (None, "") else None
    geo_region_id = int(os.environ.get("PORTER_GEO_REGION_ID", "2"))
    session = secrets.choice(load_sessions())

    body = {
        "vehicle_ids": VEHICLE_IDS,
        "order": {
            "customer_mobile": session["mobile"], "geo_region_id": geo_region_id,
            "from_address_lat": origin["lat"], "from_address_long": origin["lng"],
            "to_address_lat": destination["lat"], "to_address_long": destination["lng"],
            "waypoints_attributes": [], "value_added_services": [],
            "payment_mode": "cash", "business_order_info": None,
            "use_porter_credits": False,
        },
        "selected_vehicle_id": None, "service_type": "TWO_WHEELER",
        "part_load_only_request": False,
    }
    response = requests.post(QUOTE_URL, headers=quote_headers(session, geo_region_id),
                             json=body, timeout=30)
    provenance = {"token_id": session["token_id"], "platform": session["platform"]}
    if response.status_code in (401, 403, 429):
        return {**provenance, "status": "failed", "http_status": response.status_code,
                "error": "Porter rejected or limited the request"}
    if response.status_code != 200:
        return {**provenance, "status": "failed", "http_status": response.status_code,
                "error": "Porter quotation request failed"}
    data = response.json()
    fares = []
    for quotation in data.get("vehicle_wise_quotations", []):
        vid = quotation.get("vehicle_id")
        if selected_id is not None and vid != selected_id:
            continue
        fare_info = quotation.get("fare_info") or {}
        if fare_info.get("fare") is not None:
            fares.append({"vehicle_id": vid, "vehicle": VEHICLES.get(vid, str(vid)),
                          "fare": fare_info["fare"],
                          "quotation_uuid": quotation.get("quotation_uuid")})
    fares.sort(key=lambda fare: fare["fare"])
    if not fares:
        return {**provenance, "status": "failed", "http_status": 200,
                "error": "No fare was returned for the selected vehicle"}
    return {**provenance, "status": "success", "http_status": 200,
            "pickup": origin, "drop": destination, "fares": fares,
            "fare_count": len(fares)}


def main():
    try:
        result = run(mcp_params() or {})
    except requests.RequestException:
        result = {"status": "failed", "error": "A network request failed"}
    except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, IndexError) as exc:
        result = {"status": "failed", "error": str(exc)[:200]}
    now = datetime.datetime.now(datetime.UTC)
    run_id = "porter_fare_" + now.strftime("%Y%m%d%H%M%S%f")
    outdir = Path(os.environ.get("DATASETS_DIR", "/app/datasets")) / run_id
    outdir.mkdir(parents=True, exist_ok=True)
    artifact = outdir / "fares.json"
    result["source_fetched_at"] = now.isoformat()
    artifact.write_text(json.dumps(result), encoding="utf-8")
    count = result.get("fare_count", 0) if result["status"] == "success" else 0
    mcp_save({
        "status": result["status"], "workflow_complete": True,
        "source_fetched_at": now.isoformat(), "records_written": count,
        "artifacts": [str(artifact)],
        "scope": {"discovered": count if count else 1,
                  "processed": count, "failed": 0 if count else 1},
        **result,
    })


main()
