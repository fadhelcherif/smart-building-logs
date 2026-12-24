"""Page /predictions "Prévisions": 24-hour temperature forecast per room (US-22)."""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from .auth import login_required, role_required
from .ml.forecast import ModelMissing, get_predictions
from .ml.train import MlError, train

bp = Blueprint("predictions", __name__)


@bp.route("/predictions")
@login_required
def predictions():
    try:
        data, _ = get_predictions()
    except ModelMissing:
        return render_template("predictions.html", data=None, error=None)
    except Exception:
        return render_template("predictions.html", data=None, error="Elasticsearch est injoignable : les prévisions sont indisponibles.")

    sensors = data["sensors"]
    if not sensors:
        return render_template("predictions.html", data=data, sensors=[], current=None, error=None)
    # Default room: the one with the highest predicted temperature
    chosen = request.args.get("sensor_id", "")
    current = next((s for s in sensors if s["sensor_id"] == chosen), None) or max(sensors, key=lambda s: s["max_predicted"])
    return render_template("predictions.html", data=data, sensors=sensors, current=current, error=None)


@bp.route("/predictions/train", methods=["POST"])
@role_required("admin")
def retrain():
    try:
        meta = train(current_app.es)
        flash(f"Modèle réentraîné : {meta['rows']} lignes, erreur moyenne {meta['metrics']['linear']['mae']:.2f} °C.".replace(".", ",", 1), "ok")
    except MlError as error:
        flash(str(error), "error")
    except Exception as error:
        flash(f"L'entraînement a échoué ({type(error).__name__}). Vérifiez qu'Elasticsearch répond.", "error")
    return redirect(url_for("predictions.predictions"))
