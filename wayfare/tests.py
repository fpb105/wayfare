"""Unit tests for the wayfare app.

Nothing here talks to SerpAPI: every call to it is mocked, and SERPAPI_KEY is
replaced with a fake key. Run with: python manage.py test wayfare
"""
import datetime
import json
import re
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qsl, urlsplit

import requests
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.signing import Signer
from django.db import DataError, IntegrityError, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils.html import escape

from . import views
from .apps import WayfareConfig
from .forms import (
    AIRPORT_CODE_VALIDATOR,
    DATE_PICKER_ATTRS,
    LAYOVER_DURATION_VALIDATOR,
    MAX_SEARCH_AHEAD,
    TIME_RANGE_VALIDATOR,
    AmountOfStopsForm,
    MultiCityInfo,
    MultiCityMainForm,
    MultiStopFormSet,
    OneWayForm,
    ProfileForm,
    ReturnForm,
    TripTypeForm,
    _validate_search_date,
    check_trip_date_order,
    limit_trip_dates,
)
from .models import Airport, City, Intrests, Profile

User = get_user_model()

FAKE_SERPAPI_KEY = "fake-serpapi-key-for-tests"
TEST_CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


# --- Helpers ---------------------------------------------------------------

def today():
    return datetime.date.today()


def future(days):
    return today() + datetime.timedelta(days=days)


def one_way_data(**overrides):
    data = {
        "departure_id": "LAX",
        "arrival_id": "JFK",
        "travel_class": "1",
        "outbound_date": future(10).isoformat(),
        "layovers": "0",
        "outbound_time_range": "",
        "layover_duration": "",
    }
    data.update(overrides)
    return data


def return_data(**overrides):
    data = one_way_data(return_date=future(20).isoformat(), return_time_range="")
    data.update(overrides)
    return data


def multi_city_main_data(**overrides):
    data = {
        "departure_id": "LHR",
        "travel_class": "1",
        "outbound_date": future(10).isoformat(),
        "return_time_range": "",
    }
    data.update(overrides)
    return data


def stop_data(stop_id, days, time_range=""):
    return {"stop_id": stop_id, "outbound_date": future(days).isoformat(), "outbound_time_range": time_range}


def formset_data(stops, total=None):
    """POST data for MultiStopFormSet from a list of stop_data() dicts."""
    data = {
        "form-TOTAL_FORMS": str(len(stops) if total is None else total),
        "form-INITIAL_FORMS": "0",
    }
    for i, stop in enumerate(stops):
        for name, value in stop.items():
            data[f"form-{i}-{name}"] = value
    return data


def multi_city_post(stops, amount=None, total=None, **main):
    """A whole multi-city trip form as form_validate receives it."""
    return {
        "type": views.MULTI_CITY,
        "amount_of_stops": str(len(stops) if amount is None else amount),
        **multi_city_main_data(**main),
        **formset_data(stops, total),
    }


def serpapi_url_params(url):
    """The query parameters of a SerpAPI URL, as a dict."""
    return dict(parse_qsl(urlsplit(url).query))


def signed_flights_url(**params):
    query = "&".join(f"{name}={value}" for name, value in params.items())
    return views.flights_url_signer.sign(f"{views.SERPAPI_URL}?{query}")


@override_settings(CACHES=TEST_CACHES, SERPAPI_KEY=FAKE_SERPAPI_KEY)
class WayfareTestCase(TestCase):
    """Base for tests that need the database."""


class LoggedInTestCase(WayfareTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="traveller", email="traveller@example.com")
        self.client.force_login(self.user)


# --- Models ----------------------------------------------------------------

class IntrestsModelTests(WayfareTestCase):
    def test_str_is_the_interest(self):
        self.assertEqual(str(Intrests.objects.create(intrests="food")), "food")

    def test_interest_names_are_unique(self):
        Intrests.objects.create(intrests="food")
        with self.assertRaises(IntegrityError):
            Intrests.objects.create(intrests="food")


class ProfileModelTests(WayfareTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="traveller", email="traveller@example.com")

    def test_str_names_the_user(self):
        self.assertEqual(str(self.user.profile), "Profile of traveller")

    def test_defaults_to_budget_with_no_interests(self):
        profile = self.user.profile
        self.assertEqual(profile.type, Profile.UserPreference.BUDGET)
        self.assertFalse(profile.intrests.exists())

    def test_preference_choices(self):
        self.assertEqual(
            Profile.UserPreference.values, ["BUDGET", "COMFORT", "LUXURY"]
        )

    def test_can_have_several_interests(self):
        food = Intrests.objects.create(intrests="food")
        hiking = Intrests.objects.create(intrests="hiking")
        self.user.profile.intrests.add(food, hiking)
        self.assertQuerySetEqual(
            self.user.profile.intrests.order_by("intrests"), [food, hiking]
        )

    def test_deleting_user_deletes_profile(self):
        self.user.delete()
        self.assertFalse(Profile.objects.exists())

    def test_one_profile_per_user(self):
        with self.assertRaises(IntegrityError):
            Profile.objects.create(author=self.user)


class CityModelTests(WayfareTestCase):
    def test_str_is_the_name(self):
        self.assertEqual(str(City.objects.create(name="Paris")), "Paris")

    def test_budget_defaults_to_budget(self):
        self.assertEqual(City.objects.create(name="Paris").budget, Profile.UserPreference.BUDGET)

    def test_names_are_unique(self):
        City.objects.create(name="Paris")
        with self.assertRaises(IntegrityError):
            City.objects.create(name="Paris")

    def test_known_for_interests(self):
        food = Intrests.objects.create(intrests="food")
        city = City.objects.create(name="Paris")
        city.known_for.add(food)
        self.assertQuerySetEqual(city.known_for.all(), [food])


class AirportModelTests(WayfareTestCase):
    def setUp(self):
        self.city = City.objects.create(name="Los Angeles")

    def test_str_shows_code_name_and_city(self):
        airport = Airport.objects.create(code="LAX", name="Los Angeles International", city=self.city)
        self.assertEqual(str(airport), "LAX — Los Angeles International — Los Angeles")

    def test_str_without_city(self):
        # Fails today: prints "XXX — Nowhere Airport — None".
        airport = Airport.objects.create(code="XXX", name="Nowhere Airport")
        self.assertEqual(str(airport), "XXX — Nowhere Airport")

    def test_flights_defaults_to_zero(self):
        self.assertEqual(Airport.objects.create(code="LAX", name="LAX").flights, 0)

    def test_codes_are_unique(self):
        Airport.objects.create(code="LAX", name="One")
        with self.assertRaises(IntegrityError):
            Airport.objects.create(code="LAX", name="Two")

    def test_deleting_city_keeps_airport(self):
        airport = Airport.objects.create(code="LAX", name="LAX", city=self.city)
        self.city.delete()
        airport.refresh_from_db()
        self.assertIsNone(airport.city)

    def test_city_airports_related_name(self):
        airport = Airport.objects.create(code="LAX", name="LAX", city=self.city)
        self.assertQuerySetEqual(self.city.airports.all(), [airport])


class MigrationTests(WayfareTestCase):
    def test_models_match_migrations(self):
        # Fails (SystemExit) if a model changed without a migration.
        call_command("makemigrations", "wayfare", "--check", "--dry-run", verbosity=0)


class FixtureTests(WayfareTestCase):
    @classmethod
    def setUpTestData(cls):
        # Cities refer to interests and airports to cities, so load in that order.
        call_command("loaddata", "intrests_fixture", "cities_fixture", "airports_fixture", verbosity=0)

    def test_fixtures_load(self):
        self.assertTrue(Intrests.objects.exists())
        self.assertTrue(City.objects.exists())
        self.assertTrue(Airport.objects.exists())

    def test_every_airport_code_passes_the_form_validator(self):
        # Picking an airport puts its code in a field checked by
        # AIRPORT_CODE_VALIDATOR, so a code it rejects can never be searched.
        bad = [code for code in Airport.objects.values_list("code", flat=True)
               if not re.fullmatch(r"[A-Z]{3}", code)]
        self.assertEqual(bad, [])

    def test_no_blank_names(self):
        self.assertFalse(Airport.objects.filter(name__regex=r"^\s*$").exists())
        self.assertFalse(City.objects.filter(name__regex=r"^\s*$").exists())
        self.assertFalse(Intrests.objects.filter(intrests__regex=r"^\s*$").exists())


# --- Signals, app config, admin -------------------------------------------

class SignalTests(WayfareTestCase):
    def test_new_user_gets_a_profile(self):
        user = User.objects.create_user(username="new", email="new@example.com")
        self.assertTrue(Profile.objects.filter(author=user).exists())

    def test_saving_an_existing_user_adds_no_profile(self):
        user = User.objects.create_user(username="new", email="new@example.com")
        user.first_name = "Changed"
        user.save()
        self.assertEqual(Profile.objects.filter(author=user).count(), 1)


class AppConfigTests(SimpleTestCase):
    def test_app_config(self):
        config = apps.get_app_config("wayfare")
        self.assertIsInstance(config, WayfareConfig)
        self.assertEqual(config.default_auto_field, "django.db.models.BigAutoField")


@skipUnless(apps.is_installed("django.contrib.admin"), "admin is turned off (ADMIN=0)")
class AdminTests(SimpleTestCase):
    def test_models_are_registered(self):
        from django.contrib import admin
        for model in (Intrests, Profile, City, Airport):
            with self.subTest(model=model.__name__):
                self.assertTrue(admin.site.is_registered(model))


