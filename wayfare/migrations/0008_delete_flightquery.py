from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('wayfare', '0007_flightquery'),
    ]

    operations = [
        migrations.DeleteModel(
            name='FlightQuery',
        ),
    ]
