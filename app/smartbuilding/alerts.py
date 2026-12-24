"""Alert rules (US-11): MongoDB collection "alert_rules", page /alerts and admin forms.

Meaning of a rule (detection comes in the next step):
- "seuil": true when the condition holds for EVERY reading of the window
  (for ">" the minimum of the window is above the threshold, for "<" the maximum is below it);
- "hors_ligne": true when a sensor sent nothing for window_minutes (rule RM-04: 5 minutes).
"""
import math
from datetime import datetime, timezone

from bson import ObjectId
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for
from pymongo.errors import DuplicateKeyError

from .auth import login_required, role_required, safe_next
from .notifier import notify_channels, test_alert
from .searchlib import parse_page
from .sensorlib import TYPE_LABELS
from .validation import SENSOR_ID, TYPES

bp = Blueprint("alerts", __name__)

KINDS = {"seuil": "Seuil dépassé", "hors_ligne": "Capteur hors ligne"}
ZONES = ["SS", "E0", "E1", "E2", "E3"]
OPERATORS = [">", "<"]
SEVERITIES = ["WARNING", "CRITICAL"]
CHANNELS = {"email": "Email", "webhook": "Webhook"}
UNITS = {"temperature": "°C", "humidity": "%", "co2": "ppm", "light": "lux",
         "presence": "", "electricity": "kWh", "water": "m³", "heating": "kWh"}

# Alerts raised by the worker (alert_worker.py)
STATUSES = {"active": "Active", "acquittee": "Acquittée", "resolue": "Résolue"}
STATUS_PILLS = {"active": "pill-red", "acquittee": "pill-blue", "resolue": "pill-green"}
OPEN_STATUSES = ["active", "acquittee"]
ALERTS_PER_PAGE = 50
MAX_COMMENT = 300

# The 3 rules of the mockup, created when the collection is empty
DEFAULT_RULES = [
    {"name": "Surchauffe", "description": "Température trop élevée.", "kind": "seuil", "sensor_type": "temperature",
     "operator": ">", "threshold": 30.0, "window_minutes": 2, "severity": "CRITICAL",
     "channels": ["email", "webhook"], "cooldown_minutes": 15},
    {"name": "Qualité de l'air", "description": "CO2 trop élevé.", "kind": "seuil", "sensor_type": "co2",
     "operator": ">", "threshold": 1500.0, "window_minutes": 2, "severity": "CRITICAL",
     "channels": ["email"], "cooldown_minutes": 15},
    {"name": "Capteur hors ligne", "description": "Un capteur n'envoie plus de mesures (RM-04).", "kind": "hors_ligne",
     "sensor_type": None, "operator": None, "threshold": None, "window_minutes": 5, "severity": "WARNING",
     "channels": ["webhook"], "cooldown_minutes": 30},
]


def rules_collection(app=None):
    return (app or current_app).mongo["smartbuilding"]["alert_rules"]


def alerts_collection(app=None):
    return (app or current_app).mongo["smartbuilding"]["alerts"]


def init_alerts(app):
    """Unique name (ignoring upper/lower case) and default rules. Called once at startup."""
    alerts_collection(app).create_index([("status", 1), ("triggered_at", -1)])
    rules = rules_collection(app)
    rules.create_index("name", unique=True, collation={"locale": "fr", "strength": 2})
    if rules.count_documents({}) == 0:
        now = datetime.now(timezone.utc)
        rules.insert_many([{**rule, "enabled": True, "zone": None, "sensor_id": None,
                            "created_by": "système", "created_at": now, "updated_at": now} for rule in DEFAULT_RULES])


# ---------- Text shown on the page ----------

def french_number(value):
    """1500.0 -> '1 500', 30.5 -> '30,5'."""
    text = f"{value:,.4f}".rstrip("0").rstrip(".")
    return text.replace(",", " ").replace(".", ",")


def condition_text(rule):
    """Ex: 'température > 30 °C pendant 2 min' or 'aucune mesure depuis 5 min'."""
    if rule["kind"] == "hors_ligne":
        text = f"aucune mesure depuis {rule['window_minutes']} min"
        if rule.get("sensor_type"):
            text += f" (capteurs : {TYPE_LABELS[rule['sensor_type']]})"
        return text
    sensor_type = rule["sensor_type"]
    name = "CO2" if sensor_type == "co2" else TYPE_LABELS[sensor_type].lower()
    unit = UNITS[sensor_type]
    value = french_number(rule["threshold"]) + (f" {unit}" if unit else "")
    return f"{name} {rule['operator']} {value} pendant {rule['window_minutes']} min"


