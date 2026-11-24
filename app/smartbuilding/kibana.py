import os
import urllib.request

from flask import Blueprint, render_template, request

from .auth import login_required

bp = Blueprint("kibana", __name__)

# Id read from kibana/dashboard.ndjson (dashboard "Smart Building – Supervision")
DEFAULT_DASHBOARD_ID = "smart-building-supervision"
PERIODS = {"24h": ("24 heures", "now-24h"), "7d": ("7 jours", "now-7d"), "30d": ("30 jours", "now-30d")}


def kibana_up():
    """Quick server-side check (inside the docker network)."""
    try:
        with urllib.request.urlopen("http://kibana:5601/api/status", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


@bp.route("/kibana")
@login_required
def kibana():
    base = os.environ.get("KIBANA_PUBLIC_URL", "http://localhost:5601").rstrip("/")
    dashboard_id = os.environ.get("KIBANA_DASHBOARD_ID", DEFAULT_DASHBOARD_ID)
    period = request.args.get("period", "24h")
    if period not in PERIODS:
        period = "24h"

    g_param = f"(refreshInterval:(pause:!f,value:30000),time:(from:{PERIODS[period][1]},to:now))"
    view = f"{base}/app/dashboards#/view/{dashboard_id}"
    return render_template(
        "kibana.html",
        periods={key: label for key, (label, _) in PERIODS.items()},
        period=period,
        embed_url=f"{view}?embed=true&_g={g_param}",
        full_url=f"{view}?_g={g_param}",
        kibana_ok=kibana_up(),
    )
