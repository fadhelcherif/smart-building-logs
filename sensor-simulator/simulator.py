"""Live sensor simulator: independent IoT sensors sending readings to the Kafka topic "sensor-readings".

Each sensor has its own timer, keeps its last value and drifts towards the daily curve of
data-generator/generate.py. People come and go in the rooms, and random incidents happen.

Environment variables:
    KAFKA_SERVERS     Kafka address (default kafka:9092)
    KAFKA_TOPIC       topic name (default sensor-readings)
    INTERVAL_SECONDS  AVERAGE seconds between two readings of one sensor (default 10, +/- 30 % random)
    SCENARIO          none (default), surchauffe, co2 or hors-ligne: forces an incident for a demo
    INCIDENT_RATE     random incidents per hour for the whole building (default 3)
    SEED              empty = different every run, a number = reproducible run
"""

import heapq
import json
import math
import os
import random
import sys
import time
from datetime import datetime, timezone

from kafka import KafkaProducer
from kafka.errors import NoBrokersAvailable

KAFKA_SERVERS = os.environ.get("KAFKA_SERVERS", "kafka:9092")
TOPIC = os.environ.get("KAFKA_TOPIC", "sensor-readings")
INTERVAL = float(os.environ.get("INTERVAL_SECONDS", "10"))
SCENARIO = os.environ.get("SCENARIO", "none").strip().lower() or "none"
INCIDENT_RATE = float(os.environ.get("INCIDENT_RATE", "3"))
SEED = os.environ.get("SEED", "").strip()
SCENARIOS = ["none", "surchauffe", "co2", "hors-ligne"]

# Rooms of the building: (zone, room, sensor types)
ROOMS = [
    ("E0", "H01", ["temperature", "humidity", "co2", "light", "presence"]),
    ("E1", "B104", ["temperature", "humidity", "co2", "presence"]),
    ("E1", "B112", ["temperature", "humidity", "co2", "presence"]),
    ("E2", "S204", ["temperature", "humidity", "co2", "presence"]),
    ("E2", "S206", ["temperature", "humidity", "co2", "presence"]),
    ("E2", "S210", ["temperature", "humidity", "co2", "presence"]),
    ("E3", "O301", ["temperature", "humidity", "co2", "light", "presence"]),
    ("E3", "O302", ["temperature", "humidity", "co2", "presence"]),
    ("SS", "T01", ["presence", "electricity", "water", "heating"]),
    ("SS", "T02", ["temperature", "humidity"]),  # server room
]

PREFIX = {"temperature": "TEMP", "humidity": "HUM", "co2": "CO2", "light": "LUM",
          "presence": "PRES", "electricity": "ELEC", "water": "WATER", "heating": "HEAT"}
UNIT = {"temperature": "°C", "humidity": "%", "co2": "ppm", "light": "lux",
        "presence": "", "electricity": "kWh", "water": "m³", "heating": "kWh"}

# Random walk of a value: it moves by RATE of the distance to its target, plus a small noise (SIGMA)
RATE = 0.25
SIGMA = {"temperature": 0.08, "humidity": 0.5, "co2": 12, "light": 6,
         "electricity": 0.01, "water": 0.0003, "heating": 0.01}


# ---------- Daily curves and thresholds (same as data-generator/generate.py) ----------

def office_activity(hour):
    """0 at night, close to 1 in the middle of a working day."""
    if hour < 7 or hour >= 20:
        return 0.0
    return max(0.0, math.sin(math.pi * (hour - 7) / 13))


def bump(hour, center, width, height):
    """A smooth peak around `center` (in hours)."""
    return height * math.exp(-((hour - center) / width) ** 2)


