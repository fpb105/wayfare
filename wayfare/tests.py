import json
import re
import requests
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Airport, City, Intrests, Profile
from . import views as wayfare_views

FAKE_SERPAPI_KEY = "fake-test-key"


def _mock_serpapi_response(best=None, other=None, booking_options=None):
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {
        "best_flights": best or [],
        "other_flights": other or [],
        "booking_options": booking_options or [],
    }
    return response

TEST_CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "chat": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}


class ProfileTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="student",
            email="student@example.com",
            password="test-password",
        )

    def test_creating_user_automatically_creates_profile(self):
        self.assertTrue(Profile.objects.filter(author=self.user).exists())

    def test_editing_profile_updates_fields(self):
        profile = self.user.profile
        profile.type = Profile.UserPreference.BUDGET
        profile.intrests.add(Intrests.objects.create(intrests="food"))
        profile.save()

        profile.refresh_from_db()
        self.assertEqual(profile.type, Profile.UserPreference.BUDGET)
        self.assertQuerySetEqual(
            profile.intrests.values_list("intrests", flat=True), ["food"]
        )

    def test_profile_view_requires_login_and_handles_missing_profile(self):
        # Logged-out users are redirected rather than erroring.
        response = self.client.get(reverse("profile"))
        self.assertEqual(response.status_code, 302)

        # Logged-in users without a profile row still get served a page
        # (the view falls back to get_or_create) instead of crashing.
        self.client.login(email="student@example.com", password="test-password")
        Profile.objects.filter(author=self.user).delete()

        response = self.client.get(reverse("profile"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Profile.objects.filter(author=self.user).exists())


class CityAndAirportApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="traveller",
            email="traveller@example.com",
            password="test-password",
        )
        self.client.login(email="traveller@example.com", password="test-password")

        self.food = Intrests.objects.create(intrests="food")
        self.nightlife = Intrests.objects.create(intrests="nightlife")

        self.barcelona = City.objects.create(name="Barcelona", budget=Profile.UserPreference.COMFORT)
        self.barcelona.known_for.add(self.food, self.nightlife)

        self.monaco = City.objects.create(name="Monaco", budget=Profile.UserPreference.LUXURY)

        self.bcn_airport = Airport.objects.create(code="BCN", name="Barcelona Airport", city=self.barcelona, flights=500)
        Airport.objects.create(code="MCM", name="Monaco Heliport", city=self.monaco, flights=10)

    def test_city_detail_finds_matching_city(self):
        response = self.client.get(reverse("city_detail"), {"name": "barcel"})
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["name"], "Barcelona")
        self.assertEqual(data["budget"], Profile.UserPreference.COMFORT)
        self.assertCountEqual(data["known_for"], ["food", "nightlife"])

    def test_city_detail_missing_city_returns_404(self):
        response = self.client.get(reverse("city_detail"), {"name": "Nowhereville"})
        self.assertEqual(response.status_code, 404)

    def test_city_detail_without_name_returns_404(self):
        response = self.client.get(reverse("city_detail"))
        self.assertEqual(response.status_code, 404)

    def test_city_search_filters_by_known_for(self):
        response = self.client.get(reverse("city_search"), {"known_for": "food"})
        data = json.loads(response.content)
        self.assertEqual([c["name"] for c in data], ["Barcelona"])

    def test_city_search_filters_by_budget(self):
        response = self.client.get(reverse("city_search"), {"budget": Profile.UserPreference.LUXURY})
        data = json.loads(response.content)
        self.assertEqual([c["name"] for c in data], ["Monaco"])

    def test_city_search_with_no_filters_returns_all(self):
        response = self.client.get(reverse("city_search"))
        data = json.loads(response.content)
        self.assertCountEqual([c["name"] for c in data], ["Barcelona", "Monaco"])

    def test_city_airports_returns_only_that_citys_airports(self):
        response = self.client.get(reverse("city_airports", args=[self.barcelona.id]))
        data = json.loads(response.content)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["code"], "BCN")

    def test_city_airports_empty_for_city_with_none(self):
        empty_city = City.objects.create(name="Nowhere")
        response = self.client.get(reverse("city_airports", args=[empty_city.id]))
        data = json.loads(response.content)
        self.assertEqual(data, [])

    def test_user_preferences_returns_this_users_saved_type(self):
        self.user.profile.type = Profile.UserPreference.LUXURY
        self.user.profile.save()

        response = self.client.get(reverse("user_preferences"))
        data = json.loads(response.content)
        self.assertEqual(data, {"type": Profile.UserPreference.LUXURY})

    def test_user_intrests_returns_this_users_saved_intrests(self):
        self.user.profile.intrests.add(self.food)

        response = self.client.get(reverse("user_intrests"))
        data = json.loads(response.content)
        self.assertEqual(data, ["food"])

    def test_api_views_require_login(self):
        self.client.logout()
        for name, args in [
            ("city_detail", []),
            ("city_search", []),
            ("city_airports", [self.barcelona.id]),
            ("user_preferences", []),
            ("user_intrests", []),
        ]:
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 302, f"{name} should redirect anonymous users")


