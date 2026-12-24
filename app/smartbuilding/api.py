import re
import time
from datetime import datetime, timedelta

from elasticsearch import TransportError
from flask import Blueprint, current_app, g, jsonify, render_template, request
from pymongo.errors import PyMongoError
from werkzeug.datastructures import MultiDict

from . import sensorlib
from .ml.forecast import ModelMissing, get_predictions
from .alerts import SEVERITIES, STATUSES, alerts_collection, rules_collection
from .openapi import SPEC
from .searchlib import (PAGE_SIZE, INDEX, allowed, build_query, cache_get, cache_key, cache_set,
                        parse_filters, parse_page, run_search, sort_zones)
from .uploads import STATUS_LABELS
from .validation import LEVELS, SENSOR_ID

bp = Blueprint("api", __name__, url_prefix="/api/v1")
docs_bp = Blueprint("api_docs", __name__)

RATE_LIMIT = 60        # requests per minute per IP
MAX_SIZE = 100
DASHBOARD_CACHE_TTL = 5   # seconds: the home page shows a live stream


class ApiError(Exception):
    def __init__(self, message, status=400):
        self.message = message
        self.status = status


@bp.errorhandler(ApiError)
def handle_api_error(error):
    return jsonify(error=error.message), error.status


@bp.errorhandler(TransportError)
def handle_es_down(error):
    return jsonify(error="Elasticsearch est injoignable."), 503


@bp.errorhandler(PyMongoError)
def handle_mongo_down(error):
    return jsonify(error="MongoDB est injoignable."), 503


# Unknown /api/... paths also answer in JSON
@bp.app_errorhandler(404)
def not_found(error):
    if request.path.startswith("/api/"):
        return jsonify(error="Route introuvable."), 404
    return render_template("404.html"), 404


@bp.app_errorhandler(405)
def method_not_allowed(error):
    if request.path.startswith("/api/"):
        return jsonify(error="Méthode non autorisée : l'API est en lecture seule (GET)."), 405
    return error


# ---------- Rate limiting: fixed window of one minute, counted in Redis ----------

@bp.before_request
def rate_limit():
    try:
        key = f"ratelimit:{request.remote_addr}:{int(time.time() // 60)}"
        count = current_app.redis.incr(key)
        if count == 1:
            current_app.redis.expire(key, 60)
    except Exception:
        return None   # Redis down: let the request through
    g.remaining = max(0, RATE_LIMIT - count)
    if count > RATE_LIMIT:
        return jsonify(error="Trop de requêtes : 60 par minute maximum."), 429


@bp.after_request
def rate_limit_headers(response):
    if hasattr(g, "remaining"):
        response.headers["X-RateLimit-Limit"] = str(RATE_LIMIT)
        response.headers["X-RateLimit-Remaining"] = str(g.remaining)
    return response


# ---------- Helpers ----------

def check_errors(errors):
    if errors:
        raise ApiError(" ".join(errors))


def iso(value):
    """MongoDB datetimes are naive UTC."""
    return value.isoformat() + "Z" if isinstance(value, datetime) else value


# ---------- Endpoints ----------

@bp.route("/logs")
def logs():
    params, errors = parse_filters(request.args, strict=True)

    size_text = request.args.get("size", str(PAGE_SIZE)).strip()
    size = int(size_text) if size_text.isdigit() else 0
    if not 1 <= size <= MAX_SIZE:
        errors.append(f"Le paramètre size doit être un nombre entre 1 et {MAX_SIZE}.")
        size = PAGE_SIZE
    params["page"], page_errors = parse_page(request.args, size)
    check_errors(errors + page_errors)
    if size != PAGE_SIZE:
        params["size"] = size   # part of the cache key, since it changes the result

    result, from_cache = run_search(params)
    return jsonify(total=result["total"], page=params["page"], size=size,
                   from_cache=from_cache, results=result["hits"])


@bp.route("/logs/<log_id>")
def log_detail(log_id):
    # event_id is a SHA1 (40 hex characters), see the Logstash fingerprint
    if not re.fullmatch(r"[0-9a-f]{40}", log_id):
        raise ApiError("Log introuvable.", 404)
    response = current_app.es.search(index=INDEX, query={"term": {"event_id": log_id}}, size=1)
    hits = response["hits"]["hits"]
    if not hits:
        raise ApiError("Log introuvable.", 404)
    return jsonify({k: v for k, v in hits[0]["_source"].items() if k != "@version"})


