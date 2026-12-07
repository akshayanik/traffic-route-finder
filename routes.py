import sys
sys.stdout.reconfigure(encoding="utf-8")
import itertools
import math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
import polyline
from dotenv import load_dotenv

# Load the API key from the .env file
load_dotenv()
API_KEY = os.getenv("GOOGLE_MAPS_API_KEY")

URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"

MAX_TRIPS = 50  # safety limit: trips with several stops can have hundreds of combinations


def get_routes(origin, destination, emission_type="GASOLINE",
               avoid_tolls=False, avoid_highways=False, via_point=None, departure_time=None):
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": API_KEY,
        # Only ask Google for the fields we need (shape, tolls and traffic sections included)
        "X-Goog-FieldMask": (
            "routes.description,routes.distanceMeters,routes.duration,"
            "routes.staticDuration,routes.polyline.encodedPolyline,"
            "routes.travelAdvisory.tollInfo,"
            "routes.travelAdvisory.speedReadingIntervals"
        ),
    }
    body = {
        "origin": {"address": origin},
        "destination": {"address": destination},
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE",
        "languageCode": "en-US",
        "extraComputations": ["TOLLS", "TRAFFIC_ON_POLYLINE"],
        "routeModifiers": {
            "vehicleInfo": {"emissionType": emission_type},
            "tollPasses": ["IN_FASTAG"],
            "avoidTolls": avoid_tolls,
            "avoidHighways": avoid_highways,
        },
    }

    if departure_time:
        # A future departure makes Google predict traffic for that time
        body["departureTime"] = departure_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if via_point:
        # Force the route to pass through this point (without stopping there)
        lng, lat = via_point
        body["intermediates"] = [{
            "location": {"latLng": {"latitude": lat, "longitude": lng}},
            "via": True,
        }]
    else:
        body["computeAlternativeRoutes"] = True

    try:
        response = requests.post(URL, json=body, headers=headers, timeout=30)
    except requests.exceptions.RequestException:
        print("Network problem while fetching routes.")
        return []

    if response.status_code != 200:
        print("Something went wrong:")
        print(response.text)
        return []

    return response.json().get("routes", [])


def fetch_many(origin, destination, emission_type, ways, departure_time=None):
    # Sends several route requests at the same time instead of one after another
    # ways = list of (source name, avoid_tolls, avoid_highways, via_point)
    with ThreadPoolExecutor(max_workers=len(ways)) as pool:
        futures = [
            pool.submit(get_routes, origin, destination, emission_type,
                        tolls, highways, via, departure_time)
            for _, tolls, highways, via in ways
        ]
        return [(ways[i][0], future.result()) for i, future in enumerate(futures)]


def detour_points(start, end):
    # Points to the left and right of the straight line from start to end, at the halfway mark
    lng1, lat1 = start
    lng2, lat2 = end
    mid_lng = (lng1 + lng2) / 2
    mid_lat = (lat1 + lat2) / 2

    # Longitude degrees shrink away from the equator, so scale them to match latitude degrees
    scale = math.cos(math.radians(mid_lat))
    dx = (lng2 - lng1) * scale
    dy = lat2 - lat1

    points = []
    for side, side_name in ((1, "left"), (-1, "right")):
        for amount, size in ((0.15, "small"), (0.3, "wide")):
            # (-dy, dx) points sideways from the direction of travel
            offset_x = -dy * amount * side
            offset_y = dx * amount * side
            points.append((
                f"Detour {side_name} ({size})",
                [mid_lng + offset_x / scale, mid_lat + offset_y],
            ))
    return points


def get_all_routes(origin, destination, emission_type="GASOLINE", detours=True, departure_time=None):
    all_routes = []
    seen_shapes = set()

    def keep(route, source):
        # Skip exact duplicates, and near-duplicates (within 1% distance and 1 minute)
        shape = route.get("polyline", {}).get("encodedPolyline", "")
        if shape in seen_shapes:
            return
        meters = route["distanceMeters"]
        seconds = int(route["duration"].rstrip("s"))
        for other in all_routes:
            same_length = abs(other["distanceMeters"] - meters) <= 0.01 * meters
            same_time = abs(int(other["duration"].rstrip("s")) - seconds) <= 60
            if same_length and same_time:
                return
        seen_shapes.add(shape)
        route["_source"] = source
        all_routes.append(route)

    # Round 1: Google's own suggestions, plus toll-free and highway-free versions
    basic_ways = [
        ("Google's suggestion", False, False, None),
        ("Avoids tolls", True, False, None),
        ("Avoids highways", False, True, None),
    ]
    for source, found in fetch_many(origin, destination, emission_type, basic_ways, departure_time):
        for route in found:
            keep(route, source)

    # Round 2: force detours to the left and right of the direct path
    if detours and all_routes:
        encoded = all_routes[0].get("polyline", {}).get("encodedPolyline", "")
        if encoded:
            points = polyline.decode(encoded)  # (lat, lng) pairs
            start = [points[0][1], points[0][0]]
            end = [points[-1][1], points[-1][0]]
            detour_ways = [(name, False, False, point) for name, point in detour_points(start, end)]
            for source, found in fetch_many(origin, destination, emission_type, detour_ways, departure_time):
                for route in found:
                    keep(route, source)

    return all_routes