# ---------- Form: read and validate ----------

def read_form(form):
    """Values as typed by the admin (kept to fill the form again after an error)."""
    fields = ["name", "description", "kind", "sensor_type", "zone", "sensor_id", "operator",
              "threshold", "window_minutes", "severity", "cooldown_minutes"]
    values = {field: form.get(field, "").strip() for field in fields}
    values["sensor_id"] = values["sensor_id"].upper()
    values["channels"] = form.getlist("channels")
    values["enabled"] = "enabled" in form
    return values


def whole_number(text, low, high):
    """The number if text is a whole number between low and high, else None."""
    return int(text) if text.isdigit() and low <= int(text) <= high else None


def validate_rule(values, rule_id=None):
    """Returns (rule to store, list of French error messages)."""
    errors = []
    name, kind, sensor_type = values["name"], values["kind"], values["sensor_type"] or None
    zone, sensor_id = values["zone"] or None, values["sensor_id"] or None

    if not name:
        errors.append("Le nom de la règle est obligatoire.")
    elif len(name) > 80:
        errors.append("Le nom ne doit pas dépasser 80 caractères.")
    else:
        same = rules_collection().find_one({"name": name}, collation={"locale": "fr", "strength": 2})
        if same and same["_id"] != rule_id:
            errors.append("Une règle porte déjà ce nom.")
    if len(values["description"]) > 300:
        errors.append("La description ne doit pas dépasser 300 caractères.")
    if kind not in KINDS:
        errors.append("Choisissez le type de règle : seuil ou hors ligne.")
    if sensor_type and sensor_type not in TYPES:
        errors.append("Type de capteur inconnu.")
    if zone and zone not in ZONES:
        errors.append("Zone inconnue.")
    if sensor_id and not SENSOR_ID.match(sensor_id):
        errors.append("Identifiant de capteur invalide (exemple : TEMP-E2-S204).")
    elif sensor_id and zone and sensor_id.split("-")[1] != zone:
        errors.append("Le capteur choisi n'est pas dans la zone choisie.")

    # Operator and threshold only exist for "seuil"
    operator = threshold = None
    if kind == "seuil":
        if not sensor_type:
            errors.append("Le type de capteur est obligatoire pour une règle de seuil.")
        operator = values["operator"]
        if operator not in OPERATORS:
            errors.append("Choisissez l'opérateur > ou <.")
        try:
            threshold = float(values["threshold"].replace(",", "."))
        except ValueError:
            pass
        if threshold is None or not math.isfinite(threshold):
            errors.append("Le seuil est obligatoire et doit être un nombre.")

    window = whole_number(values["window_minutes"], 1, 60)
    if window is None:
        errors.append("La durée doit être un nombre entier entre 1 et 60 minutes.")
    cooldown = whole_number(values["cooldown_minutes"], 1, 1440)
    if cooldown is None:
        errors.append("Le délai entre deux alertes doit être un nombre entier entre 1 et 1440 minutes.")
    if values["severity"] not in SEVERITIES:
        errors.append("Choisissez la gravité : WARNING ou CRITICAL.")
    channels = [c for c in CHANNELS if c in values["channels"]]
    if not channels:
        errors.append("Choisissez au moins un canal (email ou webhook).")

    rule = {"name": name, "description": values["description"], "enabled": values["enabled"], "kind": kind,
            "sensor_type": sensor_type, "zone": zone, "sensor_id": sensor_id, "operator": operator,
            "threshold": threshold, "window_minutes": window, "severity": values["severity"],
            "channels": channels, "cooldown_minutes": cooldown}
    return rule, errors


def find_rule(rule_id):
    rule = rules_collection().find_one({"_id": ObjectId(rule_id)}) if ObjectId.is_valid(rule_id) else None
    if rule is None:
        abort(404)
    return rule