# --- URLs ------------------------------------------------------------------

class UrlTests(SimpleTestCase):
    def test_named_urls(self):
        expected = {
            "after_login": ("/after_login", views.after_login),
            "profile": ("/profile", views.profile),
            "edit_profile": ("/make_profile", views.edit_profile),
            "search": ("/search", views.search),
            "form_validate": ("/form_validate", views.form_validate),
            "build_flights_url": ("/build_flights_url", views.build_flights_url),
            "airport_search": ("/api/airports/search", views.airport_search),
        }
        for name, (path, view) in expected.items():
            with self.subTest(name=name):
                self.assertEqual(reverse(name), path)
                self.assertEqual(resolve(path).func, view)

    def test_allauth_urls_are_included(self):
        self.assertEqual(reverse("account_login"), "/accounts/login/")

    def test_widgets_post_to_the_right_urls(self):
        # forms.py hard-codes these paths in htmx attributes.
        self.assertEqual(DATE_PICKER_ATTRS["hx-post"], reverse("search"))
        self.assertEqual(
            OneWayForm().fields["departure_id"].widget.attrs["hx-post"], reverse("airport_search")
        )


# --- Validators ------------------------------------------------------------

class ValidatorAssertions:
    def assertValid(self, validator, value):
        try:
            validator(value)
        except ValidationError:
            self.fail(f"{value!r} should be valid")

    def assertInvalid(self, validator, value):
        with self.assertRaises(ValidationError, msg=f"{value!r} should be invalid"):
            validator(value)


class ValidatorTests(ValidatorAssertions, SimpleTestCase):
    def test_airport_codes(self):
        for value in ("LAX", "LAX,BUR", ",".join(["LAX"] * 10)):
            with self.subTest(value=value):
                self.assertValid(AIRPORT_CODE_VALIDATOR, value)
        for value in ("", "lax", "LA", "LAXX", "LAX,", ",LAX", "LAX, BUR", "LA1", ",".join(["LAX"] * 11)):
            with self.subTest(value=value):
                self.assertInvalid(AIRPORT_CODE_VALIDATOR, value)

    def test_time_ranges(self):
        for value in ("4,18", "0,23", "0,0", "4,18,3,19"):
            with self.subTest(value=value):
                self.assertValid(TIME_RANGE_VALIDATOR, value)
        for value in ("4", "4,24", "24,4", "04,18", "4,18,3", "4,18,3,19,1", "4-18", "a,b", " 4,18"):
            with self.subTest(value=value):
                self.assertInvalid(TIME_RANGE_VALIDATOR, value)

    def test_layover_durations(self):
        for value in ("90,330", "0,0", "9999,9999"):
            with self.subTest(value=value):
                self.assertValid(LAYOVER_DURATION_VALIDATOR, value)
        for value in ("90", "90,", "10000,1", "1,10000", "a,b", "-1,5", "90,330,1"):
            with self.subTest(value=value):
                self.assertInvalid(LAYOVER_DURATION_VALIDATOR, value)

    def test_search_dates(self):
        for value in (today(), future(1), today() + MAX_SEARCH_AHEAD):
            with self.subTest(value=value):
                self.assertValid(_validate_search_date, value)
        for value in (future(-1), today() + MAX_SEARCH_AHEAD + datetime.timedelta(days=1)):
            with self.subTest(value=value):
                self.assertInvalid(_validate_search_date, value)


# --- Date helpers ----------------------------------------------------------

class LimitTripDatesTests(SimpleTestCase):
    def attrs(self, form, name):
        return form.fields[name].widget.attrs

    def test_no_dates_limits_to_today_through_a_year(self):
        form = ReturnForm()
        limit_trip_dates([form])
        for name in ("outbound_date", "return_date"):
            self.assertEqual(self.attrs(form, name)["min"], today().isoformat())
            self.assertEqual(self.attrs(form, name)["max"], (today() + MAX_SEARCH_AHEAD).isoformat())

    def test_dates_limit_each_other(self):
        form = ReturnForm({"outbound_date": future(5).isoformat(), "return_date": future(9).isoformat()})
        limit_trip_dates([form])
        self.assertEqual(self.attrs(form, "outbound_date")["max"], future(9).isoformat())
        self.assertEqual(self.attrs(form, "return_date")["min"], future(5).isoformat())

    def test_reads_initial_values_of_unbound_forms(self):
        form = ReturnForm(initial={"outbound_date": future(5).isoformat()})
        limit_trip_dates([form])
        self.assertEqual(self.attrs(form, "return_date")["min"], future(5).isoformat())

    def test_ignores_values_that_are_not_dates(self):
        form = ReturnForm({"outbound_date": "not-a-date", "return_date": ""})
        limit_trip_dates([form])
        self.assertEqual(self.attrs(form, "return_date")["min"], today().isoformat())
        self.assertEqual(self.attrs(form, "outbound_date")["max"], (today() + MAX_SEARCH_AHEAD).isoformat())

    def test_min_is_never_before_today(self):
        form = ReturnForm({"outbound_date": future(-5).isoformat()})
        limit_trip_dates([form])
        self.assertEqual(self.attrs(form, "return_date")["min"], today().isoformat())

    def test_limits_run_across_multi_city_stops(self):
        main = MultiCityMainForm({"outbound_date": future(3).isoformat()})
        first = MultiCityInfo({"form-0-outbound_date": future(6).isoformat()}, prefix="form-0")
        second = MultiCityInfo({"form-1-outbound_date": future(9).isoformat()}, prefix="form-1")
        limit_trip_dates([main, first, second])
        self.assertEqual(self.attrs(main, "outbound_date")["max"], future(6).isoformat())
        self.assertEqual(self.attrs(first, "outbound_date")["min"], future(3).isoformat())
        self.assertEqual(self.attrs(first, "outbound_date")["max"], future(9).isoformat())
        self.assertEqual(self.attrs(second, "outbound_date")["min"], future(6).isoformat())

    def test_does_not_change_other_forms(self):
        limit_trip_dates([OneWayForm({"outbound_date": future(5).isoformat()})])
        self.assertNotIn("min", DATE_PICKER_ATTRS)
        self.assertNotIn("min", OneWayForm().fields["outbound_date"].widget.attrs)


class CheckTripDateOrderTests(SimpleTestCase):
    def valid(self, form):
        self.assertTrue(form.is_valid(), form.errors)
        return form

    def stop(self, index, days):
        prefix = f"form-{index}"
        data = {f"{prefix}-{name}": value for name, value in stop_data("CDG", days).items()}
        return self.valid(MultiCityInfo(data, prefix=prefix))

    def test_dates_in_order(self):
        form = self.valid(ReturnForm(return_data()))
        self.assertTrue(check_trip_date_order([form]))
        self.assertFalse(form.errors)

    def test_same_day_is_in_order(self):
        day = future(5).isoformat()
        form = self.valid(ReturnForm(return_data(outbound_date=day, return_date=day)))
        self.assertTrue(check_trip_date_order([form]))

    def test_return_before_outbound(self):
        form = self.valid(ReturnForm(return_data(outbound_date=future(10).isoformat(), return_date=future(5).isoformat())))
        self.assertFalse(check_trip_date_order([form]))
        self.assertIn(f"{future(10):%d/%m/%Y}", form.errors["return_date"][0])
        self.assertNotIn("outbound_date", form.errors)

    def test_stop_before_main_outbound(self):
        main = self.valid(MultiCityMainForm(multi_city_main_data(outbound_date=future(10).isoformat())))
        stop = self.stop(0, 5)
        self.assertFalse(check_trip_date_order([main, stop]))
        self.assertIn("outbound_date", stop.errors)

    def test_later_dates_compare_with_last_date_in_order(self):
        main = self.valid(MultiCityMainForm(multi_city_main_data(outbound_date=future(10).isoformat())))
        early = self.stop(0, 5)   # before main: error
        middle = self.stop(1, 7)  # still before main: error, not compared with 5
        self.assertFalse(check_trip_date_order([main, early, middle]))
        self.assertIn("outbound_date", early.errors)
        self.assertIn("outbound_date", middle.errors)

    def test_skips_missing_dates(self):
        invalid = ReturnForm(return_data(outbound_date="nope", return_date=future(5).isoformat()))
        invalid.is_valid()
        self.assertTrue(check_trip_date_order([invalid]))


# --- Forms -----------------------------------------------------------------

class RequiredLabelTests(SimpleTestCase):
    def test_required_labels_get_required_class(self):
        form = OneWayForm()
        self.assertIn('class="required"', form["departure_id"].label_tag())
        self.assertNotIn('class="required"', form["layovers"].label_tag())


