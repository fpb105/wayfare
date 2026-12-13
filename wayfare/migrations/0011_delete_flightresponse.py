from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('wayfare', '0010_alter_flightresponse_data'),
    ]

    operations = [
        migrations.DeleteModel(
            name='FlightResponse',
        ),
    ]