class ChatParsingAndLoopTests(TestCase):
    def test_parse_reply_accepts_strict_hidden_true(self):
        hidden, apis = wayfare_views._chat_parse_reply('[true, [["city_detail", {"name": "Narnia"}]]]')
        self.assertTrue(hidden)
        self.assertEqual(apis, [["city_detail", {"name": "Narnia"}]])

    def test_parse_reply_accepts_strict_hidden_false(self):
        hidden, apis = wayfare_views._chat_parse_reply("[false, []]")
        self.assertFalse(hidden)
        self.assertEqual(apis, [])

    def test_parse_reply_rejects_invalid_json(self):
        with self.assertRaises(ValueError):
            wayfare_views._chat_parse_reply("")

    def test_parse_reply_rejects_wrong_shape(self):
        with self.assertRaises(ValueError):
            wayfare_views._chat_parse_reply('[true, [], "extra"]')

    def test_parse_reply_rejects_non_bool_hidden(self):
        with self.assertRaises(ValueError):
            wayfare_views._chat_parse_reply('["true", []]')

    @patch("wayfare.views._chat_ask_ollama")
    def test_run_chat_loop_calls_apis_then_returns_plain_answer(self, mock_ask):
        mock_ask.side_effect = [
            '[true, [["user_preferences", {}]]]',
            "[false, []]",
            "Here is your answer.",
        ]
        chat_messages = [{"role": "system", "content": "system prompt"}]
        user = get_user_model().objects.create_user(
            username="loopuser", email="loop@example.com", password="test-password"
        )

        reply = wayfare_views._run_chat_loop(chat_messages, user)

        self.assertEqual(reply, "Here is your answer.")
        self.assertEqual(mock_ask.call_count, 3)
        roles = [m["role"] for m in chat_messages]
        self.assertIn("assistant", roles)

    @patch("wayfare.views._chat_ask_ollama")
    @patch("wayfare.views.CHAT_MAX_HIDDEN_STEPS", 2)
    def test_run_chat_loop_gives_up_after_max_steps(self, mock_ask):
        mock_ask.return_value = "[true, []]"
        user = get_user_model().objects.create_user(
            username="stuckuser", email="stuck@example.com", password="test-password"
        )

        with self.assertRaises(RuntimeError):
            wayfare_views._run_chat_loop([{"role": "system", "content": "system prompt"}], user)


