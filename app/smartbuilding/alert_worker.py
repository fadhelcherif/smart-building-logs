"""Alert worker (US-13): every ALERT_CHECK_SECONDS, checks each enabled rule on the LIVE data.

Runs in its own container:  python -m smartbuilding.alert_worker
An alert is born here ("active"); a user closes it on the page /alerts.
"""
import os
import time
from datetime import datetime, timezone

import redis
from elasticsearch import Elasticsearch
from pymongo import MongoClient

from .alerts import OPEN_STATUSES, UNITS, french_number
from .notifier import notify_channels
from .sensorlib import TYPE_LABELS, clean_unit
from .searchlib import INDEX

CHECK_SECONDS = int(os.environ.get("ALERT_CHECK_SECONDS", "30"))
LIVE = {"term": {"source_file": "kafka:sensor-readings"}}   # imported files never raise alerts
SEEN_MINUTES = 60          # "hors_ligne": only sensors seen in the last hour
STREAM_PAUSE_SECONDS = 60  # no reading at all for this long = the whole stream is stopped
STREAM_KEY = "alert:stream-paused"


def utc_now():
    return datetime.now(timezone.utc)


def seconds_since(text):
    """Age of an Elasticsearch date like '2026-12-14T10:00:00.000Z'."""
    return (utc_now() - datetime.fromisoformat(text.replace("Z", "+00:00"))).total_seconds()


def live_filters(rule, minutes):
    """Live readings of the last `minutes`, restricted to the type / zone / sensor of the rule."""
    filters = [LIVE, {"range": {"@timestamp": {"gte": f"now-{minutes}m"}}}]
    for field, key in (("type", "sensor_type"), ("zone", "zone"), ("sensor_id", "sensor_id")):
        if rule.get(key):
            filters.append({"term": {field: rule[key]}})
    return filters


def sensor_buckets(es, rule, minutes, extra_aggs):
    """One bucket per sensor, with its latest reading (for zone, room, unit)."""
    aggs = {"last": {"top_hits": {"size": 1, "sort": [{"@timestamp": "desc"}]}}, **extra_aggs}
    response = es.search(index=INDEX, size=0, query={"bool": {"filter": live_filters(rule, minutes)}},
                         aggs={"sensors": {"terms": {"field": "sensor_id", "size": 1000}, "aggs": aggs}})
    for bucket in response.get("aggregations", {}).get("sensors", {}).get("buckets", []):
        yield bucket, bucket["last"]["hits"]["hits"][0]["_source"]


def match_for(sensor_id, reading, value, message):
    return {"sensor_id": sensor_id, "zone": reading.get("zone"), "room": reading.get("room"),
            "sensor_type": reading.get("type"), "unit": clean_unit(reading.get("unit")),
            "value": value, "message": message}


def find_threshold_matches(es, rule):
    """"seuil": the condition held for every reading of the window (min > threshold, or max < threshold)."""
    above = rule["operator"] == ">"
    unit = UNITS[rule["sensor_type"]]
    with_unit = lambda number: french_number(number) + (f" {unit}" if unit else "")
    name = "CO2" if rule["sensor_type"] == "co2" else TYPE_LABELS[rule["sensor_type"]]
    matches = []
    stats = {"low": {"min": {"field": "value"}}, "high": {"max": {"field": "value"}}}
    for bucket, reading in sensor_buckets(es, rule, rule["window_minutes"], stats):
        if bucket["doc_count"] < 2:
            continue
        value = bucket["low" if above else "high"]["value"]
        if value is None:
            continue
        value = round(value, 2)       # floats are stored as 30.100000381...
        if (value > rule["threshold"]) if above else (value < rule["threshold"]):
            message = (f"{name} {rule['operator']} {with_unit(rule['threshold'])} depuis {rule['window_minutes']} min "
                       f"({'min' if above else 'max'} {with_unit(value)})")
            matches.append(match_for(bucket["key"], reading, value, message))
    return matches


def last_live_reading_age(es):
    """Seconds since the newest live reading of any sensor (None if there is none)."""
    hits = es.search(index=INDEX, size=1, query={"bool": {"filter": [LIVE]}},
                     sort=[{"@timestamp": "desc"}])["hits"]["hits"]
    return seconds_since(hits[0]["_source"]["@timestamp"]) if hits else None


