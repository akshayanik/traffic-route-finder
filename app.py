import math
from datetime import datetime, timedelta, timezone

import altair as alt
import pandas as pd
import pydeck as pdk
import streamlit as st
from streamlit_searchbox import st_searchbox
from routes import (
    plan_trip, add_costs, find_badges, format_time, suggest_places,
)

IST = timezone(timedelta(hours=5, minutes=30))  # Indian time

# One colour per trip, in earthy tones: terracotta, mocha, mustard, olive, dusty teal, rose clay
ROUTE_COLORS = [
    [196, 98, 64], [111, 78, 55], [212, 160, 23],
    [107, 124, 52], [72, 120, 120], [176, 104, 104],
]
# Google Maps-style traffic colours
SPEED_COLORS = {"NORMAL": [52, 168, 83], "SLOW": [251, 140, 0], "TRAFFIC_JAM": [229, 57, 53]}
SPEED_NAMES = {"NORMAL": "Smooth traffic", "SLOW": "Slow traffic", "TRAFFIC_JAM": "Jammed traffic"}
MARKER_COLOR = [62, 39, 35]

LABEL_EMOJI = {"Clear": "🟢", "Moderate": "🟡", "Heavy": "🔴"}
DEFAULT_PRICES = {"Petrol": 100.0, "Diesel": 90.0}
EMISSION_TYPES = {"Petrol": "GASOLINE", "Diesel": "DIESEL"}

PAGE_SIZE = 5  # how many extra route cards to show at a time

# What the user can prioritise, and which badge each one matches
PRIORITIES = {
    "⚖️ Balanced": None,
    "⚡ Fastest": "⚡ Fastest",
    "💰 Cheapest": "💰 Cheapest",
    "📏 Shortest": "📏 Shortest",
    "🍃 Calmest": "🍃 Calmest",
}
PRIORITY_REASONS = {
    "⚖️ Balanced": "The best all-round mix of time, cost, distance and traffic.",
    "⚡ Fastest": "Gets you there quickest with the expected traffic.",
    "💰 Cheapest": "Lowest total of fuel and tolls.",
    "📏 Shortest": "Fewest kilometres.",
    "🍃 Calmest": "Least time stuck in traffic.",
}

st.set_page_config(page_title="OTTER · Route Planner", page_icon="🦦")

st.title("🦦 OTTER")
st.caption("Optimal Traffic, Time & Expense Router")
st.write("Compare routes by time, cost, distance and traffic, and choose what matters most to you.")

with st.expander("How OTTER works"):
    st.markdown(
        "- Finds every route option, including toll-free and highway-free ones Google usually hides.\n"
        "- Forces roundabout detours to the left and right of the direct path, so you see longer alternatives too.\n"
        "- With stops, plans each leg separately and combines them, so you see every possible trip.\n"
        "- Uses live traffic now, or predicted traffic if you're leaving later.\n"
        "- Estimates fuel cost with separate mileage for smooth and slow traffic, plus FASTag tolls.\n"
        "- You pick what matters most, and OTTER recommends the one route that fits it best."
    )


def short(place):
    # "Broadcom, Financial District, Hyderabad" -> "Broadcom"
    return place.split(",")[0]


def clock(moment):
    # "9:05 PM", with the day added if it isn't today
    text = moment.astimezone(IST).strftime("%I:%M %p").lstrip("0")
    if moment.astimezone(IST).date() != datetime.now(IST).date():
        text = moment.astimezone(IST).strftime("%a %d %b, ") + text
    return text


def balanced_pick(results):
    # Scores each route from 0 (best) to 1 (worst) on four measures, then averages them
    def normalise(measure):
        values = [measure(r) for r in results]
        low, high = min(values), max(values)
        return [(v - low) / (high - low) if high > low else 0.0 for v in values]

    measures = [
        normalise(lambda r: r["with_traffic"]),
        normalise(lambda r: r["total_cost"]),
        normalise(lambda r: r["km"]),
        normalise(lambda r: r["delay"]),
    ]
    scores = [sum(m[i] for m in measures) / len(measures) for i in range(len(results))]
    return results[scores.index(min(scores))]