def classify(sensor_type, room, value):
    """Return (level, message) following RM-05 to RM-10."""
    if sensor_type == "temperature":
        if value > 80 or value < -20:
            return "ERROR", "Valeur impossible, capteur défectueux"
        warn, crit = (27, 32) if room == "T02" else (26, 30)
        if value > crit:
            return "CRITICAL", f"Seuil critique dépassé (> {crit} °C)"
        if value < 16:
            return "CRITICAL", "Température trop basse (< 16 °C)"
        if value > warn:
            return "WARNING", f"Température au-dessus de {warn} °C"
        if room != "T02" and value < 19:
            return "WARNING", "Température sous 19 °C"
        return "INFO", "Mesure normale"
    if sensor_type == "humidity":
        if value > 100 or value < 0:
            return "ERROR", "Valeur impossible, capteur défectueux"
        if value > 70 or value < 20:
            return "CRITICAL", "Humidité hors limites"
        if value > 60:
            return "WARNING", "Humidité au-dessus de 60 %"
        if value < 30:
            return "WARNING", "Humidité sous 30 %"
        return "INFO", "Mesure normale"
    if sensor_type == "co2":
        if value > 1500:
            return "CRITICAL", "CO2 au-dessus de 1 500 ppm"
        if value > 1000:
            return "WARNING", "CO2 entre 1 000 et 1 500 ppm"
        return "INFO", "Mesure normale"
    if sensor_type == "presence":
        return "INFO", "Présence détectée" if value else "Aucune présence"
    if sensor_type in ("electricity", "water", "heating"):
        return "INFO", "Relevé compteur"
    return "INFO", "Mesure normale"


# ---------- Rooms, sensors and incidents ----------

class Room:
    """People come and go: the room stays occupied or empty for a random time."""

    def __init__(self, zone, name):
        self.zone, self.name = zone, name
        self.occupied = False
        self.change_at = 0.0

    def update(self, now, hour, rng):
        if now < self.change_at:
            return
        activity = office_activity(hour)
        if self.change_at == 0.0:
            self.occupied = rng.random() < 0.1 + 0.7 * activity     # first call: random start state
        else:
            self.occupied = not self.occupied
        if self.occupied:
            minutes = rng.uniform(5, 45) if activity > 0.1 else rng.uniform(3, 10)   # at night: a short visit
        else:
            minutes = max(1.0, rng.expovariate(1 / (120 - 110 * activity)))         # empty: short in office hours, long at night
        self.change_at = now + minutes * 60


class Sensor:
    def __init__(self, zone, room, sensor_type):
        self.zone, self.room, self.type = zone, room, sensor_type
        self.id = f"{PREFIX[sensor_type]}-{zone}-{room}"
        self.value = None            # last value: it drifts, it never jumps
        self.offline_until = 0.0     # no message before this time
        self.offline_since = 0.0
        self.last_sent = 0.0


class Incident:
    """A problem on one sensor: grows, stays, then fades back to normal."""

    def __init__(self, kind, sensor, start, minutes, peak):
        self.kind, self.sensor, self.start = kind, sensor, start
        self.end = start + minutes * 60
        self.minutes = minutes
        self.peak = peak

    def shape(self, now):
        """0..1: rises during the first 40 %, then stays, then fades during the last 30 %."""
        done = (now - self.start) / (self.end - self.start)
        if done < 0.4:
            return max(0.0, done / 0.4)
        if done > 0.7:
            return max(0.0, (1 - done) / 0.3)
        return 1.0


rooms = {(zone, room): Room(zone, room) for zone, room, _ in ROOMS}
sensors = [Sensor(zone, room, t) for zone, room, types in ROOMS for t in types]
incidents = []


