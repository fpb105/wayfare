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


MAX_SEARCH_AHEAD = datetime.timedelta(days=365)


def _validate_search_date(value):
    # SerpAPI documents no min/max for outbound_date/return_date. Rejecting
    # past dates is a real requirement (a past flight can't be searched);
    # the one-year-out cap is a practical guess based on how far ahead
    # airlines typically open bookings, not a documented SerpAPI limit.
    today = datetime.date.today()
    if value < today:
        raise ValidationError("Date can't be in the past.")
    if value > today + MAX_SEARCH_AHEAD:
        raise ValidationError("Date can't be more than a year out.")


# Picking a date posts the trip form to the search view, which sends it back
# with the other dates limited to match. The condition skips half-typed years
# (0002, 0020...), which browsers also report as a change.
DATE_PICKER_ATTRS = {
    "type": "date",
    "hx-post": "/search",
    "hx-trigger": "change[target.value>'2000']",
    "hx-target": "closest form",
    "hx-select": "#trip-form",
    "hx-swap": "outerHTML",
}

# Every trip date field, in the order they are travelled within one form.
TRIP_DATE_FIELDS = ("outbound_date", "return_date")


def limit_trip_dates(trip_forms):
    """Set each date picker's min and max from the dates around it.

    trip_forms must be in travel order: the main form, then any stops.
    """
    today = datetime.date.today()
    fields = [form[name] for form in trip_forms for name in TRIP_DATE_FIELDS if name in form.fields]
    dates = []
    for field in fields:
        try:
            dates.append(datetime.date.fromisoformat(field.value()))
        except (TypeError, ValueError):
            dates.append(None)  # empty or not a date

    for i, field in enumerate(fields):
        earlier = [date for date in dates[:i] if date]
        later = [date for date in dates[i + 1:] if date]
        field.field.widget.attrs["min"] = max([today, *earlier]).isoformat()
        field.field.widget.attrs["max"] = min([today + MAX_SEARCH_AHEAD, *later]).isoformat()


def check_trip_date_order(trip_forms):
    """Add an error to any date before the one it follows. True if all are fine.

    Forms must already be validated, and in travel order.
    """
    in_order = True
    previous = None
    for form in trip_forms:
        for name in TRIP_DATE_FIELDS:
            date = form.cleaned_data.get(name)
            if not date:
                continue
            if previous and date < previous:
                form.add_error(name, f"Date can't be before {previous:%d/%m/%Y}, the date before it in your trip.")
                in_order = False
            else:
                previous = date
    return in_order


class RequiredLabelMixin:
    # Adds class="required" to required fields' labels; style.css puts a * after them.
    required_css_class = "required"


class ProfileForm(RequiredLabelMixin, forms.ModelForm):
    class Meta:
            model = Profile
            fields = ['intrests', 'type']
            widgets = {
                'intrests': forms.CheckboxSelectMultiple(),
            }
            labels = {
                'type': "Travel type",
            }

class TripTypeForm(RequiredLabelMixin, forms.Form):
    type = forms.ChoiceField(
        required=True,
        label="Trip type",
        choices=(TRAVEL_TYPE_CHOICES)
    )

class OneWayForm(RequiredLabelMixin, forms.Form):
    # --- Core route/date fields ---
    departure_id = forms.CharField(
        required=True,
        label="From",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-post": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "#departure-results",
    }))
    arrival_id = forms.CharField(
        required=True,
        label="To",
        help_text="Destination Airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-post": "/api/airports/search",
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
        widget=forms.DateInput(format="%Y-%m-%d", attrs=DATE_PICKER_ATTRS),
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

class ReturnForm(RequiredLabelMixin, forms.Form):
    # --- Core route/date fields ---
    departure_id = forms.CharField(
        required=True,
        label="From",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-post": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "#departure-results",
    }))
    arrival_id = forms.CharField(
        required=True,
        label="To",
        help_text="Destination Airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-post": "/api/airports/search",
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
        widget=forms.DateInput(format="%Y-%m-%d", attrs=DATE_PICKER_ATTRS),
        validators=[_validate_search_date],
    )
    return_date = forms.DateField(
        required=True,
        label="Return date",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs=DATE_PICKER_ATTRS),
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

class AmountOfStopsForm(RequiredLabelMixin, forms.Form):
    amount_of_stops = forms.TypedChoiceField(
        required=True,
        coerce=int,
        choices=((1, "1"), (2, "2"), (3, "3")),
        label="Amount of stops",
        help_text="how many stops you want",
    )

class MultiCityMainForm(RequiredLabelMixin, forms.Form):
    departure_id = forms.CharField(
        required=True,
        label="From",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-post": "/api/airports/search",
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
        widget=forms.DateInput(format="%Y-%m-%d", attrs=DATE_PICKER_ATTRS),
        validators=[_validate_search_date],
    )
    return_time_range = forms.CharField(
        required=False,
        label="Return time range",
        help_text="24h range as start,end, e.g. 4,18 for 4AM-6PM. For the flight home.",
        max_length=TIME_RANGE_MAX_LENGTH,
        validators=[TIME_RANGE_VALIDATOR],
    )

class MultiCityInfo(RequiredLabelMixin, forms.Form):
    # --- Multi-City ---
    #because i hate how everyone does it.
    stop_id = forms.CharField(
        required=True,
        label="From",
        help_text="Departure airport",
        max_length=AIRPORT_CODE_MAX_LENGTH,
        validators=[AIRPORT_CODE_VALIDATOR],
        widget=forms.TextInput(attrs={
        "hx-post": "/api/airports/search",
        "hx-trigger": "keyup changed delay:300ms",
        "hx-target": "next .departure-results",
    }))
    outbound_date = forms.DateField(
        required=True,
        label="Departure date for the next leg",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs=DATE_PICKER_ATTRS),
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