def show_map(trips, colour_by, focus):
    if colour_by == "Traffic":
        shown = [focus]
        paths = [
            {"name": SPEED_NAMES[s["speed"]], "path": s["path"], "color": SPEED_COLORS[s["speed"]]}
            for s in focus["segments"] if s["path"]
        ]
    else:
        shown = trips
        paths = [
            {"name": f"via {t['name']} ({t['source']})", "path": t["path"], "color": t["color"]}
            for t in trips if t["path"]
        ]

    all_points = [p for item in paths for p in item["path"]]
    if not all_points:
        return

    # Markers for the start, each stop and the destination
    legs = shown[0]["legs"]
    markers = [
        {"name": short(leg["from"]), "position": leg["path"][0]}
        for leg in legs if leg["path"]
    ]
    if legs[-1]["path"]:
        markers.append({"name": short(legs[-1]["to"]), "position": legs[-1]["path"][-1]})

    # Centre the map on the routes and zoom to fit them
    lngs = [p[0] for p in all_points]
    lats = [p[1] for p in all_points]
    span = max(max(lats) - min(lats), max(lngs) - min(lngs), 0.01)
    zoom = max(3, min(13, 9 - math.log2(span)))

    view = pdk.ViewState(
        latitude=(max(lats) + min(lats)) / 2,
        longitude=(max(lngs) + min(lngs)) / 2,
        zoom=zoom,
    )
    route_layer = pdk.Layer(
        "PathLayer",
        data=paths,
        get_path="path",
        get_color="color",
        width_min_pixels=5,
        pickable=True,
    )
    marker_layer = pdk.Layer(
        "ScatterplotLayer",
        data=markers,
        get_position="position",
        get_fill_color=MARKER_COLOR,
        get_line_color=[255, 255, 255],
        stroked=True,
        line_width_min_pixels=2,
        radius_min_pixels=7,
        pickable=True,
    )
    st.pydeck_chart(pdk.Deck(
        layers=[route_layer, marker_layer],
        initial_view_state=view,
        map_provider="carto",
        map_style=pdk.map_styles.CARTO_LIGHT,
        tooltip={"text": "{name}"},
    ))


def route_card(r, smooth_mileage, slow_mileage, fuel_price):
    # Draws one route as a bordered card with its numbers and breakups
    color = r["color"]
    toll_text = f"₹{r['toll']:,.0f}" if r["toll_known"] else "price unknown"
    depart = st.session_state["depart"]
    arrive = depart + timedelta(minutes=r["with_traffic"])

    with st.container(border=True):
        badges = "  ".join(r["badges"])
        st.markdown(
            f"<span style='color:rgb({color[0]},{color[1]},{color[2]}); font-size:1.4em'>●</span> "
            f"**via {r['name']}** &nbsp; {badges}",
            unsafe_allow_html=True,
        )
        st.caption(f"🔎 {r['source']} · 🕒 Leave {clock(depart)} · arrive about {clock(arrive)}")

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Travel time", format_time(r["with_traffic"]))
        c2.metric("In traffic", format_time(r["delay"]))
        c3.metric("Distance", f"{r['km']:.0f} km")
        c4.metric("Est. cost", f"₹{r['total_cost']:,.0f}")

        st.caption(
            f"🟢 {r['smooth_km']:.1f} km smooth · "
            f"🟠 {r['slow_km']:.1f} km slow · "
            f"🔴 {r['jam_km']:.1f} km jammed"
        )
        st.progress(
            min(r["congestion"] / 50, 1.0),
            text=f"{LABEL_EMOJI[r['label']]} Congestion: {r['congestion']:.0f}% ({r['label']})",
        )

        if len(r["legs"]) > 1:
            with st.expander("🧭 Leg by leg"):
                for n, leg in enumerate(r["legs"], start=1):
                    leg_toll = f"₹{leg['toll']:,.0f}" if leg["toll_known"] else "unknown"
                    st.markdown(f"**{n}. {short(leg['from'])} → {short(leg['to'])}** · via {leg['name']}")
                    st.caption(
                        f"{format_time(leg['with_traffic'])} ({format_time(leg['delay'])} in traffic) · "
                        f"{leg['km']:.1f} km · fuel ₹{leg['fuel_cost']:,.0f} · tolls {leg_toll} · "
                        f"total ₹{leg['total_cost']:,.0f}"
                    )

        with st.expander("💰 Cost breakup"):
            st.write(
                f"🟢 Fuel in smooth traffic: **₹{r['fuel_smooth']:,.0f}** "
                f"({r['smooth_km']:.1f} km ÷ {smooth_mileage:g} km/l × ₹{fuel_price:g})"
            )
            st.write(
                f"🟠🔴 Fuel in slow traffic: **₹{r['fuel_slow']:,.0f}** "
                f"({r['slow_km'] + r['jam_km']:.1f} km ÷ {slow_mileage:g} km/l × ₹{fuel_price:g})"
            )
            st.write(f"⛽ Total fuel: **₹{r['fuel_cost']:,.0f}**")
            st.write(f"🛣️ Tolls: **{toll_text}**")
            st.write(f"💰 Total: **₹{r['total_cost']:,.0f}**")


