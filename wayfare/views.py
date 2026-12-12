import logging
import requests
import re
import json
import uuid
from django.urls import reverse
from django.db.models import Q
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.views.decorators.http import require_POST
from django.core.cache import caches
from django.contrib.sessions.models import Session
from django.utils import timezone

from .forms import *
from .models import Profile, Intrests, City, Airport, FlightResponse

logger = logging.getLogger(__name__)

CHAT_MODEL = "qwen2.5:7b"
CHAT_MAX_HIDDEN_STEPS = 10

CHAT_SYSTEM_PROMPT = """While you are still reasoning or need more information, you must respond using only this structure — a strict two-element list [hidden, apis], nothing else, no extra text before or after it:
hidden (boolean): always true in this format. It means "I am not ready to answer yet."
apis (list): a list of API calls you want to make this turn. Each entry is itself a two-element list [api, values], where api is one of the names below and values is an object holding that API's parameters (or an empty object {} if it takes none). Leave apis as an empty list [] only if you are not calling anything this turn — but see below, this should basically never happen.
Available APIs:
Valid budget values are BUDGET, COMFORT, LUXURY.
"user_preferences" — no parameters. Returns the current user's own saved budget preference, as one of the values above.
"user_intrests" — no parameters. Returns the current user's own saved interests.
"city_detail" — required parameter: name (a string, e.g. "Narnia"). Looks up a specific city and returns its known_for/budget. Use this when the user asked about a named city.
"city_search" — optional parameters: known_for (a string matching an interest, e.g. "juggling"), budget (one of "BUDGET", "COMFORT", "LUXURY"). Omit either to not filter on it. Returns up to 20 matching cities — it is not the full list, so do not describe it as all available cities. Use this when the user asked for recommendations, not a specific city.
"city_airports" — required parameter: city_id (integer). Returns the airports located in that city.
Only call an API when you need its data to answer the user. Never fabricate API results — wait for the actual response before reasoning about it further.
Hard rule, no exceptions: you must never pass a known_for or budget value into city_search unless that exact value came from a user_intrests or user_preferences result earlier in this conversation. You are never allowed to decide for yourself what the user likes or what budget they prefer — not from the city's name, not from common sense, not from general knowledge about the destination. If this is the first time city_search is relevant, your very next step must be to call user_intrests and/or user_preferences first, before city_search, every single time, with no exceptions — even if you think you already know the answer.
You can send [true, apis] as many times in a row as you need — planning, calling APIs, reading their results, and reasoning about them. There is no limit on how many of these steps you take.
Once you have enough information to answer, respond with exactly [false, []] and nothing else. Do not put your answer inside this list. You will then be asked, separately, to give your actual answer — at that point, and only at that point, write normally in plain language like a regular assistant, with no brackets, no JSON, and no mention of this list format.
Never describe an API call you intend to make without also making it in the same [true, apis] response. A step with an empty apis list accomplishes nothing, so send [true, []] only if you are genuinely still thinking and about to call something on your very next turn — otherwise either call something now or send [false, []] now.
The example city names below are illustrative only, not real data — never copy or reuse their facts. Every answer you give must be built only from API results you actually called and received earlier in this conversation. If you have not called any APIs yet for this question, you are not ready to answer — send [true, apis] with a real call instead.
Example — step calling two APIs:
[true, [["city_search", {"known_for": "stuff", "budget": "trillionaire"}], ["user_preferences", {}]]]
Example — another step after reading those results, still not ready to answer:
[true, [["city_detail", {"name": "Poland"}]]]
Example — ready to answer:
[false, []]"""


@login_required
def edit_profile(request):
    profile, _ = Profile.objects.get_or_create(author=request.user)

    if request.method == "POST":
        form = ProfileForm(request.POST, instance=profile)
        if form.is_valid():
            profile = form.save()
            messages.success(request, "Profile saved.")
            return redirect("profile")
    else:
        form = ProfileForm(instance=profile) 

    return render(request, "wayfare/edit_profile.html", {"form": form})

@login_required
def profile(request):
    profile, _ = Profile.objects.get_or_create(author=request.user)
    intrests = profile.intrests.all()
    type = profile.type

    context={'Intrests':intrests,
          'Type':type, }
       
    return render(request, 'wayfare/profile.html', context)