class ProfileFormTests(WayfareTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="traveller", email="traveller@example.com")
        self.food = Intrests.objects.create(intrests="food")

    def test_fields_and_widgets(self):
        form = ProfileForm()
        self.assertEqual(list(form.fields), ["intrests", "type"])
        self.assertEqual(form.fields["intrests"].widget.__class__.__name__, "CheckboxSelectMultiple")
        self.assertEqual(form.fields["type"].label, "Travel type")

    def test_saves_interests_and_type(self):
        form = ProfileForm({"intrests": [self.food.pk], "type": "LUXURY"}, instance=self.user.profile)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        profile = Profile.objects.get(author=self.user)
        self.assertEqual(profile.type, "LUXURY")
        self.assertQuerySetEqual(profile.intrests.all(), [self.food])

    def test_everything_is_optional(self):
        self.assertTrue(ProfileForm({}, instance=self.user.profile).is_valid())

    def test_rejects_unknown_type_and_interest(self):
        form = ProfileForm({"intrests": [9999], "type": "CHEAP"}, instance=self.user.profile)
        self.assertFalse(form.is_valid())
        self.assertIn("type", form.errors)
        self.assertIn("intrests", form.errors)


class TripTypeFormTests(SimpleTestCase):
    def test_trip_types(self):
        for value in ("1", "2", "3"):
            with self.subTest(value=value):
                self.assertTrue(TripTypeForm({"type": value}).is_valid())
        for value in ("", "4"):
            with self.subTest(value=value):
                self.assertFalse(TripTypeForm({"type": value}).is_valid())

    def test_matches_views_trip_forms(self):
        choices = {value for value, _ in TripTypeForm().fields["type"].choices}
        self.assertEqual(choices, set(views.TRIP_FORMS))


class OneWayFormTests(SimpleTestCase):
    def test_valid(self):
        form = OneWayForm(one_way_data(outbound_time_range="4,18", layover_duration="90,330"))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["outbound_date"], future(10))

    def test_required_fields(self):
        form = OneWayForm({})
        self.assertFalse(form.is_valid())
        self.assertEqual(
            set(form.errors), {"departure_id", "arrival_id", "travel_class", "outbound_date"}
        )

    def test_filters_are_optional(self):
        form = OneWayForm(one_way_data(layovers=""))
        self.assertTrue(form.is_valid(), form.errors)

    def test_several_airports(self):
        self.assertTrue(OneWayForm(one_way_data(departure_id="LAX,BUR")).is_valid())

    def test_rejects_bad_values(self):
        bad = {
            "departure_id": "lax",
            "arrival_id": "JFK,",
            "travel_class": "9",
            "outbound_date": future(-1).isoformat(),
            "layovers": "9",
            "outbound_time_range": "4,25",
            "layover_duration": "90",
        }
        for name, value in bad.items():
            with self.subTest(field=name):
                form = OneWayForm(one_way_data(**{name: value}))
                self.assertFalse(form.is_valid())
                self.assertIn(name, form.errors)

    def test_only_iso_dates(self):
        form = OneWayForm(one_way_data(outbound_date=future(10).strftime("%d/%m/%Y")))
        self.assertIn("outbound_date", form.errors)

    def test_max_lengths(self):
        form = OneWayForm(one_way_data(
            departure_id=",".join(["LAX"] * 11),
            outbound_time_range="1,2,3,4,5,6,7,8,9",
            layover_duration="1234567890123",
        ))
        self.assertTrue({"departure_id", "outbound_time_range", "layover_duration"} <= set(form.errors))

    def test_airport_fields_point_at_their_results(self):
        fields = OneWayForm().fields
        self.assertEqual(fields["departure_id"].widget.attrs["hx-target"], "#departure-results")
        self.assertEqual(fields["arrival_id"].widget.attrs["hx-target"], "#arrival-results")

    def test_has_no_return_fields(self):
        self.assertNotIn("return_date", OneWayForm().fields)
        self.assertNotIn("return_time_range", OneWayForm().fields)


class ReturnFormTests(SimpleTestCase):
    def test_valid(self):
        form = ReturnForm(return_data(return_time_range="3,19"))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["return_date"], future(20))

    def test_return_date_required(self):
        self.assertIn("return_date", ReturnForm(return_data(return_date="")).errors)

    def test_rejects_bad_return_values(self):
        for name, value in {"return_date": future(-1).isoformat(), "return_time_range": "25,1"}.items():
            with self.subTest(field=name):
                self.assertIn(name, ReturnForm(return_data(**{name: value})).errors)


class AmountOfStopsFormTests(SimpleTestCase):
    def test_coerces_to_int(self):
        form = AmountOfStopsForm({"amount_of_stops": "2"})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["amount_of_stops"], 2)

    def test_one_to_three_only(self):
        for value in ("0", "4", "", "two"):
            with self.subTest(value=value):
                self.assertFalse(AmountOfStopsForm({"amount_of_stops": value}).is_valid())


class MultiCityMainFormTests(SimpleTestCase):
    def test_valid(self):
        form = MultiCityMainForm(multi_city_main_data(return_time_range="4,18"))
        self.assertTrue(form.is_valid(), form.errors)

    def test_required_fields(self):
        self.assertEqual(
            set(MultiCityMainForm({}).errors), {"departure_id", "travel_class", "outbound_date"}
        )

    def test_has_no_arrival(self):
        self.assertNotIn("arrival_id", MultiCityMainForm().fields)


class MultiCityInfoTests(SimpleTestCase):
    def test_valid(self):
        form = MultiCityInfo(stop_data("CDG", 12, "8,20"))
        self.assertTrue(form.is_valid(), form.errors)

    def test_required_fields(self):
        self.assertEqual(set(MultiCityInfo({}).errors), {"stop_id", "outbound_date"})

    def test_rejects_bad_values(self):
        form = MultiCityInfo({"stop_id": "cdg", "outbound_date": future(-1).isoformat(), "outbound_time_range": "x"})
        self.assertEqual(set(form.errors), {"stop_id", "outbound_date", "outbound_time_range"})

    def test_results_target_is_relative(self):
        # Each stop has its own results box, so the target can't be an id.
        self.assertEqual(
            MultiCityInfo().fields["stop_id"].widget.attrs["hx-target"], "next .departure-results"
        )


class MultiStopFormSetTests(SimpleTestCase):
    def test_exact_number_of_stops(self):
        formset = MultiStopFormSet(formset_data([stop_data("CDG", 12), stop_data("FCO", 14)]), expected=2)
        self.assertTrue(formset.is_valid(), formset.errors)

    def test_without_expected_any_number_is_fine(self):
        formset = MultiStopFormSet(formset_data([stop_data("CDG", 12)]))
        self.assertTrue(formset.is_valid())

    def test_too_few_forms(self):
        formset = MultiStopFormSet(formset_data([stop_data("CDG", 12)]), expected=2)
        self.assertFalse(formset.is_valid())
        self.assertIn("exactly 2", formset.non_form_errors()[0])

    def test_blank_form_does_not_count(self):
        blank = {"stop_id": "", "outbound_date": "", "outbound_time_range": ""}
        formset = MultiStopFormSet(formset_data([stop_data("CDG", 12), blank]), expected=2)
        self.assertFalse(formset.is_valid())
        self.assertIn("exactly 2", formset.non_form_errors()[0])

    def test_field_errors_skip_the_count_check(self):
        formset = MultiStopFormSet(formset_data([stop_data("cdg", 12)]), expected=2)
        self.assertFalse(formset.is_valid())
        self.assertFalse(formset.non_form_errors())
        self.assertIn("stop_id", formset.errors[0])

    def test_at_most_three(self):
        stops = [stop_data("CDG", 10 + i) for i in range(4)]
        formset = MultiStopFormSet(formset_data(stops))
        self.assertFalse(formset.is_valid())
        self.assertTrue(formset.non_form_errors())

    def test_missing_management_form(self):
        formset = MultiStopFormSet({}, expected=1)
        self.assertFalse(formset.is_valid())


# --- View helpers ----------------------------------------------------------

class TripParamsTests(SimpleTestCase):
    def test_one_way(self):
        form = SimpleNamespace(cleaned_data={
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "travel_class": "2",
            "outbound_date": future(10),
            "layovers": "1",
            "outbound_time_range": "4,18",
            "layover_duration": "90,330",
        })
        self.assertEqual(views._trip_params(views.ONE_WAY, form), {
            "engine": "google_flights",
            "type": "2",
            "travel_class": "2",
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "outbound_date": future(10),
            "stops": "1",
            "outbound_times": "4,18",
            "layover_duration": "90,330",
        })

    def test_drops_empty_values(self):
        form = SimpleNamespace(cleaned_data={
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "travel_class": "1",
            "outbound_date": future(10),
            "layovers": "",
            "outbound_time_range": "",
            "layover_duration": "",
        })
        params = views._trip_params(views.ONE_WAY, form)
        for name in ("stops", "outbound_times", "layover_duration", "return_date", "return_times"):
            self.assertNotIn(name, params)

    def test_round_trip(self):
        form = SimpleNamespace(cleaned_data={
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "travel_class": "1",
            "outbound_date": future(10),
            "return_date": future(20),
            "layovers": "0",
            "outbound_time_range": "",
            "return_time_range": "3,19",
            "layover_duration": "",
        })
        params = views._trip_params("1", form)
        self.assertEqual(params["type"], "1")
        self.assertEqual(params["return_date"], future(20))
        self.assertEqual(params["return_times"], "3,19")
        self.assertEqual(params["stops"], "0")

    def multi_city(self, return_time_range="", stops=()):
        main = SimpleNamespace(cleaned_data={
            "departure_id": "LHR",
            "travel_class": "3",
            "outbound_date": future(10),
            "return_time_range": return_time_range,
        })
        stop_forms = [
            SimpleNamespace(cleaned_data={"stop_id": code, "outbound_date": future(days), "outbound_time_range": times})
            for code, days, times in stops
        ]
        params = views._trip_params(views.MULTI_CITY, main, stop_forms)
        return params, json.loads(params["multi_city_json"])

    def test_multi_city_goes_round_and_back_home(self):
        params, legs = self.multi_city(stops=[("CDG", 12, "8,20"), ("FCO", 14, "")])
        self.assertEqual(params["engine"], "google_flights")
        self.assertEqual(params["type"], views.MULTI_CITY)
        self.assertEqual(params["travel_class"], "3")
        self.assertNotIn("departure_id", params)
        self.assertEqual(legs, [
            {"departure_id": "LHR", "arrival_id": "CDG", "date": future(10).isoformat()},
            {"departure_id": "CDG", "arrival_id": "FCO", "date": future(12).isoformat(), "times": "8,20"},
            {"departure_id": "FCO", "arrival_id": "LHR", "date": future(14).isoformat()},
        ])

    def test_multi_city_return_time_range_is_for_the_flight_home(self):
        _, legs = self.multi_city(return_time_range="4,18", stops=[("CDG", 12, "8,20")])
        self.assertEqual(legs[-1]["times"], "4,18")
        self.assertNotIn("times", legs[0])


