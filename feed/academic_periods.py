"""
Сервіс керування навчальними роками, семестрами, прив'язкою розкладу
та автоматичним перенесенням (копіюванням) розкладу після завершення семестру.
"""
import datetime
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone


def get_active_academic_year_for_date(ref_date=None):
    """Повертає навчальний рік, що охоплює ref_date (пріоритет активному)."""
    from .models import AcademicYear
    ref = ref_date or timezone.localdate()
    qs = AcademicYear.objects.filter(start_date__lte=ref, end_date__gte=ref)
    return qs.filter(is_active=True).first() or qs.first()


def get_active_semester_for_date(ref_date=None):
    """Повертає семестр, що безпосередньо охоплює ref_date."""
    from .models import Semester
    ref = ref_date or timezone.localdate()
    qs = Semester.objects.select_related('academic_year').filter(
        start_date__lte=ref,
        end_date__gte=ref,
    ).order_by('-academic_year__is_active', 'start_date', 'number', 'id')
    return qs.first()


def get_current_or_target_semester(ref_date=None):
    """
    Повертає поточний семестр для ref_date, або найближчий наступний
    (наприклад, у міжсеместрову перерву), або останній завершений.
    Якщо семестри ще не створені — повертає None.
    """
    from .models import Semester
    ref = ref_date or timezone.localdate()

    current = get_active_semester_for_date(ref)
    if current:
        return current

    active_qs = Semester.objects.select_related('academic_year').filter(
        academic_year__is_active=True
    )
    qs = active_qs if active_qs.exists() else Semester.objects.select_related('academic_year').all()

    upcoming = qs.filter(start_date__gt=ref).order_by('start_date', 'number', 'id').first()
    if upcoming:
        return upcoming

    return qs.order_by('-end_date', '-number', '-id').first()


def bind_legacy_schedules_to_semester(teacher, semester):
    """
    Переносить несеместрові (legacy) слоти розкладу вчителя до вказаного семестру,
    не перезаписуючи вже існуючі слоти у цьому семестрі.
    """
    from .models import TeacherLessonSchedule, TeacherSemesterScheduleState
    if not teacher or not semester:
        return 0

    legacy_slots = list(
        TeacherLessonSchedule.objects.filter(teacher=teacher, semester__isnull=True)
    )
    if not legacy_slots:
        return 0

    with transaction.atomic():
        existing_keys = set(
            TeacherLessonSchedule.objects.filter(teacher=teacher, semester=semester)
            .values_list('day_of_week', 'bell_slot_id')
        )
        moved = 0
        for slot in legacy_slots:
            key = (slot.day_of_week, slot.bell_slot_id)
            if key in existing_keys:
                slot.delete()
            else:
                slot.semester = semester
                slot.save(update_fields=['semester'])
                existing_keys.add(key)
                moved += 1
        if moved > 0:
            TeacherSemesterScheduleState.objects.get_or_create(
                teacher=teacher,
                semester=semester,
                defaults={'needs_review': False, 'reviewed_at': timezone.now()},
            )
    return moved


def bind_all_legacy_schedules_to_first_semester(semester):
    """
    Коли в системі створюється перший семестр (або набір перших семестрів), переносить до нього
    всі існуючі записи TeacherLessonSchedule без прив'язки до семестру, щоб вчителі не втратили розклад.
    """
    from .models import Semester, Teacher, TeacherLessonSchedule
    if not semester:
        return 0
    # Не переносимо legacy-слоти вдруге, якщо в базі вже існують раніші семестри з розкладом
    if Semester.objects.exclude(pk=semester.pk).filter(start_date__lt=semester.start_date).exists():
        return 0

    teacher_ids = list(
        TeacherLessonSchedule.objects.filter(semester__isnull=True)
        .values_list('teacher_id', flat=True)
        .distinct()
    )
    total = 0
    for teacher in Teacher.objects.filter(id__in=teacher_ids):
        total += bind_legacy_schedules_to_semester(teacher, semester)
    return total