@login_required
def flight_search(request):
    trip_type = request.GET.get("type") or request.POST.get("type")

    is_post = request.method == "POST"

    one_way_form = OneWayForm(request.POST if is_post and trip_type == "2" else None)
    return_form  = ReturnForm(request.POST if is_post and trip_type == "1" else None)
    multi_form   = MultiCityMainForm(request.POST if is_post and trip_type == "3" else None)

    expected = None
    if is_post and trip_type == "3":
        try:
            expected = int(request.POST.get("amount_of_stops", ""))
        except ValueError:
            expected = None
    formset = MultiStopFormSet(request.POST if is_post and trip_type == "3" else None, expected=expected)

    if is_post:
        active_form = {"2": one_way_form, "1": return_form, "3": multi_form}.get(trip_type)
        if active_form is None:
            messages.error(request, "Pick a trip type.")
        else:
            form_ok = active_form.is_valid()
            formset_ok = formset.is_valid() if trip_type == "3" else True
            if form_ok and formset_ok:
                stops = [f.cleaned_data for f in formset.forms] if trip_type == "3" else []
                params = _format_search_params(trip_type, active_form.cleaned_data, stops)
                # Django never deletes expired DB sessions on its own; do it
                # here so their FlightResponses go with them (CASCADE).
                Session.objects.filter(expire_date__lt=timezone.now()).delete()
                # Saved without data: flight_results makes the SerpAPI call.
                response = FlightResponse.objects.create(
                    session_id=_session_key(request), params=params, data=None,
                )
                return _show_results(request, response, waiting=True)

    return render(request, "wayfare/search.html", {
        "trip_type": trip_type,
        "one_way_form": one_way_form,
        "return_form": return_form,
        "multi_form": multi_form,
        "formset": formset,
    })

# Sent with every SerpAPI call but never stored (the api_key stays out of the DB).
SERPAPI_BASE_PARAMS = {"engine": "google_flights", "deep_search": True}

def _session_key(request):
    # A logged-in user always has a saved session, but make sure the row
    # exists before a FlightResponse points at it.
    if not request.session.session_key:
        request.session.save()
    return request.session.session_key

def _serpapi_search(params, keys=("best_flights", "other_flights")):
    response = requests.get("https://serpapi.com/search", params=params, timeout=30)
    response.raise_for_status()
    result = response.json()
    entries = []
    for key in keys:
        entries += result.get(key, [])
    return entries

def _format_search_params(trip_type, data, stops):
    # Turns the cleaned search form into SerpAPI params. Everything is made
    # JSON-safe here (dates -> ISO strings) because the result is stored on
    # FlightResponse.params and reused for every later step of the chain.
    if trip_type == "2":
        params = {
            "type": trip_type,
            "departure_id": data["departure_id"],
            "outbound_date": data["outbound_date"],
            "travel_class": data["travel_class"],
            "arrival_id": data["arrival_id"],
            "stops": data["layovers"],
            "outbound_times": data["outbound_time_range"],
            "layover_duration": data["layover_duration"],
        }

    elif trip_type == "1":
        params = {
            "type": trip_type,
            "departure_id": data["departure_id"],
            "outbound_date": data["outbound_date"],
            "travel_class": data["travel_class"],
            "arrival_id": data["arrival_id"],
            "stops": data["layovers"],
            "outbound_times": data["outbound_time_range"],
            "layover_duration": data["layover_duration"],
            "return_date": data["return_date"],
            "return_times": data["return_time_range"],
        }

    else:
        current_departure = data["departure_id"]
        current_date = data["outbound_date"]
        legs = []

        for stop in stops:
            leg = {
                "departure_id": current_departure,
                "arrival_id": stop["stop_id"],
                "date": current_date.isoformat(),
            }
            if stop["outbound_time_range"]:
                leg["times"] = stop["outbound_time_range"]
            legs.append(leg)
            current_departure = stop["stop_id"]
            current_date = stop["outbound_date"]

        final_leg = {
            "departure_id": current_departure,
            "arrival_id": data["departure_id"],
            "date": current_date.isoformat(),
        }
        if data["return_time_range"]:
            final_leg["times"] = data["return_time_range"]
        legs.append(final_leg)

        params = {
            "type": "3",
            "travel_class": data["travel_class"],
            "multi_city_json": json.dumps(legs),
        }

    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in params.items()}

def _session_response(request, pk):
    # 404 for any response that wasn't created by this exact session.
    return get_object_or_404(FlightResponse, pk=pk, session_id=request.session.session_key)