class BookingTicketsTests(SimpleTestCase):
    def test_get_link(self):
        options = [{"together": {
            "book_with": "Airline",
            "price": 300,
            "booking_request": {"url": "https://example.com/book?a=1&b="},
        }}]
        self.assertEqual(views._booking_tickets(options), [{
            "book_with": "Airline",
            "price": 300,
            "booking_request": {"url": "https://example.com/book?a=1&b="},
            "part": "together",
            "url": "https://example.com/book?a=1&b=",
            "method": "get",
            "fields": [("a", "1"), ("b", "")],
        }])

    def test_post_link(self):
        options = [{"together": {"booking_request": {
            "url": "https://example.com/book?ignored=1", "post_data": "token=abc&x=",
        }}}]
        (ticket,) = views._booking_tickets(options)
        self.assertEqual(ticket["method"], "post")
        self.assertEqual(ticket["fields"], [("token", "abc"), ("x", "")])

    def test_separate_tickets_each_way(self):
        options = [{"departing": {"book_with": "A"}, "returning": {"book_with": "B"}}]
        tickets = views._booking_tickets(options)
        self.assertEqual([t["part"] for t in tickets], ["departing", "returning"])
        self.assertEqual([t["book_with"] for t in tickets], ["A", "B"])

    def test_missing_link(self):
        (ticket,) = views._booking_tickets([{"together": {"book_with": "A"}}])
        self.assertEqual((ticket["url"], ticket["method"], ticket["fields"]), ("", "get", []))

    def test_skips_empty_parts(self):
        self.assertEqual(views._booking_tickets([{}, {"together": None}, {"departing": {}}]), [])


@override_settings(SERPAPI_KEY=FAKE_SERPAPI_KEY)
class CallSerpapiTests(SimpleTestCase):
    url = f"{views.SERPAPI_URL}?engine=google_flights&type=2"

    @patch("wayfare.views.requests.get")
    def test_returns_json_and_sends_key_separately(self, get):
        get.return_value.json.return_value = {"best_flights": []}
        self.assertEqual(views.call_serpapi(self.url), {"best_flights": []})
        get.assert_called_once_with(
            self.url, params={"api_key": FAKE_SERPAPI_KEY}, timeout=views.SERPAPI_TIMEOUT
        )
        get.return_value.raise_for_status.assert_called_once()

    def assertFailsQuietly(self, get, status):
        with self.assertLogs("wayfare.views", level="ERROR") as logs:
            result = views.call_serpapi(self.url)
        self.assertEqual(set(result), {"error"})
        (message,) = logs.output
        self.assertIn(f"status {status}", message)
        self.assertNotIn(FAKE_SERPAPI_KEY, message)
        self.assertNotIn("serpapi.com", message)

    @patch("wayfare.views.requests.get")
    def test_http_error(self, get):
        response = MagicMock(status_code=401)
        get.return_value.raise_for_status.side_effect = requests.HTTPError(
            f"401 for {self.url}&api_key={FAKE_SERPAPI_KEY}", response=response
        )
        self.assertFailsQuietly(get, 401)

    @patch("wayfare.views.requests.get")
    def test_connection_error(self, get):
        get.side_effect = requests.ConnectionError(f"can't reach {self.url}")
        self.assertFailsQuietly(get, None)

    @patch("wayfare.views.requests.get")
    def test_timeout(self, get):
        get.side_effect = requests.Timeout()
        self.assertFailsQuietly(get, None)

    @patch("wayfare.views.requests.get")
    def test_bad_json(self, get):
        get.return_value.json.side_effect = requests.exceptions.JSONDecodeError("bad", "doc", 0)
        self.assertFailsQuietly(get, None)


class SearchResultsTests(WayfareTestCase):
    def request(self, **headers):
        request = RequestFactory().post("/build_flights_url", headers=headers)
        request.user = User.objects.create_user(username="traveller", email="traveller@example.com")
        return request

    def test_whole_page_for_a_new_search(self):
        with self.assertTemplateUsed("wayfare/results.html"):
            response = views.search_results(self.request(), [], None)
        self.assertContains(response, "<html")

    def test_just_the_list_for_htmx(self):
        with self.assertTemplateUsed("wayfare/flights.html"):
            response = views.search_results(self.request(**{"HX-Request": "true"}), [], None)
        self.assertNotContains(response, "<html")

    def test_shows_error(self):
        response = views.search_results(self.request(), [], "No flights here")
        self.assertContains(response, "No flights here")


# --- Views -----------------------------------------------------------------

class LoginRequiredTests(WayfareTestCase):
    def test_views_redirect_to_login(self):
        for name in ("after_login", "profile", "edit_profile", "search", "form_validate",
                     "build_flights_url", "airport_search"):
            with self.subTest(view=name):
                response = self.client.post(reverse(name))
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith("/accounts/login/"))


class AfterLoginViewTests(LoggedInTestCase):
    def test_new_user_fills_in_profile(self):
        response = self.client.get(reverse("after_login"))
        self.assertRedirects(response, reverse("edit_profile"), fetch_redirect_response=False)

    def test_user_with_interests_sees_profile(self):
        self.user.profile.intrests.add(Intrests.objects.create(intrests="food"))
        response = self.client.get(reverse("after_login"))
        self.assertRedirects(response, reverse("profile"), fetch_redirect_response=False)

    def test_user_without_profile_fills_it_in(self):
        Profile.objects.filter(author=self.user).delete()
        response = self.client.get(reverse("after_login"))
        self.assertRedirects(response, reverse("edit_profile"), fetch_redirect_response=False)


class ProfileViewTests(LoggedInTestCase):
    def test_shows_profile(self):
        self.user.profile.intrests.add(Intrests.objects.create(intrests="food"))
        response = self.client.get(reverse("profile"))
        self.assertTemplateUsed(response, "wayfare/profile.html")
        self.assertEqual(response.context["profile"], self.user.profile)
        self.assertContains(response, "traveller@example.com")
        self.assertContains(response, "Budget")
        self.assertContains(response, "food")

    def test_no_interests(self):
        self.assertContains(self.client.get(reverse("profile")), "None chosen")

    def test_creates_missing_profile(self):
        Profile.objects.filter(author=self.user).delete()
        self.assertEqual(self.client.get(reverse("profile")).status_code, 200)
        self.assertTrue(Profile.objects.filter(author=self.user).exists())