def copy_semester_schedule(teacher, source_semester, target_semester, *, mark_for_review=False, overwrite=False):
    """
    Копіює тижневий розклад уроків вчителя з source_semester у target_semester.
    """
    from .models import TeacherLessonSchedule, TeacherSemesterScheduleState
    if not teacher or not source_semester or not target_semester:
        return 0
    if source_semester.pk == target_semester.pk:
        return 0

    source_slots = list(
        TeacherLessonSchedule.objects.filter(teacher=teacher, semester=source_semester)
    )
    if not source_slots:
        return 0

    with transaction.atomic():
        existing_qs = TeacherLessonSchedule.objects.filter(
            teacher=teacher, semester=target_semester
        )
        if existing_qs.exists():
            if not overwrite:
                return 0
            existing_qs.delete()

        new_slots = [
            TeacherLessonSchedule(
                teacher=teacher,
                semester=target_semester,
                day_of_week=s.day_of_week,
                bell_slot_id=s.bell_slot_id,
                class_group_id=s.class_group_id,
                subject_id=s.subject_id,
            )
            for s in source_slots
        ]
        TeacherLessonSchedule.objects.bulk_create(new_slots)

        now = timezone.now()
        TeacherSemesterScheduleState.objects.update_or_create(
            teacher=teacher,
            semester=target_semester,
            defaults={
                'copied_from_semester': source_semester,
                'copied_at': now,
                'needs_review': mark_for_review,
                'reviewed_at': None if mark_for_review else now,
            },
        )
    return len(new_slots)


def ensure_teacher_semester_rollover(teacher, ref_date=None):
    """
    Перевіряє, чи завершився попередній семестр (ref_date > prev.end_date),
    і якщо для нового/поточного семестру ще немає розкладу та запису ініціалізації —
    автоматично копіює розклад з останнього завершеного семестру і позначає його
    для перегляду та редагування вчителем (needs_review=True).
    """
    from .models import Semester, TeacherLessonSchedule, TeacherSemesterScheduleState

    if not teacher:
        return None

    ref = ref_date or timezone.localdate()
    semesters = list(
        Semester.objects.select_related('academic_year')
        .order_by('start_date', 'number', 'id')
    )
    if not semesters:
        return None

    if TeacherLessonSchedule.objects.filter(teacher=teacher, semester__isnull=True).exists():
        bind_legacy_schedules_to_semester(teacher, semesters[0])

    # Визначаємо цільовий семестр для переходу:
    # або семестр, що триває сьогодні, або найближчий наступний семестр після завершеного.
    target_sem = next((s for s in semesters if s.start_date <= ref <= s.end_date), None)
    if target_sem is None:
        upcoming = [s for s in semesters if s.start_date > ref]
        target_sem = upcoming[0] if upcoming else None

    if target_sem is None:
        return None

    existing_state = TeacherSemesterScheduleState.objects.filter(
        teacher=teacher, semester=target_sem
    ).select_related('semester__academic_year', 'copied_from_semester__academic_year').first()
    if existing_state:
        return existing_state if existing_state.needs_review else None

    if TeacherLessonSchedule.objects.filter(teacher=teacher, semester=target_sem).exists():
        return None

    # Шукаємо попередній завершений семестр перед target_sem, у якого є розклад вчителя
    ended_before_target = [
        s for s in semesters
        if s.end_date < ref and (
            s.start_date < target_sem.start_date
            or (s.start_date == target_sem.start_date and s.number < target_sem.number)
            or (s.start_date == target_sem.start_date and s.number == target_sem.number and s.id < target_sem.id)
        )
    ]
    if not ended_before_target:
        return None

    source_sem = None
    for candidate in reversed(ended_before_target):
        if TeacherLessonSchedule.objects.filter(teacher=teacher, semester=candidate).exists():
            source_sem = candidate
            break

    if not source_sem:
        return None

    copied = copy_semester_schedule(
        teacher,
        source_sem,
        target_sem,
        mark_for_review=True,
        overwrite=False,
    )
    if copied:
        return TeacherSemesterScheduleState.objects.filter(
            teacher=teacher, semester=target_sem, needs_review=True
        ).select_related('semester__academic_year', 'copied_from_semester__academic_year').first()
    return None


