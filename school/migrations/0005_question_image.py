# Generated manually
from django.db import migrations, models

class Migration(migrations.Migration):

    dependencies = [
        ('school', '0004_studentanswer_assigned_variant_group'),
    ]

    operations = [
        migrations.AddField(
            model_name='question',
            name='image',
            field=models.TextField(blank=True, default=''),
        ),
    ]