@bp.route("/files")
def files():
    query = {}
    status = request.args.get("status", "").strip()
    if status:
        if status not in STATUS_LABELS:
            raise ApiError("Statut invalide : " + ", ".join(STATUS_LABELS) + ".")
        query["status"] = status

    docs = current_app.mongo["smartbuilding"]["uploads"].find(query, {"errors": 0}).sort("uploaded_at", -1)
    results = []
    for doc in docs:
        doc["id"] = str(doc.pop("_id"))
        results.append({key: iso(value) for key, value in doc.items()})
    return jsonify(total=len(results), results=results)


@bp.route("/imports")
def imports():
    """Metadata of the imported files (MongoDB "uploads"), with filters, for the KPIs and charts of the home page."""
    query = {}
    status = request.args.get("status", "termine").strip()   # finished imports by default
    if status != "all":
        if status not in STATUS_LABELS:
            raise ApiError("Statut invalide : all, " + ", ".join(STATUS_LABELS) + ".")
        query["status"] = status
    file_format = request.args.get("format", "").strip().lower()
    if file_format:
        if not re.fullmatch(r"[a-z0-9]{1,10}", file_format):
            raise ApiError("Format invalide.")
        query["format"] = file_format

    # Dates (YYYY-MM-DD) filter on the import date; the end date is included
    dates = {}
    for name, operator, extra in (("date_from", "$gte", 0), ("date_to", "$lt", 1)):
        text = request.args.get(name, "").strip()
        if text:
            try:
                dates[operator] = datetime.strptime(text, "%Y-%m-%d") + timedelta(days=extra)
            except ValueError:
                raise ApiError(f"La date {name} est invalide (format AAAA-MM-JJ).")
    if dates:
        query["uploaded_at"] = dates

    docs = list(current_app.mongo["smartbuilding"]["uploads"].find(query, {"errors": 0}).sort("uploaded_at", -1))

    # Totals and groups, computed in Python (a few dozen documents)
    lines = sum(d.get("total_lines", 0) - d.get("invalid_lines", 0) for d in docs)
    invalid = sum(d.get("invalid_lines", 0) for d in docs)
    per_day, by_status, by_format = {}, {}, {}
    for d in docs:
        day = per_day.setdefault(d["uploaded_at"].strftime("%Y-%m-%d"), {"files": 0, "lines": 0, "invalid": 0})
        day["files"] += 1
        day["lines"] += d.get("total_lines", 0) - d.get("invalid_lines", 0)
        day["invalid"] += d.get("invalid_lines", 0)
        by_status[d.get("status")] = by_status.get(d.get("status"), 0) + 1
        by_format[d.get("format")] = by_format.get(d.get("format"), 0) + 1

    return jsonify(
        filters={"status": status, "format": file_format, "date_from": request.args.get("date_from", ""),
                 "date_to": request.args.get("date_to", "")},
        kpis={"files": len(docs), "lines": lines, "invalid_lines": invalid,
              "size": sum(d.get("size", 0) for d in docs),
              "last_import": iso(docs[0]["uploaded_at"]) if docs else None},
        per_day=[{"date": day, **values} for day, values in sorted(per_day.items())],
        by_status=[{"status": key, "count": value} for key, value in by_status.items()],
        by_format=[{"format": key, "count": value} for key, value in by_format.items()],
        results=[{"name": d.get("original_name"), "stored_name": d.get("stored_name"), "format": d.get("format"),
                  "size": d.get("size", 0), "uploaded_at": iso(d.get("uploaded_at")), "status": d.get("status"),
                  "total_lines": d.get("total_lines", 0), "invalid_lines": d.get("invalid_lines", 0),
                  "reason": d.get("reason")} for d in docs[:20]],
    )


@bp.route("/alert-rules")
def alert_rules():
    query = {}
    enabled = request.args.get("enabled", "").strip().lower()
    if enabled:
        if enabled not in ("true", "false"):
            raise ApiError("Le paramètre enabled doit valoir true ou false.")
        query["enabled"] = enabled == "true"

    results = []
    for doc in rules_collection().find(query).sort("created_at", 1):
        doc["id"] = str(doc.pop("_id"))
        results.append({key: iso(value) for key, value in doc.items()})
    return jsonify(total=len(results), results=results)