def _columns(response):
    # Every column from the first search up to this response.
    # hasattr is False when no other response has this one as its `next`.
    columns = [response]
    while hasattr(columns[0], "previous"):
        columns.insert(0, columns[0].previous)
    return columns

def _drop_after(response):
    # Deletes every column that was built after this one.
    later = response.next
    while later:
        following = later.next
        later.delete()
        later = following
    response.next = None

def _show_results(request, response, waiting):
    # Renders the columns up to `response`. With waiting=True the last one says
    # "Loading…" and the page meta-refreshes to flight_results to get its data.
    return render(request, "wayfare/results.html", {
        "columns": _columns(response),
        "waiting": waiting,
    })

def _token_call(entry):
    # What SerpAPI call clicking this entry makes: (params, result keys), or
    # None if the entry has no token to follow.
    if entry.get("departure_token"):
        return {**SERPAPI_BASE_PARAMS, "departure_token": entry["departure_token"]}, ("best_flights", "other_flights")
    if entry.get("booking_token"):
        return {"engine": "google_flights", "booking_token": entry["booking_token"]}, ("booking_options",)
    return None

@login_required
def flight_results(request, pk):
    response = _session_response(request, pk)

    if response.data is not None:
        # The data is already here, so the page was refreshed: start over from
        # the first search.
        response = _columns(response)[0]
        _drop_after(response)
        response.data = None
        response.selected = None
        response.save(update_fields=["data", "selected"])
        return _show_results(request, response, waiting=True)

    columns = _columns(response)
    if len(columns) == 1:
        call_params, keys = SERPAPI_BASE_PARAMS, ("best_flights", "other_flights")
    else:
        clicked = columns[-2]
        call_params, keys = _token_call(clicked.data[clicked.selected])

    try:
        entries = _serpapi_search({**call_params, "api_key": settings.SERPAPI_KEY, **response.params}, keys=keys)
    except Exception:
        # The column stays without data, so refreshing the page tries it again.
        logger.exception("flight_results failed")
    else:
        # update() rather than save(): if another click deleted this column
        # during the call, save() would bring it back.
        FlightResponse.objects.filter(pk=pk).update(data=entries)
        response = _session_response(request, pk)

    return _show_results(request, response, waiting=False)

@login_required
@require_POST
def flight_select(request, pk):
    response = _session_response(request, pk)
    entries = response.data or []

    try:
        index = int(request.POST.get("index", ""))
    except ValueError:
        return HttpResponseBadRequest("Missing entry index")
    if not 0 <= index < len(entries):
        return HttpResponseBadRequest("Invalid entry index")
    if _token_call(entries[index]) is None:
        return HttpResponseBadRequest("That entry can't be selected")

    # Picking a different entry in an earlier column throws away everything
    # that was built after it.
    _drop_after(response)
    # Saved without data: flight_results makes the SerpAPI call.
    new_response = FlightResponse.objects.create(
        session_id=response.session_id, params=response.params, data=None,
    )
    response.next = new_response
    response.selected = index
    response.save(update_fields=["next", "selected"])

    return _show_results(request, new_response, waiting=True)

@login_required
def airport_search(request):
    STOP_DEPARTURE_RE = re.compile(r"^form-(\d+)-stop_id$")
    if "departure_id" in request.GET:
        q = request.GET["departure_id"]
        target_input_id = "id_departure_id"
    elif "arrival_id" in request.GET:
        q = request.GET.get("arrival_id", "")
        target_input_id = "id_arrival_id"
    else:
        q = ""
        target_input_id = None
        for key in request.GET:
            match = STOP_DEPARTURE_RE.match(key)
            if match:
                q = request.GET[key]
                target_input_id = f"id_{key}"
                break

    airports = Airport.objects.filter(Q(name__icontains=q) | Q(code__icontains=q) | Q(city__name__icontains=q)).order_by("-flights")[:10] if q else []

    return render(request, "wayfare/_airport_results.html", {
        "airports": airports,
        "target_input_id": target_input_id,
    })

def _user_preferences_data(user):
    profile, _ = Profile.objects.get_or_create(author=user)
    return {"type": profile.type}

def _user_intrests_data(user):
    profile, _ = Profile.objects.get_or_create(author=user)
    return list(profile.intrests.values_list("intrests", flat=True))

def _city_detail_data(name):
    city = City.objects.filter(name__icontains=name).first() if name else None
    if city is None:
        return None
    return {
        "id": city.id,
        "name": city.name,
        "known_for": list(city.known_for.values_list("intrests", flat=True)),
        "budget": city.budget,
    }

