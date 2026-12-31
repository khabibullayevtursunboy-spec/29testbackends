from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('school', '0010_essays'),
    ]

    operations = [
        migrations.AlterField(
            model_name='test',
            name='school_class',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='school.schoolclass'),
        ),
        migrations.AddField(
            model_name='test',
            name='for_all_classes',
            field=models.BooleanField(default=False),
        ),
    ]
