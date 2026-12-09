"""Sensor data shared by the sensor pages (sensors.py) and the REST API (api.py)."""
from datetime import datetime, timedelta, timezone

from flask import current_app

from .searchlib import INDEX, cache_get, cache_key, cache_set

PERIODS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}
CHART_MINUTES = {"24h": 5, "7d": 30, "30d": 60}         # size of one point on the chart
CHART_STEP = {period: f"{minutes}m" for period, minutes in CHART_MINUTES.items()}
OFFLINE_MINUTES = 5                                     # RM-04: no reading for 5 minutes = offline
OFFLINE_PERIODS = ("24h", "7d")                         # 1-minute buckets: too many for 30 days
ALERT_LEVELS = ["WARNING", "CRITICAL", "ERROR"]
ALERTS_PAGE_SIZE = 50

TYPE_LABELS = {"temperature": "Température", "humidity": "Humidité", "co2": "CO₂", "light": "Luminosité",
               "presence": "Présence", "electricity": "Électricité", "water": "Eau", "heating": "Chauffage"}

# (WARNING, CRITICAL) thresholds per sensor type; some rooms have their own
THRESHOLDS = {"temperature": (26, 30), "humidity": (60, 70), "co2": (1000, 1500)}
ROOM_THRESHOLDS = {("temperature", "T02"): (27, 32)}


# ---------- Small helpers ----------