def to_json(value):
    """MongoDB documents contain dates, also inside lists (comments)."""
    if isinstance(value, list):
        return [to_json(item) for item in value]
    if isinstance(value, dict):
        return {key: to_json(item) for key, item in value.items()}
    return iso(value)


@bp.route("/alerts")
def alerts():
    errors = []
    query = {}
    for name, choices in (("status", list(STATUSES)), ("severity", SEVERITIES)):
        value = request.args.get(name, "").strip()
        if value:
            if value not in choices:
                errors.append(f"Le paramètre {name} doit valoir : " + ", ".join(choices) + ".")
            query[name] = value
    sensor_id = request.args.get("sensor_id", "").strip().upper()
    if sensor_id:
        if not SENSOR_ID.match(sensor_id):
            errors.append("Identifiant de capteur invalide.")
        query["sensor_id"] = sensor_id

    size_text = request.args.get("size", str(PAGE_SIZE)).strip()
    size = int(size_text) if size_text.isdigit() else 0
    if not 1 <= size <= MAX_SIZE:
        errors.append(f"Le paramètre size doit être un nombre entre 1 et {MAX_SIZE}.")
        size = PAGE_SIZE
    page, page_errors = parse_page(request.args, size)
    check_errors(errors + page_errors)

    results = []
    found = alerts_collection().find(query).sort("triggered_at", -1).skip((page - 1) * size).limit(size)
    for doc in found:
        doc["id"] = str(doc.pop("_id"))
        results.append(to_json(doc))
    return jsonify(total=alerts_collection().count_documents(query), page=page, size=size, results=results)


@bp.route("/predictions")
def predictions():
    sensor_id = request.args.get("sensor_id", "").strip().upper()
    if sensor_id and not SENSOR_ID.match(sensor_id):
        raise ApiError("Identifiant de capteur invalide.")
    try:
        data, from_cache = get_predictions()
    except ModelMissing:
        return jsonify(error="Aucun modèle de prévision : entraînez-le depuis la page Prévisions."), 503

    sensors, warnings = data["sensors"], data["warnings"]
    if sensor_id:
        sensors = [s for s in sensors if s["sensor_id"] == sensor_id]
        if not sensors:
            raise ApiError("Capteur introuvable ou sans données de température.", 404)
        warnings = [w for w in warnings if w["sensor_id"] == sensor_id]
    # The history is only used by the page: the API sends the forecast, the warnings and the model
    return jsonify(from_cache=from_cache, generated_at=data["generated_at"], model=data["model"],
                   sensors=[{key: value for key, value in s.items() if key != "history"} for s in sensors],
                   warnings=warnings)


@bp.route("/stats")
def stats():
    # Only these three filters are used here
    wanted = MultiDict((k, v) for k, v in request.args.items(multi=True) if k in ("zone", "date_from", "date_to"))
    params, errors = parse_filters(wanted, strict=True)
    check_errors(errors)

    key = cache_key({"endpoint": "stats", **params})
    data = cache_get(key)
    from_cache = data is not None
    if not from_cache:
        response = current_app.es.search(
            index=INDEX, query=build_query(params), size=0, track_total_hits=True,
            aggs={
                "by_level": {"terms": {"field": "level"}},
                "by_zone_and_type": {
                    "terms": {"field": "zone", "size": 10},
                    "aggs": {"types": {
                        "terms": {"field": "type", "size": 20},
                        "aggs": {"value_stats": {"stats": {"field": "value"}}},
                    }},
                },
                "top_alert_sensors": {
                    "filter": {"terms": {"level": ["WARNING", "CRITICAL"]}},
                    "aggs": {"sensors": {"terms": {"field": "sensor_id", "size": 10}}},
                },
                "per_hour": {"date_histogram": {"field": "@timestamp", "fixed_interval": "1h", "min_doc_count": 1}},
            },
        )
        data = clean_stats(response)
        cache_set(key, data)
    return jsonify(from_cache=from_cache, **data)


