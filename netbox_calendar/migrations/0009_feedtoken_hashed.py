import base64
import hashlib

from django.conf import settings
from django.db import migrations, models


def _fernet():
    # The same key as sync/tokens.py, written out so this migration never changes with it.
    from cryptography.fernet import Fernet, MultiFernet

    keys = [settings.SECRET_KEY, *getattr(settings, 'SECRET_KEY_FALLBACKS', ())]
    return MultiFernet([
        Fernet(base64.urlsafe_b64encode(hashlib.sha256(b'netbox-calendar-sync-tokens' + key.encode()).digest()))
        for key in keys if key
    ])


def hide_tokens(apps, schema_editor):
    """Each clear text token becomes its hash (to find it) and its encrypted copy (to show it)."""
    FeedToken = apps.get_model('netbox_calendar', 'FeedToken')
    fernet = _fernet()
    for row in FeedToken.objects.all():
        row.token_hash = hashlib.sha256(row.token.encode()).hexdigest()
        row.token_encrypted = fernet.encrypt(row.token.encode()).decode()
        row.save(update_fields=('token_hash', 'token_encrypted'))


def delete_tokens(apps, schema_editor):
    """Going back: the clear text can't be restored, and the old column doesn't allow empty values."""
    apps.get_model('netbox_calendar', 'FeedToken').objects.all().delete()


class Migration(migrations.Migration):
    """iCal feed tokens: stored as a hash and an encrypted copy, no longer in clear text."""

    dependencies = [
        ('netbox_calendar', '0008_remove_orphan_journal_entries'),
    ]

    operations = [
        migrations.AddField(
            model_name='feedtoken',
            name='token_hash',
            field=models.CharField(max_length=64, null=True),
        ),
        migrations.AddField(
            model_name='feedtoken',
            name='token_encrypted',
            field=models.TextField(default=''),
            preserve_default=False,
        ),
        # Existing feed addresses keep working.
        migrations.RunPython(hide_tokens, migrations.RunPython.noop),
        migrations.RemoveField(model_name='feedtoken', name='token'),
        migrations.AlterField(
            model_name='feedtoken',
            name='token_hash',
            field=models.CharField(max_length=64, unique=True),
        ),
        # Last here, so it runs first when going back: before the old column returns.
        migrations.RunPython(migrations.RunPython.noop, delete_tokens),
    ]