def to_minutes(duration):
    # Google sends times like "1534s", so remove the "s" and convert to minutes
    return int(duration.rstrip("s")) / 60


def congestion_label(percent):
    if percent < 10:
        return "Clear"
    elif percent < 30:
        return "Moderate"
    else:
        return "Heavy"


def get_toll(route):
    # Returns (toll amount, whether the price is known)
    toll_info = route.get("travelAdvisory", {}).get("tollInfo")
    if toll_info is None:
        return 0.0, True  # no tolls on this route

    prices = toll_info.get("estimatedPrice", [])
    if not prices:
        return 0.0, False  # tolls exist, but Google doesn't know the price

    total = sum(int(p.get("units", 0)) + p.get("nanos", 0) / 1e9 for p in prices)
    return total, True


def distance_km(p1, p2):
    # Distance between two [lng, lat] points on Earth (haversine formula)
    lng1, lat1 = map(math.radians, p1)
    lng2, lat2 = map(math.radians, p2)
    a = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2)
    return 6371 * 2 * math.asin(math.sqrt(a))


def traffic_split(path, intervals, route_km):
    # Works out how many km of the route are smooth (green), slow (orange) or jammed (red)
    no_data = {"NORMAL": route_km, "SLOW": 0.0, "TRAFFIC_JAM": 0.0}
    if not intervals or len(path) < 2:
        return no_data

    segments = [distance_km(path[i], path[i + 1]) for i in range(len(path) - 1)]
    split = {"NORMAL": 0.0, "SLOW": 0.0, "TRAFFIC_JAM": 0.0}

    for interval in intervals:
        start = interval.get("startPolylinePointIndex", 0)
        end = interval.get("endPolylinePointIndex", len(path) - 1)
        speed = interval.get("speed", "NORMAL")
        if speed not in split:
            speed = "NORMAL"
        split[speed] += sum(segments[start:end])

    covered = sum(split.values())
    if covered == 0:
        return no_data

    # Scale so the three parts add up to Google's official route distance
    return {speed: km / covered * route_km for speed, km in split.items()}


def traffic_pieces(path, intervals):
    # Cuts the route into pieces labelled smooth, slow or jammed, for drawing on the map
    if not intervals or len(path) < 2:
        return [{"path": path, "speed": "NORMAL"}]

    pieces = []
    for interval in intervals:
        start = interval.get("startPolylinePointIndex", 0)
        end = interval.get("endPolylinePointIndex", len(path) - 1)
        speed = interval.get("speed", "NORMAL")
        if speed not in ("NORMAL", "SLOW", "TRAFFIC_JAM"):
            speed = "NORMAL"
        piece = path[start:end + 1]
        if len(piece) >= 2:
            pieces.append({"path": piece, "speed": speed})

    return pieces or [{"path": path, "speed": "NORMAL"}]


def analyze_routes(routes):
    results = []
    for route in routes:
        with_traffic = to_minutes(route["duration"])
        without_traffic = to_minutes(route["staticDuration"])
        delay = max(with_traffic - without_traffic, 0)
        congestion = delay / without_traffic * 100 if without_traffic > 0 else 0
        route_km = route["distanceMeters"] / 1000

        # Decode the route shape into [longitude, latitude] points for the map
        encoded = route.get("polyline", {}).get("encodedPolyline", "")
        path = [[lng, lat] for lat, lng in polyline.decode(encoded)] if encoded else []

        intervals = route.get("travelAdvisory", {}).get("speedReadingIntervals", [])
        split = traffic_split(path, intervals, route_km)
        toll, toll_known = get_toll(route)

        results.append({
            "name": route.get("description", "unnamed road"),
            "source": route.get("_source", "Google's suggestion"),
            "km": route_km,
            "with_traffic": with_traffic,
            "delay": delay,
            "congestion": congestion,
            "label": congestion_label(congestion),
            "path": path,
            "segments": traffic_pieces(path, intervals),
            "toll": toll,
            "toll_known": toll_known,
            "smooth_km": split["NORMAL"],
            "slow_km": split["SLOW"],
            "jam_km": split["TRAFFIC_JAM"],
        })
    return results


def pick_variety(items, limit):
    # Keep the best item for each measure first, then fill up with the fastest ones
    measures = [
        lambda x: x["with_traffic"],
        lambda x: x["km"],
        lambda x: x["toll"],
        lambda x: x["delay"],
    ]
    chosen = []
    for measure in measures:
        best = min(items, key=measure)
        if all(best is not c for c in chosen):
            chosen.append(best)

    for item in sorted(items, key=lambda x: x["with_traffic"]):
        if len(chosen) >= limit:
            break
        if all(item is not c for c in chosen):
            chosen.append(item)

    return chosen[:limit]


