import json
import logging
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.signing import BadSignature, Signer
from django.db.models import BooleanField, ExpressionWrapper, Q
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .forms import (
    AmountOfStopsForm,
    MultiCityInfo,
    MultiCityMainForm,
    MultiStopFormSet,
    OneWayForm,
    ProfileForm,
    ReturnForm,
    TripTypeForm,
    check_trip_date_order,
    limit_trip_dates,
)
from .models import Airport, Profile

logger = logging.getLogger(__name__)

SERPAPI_URL = "https://serpapi.com/search"
SERPAPI_TIMEOUT = 60  # seconds
# SerpAPI gives each flight one of these, to send back when it is picked:
# departure_token while there are more flights to choose, booking_token on the last.
SERPAPI_TOKENS = ("departure_token", "booking_token")
# Signs the URLs put on the flight buttons. Our API key is added to whatever URL
# comes back, so this makes sure it is one we made and not one a user edited.
flights_url_signer = Signer(salt="wayfare.flights_url")

# Keys match TRAVEL_TYPE_CHOICES in forms.py. One-way is the first option in
# the dropdown, so it is also what the page shows before anything is picked.
ONE_WAY = "2"
MULTI_CITY = "3"
TRIP_FORMS = {
    ONE_WAY: (OneWayForm, "wayfare/one_way.html"),
    "1": (ReturnForm, "wayfare/return.html"),
    MULTI_CITY: (MultiCityMainForm, "wayfare/multi_city_main.html"),
}


@login_required
def after_login(request):
    # signals.py gives every new user a blank profile, so a profile existing
    # doesn't mean they filled it in. Having chosen an interest does.
    has_details = Profile.objects.filter(
        author=request.user, intrests__isnull=False
    ).exists()
    if has_details:
        return redirect("profile")
    return redirect("edit_profile")


@login_required
def profile(request):
    user_profile, _ = Profile.objects.get_or_create(author=request.user)
    return render(request, "wayfare/profile.html", {"profile": user_profile})


def _render_search(request, form, trip_type, trip_form, **stops):
    _, trip_template = TRIP_FORMS[trip_type]
    limit_trip_dates([trip_form, *stops.get("stop_formset", [])])
    return render(request, "wayfare/search.html", {
        "form": form,
        "trip_type": trip_type,
        "trip_form": trip_form,
        "trip_template": trip_template,
        **stops,
    })


@login_required
def search(request):
    form = TripTypeForm(request.POST or None)
    trip_type = form.cleaned_data["type"] if form.is_valid() else ONE_WAY
    trip_form_class, _ = TRIP_FORMS[trip_type]

    # Picking a date posts the whole trip form. So does clicking an airport
    # suggestion, which also sends the airport picked. Everything typed so far goes back in as initial values, so the
    # user keeps it without seeing errors for fields they haven't reached.
    posted = request.POST.dict()
    picked_field = posted.get("picked_field")
    if picked_field in posted and "picked_code" in posted:
        # Keep any earlier codes in the field: "LAX,bu" + BUR -> "LAX,BUR".
        codes = [code.strip() for code in posted[picked_field].split(",")[:-1]]
        posted[picked_field] = ",".join([*codes, posted["picked_code"]])

    stops = {}
    if trip_type == MULTI_CITY:
        # Choosing the trip type doesn't send a number of stops, so start at 1.
        chosen = request.POST if "amount_of_stops" in request.POST else None
        stops_form = AmountOfStopsForm(chosen)
        amount = stops_form.cleaned_data["amount_of_stops"] if stops_form.is_valid() else 1
        stops = {
            "stops_form": stops_form,
            "amount_of_stops": amount,
            "stop_formset": MultiStopFormSet(initial=[
                {name: posted.get(f"form-{i}-{name}", "") for name in MultiCityInfo.base_fields}
                for i in range(amount)
            ]),
        }
    return _render_search(request, form, trip_type, trip_form_class(initial=posted), **stops)


def _trip_params(trip_type, trip_form, stop_formset=None):
    """Turn validated trip forms into SerpAPI Google Flights parameters.

    stop_formset is only needed for multi-city.
    """
    data = trip_form.cleaned_data
    params = {
        "engine": "google_flights",
        "type": trip_type,
        "travel_class": data["travel_class"],
    }

    if trip_type == MULTI_CITY:
        # Home -> stop 1 -> ... -> last stop -> home. Each stop's date and time
        # range are for the flight leaving it.
        stops = [stop_form.cleaned_data for stop_form in stop_formset]
        places = [data["departure_id"], *[stop["stop_id"] for stop in stops], data["departure_id"]]
        dates = [data["outbound_date"], *[stop["outbound_date"] for stop in stops]]
        times = ["", *[stop["outbound_time_range"] for stop in stops]]
        if data["return_time_range"]:
            times[-1] = data["return_time_range"]

        legs = []
        for start, end, date, time_range in zip(places, places[1:], dates, times):
            leg = {"departure_id": start, "arrival_id": end, "date": date.isoformat()}
            if time_range:
                leg["times"] = time_range
            legs.append(leg)
        params["multi_city_json"] = json.dumps(legs)
    else:
        params.update({
            "departure_id": data["departure_id"],
            "arrival_id": data["arrival_id"],
            "outbound_date": data["outbound_date"],
            "return_date": data.get("return_date"),  # round trip only
            "stops": data["layovers"],
            "outbound_times": data["outbound_time_range"],
            "return_times": data.get("return_time_range"),  # round trip only
            "layover_duration": data["layover_duration"],
        })

    return {name: value for name, value in params.items() if value not in (None, "")}