# ---------- Inputs ----------
with st.container(border=True):
    st.subheader("Your trip")

    origin = st_searchbox(
        suggest_places,
        label="Starting point",
        placeholder="Start typing a place...",
        key="origin",
        debounce=400,
    )

    num_stops = st.number_input("Stops along the way", min_value=0, max_value=3, value=0, step=1)
    stops = []
    for i in range(num_stops):
        stop = st_searchbox(
            suggest_places,
            label=f"Stop {i + 1}",
            placeholder="Start typing a place...",
            key=f"stop_{i}",
            debounce=400,
        )
        if stop:
            stops.append(stop)

    destination = st_searchbox(
        suggest_places,
        label="Destination",
        placeholder="Start typing a place...",
        key="destination",
        debounce=400,
    )

    when = st.radio("When are you leaving?", ["Now", "Later"], horizontal=True)
    departure_time = None
    if when == "Later":
        # Set the starting values once, so the pickers don't reset on every click
        if "leave_date" not in st.session_state:
            in_an_hour = datetime.now(IST) + timedelta(hours=1)
            st.session_state["leave_date"] = in_an_hour.date()
            st.session_state["leave_time"] = in_an_hour.replace(minute=0, second=0, microsecond=0).time()

        today = datetime.now(IST).date()
        d_col, t_col = st.columns(2)
        leave_date = d_col.date_input(
            "Date", key="leave_date", min_value=today, max_value=today + timedelta(days=30),
        )
        leave_time = t_col.time_input("Time", key="leave_time", step=900)
        departure_time = datetime.combine(leave_date, leave_time, tzinfo=IST)
        st.caption("Future trips use Google's predicted traffic for that time, based on past patterns.")

    include_detours = st.checkbox(
        "Include roundabout detours",
        value=True,
        help="Adds longer routes that swing left and right of the direct path. "
             "Uses more requests, so searches take a little longer.",
    )

with st.container(border=True):
    st.subheader("Your vehicle")

    fuel_type = st.radio("Fuel type", ["Petrol", "Diesel"], horizontal=True)

    col1, col2, col3 = st.columns(3)
    smooth_mileage = col1.number_input("🟢 Mileage, smooth (km/l)", min_value=1.0, value=18.0, step=0.5)
    slow_mileage = col2.number_input("🟠🔴 Mileage, slow (km/l)", min_value=1.0, value=10.0, step=0.5)
    fuel_price = col3.number_input(
        f"{fuel_type} price (₹/litre)",
        min_value=1.0,
        value=DEFAULT_PRICES[fuel_type],
        step=1.0,
        key=f"price_{fuel_type}",
    )
    st.caption(
        "Smooth traffic is green on Google Maps; slow traffic is orange and red. "
        "Set the fuel price for your city, since it varies from place to place."
    )