class EditProfileViewTests(LoggedInTestCase):
    def setUp(self):
        super().setUp()
        self.food = Intrests.objects.create(intrests="food")

    def test_shows_form(self):
        response = self.client.get(reverse("edit_profile"))
        self.assertTemplateUsed(response, "wayfare/edit_profile.html")
        self.assertIsInstance(response.context["form"], ProfileForm)
        self.assertEqual(response.context["form"].instance, self.user.profile)

    def test_saves_and_redirects(self):
        response = self.client.post(reverse("edit_profile"), {"intrests": [self.food.pk], "type": "COMFORT"})
        self.assertRedirects(response, reverse("profile"), fetch_redirect_response=False)
        profile = Profile.objects.get(author=self.user)
        self.assertEqual(profile.type, "COMFORT")
        self.assertQuerySetEqual(profile.intrests.all(), [self.food])

    def test_invalid_shows_errors(self):
        response = self.client.post(reverse("edit_profile"), {"type": "CHEAP"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("type", response.context["form"].errors)
        self.assertEqual(Profile.objects.get(author=self.user).type, "BUDGET")

    def test_creates_missing_profile(self):
        Profile.objects.filter(author=self.user).delete()
        self.assertEqual(self.client.get(reverse("edit_profile")).status_code, 200)
        self.assertTrue(Profile.objects.filter(author=self.user).exists())


class SearchViewTests(LoggedInTestCase):
    def search(self, **data):
        return self.client.post(reverse("search"), data)

    def test_starts_on_one_way(self):
        response = self.client.get(reverse("search"))
        self.assertTemplateUsed(response, "wayfare/search.html")
        self.assertTemplateUsed(response, "wayfare/one_way.html")
        self.assertEqual(response.context["trip_type"], views.ONE_WAY)
        self.assertIsInstance(response.context["trip_form"], OneWayForm)

    def test_each_trip_type_gets_its_form(self):
        for trip_type, (form_class, template) in views.TRIP_FORMS.items():
            with self.subTest(trip_type=trip_type):
                response = self.search(type=trip_type)
                self.assertTemplateUsed(response, template)
                self.assertIsInstance(response.context["trip_form"], form_class)
                self.assertEqual(response.context["trip_template"], template)

    def test_unknown_trip_type_falls_back_to_one_way(self):
        response = self.search(type="9")
        self.assertEqual(response.context["trip_type"], views.ONE_WAY)

    def test_keeps_typed_values_without_errors(self):
        response = self.search(type=views.ONE_WAY, departure_id="LAX", arrival_id="bad")
        trip_form = response.context["trip_form"]
        self.assertFalse(trip_form.is_bound)
        self.assertEqual(trip_form.initial["departure_id"], "LAX")
        self.assertContains(response, 'value="LAX"')
        self.assertNotContains(response, "errorlist")

    def test_picked_airport_replaces_typed_text(self):
        response = self.search(type=views.ONE_WAY, departure_id="bu", picked_field="departure_id", picked_code="BUR")
        self.assertEqual(response.context["trip_form"].initial["departure_id"], "BUR")

    def test_picked_airport_keeps_earlier_codes(self):
        response = self.search(type=views.ONE_WAY, departure_id="LAX, bu", picked_field="departure_id", picked_code="BUR")
        self.assertEqual(response.context["trip_form"].initial["departure_id"], "LAX,BUR")

    def test_pick_for_a_field_not_sent_is_ignored(self):
        response = self.search(type=views.ONE_WAY, picked_field="arrival_id", picked_code="BUR")
        self.assertNotIn("arrival_id", response.context["trip_form"].initial)

    def test_pick_without_code_is_ignored(self):
        response = self.search(type=views.ONE_WAY, departure_id="bu", picked_field="departure_id")
        self.assertEqual(response.context["trip_form"].initial["departure_id"], "bu")

    def test_dates_are_limited(self):
        response = self.search(type="1", outbound_date=future(5).isoformat())
        attrs = response.context["trip_form"].fields["return_date"].widget.attrs
        self.assertEqual(attrs["min"], future(5).isoformat())

    def test_multi_city_starts_with_one_stop(self):
        response = self.search(type=views.MULTI_CITY)
        self.assertEqual(response.context["amount_of_stops"], 1)
        self.assertEqual(len(response.context["stop_formset"].forms), 1)
        self.assertFalse(response.context["stops_form"].is_bound)
        self.assertTemplateUsed(response, "wayfare/amount_of_stops.html")

    def test_multi_city_number_of_stops(self):
        response = self.search(type=views.MULTI_CITY, amount_of_stops="3")
        self.assertEqual(response.context["amount_of_stops"], 3)
        self.assertEqual(len(response.context["stop_formset"].forms), 3)
        self.assertContains(response, 'name="amount_of_stops" value="3"')

    def test_multi_city_bad_number_of_stops(self):
        response = self.search(type=views.MULTI_CITY, amount_of_stops="9")
        self.assertEqual(response.context["amount_of_stops"], 1)

    def test_multi_city_keeps_stops(self):
        response = self.search(**{"type": views.MULTI_CITY, "amount_of_stops": "2", "form-1-stop_id": "FCO"})
        forms = response.context["stop_formset"].forms
        self.assertEqual(forms[0].initial["stop_id"], "")
        self.assertEqual(forms[1].initial["stop_id"], "FCO")

    def test_multi_city_picked_airport_for_a_stop(self):
        response = self.search(**{
            "type": views.MULTI_CITY,
            "form-0-stop_id": "pa",
            "picked_field": "form-0-stop_id",
            "picked_code": "CDG",
        })
        self.assertEqual(response.context["stop_formset"].forms[0].initial["stop_id"], "CDG")


@patch("wayfare.views.call_serpapi", return_value={"best_flights": [], "other_flights": []})
class FormValidateViewTests(LoggedInTestCase):
    def validate(self, data):
        return self.client.post(reverse("form_validate"), data)

    def sent_params(self, call_serpapi):
        call_serpapi.assert_called_once()
        return serpapi_url_params(call_serpapi.call_args.args[0])

    def test_without_trip_type_goes_back_to_search(self, call_serpapi):
        for data in ({}, {"type": "9"}):
            with self.subTest(data=data):
                response = self.validate(data)
                self.assertRedirects(response, reverse("search"), fetch_redirect_response=False)
        call_serpapi.assert_not_called()

    def test_get_goes_back_to_search(self, call_serpapi):
        response = self.client.get(reverse("form_validate"))
        self.assertRedirects(response, reverse("search"), fetch_redirect_response=False)

    def test_one_way(self, call_serpapi):
        response = self.validate({"type": views.ONE_WAY, **one_way_data(outbound_time_range="4,18")})
        self.assertTemplateUsed(response, "wayfare/results.html")
        self.assertEqual(self.sent_params(call_serpapi), {
            "engine": "google_flights",
            "type": views.ONE_WAY,
            "travel_class": "1",
            "departure_id": "LAX",
            "arrival_id": "JFK",
            "outbound_date": future(10).isoformat(),
            "stops": "0",
            "outbound_times": "4,18",
        })

    def test_round_trip(self, call_serpapi):
        self.validate({"type": "1", **return_data()})
        params = self.sent_params(call_serpapi)
        self.assertEqual(params["type"], "1")
        self.assertEqual(params["return_date"], future(20).isoformat())

    def test_invalid_form_shows_errors(self, call_serpapi):
        response = self.validate({"type": views.ONE_WAY, **one_way_data(departure_id="lax")})
        self.assertTemplateUsed(response, "wayfare/search.html")
        self.assertIn("departure_id", response.context["trip_form"].errors)
        call_serpapi.assert_not_called()

    def test_dates_out_of_order(self, call_serpapi):
        data = return_data(outbound_date=future(20).isoformat(), return_date=future(10).isoformat())
        response = self.validate({"type": "1", **data})
        self.assertIn("return_date", response.context["trip_form"].errors)
        call_serpapi.assert_not_called()

    def test_multi_city(self, call_serpapi):
        data = multi_city_post([stop_data("CDG", 12), stop_data("FCO", 14, "8,20")], return_time_range="4,18")
        response = self.validate(data)
        self.assertTemplateUsed(response, "wayfare/results.html")
        params = self.sent_params(call_serpapi)
        self.assertEqual(params["type"], views.MULTI_CITY)
        self.assertEqual(json.loads(params["multi_city_json"]), [
            {"departure_id": "LHR", "arrival_id": "CDG", "date": future(10).isoformat()},
            {"departure_id": "CDG", "arrival_id": "FCO", "date": future(12).isoformat()},
            {"departure_id": "FCO", "arrival_id": "LHR", "date": future(14).isoformat(), "times": "4,18"},
        ])

    def test_multi_city_without_number_of_stops(self, call_serpapi):
        data = multi_city_post([stop_data("CDG", 12)])
        del data["amount_of_stops"]
        response = self.validate(data)
        self.assertRedirects(response, reverse("search"), fetch_redirect_response=False)
        call_serpapi.assert_not_called()

    def test_multi_city_wrong_number_of_stops(self, call_serpapi):
        response = self.validate(multi_city_post([stop_data("CDG", 12)], amount=2))
        self.assertTemplateUsed(response, "wayfare/search.html")
        self.assertIn("exactly 2", response.context["stop_formset"].non_form_errors()[0])
        call_serpapi.assert_not_called()

    def test_multi_city_too_many_stop_forms(self, call_serpapi):
        stops = [stop_data("CDG", 10 + i) for i in range(4)]
        response = self.validate(multi_city_post(stops, amount=3))
        self.assertTrue(response.context["stop_formset"].non_form_errors())
        call_serpapi.assert_not_called()

    def test_multi_city_invalid_stop(self, call_serpapi):
        response = self.validate(multi_city_post([stop_data("cdg", 12)]))
        self.assertIn("stop_id", response.context["stop_formset"].forms[0].errors)
        call_serpapi.assert_not_called()

    def test_multi_city_stop_before_departure(self, call_serpapi):
        response = self.validate(multi_city_post([stop_data("CDG", 5)], outbound_date=future(10).isoformat()))
        self.assertIn("outbound_date", response.context["stop_formset"].forms[0].errors)
        call_serpapi.assert_not_called()

    def test_multi_city_missing_management_form(self, call_serpapi):
        data = multi_city_post([stop_data("CDG", 12)])
        del data["form-TOTAL_FORMS"]
        response = self.validate(data)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "wayfare/search.html")
        call_serpapi.assert_not_called()


@patch("wayfare.views.call_serpapi")
class BuildFlightsUrlViewTests(LoggedInTestCase):
    def pick(self, next_url, htmx=True):
        headers = {"HTTP_HX_REQUEST": "true"} if htmx else {}
        return self.client.post(reverse("build_flights_url"), {"next_url": next_url}, **headers)

    def test_get_not_allowed(self, call_serpapi):
        self.assertEqual(self.client.get(reverse("build_flights_url")).status_code, 405)

    def test_rejects_unsigned_or_edited_links(self, call_serpapi):
        signed = signed_flights_url(engine="google_flights", type="1", departure_token="abc")
        for next_url in ("", f"{views.SERPAPI_URL}?type=1", signed.replace("type=1", "type=3")):
            with self.subTest(next_url=next_url):
                self.assertEqual(self.pick(next_url).status_code, 400)
        call_serpapi.assert_not_called()

    def test_calls_serpapi_with_picked_link(self, call_serpapi):
        call_serpapi.return_value = {}
        self.pick(signed_flights_url(engine="google_flights", type="1", departure_token="abc"))
        call_serpapi.assert_called_once()
        self.assertEqual(serpapi_url_params(call_serpapi.call_args.args[0]), {
            "engine": "google_flights", "type": "1", "departure_token": "abc",
        })

    def test_gives_each_flight_its_own_link(self, call_serpapi):
        call_serpapi.return_value = {
            "best_flights": [{"price": 100, "departure_token": "next1"}],
            "other_flights": [{"price": 200, "booking_token": "book2"}, {"price": 300}],
        }
        response = self.pick(signed_flights_url(engine="google_flights", type="1", departure_token="abc"))
        self.assertTemplateUsed(response, "wayfare/flights.html")
        first, second, third = response.context["flights"]

        first_params = serpapi_url_params(views.flights_url_signer.unsign(first["next_url"]))
        self.assertEqual(first_params, {"engine": "google_flights", "type": "1", "departure_token": "next1"})

        second_params = serpapi_url_params(views.flights_url_signer.unsign(second["next_url"]))
        self.assertEqual(second_params, {"engine": "google_flights", "type": "1", "booking_token": "book2"})

        self.assertNotIn("next_url", third)
        self.assertContains(response, escape(first["next_url"]))
        self.assertContains(response, "disabled")

    def test_departure_token_wins_over_booking_token(self, call_serpapi):
        call_serpapi.return_value = {"best_flights": [{"departure_token": "d", "booking_token": "b"}]}
        response = self.pick(signed_flights_url(type="1", departure_token="abc"))
        (option,) = response.context["flights"]
        params = serpapi_url_params(views.flights_url_signer.unsign(option["next_url"]))
        self.assertEqual(params.get("departure_token"), "d")
        self.assertNotIn("booking_token", params)

    def test_page_never_contains_api_key(self, call_serpapi):
        call_serpapi.return_value = {"best_flights": [{"departure_token": "next1"}]}
        response = self.pick(signed_flights_url(type="1", departure_token="abc"))
        self.assertNotContains(response, FAKE_SERPAPI_KEY)

    def test_no_flights(self, call_serpapi):
        call_serpapi.return_value = {}
        self.assertContains(self.pick(signed_flights_url(type="1", departure_token="abc")), "No flights found.")

    def test_error(self, call_serpapi):
        call_serpapi.return_value = {"error": "Something went wrong"}
        response = self.pick(signed_flights_url(type="1", departure_token="abc"))
        self.assertContains(response, "Something went wrong")

    def test_whole_page_without_htmx(self, call_serpapi):
        call_serpapi.return_value = {}
        response = self.pick(signed_flights_url(type="1", departure_token="abc"), htmx=False)
        self.assertTemplateUsed(response, "wayfare/results.html")

    def test_booking_token_shows_sellers(self, call_serpapi):
        call_serpapi.return_value = {"booking_options": [{"together": {
            "book_with": "Airline", "price": 300,
            "booking_request": {"url": "https://example.com/book", "post_data": "token=xyz"},
        }}]}
        response = self.pick(signed_flights_url(type="1", booking_token="book1"))
        self.assertTemplateUsed(response, "wayfare/booking.html")
        self.assertEqual(len(response.context["tickets"]), 1)
        self.assertContains(response, 'action="https://example.com/book"')
        self.assertContains(response, 'method="post"')
        self.assertContains(response, 'name="token" value="xyz"')
        # These forms go to another site, so they mustn't carry our CSRF token.
        self.assertNotContains(response, "csrfmiddlewaretoken")

    def test_booking_without_options(self, call_serpapi):
        call_serpapi.return_value = {}
        response = self.pick(signed_flights_url(type="1", booking_token="book1"))
        self.assertContains(response, "No booking options found.")

    def test_booking_error(self, call_serpapi):
        call_serpapi.return_value = {"error": "Booking unavailable"}
        response = self.pick(signed_flights_url(type="1", booking_token="book1"))
        self.assertEqual(response.context["error"], "Booking unavailable")
        self.assertContains(response, "Booking unavailable")


class AirportSearchViewTests(LoggedInTestCase):
    def setUp(self):
        super().setUp()
        los_angeles = City.objects.create(name="Los Angeles")
        burbank = City.objects.create(name="Burbank")
        edinburgh = City.objects.create(name="Edinburgh")
        self.lax = Airport.objects.create(code="LAX", name="Los Angeles International", city=los_angeles, flights=1000)
        self.bur = Airport.objects.create(code="BUR", name="Hollywood Burbank Airport", city=burbank, flights=10)
        self.edi = Airport.objects.create(code="EDI", name="Edinburgh Airport", city=edinburgh, flights=500)

    def find(self, typed, field="departure_id"):
        return self.client.post(reverse("airport_search"), {field: typed}, HTTP_HX_TRIGGER_NAME=field)

    def found(self, typed, field="departure_id"):
        return list(self.find(typed, field).context["airports"])

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(reverse("airport_search")).status_code, 405)

    def test_matches_code_name_or_city(self):
        self.assertEqual(self.found("la"), [self.lax])
        self.assertEqual(self.found("international"), [self.lax])
        self.assertEqual(self.found("angeles"), [self.lax])

    def test_case_insensitive(self):
        self.assertEqual(self.found("LoS AnGeLeS"), [self.lax])

    def test_exact_code_first_then_busiest(self):
        # "bur" is BUR's code, and also in "Edinburgh", which has more flights.
        self.assertEqual(self.found("bur"), [self.bur, self.edi])
        self.assertEqual(self.found("airport"), [self.edi, self.bur])

    def test_same_flights_sorted_by_name(self):
        b = Airport.objects.create(code="ZZB", name="B Test Field", flights=5)
        a = Airport.objects.create(code="ZZA", name="A Test Field", flights=5)
        self.assertEqual(self.found("test field"), [a, b])

    def test_at_most_ten(self):
        for i in range(12):
            Airport.objects.create(code=f"T{i:02d}", name=f"Tiny {i}")
        self.assertEqual(len(self.found("tiny")), 10)

    def test_only_searches_last_code(self):
        # "bu" matches BUR's code and "Edinburgh", but nothing in LAX.
        self.assertEqual(self.found("LAX, bu"), [self.edi, self.bur])

    def test_nothing_typed(self):
        for typed in ("", "   ", "LAX,"):
            with self.subTest(typed=typed):
                self.assertEqual(self.found(typed), [])

    def test_without_field_header(self):
        response = self.client.post(reverse("airport_search"), {"departure_id": "LAX"})
        self.assertEqual(list(response.context["airports"]), [])

    def test_reads_the_field_named_in_header(self):
        response = self.find("FCO,bu", field="form-1-stop_id")
        self.assertEqual(response.context["field_name"], "form-1-stop_id")
        self.assertEqual(list(response.context["airports"]), [self.edi, self.bur])

    def test_buttons_pick_the_airport(self):
        response = self.find("bur")
        self.assertTemplateUsed(response, "wayfare/airport.html")
        self.assertContains(response, '"picked_field": "departure_id", "picked_code": "BUR"')
        self.assertContains(response, "BUR — Hollywood Burbank Airport — Burbank")

    def test_field_name_is_escaped(self):
        response = self.find("bur", field='x", "picked_code": "EVIL')
        self.assertNotContains(response, '"picked_code": "EVIL"')


