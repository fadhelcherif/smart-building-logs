from flask import Blueprint, render_template, request, url_for

from .auth import login_required
from .search import get_choices
from .searchlib import parse_filters, parse_page
from .sensorlib import ALERT_LEVELS, ALERTS_PAGE_SIZE, CHART_MINUTES, PERIODS, list_sensors, sensor_history
from .validation import SENSOR_ID

bp = Blueprint("sensors", __name__)

PERIOD_LABELS = {"24h": "24 heures", "7d": "7 jours", "30d": "30 jours"}


def error_page(title, message, status):
    return render_template("404.html", title=title, message=message, status=status), status


@bp.route("/sensors")
@login_required
def sensors():
    params, errors = parse_filters(request.args)
    zones, types = params.get("zone", []), params.get("type", [])
    try:
        rows, _ = list_sensors(zones, types)
    except Exception:
        rows = []
        errors.append("Elasticsearch est injoignable : la liste des capteurs est indisponible.")
    return render_template("sensors.html", sensors=rows, choices=get_choices(), errors=errors,
                           zone=zones[0] if zones else "", type=types[0] if types else "")


@bp.route("/sensors/<sensor_id>")
@login_required
def sensor(sensor_id):
    period = request.args.get("period", "24h")
    if period not in PERIODS:
        period = "24h"
    page, page_errors = parse_page(request.args, ALERTS_PAGE_SIZE)

    data = None
    if SENSOR_ID.match(sensor_id):
        try:
            data, _ = sensor_history(sensor_id, period, page)
        except Exception:
            return error_page("Service indisponible", "Elasticsearch est injoignable : l'historique du capteur "
                              "est indisponible pour le moment.", 503)
    if data is None:
        return error_page("Capteur introuvable", f"Aucun relevé n'existe pour le capteur « {sensor_id} ».", 404)

    alerts = data["alerts"]
    total_pages = max(1, -(-alerts["total"] // alerts["size"]))

    def page_url(number):
        return url_for("sensors.sensor", sensor_id=sensor_id, period=period, page=number, _anchor="alertes")

    # Same filters as the search page: the CSV export downloads exactly the alerts of this period
    export_url = url_for("search.export", sensor_id=sensor_id, level=ALERT_LEVELS,
                         date_from=data["from"][:19], date_to=data["to"][:19])
    chart = {"labels": [point["time"] for point in data["series"]],
             "values": [point["value"] for point in data["series"]],
             "unit": data["sensor"]["unit"] or "", "thresholds": data["thresholds"],
             "step_minutes": CHART_MINUTES[period]}
    return render_template(
        "sensor.html", data=data, period=period, periods=PERIOD_LABELS, chart=chart, export_url=export_url,
        total_pages=total_pages, page=alerts["page"],
        prev_url=page_url(alerts["page"] - 1) if alerts["page"] > 1 else None,
        next_url=page_url(alerts["page"] + 1) if alerts["page"] < total_pages else None,
        page_error=page_errors[0] if page_errors else None)
