from django.conf import settings
from django.db import models
from django.contrib.sessions.models import Session
#from django.contrib.auth.models import User   use settings.AUTH_USER_MODEL as it is on documentation

# Create your models here.
class Intrests(models.Model):
    intrests = models.CharField(max_length=255, unique=True)

    def __str__(self):
        return self.intrests

class Profile(models.Model):
    class UserPreference(models.TextChoices):
        BUDGET = 'BUDGET', 'Budget'
        COMFORT = 'COMFORT', 'Comfort'
        LUXURY = 'LUXURY', 'Luxury'

    author = models.OneToOneField(settings.AUTH_USER_MODEL, 
                                  on_delete=models.CASCADE, 
                                  related_name="profile")
    intrests = models.ManyToManyField(Intrests, blank=True)
    type = models.CharField(max_length=10, choices=UserPreference, default=UserPreference.BUDGET, blank=True)

    def __str__(self):
        return f"Profile of {self.author}"

class City(models.Model):
    name = models.CharField(max_length=255, unique=True)
    known_for = models.ManyToManyField(Intrests, blank=True)
    budget = models.CharField(max_length=10, choices=Profile.UserPreference, default=Profile.UserPreference.BUDGET, blank=True)

    def __str__(self):
        return self.name

class Airport(models.Model):
    code = models.CharField(max_length=3, unique=True, db_index=True)
    name = models.CharField(max_length=255)
    city = models.ForeignKey(City, on_delete=models.SET_NULL, null=True, blank=True, related_name="airports")
    flights = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.code} — {self.name} — {self.city}"

class FlightResponse(models.Model):
    # One SerpAPI response. Responses are chained through `next` (the result of
    # clicking an entry in this one), so a whole search is a linked list that
    # starts at the response with no `previous`.
    # Tied to the session that made it: unreachable from any other session, and
    # deleted along with the session when it expires or the user logs out.
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="flight_responses")
    params = models.JSONField()
    # None until SerpAPI has answered: the column shows "Loading…" until then.
    data = models.JSONField(null=True, blank=True)
    selected = models.IntegerField(null=True, blank=True)
    next = models.OneToOneField("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="previous")
    created = models.DateTimeField(auto_now_add=True)

