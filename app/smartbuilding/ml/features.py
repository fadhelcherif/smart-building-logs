"""Features: what the model knows about one hour `t` of one sensor.

  hour_sin, hour_cos : hour of the day on a circle (23 h is close to 0 h)
  day_of_week        : 0 = Monday ... 6 = Sunday (one-hot encoded later)
  room               : the room of the sensor (one-hot encoded later)
  lag_24h            : temperature at the same hour the day before (t - 24 h)
  prev_day_mean      : average temperature of the previous calendar day

All of them only need data from yesterday or before, so the next 24 hours are predicted directly,
without feeding predictions back into the model.
"""
import math
from datetime import timedelta

FEATURES = ["hour_sin", "hour_cos", "day_of_week", "room", "lag_24h", "prev_day_mean"]
MIN_HOURS_FULL_DAY = 20      # a day with at least 20 hourly values counts as a complete day
MAX_LOOK_BACK_DAYS = 14


def day_means(hours):
    """{date: average temperature} for the complete days of one sensor."""
    by_day = {}
    for t, value in hours.items():
        by_day.setdefault(t.date(), []).append(value)
    return {day: sum(v) / len(v) for day, v in by_day.items() if len(v) >= MIN_HOURS_FULL_DAY}


def make_row(room, hours, means, t, fallback=False):
    """Features of hour t. Returns None if a value is missing (these rows are dropped for the training).

    fallback=True (forecast only): when yesterday has a gap, use the same hour of the most recent day
    that has data, and the most recent complete day, so that a forecast is still possible."""
    lag = hours.get(t - timedelta(hours=24))
    previous = means.get(t.date() - timedelta(days=1))
    if fallback:
        for days_back in range(2, MAX_LOOK_BACK_DAYS + 1):
            if lag is not None:
                break
            lag = hours.get(t - timedelta(days=days_back))
        if previous is None:
            earlier = [day for day in means if day < t.date()]
            previous = means[max(earlier)] if earlier else None
    if lag is None or previous is None:
        return None
    angle = 2 * math.pi * t.hour / 24
    return {"time": t, "room": room, "hour_sin": math.sin(angle), "hour_cos": math.cos(angle),
            "day_of_week": t.weekday(), "lag_24h": lag, "prev_day_mean": previous}


def room_of(sensor_id):
    """TEMP-E2-S204 -> S204"""
    return sensor_id.split("-")[-1]
