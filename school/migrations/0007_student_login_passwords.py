from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('school', '0006_post_postreaction'),
    ]

    operations = [
        migrations.AddField(
            model_name='student',
            name='login',
            field=models.CharField(blank=True, max_length=60, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='student',
            name='password_hash',
            field=models.CharField(blank=True, default='', max_length=256),
        ),
        migrations.AddField(
            model_name='student',
            name='backup_hash_1',
            field=models.CharField(blank=True, default='', max_length=256),
        ),
        migrations.AddField(
            model_name='student',
            name='backup_hash_2',
            field=models.CharField(blank=True, default='', max_length=256),
        ),
    ]
