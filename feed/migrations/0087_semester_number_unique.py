"""Унікальність номера семестру в межах навчального року.

Перед додаванням обмеження дублікати номерів (якщо вони вже встигли з'явитися
через прямі ORM-записи) перенумеровуються за порядком дат, щоб міграція не падала
на робочій базі.
"""
from django.db import migrations, models


def renumber_duplicate_semesters(apps, schema_editor):
    Semester = apps.get_model('feed', 'Semester')
    for year_id in Semester.objects.values_list('academic_year_id', flat=True).distinct():
        semesters = list(
            Semester.objects.filter(academic_year_id=year_id).order_by('number', 'start_date', 'id')
        )
        used = set()
        max_number = max((sem.number for sem in semesters), default=0)
        for semester in semesters:
            if semester.number in used:
                max_number += 1
                semester.number = max_number
                semester.save(update_fields=['number'])
            used.add(semester.number)


class Migration(migrations.Migration):

    dependencies = [
        ('feed', '0086_academic_years_and_semesters'),
    ]

    operations = [
        migrations.RunPython(renumber_duplicate_semesters, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='semester',
            constraint=models.UniqueConstraint(
                fields=('academic_year', 'number'),
                name='uniq_semester_number_per_year',
            ),
        ),
    ]
