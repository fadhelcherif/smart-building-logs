"""Forecast of the next 24 hours for every temperature sensor, with preventive warnings."""
import os
from datetime import datetime, timedelta, timezone

import joblib
import pandas as pd
from flask import current_app

from ..searchlib import cache_get, cache_key, cache_set
from ..sensorlib import get_thresholds
from .data import load_hourly
from .features import FEATURES, day_means, make_row, room_of
from .train import MODEL_PATH

CACHE_SECONDS = 600       # 10 minutes
HISTORY_HOURS = 48        # real values shown before "now"
HORIZON_HOURS = 24
BAND = 1.96               # 95 % of the errors are inside +/- 1.96 standard deviations


class ModelMissing(Exception):
    pass


_loaded = {"mtime": None, "bundle": None}


def load_model():
    """Read the model file (again only if the file changed)."""
    if not os.path.exists(MODEL_PATH):
        raise ModelMissing()
    mtime = os.path.getmtime(MODEL_PATH)
    if _loaded["mtime"] != mtime:
        _loaded.update(mtime=mtime, bundle=joblib.load(MODEL_PATH))
    return _loaded["bundle"]


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def warning_periods(room, sensor_id, points, now):
    """Group the predicted hours above the thresholds into periods (one message per period)."""
    limits = get_thresholds("temperature", room)
    periods, current = [], None
    for point in points:
        if point["predicted"] > limits["warning"]:
            if current is None:
                current = {"start": point["t"], "end": point["t"], "max": point["predicted"]}
                periods.append(current)
            current["end"], current["max"] = point["t"], max(current["max"], point["predicted"])
        else:
            current = None
    result = []
    for p in periods:
        critical = p["max"] > limits["critical"]
        when = "aujourd'hui" if p["start"].date() == now.date() else "demain"
        hours = f"vers {p['start'].hour} h" if p["start"] == p["end"] else f"entre {p['start'].hour} h et {p['end'].hour} h"
        maximum = f"{p['max']:.1f}".replace(".", ",")
        result.append({
            "sensor_id": sensor_id, "room": room, "zone": sensor_id.split("-")[1],
            "severity": "CRITICAL" if critical else "WARNING", "from": iso(p["start"]), "to": iso(p["end"]),
            "max_predicted": p["max"],
            "message": f"Salle {room} : risque de {'surchauffe' if critical else 'température élevée'} "
                       f"{when} {hours} (max prévu {maximum} °C)"})
    return result


def compute(es, now=None):
    """One Elasticsearch call + the model: history, forecast and warnings of every sensor."""
    bundle = load_model()
    now = now or datetime.now(timezone.utc)
    first = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    future = [first + timedelta(hours=i) for i in range(HORIZON_HOURS)]
    series = load_hourly(es)

    sensors, warnings = [], []
    for sensor_id, hours in sorted(series.items()):
        room = room_of(sensor_id)
        means = day_means(hours)
        # The features of each future hour (fallback: a gap in yesterday's data is filled with the last known day)
        rows = [r for r in (make_row(room, hours, means, t, fallback=True) for t in future) if r is not None]
        if not rows:
            continue
        frame = pd.DataFrame(rows)
        predicted = bundle["pipeline"].predict(frame[FEATURES])
        points = []
        for row, value in zip(rows, predicted):
            margin = BAND * bundle["residual_std"][row["time"].hour]       # wider where the model was less accurate
            points.append({"t": row["time"], "predicted": round(float(value), 2),
                           "low": round(float(value - margin), 2), "high": round(float(value + margin), 2)})

        history = [{"time": iso(t), "value": round(v, 2)} for t, v in sorted(hours.items())
                   if now - timedelta(hours=HISTORY_HOURS) <= t <= now]
        sensor_warnings = warning_periods(room, sensor_id, points, now)
        warnings += sensor_warnings
        sensors.append({
            "sensor_id": sensor_id, "zone": sensor_id.split("-")[1], "room": room,
            "thresholds": get_thresholds("temperature", room),
            "max_predicted": max(p["predicted"] for p in points),
            "history": history,
            "forecast": [{"time": iso(p["t"]), "predicted": p["predicted"], "low": p["low"], "high": p["high"]} for p in points],
            "warnings": sensor_warnings})
    warnings.sort(key=lambda w: (w["severity"] != "CRITICAL", w["from"]))
    return {"generated_at": iso(now), "model": bundle["meta"], "sensors": sensors, "warnings": warnings}


def get_predictions():
    """Cached for 10 minutes in Redis (the key contains the training date: a new model = a new key)."""
    meta = load_model()["meta"]
    key = cache_key({"endpoint": "predictions", "trained_at": meta["trained_at"]})
    data = cache_get(key)
    if data is None:
        data = compute(current_app.es)
        cache_set(key, data, CACHE_SECONDS)
        return data, False
    return data, True