def _booking_tickets(booking_options):
    """List every ticket on sale, with the form fields its booking link needs.

    An option is one ticket for the whole trip ("together") or a separate one
    each way ("departing" and "returning"), which are booked separately.
    """
    tickets = []
    for option in booking_options:
        for part in ("together", "departing", "returning"):
            ticket = option.get(part)
            if not ticket:
                continue
            link = ticket.get("booking_request") or {}
            url = link.get("url", "")
            # Links that come with post_data only work when it is posted.
            post_data = link.get("post_data")
            tickets.append({
                **ticket,
                "part": part,
                "url": url,
                "method": "post" if post_data else "get",
                "fields": parse_qsl(post_data or urlsplit(url).query, keep_blank_values=True),
            })
    return tickets


@login_required
@require_POST
def build_flights_url(request, trip_type=None, trip_form=None, stop_formset=None):
    """Build a SerpAPI flights URL, call it, and show the flights.

    form_validate calls this with the forms for a new search. The flight buttons
    post here with next_url instead, to get the flights that follow.
    """
    if trip_form is not None:
        params = _trip_params(trip_type, trip_form, stop_formset)
    else:
        try:
            picked_url = flights_url_signer.unsign(request.POST.get("next_url", ""))
        except BadSignature:
            return HttpResponseBadRequest("That flight link isn't valid.")
        params = dict(parse_qsl(urlsplit(picked_url).query))

    data = call_serpapi(f"{SERPAPI_URL}?{urlencode(params)}")
    if "booking_token" in params:
        # Every flight is picked, so this response has sellers, not flights.
        return render(request, "wayfare/booking.html", {
            "tickets": _booking_tickets(data.get("booking_options", [])),
            "error": data.get("error"),
        })

    flights = data.get("best_flights", []) + data.get("other_flights", [])

    # Give each flight the URL for picking it: the same search plus its own
    # token, in place of the token that led here.
    search_params = {name: value for name, value in params.items() if name not in SERPAPI_TOKENS}
    for option in flights:
        for token in SERPAPI_TOKENS:
            if option.get(token):
                query = urlencode({**search_params, token: option[token]})
                option["next_url"] = flights_url_signer.sign(f"{SERPAPI_URL}?{query}")
                break
    return search_results(request, flights, data.get("error"))


def call_serpapi(url):
    """Call SerpAPI and return its JSON, or {"error": ...} if the call fails.

    SerpAPI also uses "error" itself, e.g. when no flights are found, so
    callers only need to check for that one key.
    """
    try:
        response = requests.get(
            url, params={"api_key": settings.SERPAPI_KEY}, timeout=SERPAPI_TIMEOUT
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        # Don't log exc itself: its message can contain the URL with the API key.
        status = getattr(exc.response, "status_code", None)
        logger.error("SerpAPI call failed: %s (status %s)", type(exc).__name__, status)
        return {"error": "Flight search isn't available right now. Please try again."}


@login_required
def form_validate(request):
    # Each trip form sends its trip type in a hidden field.
    form = TripTypeForm(request.POST or None)
    if not form.is_valid():
        return redirect("search")

    trip_type = form.cleaned_data["type"]
    trip_form_class, _ = TRIP_FORMS[trip_type]
    trip_form = trip_form_class(request.POST)
    valid = trip_form.is_valid()

    stops = {}
    if trip_type == MULTI_CITY:
        stops_form = AmountOfStopsForm(request.POST)
        if not stops_form.is_valid():
            return redirect("search")
        amount = stops_form.cleaned_data["amount_of_stops"]
        stop_formset = MultiStopFormSet(request.POST, expected=amount)
        valid = stop_formset.is_valid() and valid
        stops = {
            "stops_form": stops_form,
            "amount_of_stops": amount,
            "stop_formset": stop_formset,
        }

    valid = check_trip_date_order([trip_form, *stops.get("stop_formset", [])]) and valid
    if not valid:
        return _render_search(request, form, trip_type, trip_form, **stops)

    return build_flights_url(request, trip_type, trip_form, stops.get("stop_formset"))


def search_results(request, flights, error):
    """Render the flights it is given. Called by build_flights_url."""
    # A flight button only needs the list; a new search needs the whole page.
    is_htmx = request.headers.get("HX-Request") == "true"
    template = "wayfare/flights.html" if is_htmx else "wayfare/results.html"
    return render(request, template, {"flights": flights, "error": error})


@login_required
@require_POST
def airport_search(request):
    # htmx posts the whole trip form, and names the field being typed in
    # (departure_id, arrival_id, form-0-stop_id...) in this header.
    field_name = request.headers.get("HX-Trigger-Name", "")
    typed = request.POST.get(field_name, "")
    # Fields accept several codes separated by commas, so only search for the
    # last one, which is still being typed.
    query = typed.split(",")[-1].strip()

    airports = Airport.objects.none()
    if query:
        airports = (
            Airport.objects.filter(
                Q(code__istartswith=query)
                | Q(name__icontains=query)
                | Q(city__name__icontains=query)
            )
            .annotate(exact_code=ExpressionWrapper(
                Q(code__iexact=query), output_field=BooleanField()
            ))
            .select_related("city")
            .order_by("-exact_code", "-flights", "name")[:10]
        )
    return render(request, "wayfare/airport.html", {
        "airports": airports,
        "field_name": field_name,
    })


@login_required
def edit_profile(request):
    profile, _ = Profile.objects.get_or_create(author=request.user)
    form = ProfileForm(request.POST or None, instance=profile)
    if request.method == "POST" and form.is_valid():
        form.save()
        return redirect("profile")
    return render(request, "wayfare/edit_profile.html", {"form": form})