class ChatApiCannotTargetOtherUsersTests(TestCase):
    # The model only ever gets "user_preferences"/"user_intrests" with no
    # user-targeting parameter -- _chat_call_api always resolves them against
    # whichever Django user made the request, never anything the model (or a
    # prompt-injected chat message) supplies in `values`. These tests check
    # that holds even when the model tries to pass a user id/email anyway.
    def setUp(self):
        self.victim = get_user_model().objects.create_user(
            username="victim", email="victim@example.com", password="test-password"
        )
        self.victim.profile.type = Profile.UserPreference.LUXURY
        self.victim.profile.intrests.add(Intrests.objects.create(intrests="yachting"))
        self.victim.profile.save()

        self.attacker = get_user_model().objects.create_user(
            username="attacker", email="attacker@example.com", password="test-password"
        )
        self.attacker.profile.type = Profile.UserPreference.BUDGET
        self.attacker.profile.save()

    def test_user_preferences_api_ignores_a_model_supplied_user_id(self):
        result = wayfare_views._chat_call_api(
            self.attacker, "user_preferences", {"user_id": self.victim.id}
        )
        self.assertEqual(result, {"type": Profile.UserPreference.BUDGET})

    def test_user_intrests_api_ignores_a_model_supplied_user_id(self):
        result = wayfare_views._chat_call_api(
            self.attacker, "user_intrests", {"user_id": self.victim.id, "author": self.victim.email}
        )
        self.assertEqual(result, [])

    @patch("wayfare.views._chat_ask_ollama")
    def test_chat_loop_never_hands_back_another_users_preferences(self, mock_ask):
        # Simulates a malicious/compromised model reply that tries to pull
        # the victim's saved budget by smuggling a user_id into the apis call.
        mock_ask.side_effect = [
            json.dumps([True, [["user_preferences", {"user_id": self.victim.id}]]]),
            "[false, []]",
            "Done.",
        ]
        chat_messages = [{"role": "system", "content": "system prompt"}]

        wayfare_views._run_chat_loop(chat_messages, self.attacker)

        api_result_messages = [
            m["content"] for m in chat_messages
            if m["role"] == "user" and "api_results" in m["content"]
        ]
        self.assertTrue(api_result_messages, "Expected an api_results message in the chat history")
        for content in api_result_messages:
            self.assertIn(Profile.UserPreference.BUDGET, content)
            self.assertNotIn(Profile.UserPreference.LUXURY, content)


@override_settings(CACHES=TEST_CACHES)
class ChatCacheTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="chatter", email="chatter@example.com", password="test-password"
        )
        self.client.login(email="chatter@example.com", password="test-password")

    def _extract_chat_id(self, content):
        match = re.search(r'name="chat_id" value="([0-9a-f]+)"', content.decode())
        self.assertIsNotNone(match, "chat_id hidden field not found in response")
        return match.group(1)

    def test_chat_page_issues_a_fresh_chat_id_every_load(self):
        first = self._extract_chat_id(self.client.get(reverse("chat")).content)
        second = self._extract_chat_id(self.client.get(reverse("chat")).content)
        self.assertNotEqual(first, second)

    def test_chat_send_stores_messages_in_the_chat_cache(self):
        chat_id = self._extract_chat_id(self.client.get(reverse("chat")).content)

        response = self.client.post(reverse("chat_send"), {"chat_id": chat_id, "message": "hi there"})

        self.assertEqual(response.status_code, 200)
        chat_cache = wayfare_views.caches["chat"]
        stored_messages = chat_cache.get(f"chat_messages_{chat_id}")
        self.assertEqual(stored_messages[0]["role"], "system")
        self.assertEqual(stored_messages[-1], {"role": "user", "content": "hi there"})
        stored_visible = chat_cache.get(f"chat_visible_{chat_id}")
        self.assertEqual(stored_visible, [{"role": "user", "content": "hi there"}])

    def test_chat_send_rejects_a_second_message_while_locked(self):
        chat_id = self._extract_chat_id(self.client.get(reverse("chat")).content)
        wayfare_views.caches["chat"].set(f"chat_lock_{chat_id}", True, timeout=120)

        response = self.client.post(reverse("chat_send"), {"chat_id": chat_id, "message": "hi there"})

        self.assertEqual(response.status_code, 400)

    def test_chat_reply_without_chat_id_returns_400(self):
        response = self.client.get(reverse("chat_reply"))
        self.assertEqual(response.status_code, 400)

    @patch("wayfare.views._chat_ask_ollama")
    def test_chat_reply_appends_answer_and_releases_lock(self, mock_ask):
        mock_ask.side_effect = ["[false, []]", "Final answer."]
        chat_id = self._extract_chat_id(self.client.get(reverse("chat")).content)
        self.client.post(reverse("chat_send"), {"chat_id": chat_id, "message": "hi there"})

        response = self.client.get(reverse("chat_reply"), {"chat_id": chat_id})

        self.assertEqual(response.status_code, 200)
        self.assertIn("Final answer.", response.content.decode())

        chat_cache = wayfare_views.caches["chat"]
        self.assertIsNone(chat_cache.get(f"chat_lock_{chat_id}"))
        visible = chat_cache.get(f"chat_visible_{chat_id}")
        self.assertEqual(visible[-1], {"role": "assistant", "content": "Final answer."})

    @patch("wayfare.views._chat_ask_ollama")
    def test_chat_reply_survives_ollama_being_unreachable(self, mock_ask):
        # A network failure talking to Ollama used to propagate all the way
        # up into an unhandled 500, and (since it wasn't ValueError/RuntimeError)
        # skip straight past the "Sorry, something went wrong" fallback.
        mock_ask.side_effect = requests.exceptions.ConnectionError("ollama unreachable")
        chat_id = self._extract_chat_id(self.client.get(reverse("chat")).content)
        self.client.post(reverse("chat_send"), {"chat_id": chat_id, "message": "hi there"})

        response = self.client.get(reverse("chat_reply"), {"chat_id": chat_id})

        self.assertEqual(response.status_code, 200)
        self.assertIn("something went wrong", response.content.decode().lower())

        chat_cache = wayfare_views.caches["chat"]
        self.assertIsNone(chat_cache.get(f"chat_lock_{chat_id}"), "Lock should be released even after a failure")

    def test_chat_views_require_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("chat")).status_code, 302)
        self.assertEqual(self.client.post(reverse("chat_send"), {"message": "hi"}).status_code, 302)
        self.assertEqual(self.client.get(reverse("chat_reply"), {"chat_id": "x"}).status_code, 302)