def target(sensor, hour, now):
    """Where the value of a sensor wants to go right now: daily curve + people + incidents."""
    activity = office_activity(hour)
    room = rooms[(sensor.zone, sensor.room)]
    people = 1 if room.occupied and sensor.room != "T02" else 0      # the server room has nobody
    share = sum(r.occupied for key, r in rooms.items() if key[1] != "T02") / (len(rooms) - 1)   # share of rooms in use

    if sensor.type == "temperature":
        if sensor.room == "T02":
            value = 25.0 + bump(hour, 12.5, 1.2, 4.0)
        else:
            value = 20.3 + 3.4 * activity + 0.5 * people         # people warm a room a little
            if sensor.room == "S204":
                value += bump(hour, 15.0, 1.6, 7.0)              # meeting room: overheating in the afternoon
    elif sensor.type == "humidity":
        value = 42 + 7 * activity + 2 * people
        if sensor.room == "B112":
            value += bump(hour, 13.8, 0.8, 16)
    elif sensor.type == "co2":
        value = 430 + 380 * activity + 150 * people              # people breathe: CO2 goes up
        if sensor.room == "O301":
            value += bump(hour, 14.6, 0.5, 750)
    elif sensor.type == "light":
        value = 450 * activity
    elif sensor.type == "electricity":      # kWh used during the last minute: follows the people in the building
        value = (20 + 30 * activity + 30 * share) / 60
    elif sensor.type == "water":
        value = 0.0005 + 0.004 * (0.6 * activity + 0.4 * share)
    else:                                   # heating
        value = (15 + 80 * activity) / 60

    # Random incidents on this sensor (surchauffe, co2, humidite)
    for incident in incidents:
        if incident.sensor is sensor and incident.kind in ("surchauffe", "co2", "humidite"):
            value += incident.peak * incident.shape(now)

    # Demo scenarios
    if SCENARIO == "surchauffe" and sensor.id == "TEMP-E2-S204":
        value = 32.5
    if SCENARIO == "co2" and sensor.id == "CO2-E3-O301":
        value = 1650
    return value


def next_value(sensor, hour, now, rng):
    """Move the stored value a little towards its target (small random walk)."""
    goal = target(sensor, hour, now)
    if sensor.value is None:
        sensor.value = goal                                   # first reading: start on the curve
    else:
        sensor.value += (goal - sensor.value) * RATE + rng.gauss(0, SIGMA[sensor.type])
    return sensor.value


def make_reading(sensor, moment, rng):
    """JSON message of one sensor at one moment (moment = seconds since 1970)."""
    now = time.time()
    hour = datetime.fromtimestamp(now, timezone.utc)
    hour = hour.hour + hour.minute / 60
    if sensor.type == "presence":
        value = 1 if rooms[(sensor.zone, sensor.room)].occupied else 0
    else:
        raw = next_value(sensor, hour, now, rng)
        value = {"temperature": round(raw, 1), "humidity": round(min(100, max(0, raw))), "co2": round(max(350, raw)),
                 "light": round(max(0, raw)), "electricity": round(max(0, raw), 3), "water": round(max(0, raw), 4),
                 "heating": round(max(0, raw), 3)}[sensor.type]
    # Faulty sensor incident: impossible values (RM-10)
    for incident in incidents:
        if incident.sensor is sensor and incident.kind == "capteur défectueux":
            value = round(rng.uniform(85, 99), 1) if sensor.type == "temperature" else round(rng.uniform(105, 130))
    level, message = classify(sensor.type, sensor.room, value)
    return {
        "timestamp": datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sensor_id": sensor.id, "zone": sensor.zone, "type": sensor.type,
        "value": value, "unit": UNIT[sensor.type], "level": level, "message": message,
    }


# ---------- Random incidents ----------

# kind: (weight, sensor types it can hit, peak range, duration range in minutes)
INCIDENT_KINDS = {
    "surchauffe": (25, ["temperature"], (6, 10), (4, 10)),
    "co2": (20, ["co2"], (800, 1100), (4, 10)),
    "humidite": (20, ["humidity"], (18, 28), (3, 8)),
    "capteur défectueux": (15, ["temperature", "humidity"], (0, 0), (1, 3)),
    "hors ligne": (20, None, (0, 0), (5, 15)),
}


def start_incident(now, rng):
    kind = rng.choices(list(INCIDENT_KINDS), weights=[v[0] for v in INCIDENT_KINDS.values()])[0]
    _, types, peak, minutes = INCIDENT_KINDS[kind]
    free = [s for s in sensors if (types is None or s.type in types)
            and s.room != "T02" and not any(i.sensor is s for i in incidents)]
    if kind == "co2":                                   # CO2 builds up in an occupied room
        free = [s for s in free if rooms[(s.zone, s.room)].occupied]
    if not free:
        return
    sensor = rng.choice(free)
    duration = round(rng.uniform(*minutes), 1)
    incident = Incident(kind, sensor, now, duration, rng.uniform(*peak))
    if kind == "hors ligne":
        sensor.offline_since, sensor.offline_until = now, incident.end
    incidents.append(incident)
    print(f"Incident: {kind} {sensor.id}, ~{duration:g} min", flush=True)


