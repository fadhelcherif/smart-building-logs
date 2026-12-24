"""Train and save the temperature model.

Run it with:  python -m smartbuilding.ml.train
It also runs at Flask startup (if no model file exists) and from the "Réentraîner le modèle" button.
"""
import math
import os
import threading
from datetime import datetime, timezone

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_absolute_error, mean_squared_error
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder
import warnings
warnings.filterwarnings("ignore", message="Found unknown categories")   # the test day (a weekday never seen in training) is expected

from .data import load_hourly
from .features import FEATURES, day_means, make_row, room_of

MODEL_DIR = os.environ.get("MODEL_DIR", "/app/models")
MODEL_PATH = os.path.join(MODEL_DIR, "temperature_model.joblib")
CHOSEN_MODEL = "Régression linéaire"
MIN_DAYS = 3
MIN_STD = 0.1          # °C: the confidence band is never thinner than this
LOCK = threading.Lock()


class MlError(Exception):
    """Training is not possible. The message is in French and safe to show."""


def build_pipeline(model):
    """Step 1: encode the categories (day of week, room) as 0/1 columns. Step 2: the model."""
    encoding = ColumnTransformer(
        # drop="first": avoids perfectly collinear columns, which made the linear fit unstable
        [("categories", OneHotEncoder(handle_unknown="ignore", drop="first", sparse_output=False), ["day_of_week", "room"])],
        remainder="passthrough")      # the numbers (hour_sin, hour_cos, lag_24h, prev_day_mean) go through unchanged
    return Pipeline([("encoding", encoding), ("model", model)])


def training_rows(series):
    """One row per (sensor, hour) that has all its features, with the real temperature `y` to learn."""
    rows = []
    for sensor_id, hours in series.items():
        means = day_means(hours)
        for t, value in hours.items():
            row = make_row(room_of(sensor_id), hours, means, t)
            if row is not None:
                rows.append({**row, "sensor_id": sensor_id, "y": value})
    return pd.DataFrame(rows)


def last_full_day(series):
    """The most recent date on which at least half of the sensors have a complete day."""
    complete = {}
    for hours in series.values():
        for day in day_means(hours):
            complete[day] = complete.get(day, 0) + 1
    days = [day for day, count in complete.items() if count >= max(1, len(series) / 2)]
    return max(days) if days else None


def scores(real, predicted):
    """MAE = average size of the error. RMSE = the same, but big errors count more. Both in °C."""
    return {"mae": round(float(mean_absolute_error(real, predicted)), 3),
            "rmse": round(float(math.sqrt(mean_squared_error(real, predicted))), 3)}


def train(es):
    """Train, evaluate, save. Returns the metadata of the model."""
    with LOCK:                                  # never two trainings at the same time
        series = load_hourly(es)
        days = {t.date() for hours in series.values() for t in hours}
        if len(days) < MIN_DAYS:
            raise MlError(f"Pas assez de données : il faut au moins {MIN_DAYS} jours d'historique de température "
                          f"({len(days)} jour{'s' if len(days) > 1 else ''} trouvé{'s' if len(days) > 1 else ''}).")

        data = training_rows(series)
        test_day = last_full_day(series)
        if data.empty or test_day is None:
            raise MlError("Pas assez de jours complets pour entraîner et évaluer le modèle.")
        data["day"] = data["time"].dt.date
        if not (data["day"] < test_day).any() or not (data["day"] == test_day).any():
            raise MlError("Pas assez de jours complets pour entraîner et évaluer le modèle.")

        # Evaluation: learn from the days BEFORE the last full day, then predict that day and compare
        train_part, test_part = data[data["day"] < test_day], data[data["day"] == test_day]
        linear = build_pipeline(LinearRegression()).fit(train_part[FEATURES], train_part["y"])
        boosting = build_pipeline(HistGradientBoostingRegressor(max_iter=200, random_state=0)).fit(
            train_part[FEATURES], train_part["y"])
        linear_pred = linear.predict(test_part[FEATURES])
        metrics = {"linear": scores(test_part["y"], linear_pred),
                   "boosting": scores(test_part["y"], boosting.predict(test_part[FEATURES]))}

        # Confidence interval: size of the linear model's errors on the test day, for each hour of the day
        residuals = pd.Series(test_part["y"].to_numpy() - linear_pred, index=test_part["time"].dt.hour.to_numpy())
        overall = float(residuals.std(ddof=0))
        std = {}
        for hour in range(24):
            at_hour = residuals[residuals.index == hour]
            value = float(at_hour.std(ddof=0)) if len(at_hour) > 1 else overall
            std[hour] = round(max(value, MIN_STD), 3)

        # Final model: the linear regression learns again from ALL the days (test day included)
        final = build_pipeline(LinearRegression()).fit(data[FEATURES], data["y"])

        hours_seen = [t for hours in series.values() for t in hours]
        meta = {"trained_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "period_from": min(hours_seen).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "period_to": max(hours_seen).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "rows": int(len(data)), "train_rows": int(len(train_part)), "test_rows": int(len(test_part)),
                "test_day": test_day.isoformat(), "sensors": len(series), "metrics": metrics, "chosen": CHOSEN_MODEL}

        os.makedirs(MODEL_DIR, exist_ok=True)
        joblib.dump({"pipeline": final, "meta": meta, "residual_std": std}, MODEL_PATH + ".tmp")
        os.replace(MODEL_PATH + ".tmp", MODEL_PATH)       # the file is replaced in one step
        return meta


def train_in_background_if_missing(es):
    """Called at Flask startup: train once in a thread if there is no model file yet."""
    if os.path.exists(MODEL_PATH):
        return

    def job():
        try:
            meta = train(es)
            print(f"Modèle entraîné au démarrage : {meta['rows']} lignes, MAE {meta['metrics']['linear']['mae']} °C", flush=True)
        except MlError as error:
            print(f"Modèle non entraîné : {error}", flush=True)
        except Exception as error:
            print(f"Modèle non entraîné (erreur : {type(error).__name__} {error})", flush=True)

    threading.Thread(target=job, daemon=True).start()


if __name__ == "__main__":
    from elasticsearch import Elasticsearch

    result = train(Elasticsearch(os.environ["ELASTICSEARCH_URL"]))
    print(f"Période : {result['period_from']} → {result['period_to']} ({result['sensors']} capteurs)")
    print(f"Lignes : {result['rows']} (apprentissage {result['train_rows']}, test {result['test_rows']} le {result['test_day']})")
    for key, name in (("linear", "Régression linéaire"), ("boosting", "Gradient boosting")):
        print(f"{name:20s} MAE {result['metrics'][key]['mae']:.3f} °C   RMSE {result['metrics'][key]['rmse']:.3f} °C")
    print(f"Modèle choisi : {result['chosen']}  →  {MODEL_PATH}")