def mark_semester_schedule_reviewed(teacher, semester):
    """Позначає скопійований розклад семестру як переглянутий/підтверджений вчителем."""
    from .models import TeacherSemesterScheduleState
    if not teacher or not semester:
        return
    now = timezone.now()
    state, created = TeacherSemesterScheduleState.objects.get_or_create(
        teacher=teacher,
        semester=semester,
        defaults={'needs_review': False, 'reviewed_at': now},
    )
    if not created and state.needs_review:
        state.needs_review = False
        state.reviewed_at = now
        state.save(update_fields=['needs_review', 'reviewed_at'])


def get_teacher_pending_schedule_review(teacher, ref_date=None):
    """
    Запускає перевірку автокопіювання та повертає стан семестру,
    що потребує перегляду для редагування (або None).
    """
    from .models import TeacherSemesterScheduleState
    if not teacher:
        return None
    ensure_teacher_semester_rollover(teacher, ref_date=ref_date)
    return (
        TeacherSemesterScheduleState.objects.filter(teacher=teacher, needs_review=True)
        .select_related('semester__academic_year', 'copied_from_semester__academic_year')
        .order_by('-copied_at', '-id')
        .first()
    )


def get_schedules_queryset_for_teacher(teacher, ref_date=None, semester=None, allow_rollover=True):
    """
    Повертає QuerySet слотів розкладу вчителя для вказаного семестру або для
    активного/цільового семестру на ref_date (з фолбеком на legacy-розклад).
    """
    from .models import TeacherLessonSchedule
    if not teacher:
        return TeacherLessonSchedule.objects.none()

    if semester is not None:
        return TeacherLessonSchedule.objects.filter(teacher=teacher, semester=semester)

    if allow_rollover:
        ensure_teacher_semester_rollover(teacher, ref_date=ref_date)

    target_sem = get_current_or_target_semester(ref_date=ref_date)
    if target_sem is not None:
        return TeacherLessonSchedule.objects.filter(teacher=teacher, semester=target_sem)

    return TeacherLessonSchedule.objects.filter(teacher=teacher, semester__isnull=True)


def parse_iso_date(raw_value, label='Дата'):
    """Розбирає дату формату YYYY-MM-DD і повертає datetime.date або кидає ValidationError."""
    raw = (raw_value or '').strip()
    if not raw:
        raise ValidationError(f'Вкажіть поле «{label}».')
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        raise ValidationError(f'Некоректний формат дати для поля «{label}».')


