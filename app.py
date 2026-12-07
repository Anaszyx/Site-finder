"""Closest study site finder (online version). Needs APP_PASSWORD and ORS_API_KEY."""
import csv
import hmac
import json
import math
import os
import re
import urllib.request
from pathlib import Path

import pgeocode
from flask import Flask, Response, render_template_string, request

SITES = Path(__file__).with_name("sites.csv")
MATRIX_URL = "https://api.heigit.org/openrouteservice/v2/matrix/driving-car"
app = Flask(__name__)
_geo = None


def text(value):
    return "" if value is None else str(value).strip()


def load_sites():
    with open(SITES, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def locate(zip_code):
    """(lat, lon) of a US ZIP, or None. Downloads the ZIP database on first use."""
    global _geo
    if _geo is None:
        _geo = pgeocode.Nominatim("us")
    r = _geo.query_postal_code(zip_code)
    lat, lon = float(r.latitude), float(r.longitude)
    return None if math.isnan(lat) or math.isnan(lon) else (lat, lon)


def miles(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def driving(origin, points):
    """[(miles, minutes)] from origin to each point, using one matrix request."""
    body = {
        "locations": [[lon, lat] for lat, lon in [origin, *points]],
        "sources": [0],
        "destinations": list(range(1, len(points) + 1)),
        "metrics": ["distance", "duration"],
        "units": "mi",
    }
    req = urllib.request.Request(
        MATRIX_URL, data=json.dumps(body).encode(),
        headers={"Authorization": os.environ["ORS_API_KEY"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as response:
        data = json.load(response)
    return [(d, None if t is None else t / 60)
            for d, t in zip(data["distances"][0], data["durations"][0])]


def closest_per_study(sites, origin):
    """Closest site by road for every study. Returns (results, skipped, warning)."""
    groups, skipped = {}, []
    for s in sites:
        point = locate(s["zip"])
        if point:
            groups.setdefault(s["study"], []).append(
                {**s, "point": point, "straight": miles(origin, point)})
        else:
            skipped.append(f'{s["name"]} ({s["zip"]})')
    # Only road-check the 10 nearest per study, to stay within the free API limits.
    candidates = [s for g in groups.values()
                  for s in sorted(g, key=lambda s: s["straight"])[:10]]
    warning = ""
    try:
        for s, (dist, mins) in zip(candidates, driving(origin, [s["point"] for s in candidates])):
            s["drive"], s["minutes"] = dist, mins
    except Exception as e:
        app.logger.warning("Driving distance failed: %s", e)
        warning = "Driving distance is unavailable right now. Showing straight-line distance."
    results = []
    for study in sorted(groups):
        mine = [s for s in candidates if s["study"] == study]
        if warning:
            results.append(min(mine, key=lambda s: s["straight"]))
        else:
            reachable = [s for s in mine if s.get("drive") is not None]
            if reachable:
                results.append(min(reachable, key=lambda s: s["drive"]))
    results.sort(key=lambda s: s.get("drive", s["straight"]))
    return results, skipped, warning


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Site Finder</title>
<style>
 body{font-family:system-ui,sans-serif;background:#f3f5f8;color:#17202e;margin:0;padding:32px 16px}
 main{max-width:620px;margin:auto}
 form,.card{background:#fff;border:1px solid #dde2ea;border-radius:10px;padding:18px;margin-bottom:14px}
 label{display:block;font-weight:600;margin-bottom:12px}
 input,select,button{display:block;box-sizing:border-box;width:100%;font-size:16px;padding:10px;margin-top:5px;border-radius:7px;border:1px solid #b9c1ce}
 button{background:#1554c0;color:#fff;border:0;cursor:pointer}
 .card.best{border:2px solid #1554c0}
 h2{font-size:18px;margin:0 0 6px} p{margin:4px 0} .muted{color:#5b6677;font-size:14px} .error{color:#b3261e}
</style></head><body><main>
<h1>Find the closest site</h1>
<form method="get">
 <label>ZIP code
  <input name="zip" value="{{ zip }}" inputmode="numeric" pattern="[0-9]{5}" maxlength="5" required placeholder="e.g. 75225"></label>
 <button>Search</button>
</form>
{% if error %}<p class="error">{{ error }}</p>{% endif %}
{% for r in results %}
 <div class="card {{ 'best' if loop.first }}">
  <p class="muted">{{ r.study }}</p>
  <h2>{{ r.name }}</h2>
  <p>{{ r.address }}</p>
  <p>{{ r.city }}, {{ r.state }} {{ r.zip }}</p>
  <p><strong>Phone:</strong> {{ r.phone }}</p>
  {% if r.drive is defined and r.drive is not none %}
  <p><strong>Driving:</strong> about {{ '%.0f'|format(r.drive) }} miles{% if r.minutes %}, {{ '%.0f'|format(r.minutes) }} min{% endif %}</p>
  {% else %}<p><strong>Straight line:</strong> {{ '%.0f'|format(r.straight) }} miles</p>{% endif %}
 </div>
{% endfor %}
{% if skipped %}<p class="muted">Not compared (ZIP not found): {{ skipped|join(', ') }}</p>{% endif %}
</main></body></html>"""


@app.before_request
def require_password():
    password = os.environ.get("APP_PASSWORD")
    if not password:
        return Response("APP_PASSWORD is not set.", 503)
    auth = request.authorization
    if not auth or not hmac.compare_digest((auth.password or "").encode(), password.encode()):
        return Response("Password required", 401, {"WWW-Authenticate": 'Basic realm="Site Finder"'})


@app.route("/")
def home():
    zip_code = request.args.get("zip", "").strip()
    results, skipped, error = [], [], ""
    if zip_code:
        if not re.fullmatch(r"[0-9]{5}", zip_code):
            error = "Enter a 5-digit ZIP code."
        else:
            try:
                origin = locate(zip_code)
                if origin is None:
                    error = f"ZIP code {zip_code} was not found."
                else:
                    results, skipped, error = closest_per_study(load_sites(), origin)
            except Exception:
                app.logger.exception("Search failed")
                error = "Something went wrong. Try again."
    return render_template_string(PAGE, zip=zip_code, results=results,
                                  skipped=skipped, error=error)


if __name__ == "__main__":
    app.run()