def form_page(values, rule=None, errors=(), status=200):
    return render_template("alert_rule_form.html", values=values, rule=rule, errors=errors, kinds=KINDS,
                           types=TYPE_LABELS, units=UNITS, zones=ZONES, operators=OPERATORS,
                           severities=SEVERITIES, channels=CHANNELS), status


# ---------- Pages ----------

# ---------- Alerts list ----------

def list_context(args):
    """Filters, alerts of the page and counters, used by the page and by its refresh."""
    status = args.get("status", "")          # "" = open alerts (active + acknowledged)
    if status not in ("", "all", *STATUSES):
        status = ""
    severity = args.get("severity", "")
    if severity not in SEVERITIES:
        severity = ""
    page, _ = parse_page(args, ALERTS_PER_PAGE)

    query = {}
    if status != "all":
        query["status"] = status or {"$in": OPEN_STATUSES}
    if severity:
        query["severity"] = severity
    collection = alerts_collection()
    total = collection.count_documents(query)
    pages = max(1, math.ceil(total / ALERTS_PER_PAGE))
    page = min(page, pages)
    found = collection.find(query).sort("triggered_at", -1).skip((page - 1) * ALERTS_PER_PAGE).limit(ALERTS_PER_PAGE)
    filters = {key: value for key, value in (("status", status), ("severity", severity)) if value}
    return {"alerts": list(found), "status": status, "severity": severity, "page": page, "pages": pages,
            "total": total, "filters": filters, "statuses": STATUSES, "pills": STATUS_PILLS,
            "severities": SEVERITIES, "active_count": collection.count_documents({"status": "active"}),
            "back": url_for("alerts.alerts", **filters, page=page)}   # where the action buttons come back


@bp.route("/alerts")
@login_required
def alerts():
    rules = list(rules_collection().find().sort("created_at", 1))
    for rule in rules:
        rule["condition"] = condition_text(rule)
        labels = [CHANNELS[c] for c in rule["channels"]]
        rule["channels_text"] = " + ".join([labels[0]] + [label.lower() for label in labels[1:]])
    return render_template("alerts.html", rules=rules, **list_context(request.args))


@bp.route("/alerts/list")
@login_required
def alerts_list():
    """Only the table, fetched by the page every 15 seconds."""
    return render_template("_alert_list.html", **list_context(request.args))


def change_status(alert_id, new_status, allowed, who_field, time_field):
    """Change the status if it is still in an allowed one, record who and when, add the comment."""
    if not ObjectId.is_valid(alert_id):
        abort(404)
    now = datetime.now(timezone.utc)
    update = {"$set": {"status": new_status, who_field: g.user["username"], time_field: now}}
    comment = request.form.get("comment", "").strip()[:MAX_COMMENT]
    if comment:
        update["$push"] = {"comments": {"user": g.user["username"], "text": comment, "at": now}}
    # The filter on the status avoids two users changing the same alert
    result = alerts_collection().update_one({"_id": ObjectId(alert_id), "status": {"$in": allowed}}, update)
    if result.matched_count == 0 and not alerts_collection().find_one({"_id": ObjectId(alert_id)}):
        abort(404)
    return redirect(safe_next(request.form.get("next", url_for("alerts.alerts"))))


@bp.route("/alerts/<alert_id>/acknowledge", methods=["POST"])
@login_required
def acknowledge_alert(alert_id):
    return change_status(alert_id, "acquittee", ["active"], "acknowledged_by", "acknowledged_at")


@bp.route("/alerts/<alert_id>/resolve", methods=["POST"])
@login_required
def resolve_alert(alert_id):
    return change_status(alert_id, "resolue", OPEN_STATUSES, "resolved_by", "resolved_at")


@bp.app_context_processor
def inject_active_alerts():
    """Number shown next to "Alertes" in the sidebar."""
    count = 0
    if g.get("user"):
        try:
            count = alerts_collection().count_documents({"status": "active"})
        except Exception:
            pass   # MongoDB down: no number, the page still shows
    return {"ACTIVE_ALERTS": count}


