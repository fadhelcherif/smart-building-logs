"""OpenAPI 3.0 specification of the REST API, written by hand (served as JSON)."""


def query_param(name, description, example=None, schema=None):
    param = {"name": name, "in": "query", "required": False, "description": description,
             "schema": schema or {"type": "string"}}
    if example is not None:
        param["example"] = example
    return param


def multi_param(name, description, values):
    return query_param(name, description + " (peut être répété).",
                       schema={"type": "array", "items": {"type": "string", "enum": values}})


DATE_FROM = query_param("date_from", "Date de début (ISO 8601, UTC).", "2026-10-01T00:00:00Z")
DATE_TO = query_param("date_to", "Date de fin (ISO 8601, UTC).", "2026-10-31T23:59:59Z")
ZONES = ["SS", "E0", "E1", "E2", "E3"]


def error_response(description, message):
    return {"description": description,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"},
                                             "example": {"error": message}}}}


COMMON_ERRORS = {
    "429": error_response("Trop de requêtes (60 par minute et par IP).",
                          "Trop de requêtes : 60 par minute maximum."),
    "503": error_response("Elasticsearch, MongoDB indisponible.", "Elasticsearch est injoignable."),
}

LOG_EXAMPLE = {
    "@timestamp": "2026-10-28T14:30:00.000Z", "sensor_id": "E2-R204-TEMP-01", "zone": "E2",
    "room": "R204", "floor": 2, "type": "temperature", "value": 41.2, "unit": "C",
    "level": "CRITICAL", "message": "Seuil critique dépassé", "source_file": "20261028-143000_logs.csv",
}

