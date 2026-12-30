from django.db import migrations, models
import django.db.models.deletion


def _drop_orphan_tables(apps, schema_editor):
    from django.db import connection
    with connection.cursor() as cursor:
        for tbl in ('school_essaycomment', 'school_essaylike', 'school_essay'):
            cursor.execute('DROP TABLE IF EXISTS "%s" CASCADE' % tbl)


class Migration(migrations.Migration):

    dependencies = [
        ('school', '0009_zeemiko_profile_comments'),
    ]

    operations = [
        migrations.RunPython(_drop_orphan_tables, migrations.RunPython.noop),
        migrations.CreateModel(
            name='Essay',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('title', models.CharField(blank=True, max_length=200)),
                ('subject', models.CharField(blank=True, max_length=120)),
                ('body', models.TextField(blank=True)),
                ('image_url', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('author', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to='school.user')),
            ],
        ),
        migrations.CreateModel(
            name='EssayLike',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('essay', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='likes', to='school.essay')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='school.user')),
            ],
        ),
        migrations.AddConstraint(
            model_name='essaylike',
            constraint=models.UniqueConstraint(fields=('essay', 'user'), name='uniq_essay_like'),
        ),
        migrations.CreateModel(
            name='EssayComment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('text', models.TextField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('author', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='school.user')),
                ('essay', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='comments', to='school.essay')),
            ],
        ),
    ]