@bp.route("/alerts/rules/new", methods=["GET", "POST"])
@role_required("admin")
def new_rule():
    if request.method == "GET":
        return form_page({"kind": "seuil", "operator": ">", "window_minutes": "2", "cooldown_minutes": "15",
                          "severity": "WARNING", "channels": ["email"], "enabled": True})
    values = read_form(request.form)
    rule, errors = validate_rule(values)
    if not errors:
        now = datetime.now(timezone.utc)
        try:
            rules_collection().insert_one({**rule, "created_by": g.user["username"], "created_at": now, "updated_at": now})
            return redirect(url_for("alerts.alerts"))
        except DuplicateKeyError:
            errors = ["Une règle porte déjà ce nom."]
    return form_page(values, errors=errors, status=400)


@bp.route("/alerts/rules/<rule_id>/edit", methods=["GET", "POST"])
@role_required("admin")
def edit_rule(rule_id):
    stored = find_rule(rule_id)
    if request.method == "GET":
        # The form works with text values
        values = {key: "" if value is None else value for key, value in stored.items()}
        if stored["threshold"] is not None:
            values["threshold"] = f"{stored['threshold']:.10g}"
        values["window_minutes"] = str(stored["window_minutes"])
        values["cooldown_minutes"] = str(stored["cooldown_minutes"])
        return form_page(values, rule=stored)
    values = read_form(request.form)
    rule, errors = validate_rule(values, stored["_id"])
    if not errors:
        try:
            rules_collection().update_one({"_id": stored["_id"]},
                                          {"$set": {**rule, "updated_at": datetime.now(timezone.utc)}})
            return redirect(url_for("alerts.alerts"))
        except DuplicateKeyError:
            errors = ["Une règle porte déjà ce nom."]
    return form_page(values, rule=stored, errors=errors, status=400)


@bp.route("/alerts/rules/<rule_id>/toggle", methods=["POST"])
@role_required("admin")
def toggle_rule(rule_id):
    rule = find_rule(rule_id)
    rules_collection().update_one({"_id": rule["_id"]}, {"$set": {"enabled": not rule["enabled"],
                                                                  "updated_at": datetime.now(timezone.utc)}})
    return redirect(url_for("alerts.alerts"))


def flash_results(results, prefix=""):
    """Show the result of each channel (email, webhook) at the top of the page."""
    for item in results:
        failed = item["status"] in ("erreur", "échec")
        flash(f"{prefix}{item['detail']}" + ("" if failed else " ✓"), "error" if failed else "ok")
        print(f"{prefix or 'Notification '}{item['channel']} : {item['status']} — {item['detail']}", flush=True)


@bp.route("/alerts/rules/<rule_id>/test", methods=["POST"])
@role_required("admin")
def test_rule(rule_id):
    """"Tester": send a test on every channel of this rule (same code and settings as the worker)."""
    rule = find_rule(rule_id)
    flash_results(notify_channels(test_alert(rule, g.user["username"]), rule, "alert.test"), "Test : ")
    return redirect(url_for("alerts.alerts"))


@bp.route("/alerts/<alert_id>/renotify", methods=["POST"])
@role_required("admin")
def renotify_alert(alert_id):
    """"Renvoyer les notifications": same channels as the rule, new results are added to the alert."""
    if not ObjectId.is_valid(alert_id):
        abort(404)
    alert = alerts_collection().find_one({"_id": ObjectId(alert_id)})
    if alert is None:
        abort(404)
    rule = rules_collection().find_one({"_id": ObjectId(alert["rule_id"])}) if ObjectId.is_valid(alert["rule_id"]) else None
    if rule is None:
        flash("La règle de cette alerte a été supprimée : impossible de renvoyer les notifications.", "error")
    else:
        results = notify_channels(alert, rule, "alert.triggered")
        alerts_collection().update_one({"_id": alert["_id"]}, {"$push": {"notifications": {"$each": results}}})
        flash_results(results, "Renvoi : ")
    return redirect(safe_next(request.form.get("next", url_for("alerts.alerts"))))


@bp.route("/alerts/rules/<rule_id>/delete", methods=["GET", "POST"])
@role_required("admin")
def delete_rule(rule_id):
    rule = find_rule(rule_id)
    if request.method == "GET":                      # confirmation step
        return render_template("alert_rule_delete.html", rule=rule, condition=condition_text(rule))
    rules_collection().delete_one({"_id": rule["_id"]})
    return redirect(url_for("alerts.alerts"))