SPEC = {
    "openapi": "3.0.3",
    "info": {
        "title": "API Smart Building",
        "version": "1.0.0",
        "description": "API en lecture seule pour consulter les logs des capteurs, "
                       "les fichiers importés et les statistiques. Limite : 60 requêtes par minute par IP "
                       "(en-têtes X-RateLimit-Limit et X-RateLimit-Remaining).",
    },
    "servers": [{"url": "/api/v1"}],
    "paths": {
        "/logs": {"get": {
            "summary": "Rechercher dans les logs",
            "description": "Mêmes filtres que la page de recherche. Résultats triés du plus récent au plus ancien.",
            "parameters": [
                query_param("q", "Texte libre. Chaque mot doit être trouvé quelque part : dans le message, ou dans le capteur, "
                                 "la zone, la salle, le type, le niveau, l'unité ou le nom du fichier "
                                 "(majuscules ignorées ; une partie du capteur, de la salle ou du fichier suffit). "
                                 "Exemples : `E2 CRITICAL`, `S204`, `capteurs_2026-11`, `seuil`.", "E2 CRITICAL"),
                multi_param("zone", "Zone", ZONES),
                multi_param("level", "Niveau", ["INFO", "WARNING", "CRITICAL", "ERROR"]),
                multi_param("type", "Type de capteur", ["temperature", "humidity", "co2", "light",
                                                        "presence", "electricity", "water", "heating"]),
                query_param("sensor_id", "Identifiant exact du capteur.", "E2-R204-TEMP-01"),
                DATE_FROM, DATE_TO,
                query_param("page", "Numéro de page (défaut 1).", 1, {"type": "integer", "minimum": 1, "default": 1}),
                query_param("size", "Résultats par page (défaut 50, maximum 100).", 50,
                            {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}),
            ],
            "responses": {
                "200": {"description": "Liste des logs.", "content": {"application/json": {"example": {
                    "total": 192, "page": 1, "size": 1, "from_cache": False, "results": [LOG_EXAMPLE]}}}},
                "400": error_response("Paramètre invalide.", "La date de début est invalide."),
                **COMMON_ERRORS,
            },
        }},
        "/logs/{id}": {"get": {
            "summary": "Détail d'un log",
            "description": "Retourne un log à partir de son identifiant `event_id` (présent dans les résultats de la recherche).",
            "parameters": [{"name": "id", "in": "path", "required": True, "description": "Identifiant du log (event_id, 40 caractères hexadécimaux).",
                            "schema": {"type": "string"}, "example": "c3fa538dd2746b6acab15b4e327c4ed17ffc3c01"}],
            "responses": {
                "200": {"description": "Le log.", "content": {"application/json": {"example": {
                    **LOG_EXAMPLE, "event_id": "c3fa538dd2746b6acab15b4e327c4ed17ffc3c01"}}}},
                "404": error_response("Log introuvable.", "Log introuvable."),
                **COMMON_ERRORS,
            },
        }},
        "/sensors": {"get": {
            "summary": "Liste des capteurs",
            "description": "Tous les capteurs, triés par nombre d'alertes (WARNING, CRITICAL, ERROR) sur les 24 h "
                           "précédant leur dernier relevé. Statut `offline` : aucun relevé depuis 5 minutes ou plus "
                           "(règle RM-04). Résultat mis en cache 60 s.",
            "parameters": [multi_param("zone", "Zone", ZONES),
                           multi_param("type", "Type de capteur", ["temperature", "humidity", "co2", "light",
                                                                   "presence", "electricity", "water", "heating"])],
            "responses": {
                "200": {"description": "Liste des capteurs.", "content": {"application/json": {"example": {
                    "from_cache": False, "total": 1, "results": [{
                        "sensor_id": "TEMP-E2-S204", "type": "temperature", "zone": "E2", "room": "S204", "floor": 2,
                        "unit": "°C", "last_time": "2026-11-24T16:33:00.000Z", "last_value": 26.1,
                        "alerts_24h": 12, "status": "offline"}]}}}},
                "400": error_response("Paramètre invalide.", "Valeur inconnue pour zone : Z9."),
                **COMMON_ERRORS,
            },
        }},
        "/sensors/{sensor_id}/history": {"get": {
            "summary": "Historique d'un capteur",
            "description": "Pour la maintenance préventive : compteurs par niveau, valeurs dans le temps, seuils, "
                           "périodes hors ligne (24h et 7d seulement : `null` sur 30d) et alertes paginées. "
                           "La période se termine au dernier relevé du capteur. Résultat mis en cache 60 s.",
            "parameters": [
                {"name": "sensor_id", "in": "path", "required": True, "description": "Identifiant du capteur.",
                 "schema": {"type": "string"}, "example": "PRES-SS-T01"},
                query_param("period", "Période : 24h (défaut), 7d ou 30d.", "24h", {
                    "type": "string", "enum": ["24h", "7d", "30d"], "default": "24h"}),
                query_param("page", "Page des alertes (50 par page, défaut 1).", 1,
                            {"type": "integer", "minimum": 1, "default": 1}),
            ],
            "responses": {
                "200": {"description": "Historique du capteur.", "content": {"application/json": {"example": {
                    "from_cache": False, "period": "24h", "from": "2026-11-24T01:59:00Z", "to": "2026-11-25T01:59:00Z",
                    "sensor": {"sensor_id": "PRES-SS-T01", "type": "presence", "zone": "SS", "room": "T01",
                               "floor": -1, "unit": "bool"},
                    "last_reading": {"time": "2026-11-25T01:59:00.000Z", "value": 0.0},
                    "counts": {"WARNING": 0, "CRITICAL": 0, "ERROR": 0},
                    "thresholds": None,
                    "series": [{"time": "2026-11-24T13:10:00.000Z", "value": 1.0}],
                    "offline_periods": [{"start": "2026-11-24T13:13:00Z", "end": "2026-11-24T13:40:00Z", "minutes": 27}],
                    "alerts": {"total": 0, "page": 1, "size": 50, "results": []}}}}},
                "400": error_response("Paramètre invalide.", "Période invalide : choisissez 24h, 7d ou 30d."),
                "404": error_response("Capteur inconnu.", "Capteur introuvable."),
                **COMMON_ERRORS,
            },
        }},
        "/files": {"get": {
            "summary": "Lister les fichiers importés",
            "description": "Documents de la collection MongoDB `uploads`, du plus récent au plus ancien.",
            "parameters": [query_param("status", "Filtrer par statut.", "termine", {
                "type": "string", "enum": ["en_attente", "rejete", "annule", "en_cours", "termine"]})],
            "responses": {
                "200": {"description": "Liste des fichiers.", "content": {"application/json": {"example": {
                    "total": 1, "results": [{
                        "id": "66f1c0a2b3d4e5f601234567", "original_name": "logs.csv",
                        "stored_name": "20261028-143000_logs.csv", "format": "csv", "size": 20480,
                        "uploaded_at": "2026-10-28T14:30:00Z", "total_lines": 100, "invalid_lines": 2,
                        "status": "termine", "reason": None}]}}}},
                "400": error_response("Statut inconnu.", "Statut invalide."),
                **COMMON_ERRORS,
            },
        }},
        "/predictions": {"get": {
            "summary": "Prévision de température sur 24 heures",
            "description": "Pour chaque capteur de température : prévision des 24 prochaines heures (valeur prévue et intervalle de "
                           "confiance à 95 %), alertes préventives (heures prévues au-dessus des seuils) et métadonnées du modèle "
                           "(régression linéaire, erreurs MAE et RMSE). Résultat mis en cache 10 minutes.",
            "parameters": [query_param("sensor_id", "Un seul capteur (tous par défaut).", "TEMP-E2-S204")],
            "responses": {
                "200": {"description": "Prévisions.", "content": {"application/json": {"example": {
                    "from_cache": False, "generated_at": "2026-12-24T15:20:00Z",
                    "model": {"chosen": "Régression linéaire", "trained_at": "2026-12-24T15:00:00Z",
                              "period_from": "2026-12-17T00:00:00Z", "period_to": "2026-12-24T15:00:00Z", "rows": 1300,
                              "metrics": {"linear": {"mae": 0.31, "rmse": 0.4}, "boosting": {"mae": 0.45, "rmse": 0.6}}},
                    "sensors": [{"sensor_id": "TEMP-E2-S204", "zone": "E2", "room": "S204",
                                 "thresholds": {"warning": 26, "critical": 30}, "max_predicted": 31.2,
                                 "forecast": [{"time": "2026-12-24T16:00:00Z", "predicted": 31.2, "low": 30.5, "high": 31.9}],
                                 "warnings": []}],
                    "warnings": [{"sensor_id": "TEMP-E2-S204", "room": "S204", "zone": "E2", "severity": "CRITICAL",
                                  "from": "2026-12-25T14:00:00Z", "to": "2026-12-25T16:00:00Z", "max_predicted": 31.2,
                                  "message": "Salle S204 : risque de surchauffe demain entre 14 h et 16 h (max prévu 31,2 °C)"}]}}}},
                "400": error_response("Capteur invalide.", "Identifiant de capteur invalide."),
                "404": error_response("Capteur sans données.", "Capteur introuvable ou sans données de température."),
                "503": error_response("Pas de modèle entraîné.", "Aucun modèle de prévision : entraînez-le depuis la page Prévisions."),
                **COMMON_ERRORS,
            },
        }},
        "/alerts": {"get": {
            "summary": "Lister les alertes",
            "description": "Alertes créées par le worker (collection MongoDB `alerts`), de la plus récente à la plus ancienne. "
                           "Lecture seule : l'acquittement et la résolution se font sur la page /alerts.",
            "parameters": [
                query_param("status", "Filtrer par statut.", "active", {"type": "string", "enum": ["active", "acquittee", "resolue"]}),
                query_param("severity", "Filtrer par gravité.", "CRITICAL", {"type": "string", "enum": ["WARNING", "CRITICAL"]}),
                query_param("sensor_id", "Filtrer par capteur.", "TEMP-E2-S204"),
                query_param("page", "Numéro de page.", 1, {"type": "integer", "minimum": 1, "default": 1}),
                query_param("size", "Alertes par page (1 à 100).", 50, {"type": "integer", "minimum": 1, "maximum": 100, "default": 50}),
            ],
            "responses": {
                "200": {"description": "Liste des alertes.", "content": {"application/json": {"example": {
                    "total": 1, "page": 1, "size": 50, "results": [{
                        "id": "66f1c0a2b3d4e5f601234567", "rule_id": "66f1c0a2b3d4e5f601234560", "rule_name": "Surchauffe",
                        "sensor_id": "TEMP-E2-S204", "zone": "E2", "room": "S204", "sensor_type": "temperature",
                        "severity": "CRITICAL", "value": 31.6, "unit": "°C",
                        "message": "Température > 30 °C depuis 2 min (min 31,6 °C)", "status": "acquittee",
                        "triggered_at": "2026-12-14T10:00:00Z", "acknowledged_by": "admin",
                        "acknowledged_at": "2026-12-14T10:02:00Z", "resolved_by": None, "resolved_at": None,
                        "comments": [{"user": "admin", "text": "Technicien prévenu", "at": "2026-12-14T10:02:00Z"}],
                        "notifications": []}]}}}},
                "400": error_response("Paramètre invalide.", "Le paramètre status doit valoir : active, acquittee, resolue."),
                **COMMON_ERRORS,
            },
        }},
        "/alert-rules": {"get": {
            "summary": "Lister les règles d'alerte",
            "description": "Documents de la collection MongoDB `alert_rules`, du plus ancien au plus récent. "
                           "Une règle « seuil » est vraie quand la condition est vraie pour tous les relevés de la fenêtre ; "
                           "une règle « hors_ligne » quand un capteur n'a rien envoyé pendant window_minutes.",
            "parameters": [query_param("enabled", "Filtrer les règles actives ou inactives.", "true", {
                "type": "string", "enum": ["true", "false"]})],
            "responses": {
                "200": {"description": "Liste des règles.", "content": {"application/json": {"example": {
                    "total": 1, "results": [{
                        "id": "66f1c0a2b3d4e5f601234567", "name": "Surchauffe", "description": "Température trop élevée.",
                        "enabled": True, "kind": "seuil", "sensor_type": "temperature", "zone": None, "sensor_id": None,
                        "operator": ">", "threshold": 30.0, "window_minutes": 2, "severity": "CRITICAL",
                        "channels": ["email", "webhook"], "cooldown_minutes": 15, "created_by": "système",
                        "created_at": "2026-12-13T10:00:00Z", "updated_at": "2026-12-13T10:00:00Z"}]}}}},
                "400": error_response("Paramètre invalide.", "Le paramètre enabled doit valoir true ou false."),
                **COMMON_ERRORS,
            },
        }},
        "/stats": {"get": {
            "summary": "Statistiques sur les logs",
            "description": "Agrégations Elasticsearch : par niveau, par zone et type, "
                           "capteurs les plus en alerte, volume par heure. Résultat mis en cache 60 s.",
            "parameters": [DATE_FROM, DATE_TO, multi_param("zone", "Zone", ZONES)],
            "responses": {
                "200": {"description": "Statistiques.", "content": {"application/json": {"example": {
                    "total": 172713, "from_cache": False,
                    "by_level": [{"level": "INFO", "count": 150000}],
                    "by_zone_and_type": [{"zone": "E2", "types": [
                        {"type": "temperature", "count": 5000, "min": 15.1, "max": 41.2, "avg": 21.37}]}],
                    "top_alert_sensors": [{"sensor_id": "E2-R204-TEMP-01", "count": 42}],
                    "per_hour": [{"hour": "2026-10-28T14:00:00.000Z", "count": 120}]}}}},
                "400": error_response("Paramètre invalide.", "La date de fin est invalide."),
                **COMMON_ERRORS,
            },
        }},
        "/imports": {"get": {
            "summary": "Métadonnées des fichiers importés (MongoDB)",
            "description": "Indicateurs, import par jour, répartition par statut et par format, et les 20 derniers fichiers, "
                           "calculés depuis la collection MongoDB uploads. Par défaut : seulement les imports terminés.",
            "parameters": [
                query_param("status", "Statut : termine (défaut), all, en_attente, rejete, annule ou en_cours.", "termine", {"type": "string"}),
                query_param("format", "Format du fichier, par exemple csv.", "csv", {"type": "string"}),
                query_param("date_from", "Date d'import minimale (AAAA-MM-JJ).", "2026-11-01", {"type": "string", "format": "date"}),
                query_param("date_to", "Date d'import maximale (AAAA-MM-JJ), incluse.", "2026-11-30", {"type": "string", "format": "date"}),
            ],
            "responses": {
                "200": {"description": "Métadonnées filtrées.", "content": {"application/json": {"example": {
                    "filters": {"status": "termine", "format": "", "date_from": "", "date_to": ""},
                    "kpis": {"files": 12, "lines": 580572, "invalid_lines": 3, "size": 43400000,
                             "last_import": "2026-11-25T10:00:00Z"},
                    "per_day": [{"date": "2026-11-25", "files": 2, "lines": 120000, "invalid": 0}],
                    "by_status": [{"status": "termine", "count": 12}],
                    "by_format": [{"format": "csv", "count": 12}],
                    "results": [{"name": "capteurs_2026-11-25.csv", "stored_name": "20261125-100000_capteurs_2026-11-25.csv",
                                 "format": "csv", "size": 4229662, "uploaded_at": "2026-11-25T10:00:00Z",
                                 "status": "termine", "total_lines": 57571, "invalid_lines": 0, "reason": None}]}}}},
                "400": error_response("Paramètre invalide.", "Statut invalide : all, en_attente, rejete, annule, en_cours, termine."),
                **COMMON_ERRORS,
            },
        }},
        "/dashboard": {"get": {
            "summary": "Données de la page d'accueil",
            "description": "Indicateurs (KPI), relevés par niveau dans le temps, température moyenne par zone, "
                           "alertes par zone, capteurs les plus en alerte et dernières alertes. "
                           "Les KPI portent sur la période, sauf le total des relevés et les métadonnées des fichiers importés (MongoDB : fichiers, lignes, taille, dernier import). "
                           "Résultat mis en cache 5 s.",
            "parameters": [query_param("period", "Période : 24h (défaut), 7d ou 30d.", "24h", {
                "type": "string", "enum": ["24h", "7d", "30d"], "default": "24h"})],
            "responses": {
                "200": {"description": "Données du tableau de bord.", "content": {"application/json": {"example": {
                    "from_cache": False, "period": "24h",
                    "kpis": {"total_readings": 172713, "period_readings": 5760, "critical_alerts": 12,
                             "error_readings": 3, "avg_temperature": 21.4, "imported_files": 4,
                             "imported_lines": 172500, "invalid_lines": 213, "imported_size": 20860249,
                             "last_import": "2026-11-24T21:11:59Z"},
                    "per_time": [{"time": "2026-10-28T14:00:00.000Z", "INFO": 230, "WARNING": 8,
                                  "CRITICAL": 2, "ERROR": 0}],
                    "temp_by_zone_time": [{"time": "2026-10-28T14:00:00.000Z", "zones": {"E0": 20.8, "E2": 22.1}}],
                    "alerts_by_zone": [{"zone": "E2", "WARNING": 8, "CRITICAL": 2, "ERROR": 0}],
                    "top_alert_sensors": [{"sensor_id": "E2-R204-TEMP-01", "count": 10}],
                    "latest_alerts": [{"time": "2026-10-28T14:30:00.000Z", "sensor_id": "E2-R204-TEMP-01",
                                       "zone": "E2", "room": "R204", "type": "temperature", "value": 41.2,
                                       "unit": "C", "level": "CRITICAL", "message": "Seuil critique dépassé"}]}}}},
                "400": error_response("Période invalide.", "Période invalide : choisissez 24h, 7d ou 30d."),
                **COMMON_ERRORS,
            },
        }},
    },
    "components": {"schemas": {"Error": {"type": "object", "properties": {"error": {"type": "string"}}}}},
}
