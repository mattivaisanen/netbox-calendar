from django.db import migrations, models


class Migration(migrations.Migration):
    """Where an event happens: regions, site groups, sites and locations, apart from its linked objects."""

    dependencies = [
        ('dcim', '0250_cooling_infrastructure'),
        ('netbox_calendar', '0007_calendarconnection_server'),
    ]

    operations = [
        migrations.AddField(
            model_name='event',
            name='regions',
            field=models.ManyToManyField(blank=True, related_name='+', to='dcim.region', verbose_name='regions'),
        ),
        migrations.AddField(
            model_name='event',
            name='site_groups',
            field=models.ManyToManyField(
                blank=True, related_name='+', to='dcim.sitegroup', verbose_name='site groups',
            ),
        ),
        migrations.AddField(
            model_name='event',
            name='sites',
            field=models.ManyToManyField(blank=True, related_name='+', to='dcim.site', verbose_name='sites'),
        ),
        migrations.AddField(
            model_name='event',
            name='locations',
            field=models.ManyToManyField(
                blank=True, related_name='+', to='dcim.location', verbose_name='locations',
            ),
        ),
    ]