# period -> (start of the period, size of one chart step)
PERIODS = {"24h": ("now-24h", "1h"), "7d": ("now-7d", "1d"), "30d": ("now-30d", "1d")}
ALERT_LEVELS = ["WARNING", "CRITICAL", "ERROR"]


@bp.route("/dashboard")
def dashboard():
    period = request.args.get("period", "24h").strip()
    if period not in PERIODS:
        raise ApiError("Période invalide : choisissez 24h, 7d ou 30d.")

    key = cache_key({"endpoint": "dashboard", "period": period})
    data = cache_get(key)
    from_cache = data is not None
    if not from_cache:
        start, step = PERIODS[period]
        response = current_app.es.search(
            index=INDEX, size=10, track_total_hits=False,
            # The hits are the 10 latest alerts; the aggregations below ignore this query ("global")
            query={"terms": {"level": ALERT_LEVELS}},
            sort=[{"@timestamp": "desc"}],
            aggs={"everything": {"global": {}, "aggs": {"period": {
                "filter": {"range": {"@timestamp": {"gte": start}}},
                "aggs": {
                    "critical": {"filter": {"term": {"level": "CRITICAL"}}},
                    "errors": {"filter": {"term": {"level": "ERROR"}}},
                    "temperature": {"filter": {"term": {"type": "temperature"}},
                                    "aggs": {"avg": {"avg": {"field": "value"}}}},
                    "per_time": {
                        "date_histogram": {"field": "@timestamp", "fixed_interval": step, "min_doc_count": 1},
                        "aggs": {"levels": {"terms": {"field": "level", "size": 4}}},
                    },
                    "temp_by_time": {
                        "filter": {"term": {"type": "temperature"}},
                        "aggs": {"times": {
                            "date_histogram": {"field": "@timestamp", "fixed_interval": step, "min_doc_count": 1},
                            "aggs": {"zones": {"terms": {"field": "zone", "size": 10},
                                               "aggs": {"avg": {"avg": {"field": "value"}}}}},
                        }},
                    },
                    "alerts": {
                        "filter": {"terms": {"level": ALERT_LEVELS}},
                        "aggs": {
                            "by_zone": {"terms": {"field": "zone", "size": 10},
                                        "aggs": {"levels": {"terms": {"field": "level", "size": 3}}}},
                            "top_sensors": {"filter": {"terms": {"level": ["WARNING", "CRITICAL"]}},
                                            "aggs": {"sensors": {"terms": {"field": "sensor_id", "size": 5}}}},
                        },
                    },
                },
            }}}},
        )
        # Metadata of the imported files (MongoDB collection "uploads"): count, lines, size, last import
        uploads = next(current_app.mongo["smartbuilding"]["uploads"].aggregate([
            {"$match": {"status": "termine"}},
            {"$group": {"_id": None, "files": {"$sum": 1}, "lines": {"$sum": "$total_lines"},
                        "invalid": {"$sum": "$invalid_lines"}, "size": {"$sum": "$size"},
                        "last": {"$max": "$uploaded_at"}}},
        ]), {})
        data = clean_dashboard(response, uploads)
        cache_set(key, data, DASHBOARD_CACHE_TTL)
    return jsonify(from_cache=from_cache, period=period, **data)