def find_offline_matches(es, rds, rule):
    """"hors_ligne": sensors seen in the last hour but silent for window_minutes (RM-04)."""
    window = rule["window_minutes"] * 60
    stream_age = last_live_reading_age(es)
    if stream_age is None:
        return []
    seen = list(sensor_buckets(es, rule, SEEN_MINUTES, {}))
    if stream_age >= window:          # EVERY sensor is silent: one alert for the whole stream
        if not seen:
            return []
        message = f"Flux de capteurs interrompu (aucune mesure depuis {int(stream_age // 60)} min)"
        return [{"sensor_id": None, "zone": None, "room": None, "sensor_type": None, "unit": None,
                 "value": None, "message": message}]
    if rds.exists(STREAM_KEY):        # the stream just stopped or came back: give the sensors time to send again
        return []
    matches = []
    for bucket, reading in seen:
        age = seconds_since(reading["@timestamp"])
        if age >= window:
            matches.append(match_for(bucket["key"], reading, None, f"Aucune mesure depuis {int(age // 60)} min"))
    return matches


def notify(db, alert, rule):
    """Send the alert on the channels of the rule and keep the results on the alert."""
    results = notify_channels(alert, rule, "alert.triggered")
    if results:
        db["alerts"].update_one({"_id": alert["_id"]}, {"$push": {"notifications": {"$each": results}}})
    for item in results:      # one short line per channel (never the password)
        print(f"Notification {item['channel']} : {item['status']} — {item['detail']}", flush=True)


def create_alert(db, rds, rule, match):
    """Insert the alert, unless one is already open or the cooldown is running. Returns True if created."""
    rule_id = str(rule["_id"])
    sensor_key = match["sensor_id"] or "flux"
    cooldown_key = f"alert:cooldown:{rule_id}:{sensor_key}"
    already_open = db["alerts"].find_one({"rule_id": rule_id, "sensor_id": match["sensor_id"],
                                          "status": {"$in": OPEN_STATUSES}})
    if already_open or rds.exists(cooldown_key):
        return False
    alert = {**match, "rule_id": rule_id, "rule_name": rule["name"], "severity": rule["severity"],
             "status": "active", "triggered_at": utc_now(),
             "acknowledged_by": None, "acknowledged_at": None, "resolved_by": None, "resolved_at": None,
             "comments": [], "notifications": []}
    db["alerts"].insert_one(alert)
    rds.setex(cooldown_key, rule["cooldown_minutes"] * 60, "1")
    print(f"Alerte : {rule['name']} {sensor_key} — {match['message']}", flush=True)
    notify(db, alert, rule)
    return True


def check_rules(es, db, rds):
    """One round: every enabled rule."""
    # Remember that the stream stopped (the key stays 2 minutes after it comes back)
    stream_age = last_live_reading_age(es)
    if stream_age is not None and stream_age >= STREAM_PAUSE_SECONDS:
        rds.setex(STREAM_KEY, 120, "1")

    rules = list(db["alert_rules"].find({"enabled": True}))
    created = 0
    for rule in rules:
        try:
            if rule["kind"] == "seuil":
                matches = find_threshold_matches(es, rule)
            else:
                matches = find_offline_matches(es, rds, rule)
            created += sum(create_alert(db, rds, rule, match) for match in matches)
        except Exception as error:     # one broken rule must not stop the others
            print(f"Erreur sur la règle « {rule.get('name')} » : {error}", flush=True)
    print(f"Vérification : {len(rules)} règle{'s' if len(rules) > 1 else ''}, "
          f"{created} nouvelle{'s' if created > 1 else ''} alerte{'s' if created > 1 else ''}", flush=True)


def main():
    es = Elasticsearch(os.environ["ELASTICSEARCH_URL"])
    db = MongoClient(os.environ["MONGO_URL"], serverSelectionTimeoutMS=3000)["smartbuilding"]
    rds = redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True, socket_timeout=3)
    print(f"Worker d'alertes démarré : vérification toutes les {CHECK_SECONDS} s", flush=True)
    while True:
        try:
            check_rules(es, db, rds)
        except Exception as error:     # Elasticsearch, MongoDB or Redis down: try again next round
            print(f"Erreur pendant la vérification : {error}", flush=True)
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    main()
