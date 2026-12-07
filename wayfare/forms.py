from django import forms
from .models import Profile, Intrests
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.forms import BaseFormSet, formset_factory
import datetime

TRAVEL_CLASS_CHOICES = (
    ("1", "Economy"),
    ("2", "Premium Economy"),
    ("3", "Business"),
    ("4", "First"),
)

TRAVEL_TYPE_CHOICES = (
    ("2", "One-Way"),
    ("1", "Round Trip"),
    ("3", "Multi city")
)

STOPS_CHOICES = (
    ("0", "Any number of stops"),
    ("1", "Nonstop only"),
    ("2", "1 stop or fewer"),
    ("3", "2 stops or fewer"),
)

SORT_BY_CHOICES = (
    ("1", "Top flights"),
    ("2", "Price"),
    ("3", "Departure time"),
    ("4", "Arrival time"),
    ("5", "Duration"),
    ("6", "Emissions"),
)

# --- Limits for fields forwarded to SerpAPI's google_flights engine
# (https://serpapi.com/google-flights-api). Where SerpAPI documents an
# exact format, the validator enforces it directly. Where it documents no
# upper bound at all, the cap below is a practical guess to stop abuse
# (oversized input reaching a paid third-party API) -- flagged as a guess,
# not a real spec limit, at the point it's used.

AIRPORT_CODE_VALIDATOR = RegexValidator(
    r'^[A-Z]{3}(,[A-Z]{3}){0,9}$',
    message="Enter one or more 3-letter airport codes separated by commas (e.g. LAX or LAX,BUR).",
)
# SerpAPI allows a comma-separated list of IATA codes for departure_id/
# arrival_id but documents no max count. 10 airports is a guessed,
# generous ceiling, not a documented SerpAPI/IATA limit.
AIRPORT_CODE_MAX_LENGTH = 39

TIME_RANGE_VALIDATOR = RegexValidator(
    r'^([0-9]|1[0-9]|2[0-3]),([0-9]|1[0-9]|2[0-3])(,([0-9]|1[0-9]|2[0-3]),([0-9]|1[0-9]|2[0-3]))?$',
    message="Use 2 or 4 comma-separated hours from 0-23, e.g. 4,18 or 4,18,3,19.",
)
# Matches SerpAPI's documented outbound_times/return_times format exactly.
TIME_RANGE_MAX_LENGTH = 16

LAYOVER_DURATION_VALIDATOR = RegexValidator(
    r'^\d{1,4},\d{1,4}$',
    message="Use two comma-separated minute values, e.g. 90,330.",
)
# SerpAPI documents the "min,max minutes" format but no upper bound. The
# 4-digit cap (up to 9999 minutes) is a guess purely to stop abuse.
LAYOVER_DURATION_MAX_LENGTH = 12


def _validate_search_date(value):
    # SerpAPI documents no min/max for outbound_date/return_date. Rejecting
    # past dates is a real requirement (a past flight can't be searched);
    # the one-year-out cap is a practical guess based on how far ahead
    # airlines typically open bookings, not a documented SerpAPI limit.
    today = datetime.date.today()
    if value < today:
        raise ValidationError("Date can't be in the past.")
    if value > today + datetime.timedelta(days=365):
        raise ValidationError("Date can't be more than a year out.")


class ProfileForm(forms.ModelForm):
    class Meta:
            model = Profile
            fields = ['intrests', 'type']
            widgets = {
                'intrests': forms.CheckboxSelectMultiple(),
            }
            labels = {
                'type': "Travel type",
            }

class TripTypeForm(forms.Form):
    type = forms.ChoiceField(
        required=True,
        label="Trip type",
        choices=(TRAVEL_TYPE_CHOICES)
    )

class OneWayForm(forms.Form):
    # --- Core route/date fields ---
    departure_id = forms.CharField(
        required=True,
        label="From: ",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-get": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "#departure-results",
    }))
    arrival_id = forms.CharField(
        required=True,
        label="To:",
        help_text="Destination Airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-get": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "#arrival-results",
    }))
    travel_class = forms.ChoiceField(
        required=True,
        label="Class",
        choices=(TRAVEL_CLASS_CHOICES)
    )
    outbound_date = forms.DateField(
        required=True,
        label="Leaving date",
        input_formats=["%Y-%m-%d"],
        help_text="YYYY-MM-DD eg. 2000-04-06",
        validators=[_validate_search_date],
    )
    # --- Filters ---
    layovers = forms.ChoiceField(
        required=False,
        choices=STOPS_CHOICES,
        initial="0",
        label="Stops",
    )
    outbound_time_range = forms.CharField(
        required=False,
        label="Departure time range",
        help_text="24h range as start,end, e.g. 4,18 for 4AM-6PM.",
        max_length=TIME_RANGE_MAX_LENGTH,
        validators=[TIME_RANGE_VALIDATOR],
    )
    layover_duration = forms.CharField(
        required=False,
        label="Layover duration (minutes)",
        help_text="min,max e.g. 90,330",
        max_length=LAYOVER_DURATION_MAX_LENGTH,
        validators=[LAYOVER_DURATION_VALIDATOR],
    )