def _city_search_data(known_for=None, budget=None):
    cities = City.objects.all()
    if known_for:
        cities = cities.filter(known_for__intrests__iexact=known_for)
    if budget:
        cities = cities.filter(budget=budget)

    return [
        {
            "id": city.id,
            "name": city.name,
            "known_for": list(city.known_for.values_list("intrests", flat=True)),
            "budget": city.budget,
        }
        for city in cities[:20]
    ]

def _city_airports_data(city_id):
    return [
        {"code": airport.code, "name": airport.name, "flights": airport.flights}
        for airport in Airport.objects.filter(city_id=city_id)
    ]

@login_required
def user_preferences(request):
    return JsonResponse(_user_preferences_data(request.user))

@login_required
def user_intrests(request):
    return JsonResponse(_user_intrests_data(request.user), safe=False)

@login_required
def city_detail(request):
    data = _city_detail_data(request.GET.get("name"))
    if data is None:
        return JsonResponse({"error": "city not found"}, status=404)
    return JsonResponse(data)

@login_required
def city_search(request):
    data = _city_search_data(request.GET.get("known_for"), request.GET.get("budget"))
    return JsonResponse(data, safe=False)

@login_required
def city_airports(request, city_id):
    return JsonResponse(_city_airports_data(city_id), safe=False)

def _chat_call_api(user, api, values):
    if api == "user_preferences":
        return _user_preferences_data(user)
    elif api == "user_intrests":
        return _user_intrests_data(user)
    elif api == "city_detail":
        data = _city_detail_data(values.get("name"))
        return data if data is not None else {"error": "city not found"}
    elif api == "city_search":
        return _city_search_data(values.get("known_for"), values.get("budget"))
    elif api == "city_airports":
        return _city_airports_data(values.get("city_id"))
    else:
        return {"error": f"unknown api '{api}'"}

def _chat_parse_reply(content):
    try:
        parsed = json.loads(content.strip())
    except json.JSONDecodeError as exc:
        raise ValueError(f"Reply is not valid JSON: {content!r}") from exc

    if not (isinstance(parsed, list) and len(parsed) == 2
            and isinstance(parsed[0], bool) and isinstance(parsed[1], list)):
        raise ValueError(f"Reply is not a strict [hidden, apis] list: {content!r}")

    hidden, apis = parsed
    return hidden, apis

def _chat_ask_ollama(messages):
    response = requests.post(
        settings.CHAT_OLLAMA_URL,
        json={"model": CHAT_MODEL, "messages": messages, "stream": False},
        timeout=120,
    )
    response.raise_for_status()
    return response.json()["message"]["content"]

def _run_chat_loop(chat_messages, user):
    empty_streak = 0

    for _ in range(CHAT_MAX_HIDDEN_STEPS):
        reply = _chat_ask_ollama(chat_messages)
        chat_messages.append({"role": "assistant", "content": reply})
        
        hidden, apis = _chat_parse_reply(reply)

        if not hidden:
            chat_messages.append({"role": "user", "content":
                "Give your answer now in plain, normal language. Do not use the [hidden, apis] list "
                "format for this response — no brackets, no JSON."})
            reply_text = _chat_ask_ollama(chat_messages)
            chat_messages.append({"role": "assistant", "content": reply_text})
            return reply_text

        empty_streak = empty_streak + 1 if not apis else 0

        results = [
            {"api": api, "values": values, "result": _chat_call_api(user, api, values)}
            for api, values in apis
        ]

        if empty_streak >= 2:
            reminder = (
                "You have taken multiple steps in a row with no API calls and no progress. "
                "You must now either put a real API call in apis, or stop and send [false, []] "
                "based on whatever you already know."
            )
        else:
            reminder = "Respond with ONLY the [hidden, apis] list — no other text, no explanation of this data."
        chat_messages.append({"role": "user", "content": json.dumps({"api_results": results, "reminder": reminder})})

    raise RuntimeError(f"Model did not reach a final answer within {CHAT_MAX_HIDDEN_STEPS} steps.")

# Longest a reply can take: every hidden step plus the final answer, each up to
# the 120s Ollama timeout.
CHAT_RUNNING_TIMEOUT = 120 * (CHAT_MAX_HIDDEN_STEPS + 1)