# --- Edge cases --------------------------------------------------------------
# Each test asserts what the app should do. Those marked "Fails today" don't
# pass against the current code: they show a gap in the app, not a broken test.

class ModelEdgeCaseTests(WayfareTestCase):
    def test_airport_code_longer_than_three(self):
        with self.assertRaises(DataError), transaction.atomic():
            Airport.objects.create(code="ABCD", name="Too long")

    def test_airport_flights_cannot_be_negative(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Airport.objects.create(code="NEG", name="Negative", flights=-1)

    def test_names_longer_than_255(self):
        with self.assertRaises(DataError), transaction.atomic():
            City.objects.create(name="x" * 256)

    def test_profile_rejects_unknown_type(self):
        user = User.objects.create_user(username="traveller", email="traveller@example.com")
        user.profile.type = "CHEAP"
        with self.assertRaises(ValidationError):
            user.profile.full_clean()

    def test_city_rejects_unknown_budget(self):
        with self.assertRaises(ValidationError):
            City(name="Paris", budget="CHEAP").full_clean()

    def test_deleting_interest_removes_it_everywhere(self):
        food = Intrests.objects.create(intrests="food")
        user = User.objects.create_user(username="traveller", email="traveller@example.com")
        user.profile.intrests.add(food)
        city = City.objects.create(name="Paris")
        city.known_for.add(food)
        food.delete()
        self.assertFalse(user.profile.intrests.exists())
        self.assertFalse(city.known_for.exists())
        self.assertTrue(Profile.objects.filter(author=user).exists())


class SignalEdgeCaseTests(WayfareTestCase):
    def test_fixture_loading_creates_no_profile(self):
        # Fails today: loaddata saves users with raw=True and the signal still
        # makes a profile, which clashes with one loaded from the same fixture.
        user = User(username="loaded", email="loaded@example.com")
        user.save_base(raw=True)
        self.assertFalse(Profile.objects.filter(author=user).exists())


class ValidatorEdgeCaseTests(ValidatorAssertions, SimpleTestCase):
    def test_trailing_newline(self):
        # Fails today: "$" also matches just before a final newline. Form fields
        # strip whitespace first, so only direct calls to the validators see it.
        for validator, value in (
            (AIRPORT_CODE_VALIDATOR, "LAX\n"),
            (TIME_RANGE_VALIDATOR, "4,18\n"),
            (LAYOVER_DURATION_VALIDATOR, "90,330\n"),
        ):
            with self.subTest(value=value):
                self.assertInvalid(validator, value)

    def test_layover_non_ascii_digits(self):
        # Fails today: \d matches any Unicode digit, e.g. Arabic-Indic ones.
        self.assertInvalid(LAYOVER_DURATION_VALIDATOR, "٩٠,٣٣٠")

    def test_time_range_start_after_end(self):
        # Fails today: only each hour is checked, not their order.
        for value in ("18,4", "23,0", "4,18,19,3", "23,0,0,23"):
            with self.subTest(value=value):
                self.assertInvalid(TIME_RANGE_VALIDATOR, value)

    def test_time_range_single_hour(self):
        self.assertValid(TIME_RANGE_VALIDATOR, "4,4")

    def test_layover_min_above_max(self):
        # Fails today: only the format is checked, not the order.
        self.assertInvalid(LAYOVER_DURATION_VALIDATOR, "330,90")

    def test_layover_min_equals_max(self):
        self.assertValid(LAYOVER_DURATION_VALIDATOR, "90,90")

    def test_duplicate_airport_codes(self):
        # Fails today.
        self.assertInvalid(AIRPORT_CODE_VALIDATOR, "LAX,LAX")


class FormEdgeCaseTests(SimpleTestCase):
    def test_same_departure_and_arrival(self):
        # Fails today: nothing compares the two fields.
        for form_class, data in ((OneWayForm, one_way_data), (ReturnForm, return_data)):
            with self.subTest(form=form_class.__name__):
                self.assertFalse(form_class(data(departure_id="LAX", arrival_id="LAX")).is_valid())

    def test_departure_and_arrival_share_an_airport(self):
        # Fails today.
        self.assertFalse(OneWayForm(one_way_data(departure_id="LAX,BUR", arrival_id="BUR,JFK")).is_valid())

    def test_whitespace_around_values_is_stripped(self):
        form = OneWayForm(one_way_data(departure_id="  LAX ", outbound_time_range=" 4,18 "))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["departure_id"], "LAX")
        self.assertEqual(form.cleaned_data["outbound_time_range"], "4,18")

    def test_ten_airports_fit_max_length(self):
        form = OneWayForm(one_way_data(departure_id=",".join(f"A{c}A" for c in "ABCDEFGHIJ")))
        self.assertTrue(form.is_valid(), form.errors)

    def test_impossible_dates(self):
        for value in (f"{future(30).year + 1}-02-30", "2027-13-01", "99999-01-01", "2027-1-1x"):
            with self.subTest(value=value):
                self.assertIn("outbound_date", OneWayForm(one_way_data(outbound_date=value)).errors)

    def test_date_limits_through_the_form(self):
        last_day = today() + MAX_SEARCH_AHEAD
        self.assertTrue(OneWayForm(one_way_data(outbound_date=today().isoformat())).is_valid())
        self.assertTrue(OneWayForm(one_way_data(outbound_date=last_day.isoformat())).is_valid())
        too_late = (last_day + datetime.timedelta(days=1)).isoformat()
        self.assertIn("outbound_date", OneWayForm(one_way_data(outbound_date=too_late)).errors)