def parse_time(text):
    """'2026-11-24T14:49:00.000Z' -> datetime (UTC)."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def es_time(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_unit(unit):
    """Some files write 'C' instead of '°C'."""
    return "°C" if unit == "C" else unit


def get_thresholds(sensor_type, room):
    """Returns {'warning': .., 'critical': ..} or None when this type has no threshold."""
    values = ROOM_THRESHOLDS.get((sensor_type, room)) or THRESHOLDS.get(sensor_type)
    return {"warning": values[0], "critical": values[1]} if values else None


def cached(key_data, compute):
    """Look in Redis first (60 s), otherwise compute and store."""
    key = cache_key(key_data)
    data = cache_get(key)
    if data is not None:
        return data, True
    data = compute()
    if data is not None:
        cache_set(key, data)
    return data, False


# ---------- History of one sensor (US-20) ----------

def latest_reading(sensor_id):
    response = current_app.es.search(index=INDEX, query={"term": {"sensor_id": sensor_id}},
                                     sort=[{"@timestamp": "desc"}], size=1)
    hits = response["hits"]["hits"]
    return hits[0]["_source"] if hits else None


def find_offline_periods(buckets):
    """buckets: 1-minute histogram (with the empty minutes). A run of 5 empty minutes or more,
    between two readings, is an offline period. Returns the periods, newest first."""
    periods = []
    run_start = None
    for bucket in buckets:
        if bucket["doc_count"] == 0:
            if run_start is None:
                run_start = bucket["key"]
            continue
        if run_start is not None:
            minutes = (bucket["key"] - run_start) // 60000
            if minutes >= OFFLINE_MINUTES:
                periods.append({
                    "start": es_time(datetime.fromtimestamp(run_start / 1000, timezone.utc)),
                    "end": es_time(datetime.fromtimestamp(bucket["key"] / 1000, timezone.utc)),   # first reading back
                    "minutes": int(minutes),
                })
            run_start = None
    return periods[::-1]


def compute_history(sensor_id, period, page):
    last = latest_reading(sensor_id)
    if last is None:
        return None
    # The period ends at the last reading of the sensor (so an old sensor still shows its history)
    end = parse_time(last["@timestamp"])
    start = end - PERIODS[period]
    in_period = [{"term": {"sensor_id": sensor_id}},
                 {"range": {"@timestamp": {"gte": es_time(start), "lte": es_time(end)}}}]

    # One request: counts by level + chart points + the alerts table (post_filter keeps the counts complete)
    response = current_app.es.search(
        index=INDEX, query={"bool": {"filter": in_period}},
        post_filter={"terms": {"level": ALERT_LEVELS}},
        sort=[{"@timestamp": "desc"}], from_=(page - 1) * ALERTS_PAGE_SIZE, size=ALERTS_PAGE_SIZE,
        track_total_hits=True,
        aggs={
            "levels": {"terms": {"field": "level", "size": 10}},
            "series": {"date_histogram": {"field": "@timestamp", "fixed_interval": CHART_STEP[period], "min_doc_count": 1},
                       "aggs": {"avg": {"avg": {"field": "value"}}}},
        },
    )
    aggs = response["aggregations"]
    counts = {level: 0 for level in ALERT_LEVELS}
    for bucket in aggs["levels"]["buckets"]:
        if bucket["key"] in counts:
            counts[bucket["key"]] = bucket["doc_count"]

    offline = None
    if period in OFFLINE_PERIODS:
        minutes = current_app.es.search(
            index=INDEX, query={"bool": {"filter": in_period}}, size=0,
            aggs={"minutes": {"date_histogram": {"field": "@timestamp", "fixed_interval": "1m", "min_doc_count": 0}}},
        )["aggregations"]["minutes"]["buckets"]
        offline = find_offline_periods(minutes)

    return {
        "sensor": {"sensor_id": sensor_id, "type": last.get("type"), "zone": last.get("zone"),
                   "room": last.get("room"), "floor": last.get("floor"), "unit": clean_unit(last.get("unit"))},
        "last_reading": {"time": last["@timestamp"], "value": last.get("value")},
        "period": period, "from": es_time(start), "to": es_time(end),
        "counts": counts,
        "thresholds": get_thresholds(last.get("type"), last.get("room")),
        "series": [{"time": b["key_as_string"], "value": round(b["avg"]["value"], 2) if b["avg"]["value"] is not None else None}
                   for b in aggs["series"]["buckets"]],
        "offline_periods": offline,   # None = not computed (30 days)
        "alerts": {
            "total": response["hits"]["total"]["value"], "page": page, "size": ALERTS_PAGE_SIZE,
            "results": [{"time": h["_source"].get("@timestamp"), "level": h["_source"].get("level"),
                         "value": h["_source"].get("value"), "unit": clean_unit(h["_source"].get("unit")),
                         "message": h["_source"].get("message"), "event_id": h["_source"].get("event_id")}
                        for h in response["hits"]["hits"]],
        },
    }


def sensor_history(sensor_id, period, page=1):
    """Returns (data, from_cache). data is None if the sensor has no reading at all."""
    return cached({"endpoint": "sensor-history", "sensor_id": sensor_id, "period": period, "page": page},
                  lambda: compute_history(sensor_id, period, page))


# ---------- List of all sensors ----------

def compute_sensor_list(zones, types):
    filters = []
    if zones:
        filters.append({"terms": {"zone": zones}})
    if types:
        filters.append({"terms": {"type": types}})
    response = current_app.es.search(
        index=INDEX, query={"bool": {"filter": filters}} if filters else {"match_all": {}}, size=0,
        aggs={"sensors": {"terms": {"field": "sensor_id", "size": 1000},
                          "aggs": {"last": {"top_hits": {"size": 1, "sort": [{"@timestamp": "desc"}]}}}}},
    )
    sensors = []
    for bucket in response["aggregations"]["sensors"]["buckets"]:
        last = bucket["last"]["hits"]["hits"][0]["_source"]
        sensors.append({"sensor_id": bucket["key"], "type": last.get("type"), "zone": last.get("zone"),
                        "room": last.get("room"), "floor": last.get("floor"), "unit": clean_unit(last.get("unit")),
                        "last_time": last["@timestamp"], "last_value": last.get("value"), "alerts_24h": 0})
    if not sensors:
        return []

    # Alerts in the 24 h before the last reading of each sensor: one named filter per sensor
    named = {}
    for s in sensors:
        last_time = parse_time(s["last_time"])
        named[s["sensor_id"]] = {"bool": {"filter": [
            {"term": {"sensor_id": s["sensor_id"]}},
            {"range": {"@timestamp": {"gt": es_time(last_time - timedelta(hours=24)), "lte": es_time(last_time)}}},
        ]}}
    counts = current_app.es.search(
        index=INDEX, query={"terms": {"level": ALERT_LEVELS}}, size=0,
        aggs={"alerts": {"filters": {"filters": named}}},
    )["aggregations"]["alerts"]["buckets"]
    for s in sensors:
        s["alerts_24h"] = counts[s["sensor_id"]]["doc_count"]
    sensors.sort(key=lambda s: (-s["alerts_24h"], s["sensor_id"]))
    return sensors


def list_sensors(zones=(), types=()):
    """Returns (sensors, from_cache). Status is computed after the cache, so it is always up to date."""
    zones, types = sorted(zones), sorted(types)
    sensors, from_cache = cached({"endpoint": "sensor-list", "zones": zones, "types": types},
                                 lambda: compute_sensor_list(zones, types))
    now = datetime.now(timezone.utc)
    for s in sensors:
        silent = now - parse_time(s["last_time"])
        s["status"] = "offline" if silent >= timedelta(minutes=OFFLINE_MINUTES) else "online"
    return sensors, from_cache