if st.button("Find routes", type="primary"):
    if not origin or not destination:
        st.warning("Choose both a starting point and a destination.")
    elif len(stops) < num_stops:
        st.warning("Fill in every stop, or reduce the number of stops.")
    elif departure_time and departure_time <= datetime.now(IST):
        st.warning("That departure time has already passed. Pick a time in the future, or choose Now.")
    else:
        with st.spinner("Checking traffic, tolls, alternative roads and detours..."):
            trips, total = plan_trip(
                [origin, *stops, destination],
                EMISSION_TYPES[fuel_type],
                include_detours,
                departure_time,
            )

        if not trips:
            st.error("No routes found. Check the place names and try again.")
            st.session_state.pop("results", None)
        else:
            # Give each trip a fixed colour so the map, chart and cards always match
            for i, t in enumerate(trips):
                t["color"] = ROUTE_COLORS[i % len(ROUTE_COLORS)]
            st.session_state["results"] = trips
            st.session_state["total"] = total
            st.session_state["depart"] = departure_time or datetime.now(IST)
            st.session_state["leaving_later"] = departure_time is not None
            st.session_state["shown"] = PAGE_SIZE  # start each new search with the first few


# ---------- Results ----------
results = st.session_state.get("results")

if results:
    add_costs(results, smooth_mileage, slow_mileage, fuel_price)
    picks = find_badges(results)

    count = len(results)
    total = st.session_state.get("total", count)
    st.subheader(f"{count} {'route' if count == 1 else 'routes'} found")
    if st.session_state.get("leaving_later"):
        st.caption(f"🕒 Leaving {clock(st.session_state['depart'])}, using predicted traffic.")
    else:
        st.caption(f"🕒 Leaving now ({clock(st.session_state['depart'])}), using live traffic.")
    if total > count:
        st.caption(f"There were {total} possible combinations, so OTTER is showing the {count} most varied ones.")

    # ----- Recommended for you -----
    with st.container(border=True):
        st.subheader("🎯 Recommended for you")
        priority = st.radio(
            "What matters most on this trip?",
            list(PRIORITIES),
            horizontal=True,
        )
        badge = PRIORITIES[priority]
        recommended = balanced_pick(results) if badge is None else picks[badge]

        fastest = picks["⚡ Fastest"]
        cheapest = picks["💰 Cheapest"]
        notes = [PRIORITY_REASONS[priority]]
        if recommended is not fastest:
            notes.append(f"{format_time(recommended['with_traffic'] - fastest['with_traffic'])} slower than the fastest.")
        if recommended is not cheapest:
            notes.append(f"₹{recommended['total_cost'] - cheapest['total_cost']:,.0f} more than the cheapest.")
        st.caption(" ".join(notes))

        route_card(recommended, smooth_mileage, slow_mileage, fuel_price)

    # ----- Quick summary -----
    with st.expander("At a glance: the winner in each category"):
        for name, r in picks.items():
            st.markdown(
                f"**{name}:** via {r['name']} · {format_time(r['with_traffic'])} · "
                f"{r['km']:.0f} km · ₹{r['total_cost']:,.0f}"
            )

    if any(not r["toll_known"] for r in results):
        st.caption("Some routes have tolls without a known price, so their real cost may be higher than shown.")

    # The category winners, without repeats (one route can win several badges)
    best = []
    for winner in picks.values():
        if all(winner is not b for b in best):
            best.append(winner)

    tab_map, tab_chart, tab_table = st.tabs(["🗺️ Map", "📊 Chart", "📋 Table"])

    with tab_map:
        colour_by = st.radio("Colour the map by", ["Route", "Traffic"], horizontal=True)
        focus = None
        on_map = best
        if colour_by == "Traffic":
            choice = st.selectbox(
                "Show traffic for",
                range(count),
                index=results.index(recommended),
                format_func=lambda i: f"{i + 1}. via {results[i]['name']}",
            )
            focus = results[choice]
            st.caption("🟢 Smooth · 🟠 Slow · 🔴 Jammed")
        elif st.checkbox(f"Show all {count} routes on the map", value=False):
            on_map = results
        show_map(on_map, colour_by, focus)

    with tab_chart:
        chart_data = pd.DataFrame([{
            "Route": f"via {r['name']}",
            "Type": r["source"],
            "Time (min)": round(r["with_traffic"]),
            "Cost (₹)": round(r["total_cost"]),
            "Distance (km)": round(r["km"], 1),
            "Badges": " ".join(r["badges"]),
            "color": f"rgb({r['color'][0]},{r['color'][1]},{r['color'][2]})",
        } for r in results])

        chart = alt.Chart(chart_data).mark_circle(size=400).encode(
            x=alt.X("Time (min):Q", scale=alt.Scale(zero=False)),
            y=alt.Y("Cost (₹):Q", scale=alt.Scale(zero=False)),
            color=alt.Color("color:N", scale=None),
            tooltip=["Route", "Type", "Badges", "Time (min)", "Cost (₹)", "Distance (km)"],
        )
        st.altair_chart(chart)
        st.caption("Each dot is a route, in the same colour as on the map. Further left is quicker, lower down is cheaper. Hover over a dot for details.")

    with tab_table:
        st.caption(f"Every route OTTER found ({count}). Click a column header to sort.")
        depart = st.session_state["depart"]
        table = pd.DataFrame([{
            "Route": f"via {r['name']}",
            "Type": r["source"],
            "Badges": " ".join(r["badges"]),
            "Time": format_time(r["with_traffic"]),
            "Arrive": clock(depart + timedelta(minutes=r["with_traffic"])),
            "In traffic": format_time(r["delay"]),
            "Distance (km)": round(r["km"], 1),
            "Fuel (₹)": round(r["fuel_cost"]),
            "Tolls (₹)": f"{r['toll']:.0f}" if r["toll_known"] else "unknown",
            "Total (₹)": round(r["total_cost"]),
        } for r in results])
        st.dataframe(table, hide_index=True)

    # ----- Other category winners -----
    other_best = [r for r in best if r is not recommended]
    if other_best:
        st.subheader("⭐ Other best picks")
        for r in other_best:
            route_card(r, smooth_mileage, slow_mileage, fuel_price)

    # ----- Everything else, a few at a time -----
    others = [r for r in results if r is not recommended and all(r is not b for b in best)]
    if others:
        st.subheader(f"Other routes ({len(others)})")
        sort_by = st.radio(
            "Sort routes by",
            ["Fastest", "Cheapest", "Shortest", "Calmest"],
            horizontal=True,
        )
        sort_keys = {
            "Fastest": lambda r: r["with_traffic"],
            "Cheapest": lambda r: r["total_cost"],
            "Shortest": lambda r: r["km"],
            "Calmest": lambda r: (round(r["delay"]), r["with_traffic"]),
        }
        others_sorted = sorted(others, key=sort_keys[sort_by])

        shown = st.session_state.get("shown", PAGE_SIZE)
        for r in others_sorted[:shown]:
            route_card(r, smooth_mileage, slow_mileage, fuel_price)

        remaining = len(others_sorted) - shown
        if remaining > 0:
            st.caption(f"{remaining} more routes are hidden here. You can see all of them in the 📋 Table tab.")
            col_more, col_all = st.columns(2)
            if col_more.button(f"Show {min(PAGE_SIZE, remaining)} more"):
                st.session_state["shown"] = shown + PAGE_SIZE
                st.rerun()
            if col_all.button(f"Show all {len(others_sorted)}"):
                st.session_state["shown"] = len(others_sorted)
                st.rerun()


# ---------- Footer ----------
st.divider()
st.caption("Built by @akshayanik · Route, traffic and toll data from Google Maps Platform · Costs are estimates")