class ReturnForm(forms.Form):
    # --- Core route/date fields ---
    departure_id = forms.CharField(
        required=True,
        label="From: ",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-get": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "#departure-results",
    }))
    arrival_id = forms.CharField(
        required=True,
        label="To:",
        help_text="Destination Airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-get": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "#arrival-results",
    }))
    travel_class = forms.ChoiceField(
        required=True,
        label="Class",
        choices=(TRAVEL_CLASS_CHOICES)
    )
    outbound_date = forms.DateField(
        required=True,
        label="Leaving date",
        input_formats=["%Y-%m-%d"],
        help_text="YYYY-MM-DD eg. 2000-04-06",
        validators=[_validate_search_date],
    )
    return_date = forms.DateField(
        required=True,
        label="Return date",
        input_formats=["%Y-%m-%d"],
        help_text="YYYY-MM-DD eg. 2000-04-06",
        validators=[_validate_search_date],
    )
    # --- Filters ---
    layovers = forms.ChoiceField(
        required=False,
        choices=STOPS_CHOICES,
        initial="0",
        label="Stops",
    )
    outbound_time_range = forms.CharField(
        required=False,
        label="Departure time range",
        help_text="24h range as start,end, e.g. 4,18 for 4AM-6PM.",
        max_length=TIME_RANGE_MAX_LENGTH,
        validators=[TIME_RANGE_VALIDATOR],
    )
    return_time_range = forms.CharField(
        required=False,
        label="Return time range",
        help_text="24h range as start,end, e.g. 4,18 for 4AM-6PM.",
        max_length=TIME_RANGE_MAX_LENGTH,
        validators=[TIME_RANGE_VALIDATOR],
    )
    layover_duration = forms.CharField(
        required=False,
        label="Layover duration (minutes)",
        help_text="min,max e.g. 90,330",
        max_length=LAYOVER_DURATION_MAX_LENGTH,
        validators=[LAYOVER_DURATION_VALIDATOR],
    )

class MultiCityMainForm(forms.Form):
    departure_id = forms.CharField(
        required=True,
        label="From: ",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-get": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "#departure-results",
    }))
    travel_class = forms.ChoiceField(
        required=True,
        label="Class",
        choices=(TRAVEL_CLASS_CHOICES)
    )
    outbound_date = forms.DateField(
        required=True,
        label="Leaving date",
        input_formats=["%Y-%m-%d"],
        help_text="YYYY-MM-DD eg. 2000-04-06",
        validators=[_validate_search_date],
    )
    amount_of_stops = forms.IntegerField(
        min_value=1,
        max_value=3,
        required=True,
        label="Amount of stops",
        help_text="how many stops you want",
    )
    return_time_range = forms.CharField(
        required=False,
        label="Return time range",
        help_text="24h range as start,end, e.g. 4,18 for 4AM-6PM. For the flight home.",
        max_length=TIME_RANGE_MAX_LENGTH,
        validators=[TIME_RANGE_VALIDATOR],
    )

class MultiCityInfo(forms.Form):
    # --- Multi-City ---
    #because i hate how everyone does it.
    stop_id = forms.CharField(
        required=True,
        label="From: ",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-get": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "next .departure-results",
    }))
    outbound_date = forms.DateField(
        required=True,
        label="Departure date for the next leg",
        input_formats=["%Y-%m-%d"],
        help_text="YYYY-MM-DD eg. 2000-04-06",
        validators=[_validate_search_date],
    )
    outbound_time_range = forms.CharField(
        required=False,
        label="Departure time range",
        help_text="24h range as start,end, e.g. 4,18 for 4AM-6PM. One-way only.",
        max_length=TIME_RANGE_MAX_LENGTH,
        validators=[TIME_RANGE_VALIDATOR],
    )


class BaseFullForm(BaseFormSet):
    def __init__(self, *args, expected=None, **kwargs):
        self.expected = expected
        super().__init__(*args, **kwargs)

    def clean(self):
        if any(self.errors) or self.expected is None:
            return
        filled = [f for f in self.forms if f.has_changed()]
        if len(self.forms) != self.expected or len(filled) != self.expected:
            raise ValidationError(f"Please fill in exactly {self.expected} city field(s).")

MultiStopFormSet = formset_factory(
    MultiCityInfo, formset=BaseFullForm, extra=0,
    max_num=3, validate_max=True,
)
