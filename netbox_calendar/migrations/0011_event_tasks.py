import django.db.models.deletion
import netbox.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """An event's tasks (checklist, agenda, runbook), and which are done for each occurrence."""

    dependencies = [
        ('netbox_calendar', '0010_event_where'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='EventTask',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ('created', models.DateTimeField(auto_now_add=True, null=True)),
                ('last_updated', models.DateTimeField(auto_now=True, null=True)),
                ('position', models.PositiveIntegerField(default=0)),
                ('title', models.CharField(max_length=200)),
                ('offset', models.IntegerField(blank=True, null=True)),
                ('assignee', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+',
                    to=settings.AUTH_USER_MODEL,
                )),
                ('event', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name='tasks', to='netbox_calendar.event',
                )),
            ],
            options={
                'verbose_name': 'event task',
                'verbose_name_plural': 'event tasks',
                'ordering': ('event', 'position', 'pk'),
            },
            bases=(netbox.models.deletion.DeleteMixin, models.Model),
        ),
        migrations.CreateModel(
            name='TaskCompletion',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ('created', models.DateTimeField(auto_now_add=True, null=True)),
                ('last_updated', models.DateTimeField(auto_now=True, null=True)),
                ('occurrence', models.DateTimeField(blank=True, null=True)),
                ('done_by', models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+',
                    to=settings.AUTH_USER_MODEL,
                )),
                ('task', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name='completions',
                    to='netbox_calendar.eventtask',
                )),
            ],
            options={
                'verbose_name': 'task completion',
                'verbose_name_plural': 'task completions',
                'ordering': ('task', 'occurrence'),
                'constraints': [
                    models.UniqueConstraint(
                        fields=('task', 'occurrence'), name='netbox_calendar_task_done_unique', nulls_distinct=False,
                    ),
                ],
            },
            bases=(netbox.models.deletion.DeleteMixin, models.Model),
        ),
    ]