def end_finished_incidents(now):
    for incident in list(incidents):
        if now >= incident.end:
            incidents.remove(incident)
            print(f"Fin d'incident: {incident.kind} {incident.sensor.id}", flush=True)


# ---------- Sending ----------

def connect():
    """Kafka can need a few seconds after its healthcheck: retry."""
    while True:
        try:
            return KafkaProducer(
                bootstrap_servers=KAFKA_SERVERS,
                key_serializer=lambda key: key.encode("utf-8"),                     # key = sensor_id
                value_serializer=lambda row: json.dumps(row, ensure_ascii=False).encode("utf-8"),
            )
        except NoBrokersAvailable:
            print("Kafka pas prêt, nouvel essai dans 3 s...", flush=True)
            time.sleep(3)


def main():
    if SCENARIO not in SCENARIOS:
        sys.exit(f"SCENARIO invalide : {SCENARIO}. Choix : {', '.join(SCENARIOS)}")
    rng = random.Random(int(SEED) if SEED else None)
    producer = connect()
    print(f"Simulateur démarré : {len(sensors)} capteurs, topic={TOPIC}, intervalle moyen={INTERVAL:g}s, "
          f"incidents/heure={INCIDENT_RATE:g}, scénario={SCENARIO}, graine={SEED or 'aléatoire'}", flush=True)

    now = time.time()
    # Each sensor starts at a random moment inside its first interval: no burst of 40 messages
    queue = [(now + rng.uniform(0, INTERVAL), n, sensor) for n, sensor in enumerate(sensors)]
    heapq.heapify(queue)
    next_incident = now + rng.expovariate(INCIDENT_RATE / 3600) if INCIDENT_RATE > 0 else float("inf")
    next_report, sent, alerts = now + 30, 0, 0

    def send(sensor, moment):
        nonlocal sent, alerts
        row = make_reading(sensor, moment, rng)
        producer.send(TOPIC, key=row["sensor_id"], value=row)
        sent += 1
        alerts += row["level"] != "INFO" and row["type"] != "presence"

    while True:
        due, n, sensor = heapq.heappop(queue)
        time.sleep(max(0, due - time.time()))
        now = time.time()
        hour = datetime.fromtimestamp(now, timezone.utc)
        hour = hour.hour + hour.minute / 60
        for room in rooms.values():
            room.update(now, hour, rng)
        end_finished_incidents(now)
        if now >= next_incident:
            start_incident(now, rng)
            next_incident = now + rng.expovariate(INCIDENT_RATE / 3600)

        offline = now < sensor.offline_until or (SCENARIO == "hors-ligne" and sensor.id == "PRES-SS-T01")
        if not offline:
            if sensor.offline_since:       # the sensor is back: sometimes it sends the readings it kept
                missed = now - sensor.offline_since
                if missed > 60 and rng.random() < 0.3:
                    for k in range(rng.randint(3, 6)):
                        send(sensor, now - missed * (k + 1) / 7)
                    print(f"Rattrapage: {sensor.id} envoie des relevés en retard", flush=True)
                sensor.offline_since = 0.0
            # Network delay: sometimes a reading arrives late, with an older timestamp
            late = rng.uniform(3, 15) if rng.random() < 0.02 else 0
            send(sensor, now - late)

        # Next reading of this sensor: the average interval, +/- 30 % (at least 1 s)
        heapq.heappush(queue, (now + max(1.0, INTERVAL * rng.uniform(0.7, 1.3)), n, sensor))

        if now >= next_report:
            print(f"30 s : {sent} messages envoyés, {alerts} hors normale, {len(incidents)} incident(s) en cours", flush=True)
            next_report, sent, alerts = now + 30, 0, 0


if __name__ == "__main__":
    main()
