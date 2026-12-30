from django.db import migrations, models, connection
import django.db.models.deletion


def _drop_orphan_tables(apps, schema_editor):
    # If a previous concurrent/partial migrate already created these tables
    # without recording the migration, remove empty leftovers so CreateModel succeeds.
    with connection.cursor() as cursor:
        for tbl in ('school_zeemessage', 'school_conversation', 'school_zeelike', 'school_zeepost'):
            cursor.execute('DROP TABLE IF EXISTS "%s" CASCADE' % tbl)


class Migration(migrations.Migration):

    dependencies = [
        ('school', '0007_student_login_passwords'),
    ]

    operations = [
        migrations.RunPython(_drop_orphan_tables, migrations.RunPython.noop),
        migrations.CreateModel(
            name='ZeePost',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('body', models.TextField(blank=True)),
                ('image_url', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('author', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to='school.user')),
            ],
        ),
        migrations.CreateModel(
            name='ZeeLike',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('post', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='likes', to='school.zeepost')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='school.user')),
            ],
        ),
        migrations.AddConstraint(
            model_name='zeelike',
            constraint=models.UniqueConstraint(fields=('post', 'user'), name='uniq_zee_post_user'),
        ),
        migrations.CreateModel(
            name='Conversation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('user_a', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='conv_a', to='school.user')),
                ('user_b', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='conv_b', to='school.user')),
            ],
        ),
        migrations.AddConstraint(
            model_name='conversation',
            constraint=models.UniqueConstraint(fields=('user_a', 'user_b'), name='uniq_zee_conversation'),
        ),
        migrations.CreateModel(
            name='ZeeMessage',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('text', models.TextField()),
                ('read_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('conversation', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='messages', to='school.conversation')),
                ('sender', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='school.user')),
            ],
        ),
    ]