class DateHelperEdgeCaseTests(SimpleTestCase):
    def attrs(self, form, name):
        return form.fields[name].widget.attrs

    def test_reads_date_objects_too(self):
        # Fails today: fromisoformat() gets a date, raises TypeError, and the
        # date is ignored.
        form = ReturnForm(initial={"outbound_date": future(5)})
        limit_trip_dates([form])
        self.assertEqual(self.attrs(form, "return_date")["min"], future(5).isoformat())

    def test_range_is_never_empty(self):
        # Fails today: a blank stop between a later and an earlier date gets a
        # min after its max, so no date can be picked to fix the trip.
        main = MultiCityMainForm({"outbound_date": future(9).isoformat()})
        blank = MultiCityInfo({}, prefix="form-0")
        last = MultiCityInfo({"form-1-outbound_date": future(5).isoformat()}, prefix="form-1")
        limit_trip_dates([main, blank, last])
        for form in (main, blank, last):
            attrs = self.attrs(form, "outbound_date")
            self.assertLessEqual(attrs["min"], attrs["max"])

    def test_current_value_stays_pickable(self):
        # Fails today: with dates out of order, each picker's limits leave out
        # the date already in it.
        form = ReturnForm({"outbound_date": future(9).isoformat(), "return_date": future(5).isoformat()})
        limit_trip_dates([form])
        for name in ("outbound_date", "return_date"):
            with self.subTest(field=name):
                attrs = self.attrs(form, name)
                self.assertTrue(attrs["min"] <= form[name].value() <= attrs["max"])

    def test_no_forms(self):
        limit_trip_dates([])
        self.assertTrue(check_trip_date_order([]))

    def test_forms_without_dates_are_skipped(self):
        form = TripTypeForm()
        limit_trip_dates([form])
        self.assertNotIn("min", form.fields["type"].widget.attrs)

    def test_same_date_all_the_way(self):
        day = future(5).isoformat()
        main = MultiCityMainForm(multi_city_main_data(outbound_date=day))
        stop = MultiCityInfo({"form-0-stop_id": "CDG", "form-0-outbound_date": day}, prefix="form-0")
        self.assertTrue(main.is_valid() and stop.is_valid())
        self.assertTrue(check_trip_date_order([main, stop]))


class FormSetEdgeCaseTests(SimpleTestCase):
    def test_non_numeric_total(self):
        data = formset_data([stop_data("CDG", 12)])
        data["form-TOTAL_FORMS"] = "abc"
        self.assertFalse(MultiStopFormSet(data, expected=1).is_valid())

    def test_negative_total(self):
        data = formset_data([stop_data("CDG", 12)])
        data["form-TOTAL_FORMS"] = "-1"
        self.assertFalse(MultiStopFormSet(data, expected=1).is_valid())

    def test_huge_total_is_capped(self):
        formset = MultiStopFormSet(formset_data([], total=100000), expected=3)
        self.assertFalse(formset.is_valid())
        self.assertLessEqual(len(formset.forms), 1003)

    def test_blank_initial_form_is_required(self):
        data = formset_data([{"stop_id": "", "outbound_date": "", "outbound_time_range": ""}])
        data["form-INITIAL_FORMS"] = "1"
        formset = MultiStopFormSet(data, expected=1)
        self.assertFalse(formset.is_valid())
        self.assertIn("stop_id", formset.errors[0])

    def test_only_time_range_filled(self):
        data = formset_data([{"stop_id": "", "outbound_date": "", "outbound_time_range": "4,18"}])
        formset = MultiStopFormSet(data, expected=1)
        self.assertFalse(formset.is_valid())
        self.assertIn("stop_id", formset.errors[0])


class BookingTicketsEdgeCaseTests(SimpleTestCase):
    def test_null_url_is_no_link(self):
        # Probably fails today: the url stays None, and the page shows action="None".
        (ticket,) = views._booking_tickets([{"together": {"booking_request": {"url": None}}}])
        self.assertEqual(ticket["url"], "")
        self.assertEqual(ticket["fields"], [])

    def test_null_booking_request(self):
        (ticket,) = views._booking_tickets([{"together": {"booking_request": None}}])
        self.assertEqual((ticket["url"], ticket["method"]), ("", "get"))

    def test_empty_post_data_is_a_get(self):
        (ticket,) = views._booking_tickets([{"together": {"booking_request": {
            "url": "https://example.com/book?a=1", "post_data": "",
        }}}])
        self.assertEqual((ticket["method"], ticket["fields"]), ("get", [("a", "1")]))

    def test_only_web_links(self):
        # Fails today: any URL from SerpAPI becomes the form's action.
        for url in ("javascript:alert(1)", "data:text/html,hi", "ftp://example.com/x"):
            with self.subTest(url=url):
                (ticket,) = views._booking_tickets([{"together": {"booking_request": {"url": url}}}])
                self.assertEqual(ticket["url"], "")

    def test_null_options(self):
        # Fails today: iterating None raises TypeError.
        self.assertEqual(views._booking_tickets(None), [])


@override_settings(SERPAPI_KEY=FAKE_SERPAPI_KEY)
class CallSerpapiEdgeCaseTests(SimpleTestCase):
    url = f"{views.SERPAPI_URL}?engine=google_flights&type=2"

    @patch("wayfare.views.requests.get")
    def test_json_that_is_not_an_object(self, get):
        # Fails today: callers use .get() on the result, so anything but a dict
        # crashes them.
        for body in ([], None, "text", 5):
            with self.subTest(body=body):
                get.return_value.json.return_value = body
                result = views.call_serpapi(self.url)
                self.assertIsInstance(result, dict)
                self.assertIn("error", result)

    @patch("wayfare.views.requests.get")
    def test_serpapi_error_passes_through(self, get):
        get.return_value.json.return_value = {"error": "Google Flights hasn't returned any results."}
        self.assertEqual(views.call_serpapi(self.url), {"error": "Google Flights hasn't returned any results."})