def combine_legs(legs):
    # Joins one option from each leg into a single complete trip
    def total(key):
        return sum(leg[key] for leg in legs)

    with_traffic = total("with_traffic")
    delay = total("delay")
    without_traffic = with_traffic - delay
    congestion = delay / without_traffic * 100 if without_traffic > 0 else 0
    sources = {leg["source"] for leg in legs}

    return {
        "name": " → ".join(leg["name"] for leg in legs),
        "source": sources.pop() if len(sources) == 1 else "Mixed",
        "km": total("km"),
        "with_traffic": with_traffic,
        "delay": delay,
        "congestion": congestion,
        "label": congestion_label(congestion),
        "path": [p for leg in legs for p in leg["path"]],
        "segments": [s for leg in legs for s in leg["segments"]],
        "toll": total("toll"),
        "toll_known": all(leg["toll_known"] for leg in legs),
        "smooth_km": total("smooth_km"),
        "slow_km": total("slow_km"),
        "jam_km": total("jam_km"),
        "legs": legs,
    }


def plan_trip(places, emission_type="GASOLINE", detours=True, departure_time=None):
    # places = [start, stop 1, stop 2, ..., destination]
    # departure_time = None means "leave now"
    # Returns (trips, total number of combinations that existed)
    leg_options = []
    leg_departure = departure_time

    for start, end in zip(places, places[1:]):
        options = analyze_routes(get_all_routes(start, end, emission_type, detours, leg_departure))
        if not options:
            return [], 0  # if one leg can't be found, the whole trip can't be planned
        for option in options:
            option["from"] = start
            option["to"] = end
        leg_options.append(options)

        # The next leg starts roughly when this one ends (using its quickest option)
        leg_start = leg_departure or datetime.now(timezone.utc)
        leg_departure = leg_start + timedelta(minutes=min(o["with_traffic"] for o in options))

    # Every combination of one option per leg is a possible trip
    trips = [combine_legs(list(combo)) for combo in itertools.product(*leg_options)]
    total = len(trips)

    if total > MAX_TRIPS:
        trips = pick_variety(trips, MAX_TRIPS)
    return trips, total


def apply_cost(item, smooth_mileage, slow_mileage, fuel_price):
    # Smooth km use the smooth mileage; slow and jammed km use the slow mileage
    item["fuel_smooth"] = item["smooth_km"] / smooth_mileage * fuel_price
    item["fuel_slow"] = (item["slow_km"] + item["jam_km"]) / slow_mileage * fuel_price
    item["fuel_cost"] = item["fuel_smooth"] + item["fuel_slow"]
    item["total_cost"] = item["fuel_cost"] + item["toll"]


def add_costs(trips, smooth_mileage, slow_mileage, fuel_price):
    for trip in trips:
        apply_cost(trip, smooth_mileage, slow_mileage, fuel_price)
        for leg in trip["legs"]:
            apply_cost(leg, smooth_mileage, slow_mileage, fuel_price)
    return trips


def format_time(minutes):
    # Turns 883 into "14 h 43 min"
    total = round(minutes)
    hours, mins = divmod(total, 60)
    if hours == 0:
        return f"{mins} min"
    return f"{hours} h {mins} min"


def rank_routes(results):
    # Least time stuck in traffic first; if tied, the faster route wins
    return sorted(results, key=lambda r: (round(r["delay"]), r["with_traffic"]))


def find_badges(results):
    # Work out which trip wins each category, and label the trips
    picks = {
        "⚡ Fastest": min(results, key=lambda r: r["with_traffic"]),
        "💰 Cheapest": min(results, key=lambda r: r["total_cost"]),
        "📏 Shortest": min(results, key=lambda r: r["km"]),
        "🍃 Calmest": rank_routes(results)[0],
    }
    for r in results:
        r["badges"] = [badge for badge, winner in picks.items() if winner is r]
    return picks


def suggest_places(text):
    # Called while the user types; returns a list of matching place names
    if not text or len(text) < 3:
        return []

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": API_KEY,
    }
    body = {
        "input": text,
        "includedRegionCodes": ["in"],  # only suggest places in India
        "languageCode": "en",
    }
    try:
        response = requests.post(AUTOCOMPLETE_URL, json=body, headers=headers, timeout=10)
    except requests.exceptions.RequestException:
        return []

    if response.status_code != 200:
        print("Autocomplete error:", response.text)
        return []

    suggestions = response.json().get("suggestions", [])
    return [
        s["placePrediction"]["text"]["text"]
        for s in suggestions
        if "placePrediction" in s
    ]


if __name__ == "__main__":
    trips, total = plan_trip(["Andheri, Mumbai", "Gateway of India, Mumbai"])

    if not trips:
        print("No routes found.")
    else:
        add_costs(trips, smooth_mileage=18, slow_mileage=10, fuel_price=100)
        print(f"{total} possible trips, showing {len(trips)}")
        for t in rank_routes(trips):
            print(f"[{t['source']}] via {t['name']}: {format_time(t['with_traffic'])}, "
                  f"{t['km']:.1f} km, ₹{t['total_cost']:.0f}")