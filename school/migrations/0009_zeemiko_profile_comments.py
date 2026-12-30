from django.db import migrations, models
import django.db.models.deletion


def _drop_orphan_tables(apps, schema_editor):
    from django.db import connection
    with connection.cursor() as cursor:
        for tbl in ('school_zeepostview', 'school_zeecomment', 'school_zeefollow', 'school_zeeprofile'):
            cursor.execute('DROP TABLE IF EXISTS "%s" CASCADE' % tbl)


class Migration(migrations.Migration):

    dependencies = [
        ('school', '0008_zeemiko'),
    ]

    operations = [
        migrations.RunPython(_drop_orphan_tables, migrations.RunPython.noop),
        migrations.CreateModel(
            name='ZeeProfile',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('nick', models.CharField(blank=True, default='', max_length=40)),
                ('bio', models.CharField(blank=True, default='', max_length=200)),
                ('avatar_url', models.TextField(blank=True, default='')),
                ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='zee_profile', to='school.user')),
            ],
        ),
        migrations.CreateModel(
            name='ZeeFollow',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('follower', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='zee_following', to='school.user')),
                ('target', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='zee_followers', to='school.user')),
            ],
        ),
        migrations.AddConstraint(
            model_name='zeefollow',
            constraint=models.UniqueConstraint(fields=('follower', 'target'), name='uniq_zee_follow'),
        ),
        migrations.CreateModel(
            name='ZeeComment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('text', models.TextField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('author', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='school.user')),
                ('post', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='comments', to='school.zeepost')),
            ],
        ),
        migrations.CreateModel(
            name='ZeePostView',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('post', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='views', to='school.zeepost')),
                ('user', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to='school.user')),
            ],
        ),
    ]
