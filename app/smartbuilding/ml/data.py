"""Hourly average temperature of every sensor, read from Elasticsearch with ONE aggregation."""
from datetime import datetime, timezone

HISTORY_DAYS = 14


def load_hourly(es):
    """Returns {sensor_id: {hour (UTC datetime): average temperature}} for the last 14 days."""
    response = es.search(
        index="sensor-logs-*", size=0,
        query={"bool": {"filter": [{"term": {"type": "temperature"}},
                                   {"range": {"@timestamp": {"gte": f"now-{HISTORY_DAYS}d"}}}]}},
        aggs={"sensors": {
            "terms": {"field": "sensor_id", "size": 100},
            "aggs": {"hours": {"date_histogram": {"field": "@timestamp", "fixed_interval": "1h", "min_doc_count": 1},
                               "aggs": {"avg": {"avg": {"field": "value"}}}}},
        }},
    )
    series = {}
    for sensor in response["aggregations"]["sensors"]["buckets"]:
        hours = {}
        for bucket in sensor["hours"]["buckets"]:
            if bucket["avg"]["value"] is not None:
                hours[datetime.fromtimestamp(bucket["key"] / 1000, timezone.utc)] = bucket["avg"]["value"]
        if hours:
            series[sensor["key"]] = hours
    return series