def clean_dashboard(response, uploads):
    """Turn the raw Elasticsearch answer (and the MongoDB file totals) into simple JSON for the home page."""
    everything = response["aggregations"]["everything"]
    period = everything["period"]
    avg_temp = period["temperature"]["avg"]["value"]

    per_time = []
    for b in period["per_time"]["buckets"]:
        row = {"time": b["key_as_string"], "INFO": 0, "WARNING": 0, "CRITICAL": 0, "ERROR": 0}
        for level in b["levels"]["buckets"]:
            if level["key"] in LEVELS:
                row[level["key"]] = level["doc_count"]
        per_time.append(row)

    temp_by_zone_time = []
    for b in period["temp_by_time"]["times"]["buckets"]:
        zones = {z["key"]: round(z["avg"]["value"], 1) for z in b["zones"]["buckets"]
                 if allowed("zone", z["key"]) and z["avg"]["value"] is not None}
        temp_by_zone_time.append({"time": b["key_as_string"], "zones": zones})

    alerts_by_zone = []
    zone_buckets = {z["key"]: z for z in period["alerts"]["by_zone"]["buckets"] if allowed("zone", z["key"])}
    for zone in sort_zones(zone_buckets):
        row = {"zone": zone, "WARNING": 0, "CRITICAL": 0, "ERROR": 0}
        for level in zone_buckets[zone]["levels"]["buckets"]:
            row[level["key"]] = level["doc_count"]
        alerts_by_zone.append(row)

    latest_alerts = []
    for hit in response["hits"]["hits"]:
        s = hit["_source"]
        latest_alerts.append({"time": s.get("@timestamp"), "sensor_id": s.get("sensor_id"),
                              "zone": s.get("zone"), "room": s.get("room"), "type": s.get("type"),
                              "value": s.get("value"), "unit": s.get("unit"),
                              "level": s.get("level"), "message": s.get("message")})

    return {
        "kpis": {
            "total_readings": everything["doc_count"],
            "period_readings": period["doc_count"],
            "critical_alerts": period["critical"]["doc_count"],
            "error_readings": period["errors"]["doc_count"],
            "avg_temperature": round(avg_temp, 1) if avg_temp is not None else None,
            "imported_files": uploads.get("files", 0),
            "imported_lines": uploads.get("lines", 0) - uploads.get("invalid", 0),   # valid lines sent to Logstash
            "invalid_lines": uploads.get("invalid", 0),
            "imported_size": uploads.get("size", 0),                                  # bytes
            "last_import": iso(uploads.get("last")),
        },
        "per_time": per_time,
        "temp_by_zone_time": temp_by_zone_time,
        "alerts_by_zone": alerts_by_zone,
        "top_alert_sensors": [{"sensor_id": b["key"], "count": b["doc_count"]}
                              for b in period["alerts"]["top_sensors"]["sensors"]["buckets"]],
        "latest_alerts": latest_alerts,
    }


def clean_stats(response):
    """Turn the raw Elasticsearch answer into simple JSON."""
    aggs = response["aggregations"]

    def round2(number):
        return round(number, 2) if number is not None else None

    zones = []
    for zone in aggs["by_zone_and_type"]["buckets"]:
        types = []
        for t in zone["types"]["buckets"]:
            s = t["value_stats"]
            types.append({"type": t["key"], "count": s["count"], "min": round2(s["min"]),
                          "max": round2(s["max"]), "avg": round2(s["avg"])})
        zones.append({"zone": zone["key"], "types": types})

    return {
        "total": response["hits"]["total"]["value"],
        "by_level": [{"level": b["key"], "count": b["doc_count"]} for b in aggs["by_level"]["buckets"]],
        "by_zone_and_type": zones,
        "top_alert_sensors": [{"sensor_id": b["key"], "count": b["doc_count"]}
                              for b in aggs["top_alert_sensors"]["sensors"]["buckets"]],
        "per_hour": [{"hour": b["key_as_string"], "count": b["doc_count"]} for b in aggs["per_hour"]["buckets"]],
    }


@bp.route("/sensors")
def sensors():
    # Only zone and type are used as filters here
    wanted = MultiDict((k, v) for k, v in request.args.items(multi=True) if k in ("zone", "type"))
    params, errors = parse_filters(wanted, strict=True)
    check_errors(errors)
    rows, from_cache = sensorlib.list_sensors(params.get("zone", []), params.get("type", []))
    return jsonify(from_cache=from_cache, total=len(rows), results=rows)


@bp.route("/sensors/<sensor_id>/history")
def sensor_history(sensor_id):
    period = request.args.get("period", "24h").strip()
    if period not in sensorlib.PERIODS:
        raise ApiError("Période invalide : choisissez 24h, 7d ou 30d.")
    page, page_errors = parse_page(request.args, sensorlib.ALERTS_PAGE_SIZE)
    check_errors(page_errors)
    data, from_cache = (None, False)
    if SENSOR_ID.match(sensor_id):
        data, from_cache = sensorlib.sensor_history(sensor_id, period, page)
    if data is None:
        raise ApiError("Capteur introuvable.", 404)
    return jsonify(from_cache=from_cache, **data)


# ---------- Documentation ----------

@bp.route("/openapi.json")
def openapi():
    return jsonify(SPEC)


@docs_bp.route("/api/docs")
def docs():
    return render_template("api_docs.html")