def suggest_default_semesters_for_year(academic_year):
    """
    Формує типові дати для I та II семестрів у межах заданого навчального року.
    """
    start = academic_year.start_date
    end = academic_year.end_date
    total_days = (end - start).days
    if total_days < 14:
        return [('I семестр', 1, start, end)]

    # Якщо рік перетинає Новий рік (класичний вересень–травень)
    if start.year < end.year and datetime.date(start.year, 12, 25) > start and datetime.date(start.year + 1, 1, 11) < end:
        sem1_end = datetime.date(start.year, 12, 25)
        sem2_start = datetime.date(start.year + 1, 1, 11)
        if sem1_end >= start and sem2_start <= end:
            return [
                ('I семестр', 1, start, sem1_end),
                ('II семестр', 2, sem2_start, end),
            ]

    mid = start + datetime.timedelta(days=total_days // 2)
    sem2_start = mid + datetime.timedelta(days=1)
    if sem2_start > end:
        return [('I семестр', 1, start, end)]
    return [
        ('I семестр', 1, start, mid),
        ('II семестр', 2, sem2_start, end),
    ]


def save_academic_year_from_data(*, name, start_date, end_date, is_active=True,
                                 year_instance=None, school=None, teacher=None,
                                 auto_create_semesters=False):
    """Створює або оновлює навчальний рік із валідацією дат."""
    from .models import AcademicYear, Semester

    clean_name = (name or '').strip()
    if not clean_name:
        raise ValidationError('Вкажіть назву навчального року (наприклад: 2026–2027).')

    with transaction.atomic():
        if year_instance is None:
            year = AcademicYear(
                school=school,
                name=clean_name,
                start_date=start_date,
                end_date=end_date,
                is_active=bool(is_active),
                created_by=teacher,
            )
        else:
            year = year_instance
            year.name = clean_name
            year.start_date = start_date
            year.end_date = end_date
            year.is_active = bool(is_active)

        year.full_clean()
        if year.is_active:
            AcademicYear.objects.exclude(pk=year.pk).update(is_active=False)
        year.save()

        created_semesters = []
        if year_instance is None and auto_create_semesters:
            for sem_name, num, s_start, s_end in suggest_default_semesters_for_year(year):
                sem = Semester(
                    academic_year=year,
                    name=sem_name,
                    number=num,
                    start_date=s_start,
                    end_date=s_end,
                )
                sem.full_clean()
                sem.save()
                created_semesters.append(sem)
            if created_semesters:
                bind_all_legacy_schedules_to_first_semester(created_semesters[0])

    return year, created_semesters


def save_semester_from_data(*, academic_year, name, start_date, end_date,
                            number=None, semester_instance=None, teacher=None):
    """Створює або оновлює семестр із валідацією меж навчального року та без перетинів."""
    from .models import Semester

    clean_name = (name or '').strip()
    if not clean_name:
        raise ValidationError('Вкажіть назву семестру (наприклад: I семестр).')

    with transaction.atomic():
        if semester_instance is None:
            if number is None:
                last_num = academic_year.semesters.order_by('-number').values_list('number', flat=True).first() or 0
                number = last_num + 1
            sem = Semester(
                academic_year=academic_year,
                name=clean_name,
                number=number,
                start_date=start_date,
                end_date=end_date,
            )
        else:
            sem = semester_instance
            sem.academic_year = academic_year
            sem.name = clean_name
            if number is not None:
                sem.number = number
            sem.start_date = start_date
            sem.end_date = end_date

        sem.full_clean()
        sem.save()

        if semester_instance is None:
            bind_all_legacy_schedules_to_first_semester(sem)
            if teacher:
                ensure_teacher_semester_rollover(teacher)

    return sem


def handle_academic_period_post(request, teacher=None, school=None):
    """
    Уніфікований обробник POST-дій для створення, редагування та видалення
    навчальних років і семестрів. Використовується у teacher_students та teacher_settings_view.
    Повертає (handled: bool, extra_query: dict).
    """
    from django.contrib import messages
    from .models import AcademicYear, Semester, School

    action = (request.POST.get('action') or '').strip()
    if action not in {
        'create_academic_year',
        'update_academic_year',
        'delete_academic_year',
        'create_semester',
        'update_semester',
        'delete_semester',
    }:
        return False, {}

    if school is None:
        school = School.objects.first()

    try:
        if action == 'create_academic_year':
            start_d = parse_iso_date(request.POST.get('start_date'), 'Початок навчального року')
            end_d = parse_iso_date(request.POST.get('end_date'), 'Кінець навчального року')
            auto_sems = request.POST.get('auto_create_semesters') in ('1', 'true', 'on', 'yes')
            is_active = request.POST.get('is_active', '1') in ('1', 'true', 'on', 'yes')
            year, created_sems = save_academic_year_from_data(
                name=request.POST.get('name', ''),
                start_date=start_d,
                end_date=end_d,
                is_active=is_active,
                school=school,
                teacher=teacher,
                auto_create_semesters=auto_sems,
            )
            if created_sems:
                messages.success(
                    request,
                    f"Навчальний рік «{year.name}» створено разом із семестрами ({len(created_sems)})! 🎓"
                )
                return True, {'semester': created_sems[0].id, 'academic_year': year.id}
            messages.success(
                request,
                f"Навчальний рік «{year.name}» створено! Тепер додайте до нього семестри. 🎓"
            )
            return True, {'academic_year': year.id}

        if action == 'update_academic_year':
            year_id = request.POST.get('academic_year_id', '').strip()
            year = AcademicYear.objects.filter(pk=int(year_id)).first() if year_id.isdigit() else None
            if not year:
                messages.error(request, 'Навчальний рік не знайдено.')
                return True, {}
            start_d = parse_iso_date(request.POST.get('start_date'), 'Початок навчального року')
            end_d = parse_iso_date(request.POST.get('end_date'), 'Кінець навчального року')
            is_active = request.POST.get('is_active') in ('1', 'true', 'on', 'yes')
            save_academic_year_from_data(
                name=request.POST.get('name', ''),
                start_date=start_d,
                end_date=end_d,
                is_active=is_active,
                year_instance=year,
            )
            messages.success(request, f"Період навчального року «{year.name}» оновлено! ✅")
            return True, {'academic_year': year.id}

        if action == 'delete_academic_year':
            year_id = request.POST.get('academic_year_id', '').strip()
            year = AcademicYear.objects.filter(pk=int(year_id)).first() if year_id.isdigit() else None
            if year:
                year_name = year.name
                year.delete()
                messages.info(request, f"Навчальний рік «{year_name}» видалено.")
            return True, {}

        if action == 'create_semester':
            year_id = request.POST.get('academic_year_id', '').strip()
            year = AcademicYear.objects.filter(pk=int(year_id)).first() if year_id.isdigit() else None
            if not year:
                messages.error(request, 'Оберіть навчальний рік для створення семестру.')
                return True, {}
            start_d = parse_iso_date(request.POST.get('start_date'), 'Початок семестру')
            end_d = parse_iso_date(request.POST.get('end_date'), 'Кінець семестру')
            raw_num = (request.POST.get('number') or '').strip()
            number = int(raw_num) if raw_num.isdigit() and int(raw_num) > 0 else None
            sem = save_semester_from_data(
                academic_year=year,
                name=request.POST.get('name', ''),
                start_date=start_d,
                end_date=end_d,
                number=number,
                teacher=teacher,
            )
            messages.success(request, f"Семестр «{sem.name}» ({year.name}) створено! 📅")
            return True, {'semester': sem.id, 'academic_year': year.id}

        if action == 'update_semester':
            sem_id = request.POST.get('semester_id', '').strip()
            sem = Semester.objects.select_related('academic_year').filter(pk=int(sem_id)).first() if sem_id.isdigit() else None
            if not sem:
                messages.error(request, 'Семестр не знайдено.')
                return True, {}
            year_id = request.POST.get('academic_year_id', '').strip()
            year = AcademicYear.objects.filter(pk=int(year_id)).first() if year_id.isdigit() else sem.academic_year
            start_d = parse_iso_date(request.POST.get('start_date'), 'Початок семестру')
            end_d = parse_iso_date(request.POST.get('end_date'), 'Кінець семестру')
            raw_num = (request.POST.get('number') or '').strip()
            number = int(raw_num) if raw_num.isdigit() and int(raw_num) > 0 else sem.number
            sem = save_semester_from_data(
                academic_year=year,
                name=request.POST.get('name', ''),
                start_date=start_d,
                end_date=end_d,
                number=number,
                semester_instance=sem,
                teacher=teacher,
            )
            if teacher:
                ensure_teacher_semester_rollover(teacher)
            messages.success(request, f"Період семестру «{sem.name}» оновлено! ✅")
            return True, {'semester': sem.id, 'academic_year': year.id}

        if action == 'delete_semester':
            sem_id = request.POST.get('semester_id', '').strip()
            sem = Semester.objects.select_related('academic_year').filter(pk=int(sem_id)).first() if sem_id.isdigit() else None
            if sem:
                sem_name = sem.name
                year_id = sem.academic_year_id
                sem.delete()
                messages.info(request, f"Семестр «{sem_name}» видалено.")
                return True, {'academic_year': year_id}
            return True, {}

    except ValidationError as exc:
        err_msgs = exc.messages if hasattr(exc, 'messages') else [str(exc)]
        for msg in err_msgs:
            messages.error(request, msg)
        return True, {}

    return False, {}