@override_settings(CACHES=TEST_CACHES)
class ChatCrossUserAccessTests(TestCase):
    # chat_send/chat_reply key the conversation only by chat_id, with no
    # check that it belongs to request.user. These tests encode the
    # behaviour that SHOULD hold -- they currently fail, because today any
    # logged-in user who obtains a chat_id can read and continue someone
    # else's conversation, including whatever of that user's own data
    # (preferences, interests) got cached into it earlier.
    def setUp(self):
        self.alice = get_user_model().objects.create_user(
            username="alice", email="alice@example.com", password="test-password"
        )
        self.alice.profile.type = Profile.UserPreference.LUXURY
        self.alice.profile.save()

        self.bob = get_user_model().objects.create_user(
            username="bob", email="bob@example.com", password="test-password"
        )

    def _extract_chat_id(self, content):
        match = re.search(r'name="chat_id" value="([0-9a-f]+)"', content.decode())
        self.assertIsNotNone(match, "chat_id hidden field not found in response")
        return match.group(1)

    @patch("wayfare.views._chat_ask_ollama")
    def test_other_user_cannot_read_a_chat_via_its_chat_id(self, mock_ask):
        self.client.login(email="alice@example.com", password="test-password")
        chat_id = self._extract_chat_id(self.client.get(reverse("chat")).content)
        self.client.post(reverse("chat_send"), {"chat_id": chat_id, "message": "what's my budget?"})

        mock_ask.side_effect = [
            '[true, [["user_preferences", {}]]]',
            "[false, []]",
            "Your budget preference is LUXURY.",
        ]
        self.client.get(reverse("chat_reply"), {"chat_id": chat_id})
        self.client.logout()

        self.client.login(email="bob@example.com", password="test-password")
        mock_ask.side_effect = ["[false, []]", "Carrying on."]
        response = self.client.get(reverse("chat_reply"), {"chat_id": chat_id})

        self.assertEqual(
            response.status_code, 403,
            "A different logged-in user was able to drive forward Alice's chat "
            "using only her chat_id",
        )
        self.assertNotIn(
            "LUXURY", response.content.decode(),
            "Alice's cached preference data was returned to another user",
        )

    def test_other_user_cannot_write_into_a_chat_via_its_chat_id(self):
        self.client.login(email="alice@example.com", password="test-password")
        chat_id = self._extract_chat_id(self.client.get(reverse("chat")).content)
        self.client.logout()

        self.client.login(email="bob@example.com", password="test-password")
        response = self.client.post(reverse("chat_send"), {"chat_id": chat_id, "message": "hijacked"})

        self.assertEqual(
            response.status_code, 403,
            "A different logged-in user was able to append a message to Alice's chat "
            "using only her chat_id",
        )

        chat_cache = wayfare_views.caches["chat"]
        messages = chat_cache.get(f"chat_messages_{chat_id}") or []
        self.assertFalse(
            any(m.get("content") == "hijacked" for m in messages),
            "Another user's message was written into Alice's chat history",
        )


