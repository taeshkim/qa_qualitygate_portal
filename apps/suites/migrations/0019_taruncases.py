from django.db import migrations, models
import django.db.models.deletion


COPY_SQL = (
    "INSERT INTO suites_tap_run_cases (run_id, cases_json) "
    "SELECT id, raw_cases_json FROM suites_tap_run WHERE length(raw_cases_json) > 2 "
    "AND id NOT IN (SELECT run_id FROM suites_tap_run_cases)"
)
# 복사 후 원본 컬럼을 '[]' 로 비워 run 행을 작게 만든다 (overflow 페이지는 free list 로 반환).
CLEAR_SQL = ("UPDATE suites_tap_run SET raw_cases_json = '[]' "
             "WHERE length(raw_cases_json) > 2 "
             "AND id IN (SELECT run_id FROM suites_tap_run_cases)")
RESTORE_SQL = ("UPDATE suites_tap_run SET raw_cases_json = "
               "(SELECT cases_json FROM suites_tap_run_cases c WHERE c.run_id = suites_tap_run.id) "
               "WHERE id IN (SELECT run_id FROM suites_tap_run_cases)")


class Migration(migrations.Migration):

    dependencies = [
        ('suites', '0018_taprun_verdict_triaged_by_triaged_at'),
    ]

    operations = [
        migrations.CreateModel(
            name='TapRunCases',
            fields=[
                ('run', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True, related_name='cases_row', serialize=False, to='suites.taprun')),
                ('cases_json', models.JSONField(blank=True, default=list)),
            ],
            options={'db_table': 'suites_tap_run_cases'},
        ),
        migrations.RunSQL(sql=COPY_SQL, reverse_sql=migrations.RunSQL.noop),
        migrations.RunSQL(sql=CLEAR_SQL, reverse_sql=RESTORE_SQL),
    ]