@patch("wayfare.views.call_serpapi")
class BuildFlightsUrlEdgeCaseTests(LoggedInTestCase):
    def pick(self, next_url):
        return self.client.post(reverse("build_flights_url"), {"next_url": next_url}, HTTP_HX_REQUEST="true")

    def test_link_signed_with_another_salt(self, call_serpapi):
        other = Signer(salt="something.else").sign(f"{views.SERPAPI_URL}?type=1&departure_token=abc")
        self.assertEqual(self.pick(other).status_code, 400)
        call_serpapi.assert_not_called()

    def test_null_flight_lists(self, call_serpapi):
        # Fails today: None + list raises TypeError.
        call_serpapi.return_value = {"best_flights": None, "other_flights": None}
        self.assertContains(self.pick(signed_flights_url(type="1", departure_token="abc")), "No flights found.")

    def test_null_booking_options(self, call_serpapi):
        # Fails today: _booking_tickets(None) raises TypeError.
        call_serpapi.return_value = {"booking_options": None}
        response = self.pick(signed_flights_url(type="1", booking_token="book1"))
        self.assertContains(response, "No booking options found.")

    def test_flight_details_are_escaped(self, call_serpapi):
        call_serpapi.return_value = {"best_flights": [{"flights": [{"airline": "<script>alert(1)</script>"}]}]}
        response = self.pick(signed_flights_url(type="1", departure_token="abc"))
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;")

    def test_free_flight_shows_its_price(self, call_serpapi):
        # Fails today: {% if option.price %} treats 0 as no price.
        call_serpapi.return_value = {"best_flights": [{"price": 0}]}
        response = self.pick(signed_flights_url(type="1", departure_token="abc"))
        self.assertNotContains(response, "Price not available")

    def test_booking_page_has_no_script_links(self, call_serpapi):
        # Fails today.
        call_serpapi.return_value = {"booking_options": [{"together": {
            "book_with": "Evil", "booking_request": {"url": "javascript:alert(1)"},
        }}]}
        response = self.pick(signed_flights_url(type="1", booking_token="book1"))
        self.assertNotContains(response, "javascript:")

    def test_booking_values_are_escaped(self, call_serpapi):
        call_serpapi.return_value = {"booking_options": [{"together": {
            "book_with": "<b>Airline</b>",
            "booking_request": {"url": "https://example.com/book", "post_data": 'x="><script>'},
        }}]}
        response = self.pick(signed_flights_url(type="1", booking_token="book1"))
        self.assertNotContains(response, "<b>Airline</b>")
        self.assertNotContains(response, '"><script>')


class SearchViewEdgeCaseTests(LoggedInTestCase):
    def search(self, **data):
        return self.client.post(reverse("search"), data)

    def test_pick_after_trailing_comma(self):
        response = self.search(type=views.ONE_WAY, departure_id="LAX,", picked_field="departure_id", picked_code="BUR")
        self.assertEqual(response.context["trip_form"].initial["departure_id"], "LAX,BUR")

    def test_pick_into_empty_field(self):
        response = self.search(type=views.ONE_WAY, departure_id="", picked_field="departure_id", picked_code="BUR")
        self.assertEqual(response.context["trip_form"].initial["departure_id"], "BUR")

    def test_pick_does_not_repeat_a_code(self):
        # Fails today: gives "LAX,LAX".
        response = self.search(type=views.ONE_WAY, departure_id="LAX,la", picked_field="departure_id", picked_code="LAX")
        self.assertEqual(response.context["trip_form"].initial["departure_id"], "LAX")

    def test_stops_only_for_multi_city(self):
        response = self.search(type=views.ONE_WAY, amount_of_stops="3")
        self.assertNotIn("stop_formset", response.context)

    def test_fewer_stops_drops_the_rest(self):
        response = self.search(**{"type": views.MULTI_CITY, "amount_of_stops": "1",
                                  "form-0-stop_id": "CDG", "form-1-stop_id": "FCO"})
        forms = response.context["stop_formset"].forms
        self.assertEqual([form.initial["stop_id"] for form in forms], ["CDG"])


@patch("wayfare.views.call_serpapi", return_value={"best_flights": [], "other_flights": []})
class FormValidateEdgeCaseTests(LoggedInTestCase):
    def validate(self, data):
        return self.client.post(reverse("form_validate"), data)

    def test_same_departure_and_arrival(self, call_serpapi):
        # Fails today.
        self.validate({"type": views.ONE_WAY, **one_way_data(departure_id="LAX", arrival_id="LAX")})
        call_serpapi.assert_not_called()

    def test_stop_same_as_home(self, call_serpapi):
        # Fails today: gives a leg from LHR to LHR.
        self.validate(multi_city_post([stop_data("LHR", 12)]))
        call_serpapi.assert_not_called()

    def test_same_stop_twice_in_a_row(self, call_serpapi):
        # Fails today: gives a leg from CDG to CDG.
        self.validate(multi_city_post([stop_data("CDG", 12), stop_data("CDG", 14)]))
        call_serpapi.assert_not_called()

    def test_serpapi_error_is_shown(self, call_serpapi):
        call_serpapi.return_value = {"error": "Flight search isn't available right now."}
        response = self.validate({"type": views.ONE_WAY, **one_way_data()})
        self.assertContains(response, "Flight search isn&#x27;t available right now.")

    def test_trip_type_without_its_fields(self, call_serpapi):
        # Round trip chosen, but only one-way fields sent.
        response = self.validate({"type": "1", **one_way_data()})
        self.assertIn("return_date", response.context["trip_form"].errors)
        call_serpapi.assert_not_called()

    def test_blank_second_stop(self, call_serpapi):
        blank = {"stop_id": "", "outbound_date": "", "outbound_time_range": ""}
        response = self.validate(multi_city_post([stop_data("CDG", 12), blank]))
        self.assertTrue(response.context["stop_formset"].non_form_errors())
        call_serpapi.assert_not_called()

    def test_non_numeric_total(self, call_serpapi):
        data = multi_city_post([stop_data("CDG", 12)])
        data["form-TOTAL_FORMS"] = "abc"
        self.assertEqual(self.validate(data).status_code, 200)
        call_serpapi.assert_not_called()


class AirportSearchEdgeCaseTests(LoggedInTestCase):
    def setUp(self):
        super().setUp()
        edinburgh = City.objects.create(name="Edinburgh")
        self.edi = Airport.objects.create(code="EDI", name="Edinburgh Airport", city=edinburgh, flights=500)
        self.bur = Airport.objects.create(code="BUR", name="Hollywood Burbank Airport", flights=10)

    def find(self, typed, field="departure_id"):
        return self.client.post(reverse("airport_search"), {field: typed}, HTTP_HX_TRIGGER_NAME=field)

    def found(self, typed):
        return list(self.find(typed).context["airports"])

    def test_lowercase_exact_code_comes_first(self):
        med = Airport.objects.create(code="MED", name="Medina Airport", flights=2000)
        self.assertEqual(self.found("edi"), [self.edi, med])

    def test_wildcards_are_literal(self):
        for typed in ("%", "_", "\\"):
            with self.subTest(typed=typed):
                self.assertEqual(self.found(typed), [])

    def test_very_long_query(self):
        response = self.find("x" * 1000)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["airports"]), [])

    def test_airport_without_city(self):
        response = self.find("bur")
        self.assertContains(response, "BUR — Hollywood Burbank Airport")
        self.assertNotContains(response, "None")

    def test_hx_vals_round_trips_any_field_name(self):
        for field in ("form-0-stop_id", 'x", "picked_code": "EVIL', "it's", "</script><b>"):
            with self.subTest(field=field):
                content = self.find("bur", field=field).content.decode()
                vals = json.loads(re.search(r"hx-vals='([^']*)'", content).group(1))
                self.assertEqual(vals, {"picked_field": field, "picked_code": "BUR"})


class ProfileEdgeCaseTests(LoggedInTestCase):
    def test_saving_with_no_interests_clears_them(self):
        self.user.profile.intrests.add(Intrests.objects.create(intrests="food"))
        self.client.post(reverse("edit_profile"), {"type": "BUDGET"})
        self.assertFalse(Profile.objects.get(author=self.user).intrests.exists())

    def test_only_changes_own_profile(self):
        other = User.objects.create_user(username="other", email="other@example.com")
        self.client.post(reverse("edit_profile"), {"type": "LUXURY"})
        self.assertEqual(Profile.objects.get(author=other).type, "BUDGET")

    def test_interest_names_are_escaped(self):
        self.user.profile.intrests.add(Intrests.objects.create(intrests="<b>food</b>"))
        response = self.client.get(reverse("profile"))
        self.assertNotContains(response, "<b>food</b>")
        self.assertContains(response, "&lt;b&gt;food&lt;/b&gt;")

    def test_interests_removed_later_means_details_again(self):
        food = Intrests.objects.create(intrests="food")
        self.user.profile.intrests.add(food)
        food.delete()
        response = self.client.get(reverse("after_login"))
        self.assertRedirects(response, reverse("edit_profile"), fetch_redirect_response=False)
