from django.db import migrations, models


def label_replaced_keys(apps, schema_editor):
    """Only a database that ran this feature before the label existed has any."""
    VaultWrappedDEK = apps.get_model('auth_module', 'VaultWrappedDEK')
    for row in VaultWrappedDEK.objects.exclude(retired_keys=[]):
        row.blob = {**row.blob, 'v': 'wdek-2'}
        row.save(update_fields=['blob'])


class Migration(migrations.Migration):

    dependencies = [
        ('auth_module', '0027_vault_key_replacement'),
    ]

    operations = [
        migrations.RunPython(label_replaced_keys, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='vaultwrappeddek',
            constraint=models.CheckConstraint(
                condition=models.Q(('retired_keys', []), ('blob__v', 'wdek-2'), _connector='OR'),
                name='replaced_vault_key_is_labelled'),
        ),
    ]