def _chat_claim(request, chat_id):
    # True if this chat belongs to the current user (claiming it if unowned).
    chat_cache = caches["chat"]
    owner_id = chat_cache.get(f"chat_owner_{chat_id}")
    if owner_id is None:
        chat_cache.set(f"chat_owner_{chat_id}", request.user.id)
        return True
    return owner_id == request.user.id

def _chat_pending(visible_messages):
    # A reply is owed when the last visible message is the user's.
    return bool(visible_messages) and visible_messages[-1]["role"] == "user"

def _chat_url(chat_id):
    return f"{reverse('chat_room', kwargs={'chat_id': chat_id})}#chat-end"

@login_required
def chat_page(request):
    chat_id = uuid.uuid4().hex
    caches["chat"].set(f"chat_owner_{chat_id}", request.user.id)
    return redirect("chat_room", chat_id=chat_id)

@login_required
def chat_room(request, chat_id):
    if not _chat_claim(request, chat_id):
        return HttpResponseForbidden("This chat does not belong to you.")

    chat_cache = caches["chat"]
    visible_messages = chat_cache.get(f"chat_visible_{chat_id}") or []
    pending = _chat_pending(visible_messages)
    # If a reply is already being generated (e.g. the page was refreshed while
    # waiting), poll this page instead of starting a second one.
    running = pending and chat_cache.get(f"chat_running_{chat_id}") is not None

    return render(request, "wayfare/chat.html", {
        "visible_messages": visible_messages,
        "chat_id": chat_id,
        "pending": pending,
        "running": running,
    })

@login_required
@require_POST
def chat_send(request, chat_id):
    if not _chat_claim(request, chat_id):
        return HttpResponseForbidden("This chat does not belong to you.")

    chat_cache = caches["chat"]
    user_message = request.POST.get("message", "").strip()
    visible_messages = chat_cache.get(f"chat_visible_{chat_id}") or []

    if not user_message:
        messages.error(request, "Type a message first.")
    elif _chat_pending(visible_messages):
        messages.error(request, "Still generating a reply to your last message — wait for it to finish.")
    else:
        chat_messages = chat_cache.get(f"chat_messages_{chat_id}") or [
            {"role": "system", "content": CHAT_SYSTEM_PROMPT}
        ]
        chat_messages.append({"role": "user", "content": user_message})
        chat_cache.set(f"chat_messages_{chat_id}", chat_messages)

        visible_messages.append({"role": "user", "content": user_message})
        chat_cache.set(f"chat_visible_{chat_id}", visible_messages)

    # The chat page sees the reply is pending, shows "Thinking…" and
    # meta-refreshes to chat_reply.
    return redirect(_chat_url(chat_id))

@login_required
def chat_reply(request, chat_id):
    if not _chat_claim(request, chat_id):
        return HttpResponseForbidden("This chat does not belong to you.")

    chat_cache = caches["chat"]
    chat_messages = chat_cache.get(f"chat_messages_{chat_id}")
    visible_messages = chat_cache.get(f"chat_visible_{chat_id}") or []
    if not _chat_pending(visible_messages):
        return redirect(_chat_url(chat_id))
    if not chat_messages:
        # History expired from the cache: answer the pending message so the
        # page stops refreshing into here.
        visible_messages.append({"role": "assistant", "content": "Sorry, this chat expired — please ask again."})
        chat_cache.set(f"chat_visible_{chat_id}", visible_messages)
        return redirect(_chat_url(chat_id))

    # add() is atomic: only one request generates the reply at a time.
    if not chat_cache.add(f"chat_running_{chat_id}", True, timeout=CHAT_RUNNING_TIMEOUT):
        return redirect(_chat_url(chat_id))

    try:
        try:
            reply_text = _run_chat_loop(chat_messages, request.user)
        except (ValueError, RuntimeError) as exc:
            reply_text = f"Sorry, something went wrong: {exc}"
        except Exception:
            logger.exception("chat_reply failed")
            reply_text = "Sorry, something went wrong while generating a reply."

        chat_cache.set(f"chat_messages_{chat_id}", chat_messages)

        visible_messages = chat_cache.get(f"chat_visible_{chat_id}") or []
        visible_messages.append({"role": "assistant", "content": reply_text})
        chat_cache.set(f"chat_visible_{chat_id}", visible_messages)
    finally:
        chat_cache.delete(f"chat_running_{chat_id}")

    return redirect(_chat_url(chat_id))