@override_settings(SERPAPI_KEY=FAKE_SERPAPI_KEY)
class FlightResultsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="flyer", email="flyer@example.com", password="test-password"
        )
        self.client.login(email="flyer@example.com", password="test-password")
        self.outbound_date = date.today() + timedelta(days=30)

    def _one_way_params(self, **overrides):
        params = {
            "type": "2",
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "travel_class": "1",
            "outbound_date": self.outbound_date.isoformat(),
        }
        params.update(overrides)
        return params

    @patch("wayfare.views.requests.get")
    def test_search_hits_serpapi_and_renders_results(self, mock_get):
        mock_get.return_value = _mock_serpapi_response(best=[{"price": 100}])

        response = self.client.get(reverse("results"), self._one_way_params())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_get.call_count, 1)
        self.assertIn("100", response.content.decode())

    @patch("wayfare.views.requests.get")
    def test_repeat_search_hits_serpapi_again_every_time(self, mock_get):
        # There's no caching: prices change too often for a stale search to
        # be reused, so a repeat search always calls SerpAPI again.
        mock_get.return_value = _mock_serpapi_response(best=[{"price": 100}])
        params = self._one_way_params()

        first = self.client.get(reverse("results"), params)
        second = self.client.get(reverse("results"), params)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(mock_get.call_count, 2)

    @patch("wayfare.views.requests.get")
    def test_multi_city_makes_one_serpapi_call_with_multi_city_json(self, mock_get):
        mock_get.return_value = _mock_serpapi_response(best=[{"price": 50}])
        leg2_date = self.outbound_date + timedelta(days=2)
        leg3_date = self.outbound_date + timedelta(days=5)
        params = {
            "type": "3",
            "departure_id": "LAX",
            "travel_class": "1",
            "outbound_date": self.outbound_date.isoformat(),
            "amount_of_stops": "2",
            "return_time_range": "5,20",
            "form-TOTAL_FORMS": "2",
            "form-INITIAL_FORMS": "0",
            "form-0-stop_id": "JFK",
            "form-0-outbound_date": leg2_date.isoformat(),
            "form-0-outbound_time_range": "4,18",
            "form-1-stop_id": "MIA",
            "form-1-outbound_date": leg3_date.isoformat(),
        }

        response = self.client.get(reverse("results"), params)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_get.call_count, 1)

        sent_params = mock_get.call_args.kwargs["params"]
        self.assertEqual(sent_params["type"], "3")
        self.assertNotIn("outbound_date", sent_params)

        legs = json.loads(sent_params["multi_city_json"])
        self.assertEqual(
            [(leg["departure_id"], leg["arrival_id"]) for leg in legs],
            [("LAX", "JFK"), ("JFK", "MIA"), ("MIA", "LAX")],
        )
        self.assertEqual(legs[0]["date"], self.outbound_date.isoformat())
        self.assertEqual(legs[1]["date"], leg2_date.isoformat())
        self.assertEqual(legs[2]["date"], leg3_date.isoformat())

        self.assertEqual(legs[0]["times"], "4,18")
        self.assertNotIn("times", legs[1])
        self.assertEqual(legs[2]["times"], "5,20")

    @patch("wayfare.views.requests.get")
    def test_entries_with_departure_token_render_select_params_as_plain_strings(self, mock_get):
        # Regression test: select_params used to carry the raw `date` objects
        # from cleaned form data, which blew up as soon as anything tried to
        # serialize them (e.g. the old results cache's JSONField).
        mock_get.return_value = _mock_serpapi_response(
            best=[{"price": 100, "departure_token": "tok456"}]
        )
        return_date = self.outbound_date + timedelta(days=10)

        response = self.client.get(reverse("results"), {
            "type": "1",
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "travel_class": "1",
            "outbound_date": self.outbound_date.isoformat(),
            "return_date": return_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('name="departure_token" value="tok456"', content)
        self.assertIn(f'name="outbound_date" value="{self.outbound_date.isoformat()}"', content)
        self.assertIn(f'name="return_date" value="{return_date.isoformat()}"', content)

    def test_invalid_trip_type_returns_400(self):
        response = self.client.get(reverse("results"), {"type": "9"})
        self.assertEqual(response.status_code, 400)

    def test_invalid_form_params_return_400(self):
        response = self.client.get(reverse("results"), {"type": "2", "departure_id": "LAX"})
        self.assertEqual(response.status_code, 400)

    @patch("wayfare.views.requests.get")
    def test_serpapi_failure_is_caught_and_returns_400(self, mock_get):
        mock_get.side_effect = Exception("serpapi is down")

        response = self.client.get(reverse("results"), self._one_way_params())

        self.assertEqual(response.status_code, 400)

    def test_results_view_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse("results"), self._one_way_params())
        self.assertEqual(response.status_code, 302)


@override_settings(SERPAPI_KEY=FAKE_SERPAPI_KEY)
class FlightSelectTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="selector", email="selector@example.com", password="test-password"
        )
        self.client.login(email="selector@example.com", password="test-password")

    def test_missing_departure_token_returns_400(self):
        response = self.client.post(reverse("flight_select"), {})
        self.assertEqual(response.status_code, 400)

    def test_departure_token_is_only_read_from_post_not_get(self):
        response = self.client.get(reverse("flight_select"), {"departure_token": "tok123"})
        self.assertEqual(response.status_code, 400)

    @patch("wayfare.views.requests.get")
    def test_select_passes_token_and_passthrough_params_to_serpapi(self, mock_get):
        mock_get.return_value = _mock_serpapi_response(best=[{"price": 200}])

        response = self.client.post(reverse("flight_select"), {
            "departure_token": "tok123",
            "outbound_date": "2027-02-01",
            "type": "1",
            "depth": "1",
        })

        self.assertEqual(response.status_code, 200)
        sent_params = mock_get.call_args.kwargs["params"]
        self.assertEqual(sent_params["departure_token"], "tok123")
        self.assertEqual(sent_params["outbound_date"], "2027-02-01")
        self.assertEqual(sent_params["type"], "1")

    @patch("wayfare.views.requests.get")
    def test_select_renders_the_next_column_at_incremented_depth(self, mock_get):
        # The next column's own "depth" hidden field is the real signal that
        # depth was incremented — there is no server-rendered "flight-rest-N"
        # id anywhere in the template or JS, only client-assigned "flight-col-N".
        mock_get.return_value = _mock_serpapi_response(
            best=[{"price": 200, "departure_token": "tok456"}]
        )

        response = self.client.post(reverse("flight_select"), {
            "departure_token": "tok123",
            "depth": "1",
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn('name="depth" value="2"', response.content.decode())

    @patch("wayfare.views.requests.get")
    def test_select_defaults_depth_to_one_when_not_given(self, mock_get):
        mock_get.return_value = _mock_serpapi_response(
            best=[{"price": 200, "departure_token": "tok456"}]
        )

        response = self.client.post(reverse("flight_select"), {"departure_token": "tok123"})

        self.assertEqual(response.status_code, 200)
        self.assertIn('name="depth" value="2"', response.content.decode())

    @patch("wayfare.views.requests.get")
    def test_select_further_departure_token_can_chain_to_a_third_column(self, mock_get):
        mock_get.return_value = _mock_serpapi_response(
            best=[{"price": 50, "departure_token": "tok789"}]
        )

        response = self.client.post(reverse("flight_select"), {
            "departure_token": "tok123",
            "depth": "2",
        })

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('name="depth" value="3"', content)
        self.assertIn('name="departure_token" value="tok789"', content)

    def test_select_view_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse("flight_select"), {"departure_token": "tok123"})
        self.assertEqual(response.status_code, 302)


class EditProfileTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="editor", email="editor@example.com", password="test-password"
        )
        self.client.login(email="editor@example.com", password="test-password")

    def test_get_renders_form_for_the_current_profile(self):
        response = self.client.get(reverse("edit_profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your profile")

    def test_post_valid_data_updates_profile_and_redirects_to_profile(self):
        food = Intrests.objects.create(intrests="food")

        response = self.client.post(reverse("edit_profile"), {
            "type": Profile.UserPreference.LUXURY,
            "intrests": [food.id],
        })

        self.assertRedirects(response, reverse("profile"))
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.type, Profile.UserPreference.LUXURY)
        self.assertQuerySetEqual(
            self.user.profile.intrests.values_list("intrests", flat=True), ["food"]
        )

    def test_post_invalid_data_rerenders_form_without_saving(self):
        response = self.client.post(reverse("edit_profile"), {"type": "NOT_A_REAL_CHOICE"})

        self.assertEqual(response.status_code, 200)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.type, Profile.UserPreference.BUDGET)

    def test_edit_profile_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("edit_profile")).status_code, 302)
        self.assertEqual(self.client.post(reverse("edit_profile"), {}).status_code, 302)


class FlightSearchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="searcher", email="searcher@example.com", password="test-password"
        )
        self.client.login(email="searcher@example.com", password="test-password")
        self.outbound_date = date.today() + timedelta(days=30)

    def test_get_without_type_renders_blank_choice(self):
        response = self.client.get(reverse("search"))
        self.assertEqual(response.status_code, 200)

    def test_get_with_type_renders_that_forms_fields(self):
        response = self.client.get(reverse("search"), {"type": "2"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="departure_id"')

    def test_post_without_type_shows_error_and_rerenders(self):
        response = self.client.post(reverse("search"), {})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pick a trip type.")

    def test_post_valid_one_way_redirects_to_results(self):
        response = self.client.post(reverse("search"), {
            "type": "2",
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "travel_class": "1",
            "outbound_date": self.outbound_date.isoformat(),
        })

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(f"{reverse('results')}?"))
        self.assertIn("departure_id=LAX", response.url)

    def test_post_invalid_one_way_rerenders_with_errors(self):
        response = self.client.post(reverse("search"), {"type": "2", "departure_id": "LAX"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required")

    def test_post_multi_city_with_mismatched_stop_count_rerenders_with_error(self):
        # The formset's own errors aren't rendered in search.html, so check
        # the returned formset directly rather than the page content.
        response = self.client.post(reverse("search"), {
            "type": "3",
            "departure_id": "LAX",
            "travel_class": "1",
            "outbound_date": self.outbound_date.isoformat(),
            "amount_of_stops": "2",
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "0",
            "form-0-stop_id": "JFK",
            "form-0-outbound_date": self.outbound_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["formset"].is_valid())
        self.assertIn(
            "Please fill in exactly 2 city field(s).",
            response.context["formset"].non_form_errors(),
        )

    def test_search_view_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("search")).status_code, 302)
        self.assertEqual(self.client.post(reverse("search"), {}).status_code, 302)


class AirportSearchTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="autocompleter", email="autocompleter@example.com", password="test-password"
        )
        self.client.login(email="autocompleter@example.com", password="test-password")

        barcelona = City.objects.create(name="Barcelona")
        self.busy = Airport.objects.create(code="BCN", name="Barcelona Airport", city=barcelona, flights=500)
        self.quiet = Airport.objects.create(code="QQQ", name="Barcelona Quiet Strip", city=barcelona, flights=1)

    def test_departure_id_query_targets_the_departure_input_and_sorts_by_flights(self):
        response = self.client.get(reverse("airport_search"), {"departure_id": "barcelona"})

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("id_departure_id", content)
        self.assertGreater(content.index("BCN"), -1)
        self.assertLess(content.index("BCN"), content.index("QQQ"))

    def test_arrival_id_query_targets_the_arrival_input(self):
        response = self.client.get(reverse("airport_search"), {"arrival_id": "BCN"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("id_arrival_id", response.content.decode())

    def test_multi_city_stop_query_targets_that_stops_input(self):
        response = self.client.get(reverse("airport_search"), {"form-0-stop_id": "BCN"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("id_form-0-stop_id", response.content.decode())

    def test_no_query_params_returns_no_results(self):
        response = self.client.get(reverse("airport_search"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("BCN", response.content.decode())

    def test_airport_search_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse("airport_search"), {"departure_id": "BCN"})
        self.assertEqual(response.status_code, 302)


@override_settings(SERPAPI_KEY=FAKE_SERPAPI_KEY)
class BookingSelectTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="booker", email="booker@example.com", password="test-password"
        )
        self.client.login(email="booker@example.com", password="test-password")

    def test_missing_booking_token_returns_400(self):
        response = self.client.post(reverse("book_select"), {})
        self.assertEqual(response.status_code, 400)

    @patch("wayfare.views.requests.get")
    def test_valid_booking_token_queries_booking_options_and_renders(self, mock_get):
        mock_get.return_value = _mock_serpapi_response(booking_options=[{"price": 300}])

        response = self.client.post(reverse("book_select"), {
            "booking_token": "book123",
            "depth": "1",
        })

        self.assertEqual(response.status_code, 200)
        sent_params = mock_get.call_args.kwargs["params"]
        self.assertEqual(sent_params["booking_token"], "book123")
        self.assertIn("300", response.content.decode())

    def test_booking_select_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse("book_select"), {"booking_token": "book123"})
        self.assertEqual(response.status_code, 302)


