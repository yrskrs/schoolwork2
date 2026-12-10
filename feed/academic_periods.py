"""
Сервіс керування навчальними роками, семестрами, прив'язкою розкладу
та автоматичним перенесенням (копіюванням) розкладу після завершення семестру.
"""
import datetime
import logging
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


def _lock_teacher_row(teacher):
    """
    Серіалізує зміни розкладу одного вчителя в PostgreSQL.

    SQLite не підтримує SELECT FOR UPDATE, але серіалізує записи самостійно,
    тому перевірка можливостей backend'а потрібна, щоб не ламати локальні тести.
    """
    from .models import Teacher
    if not teacher or not getattr(teacher, 'pk', None):
        return
    if not connection.features.has_select_for_update:
        return
    Teacher.objects.select_for_update().filter(pk=teacher.pk).exists()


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


class SemesterLookup:
    """
    Резолвить семестр для дати, використовуючи одне читання БД на весь набір.

    Правила:
    - якщо є активний навчальний рік — розглядаються лише його семестри
      (це усуває вибір семестру минулого року, коли активний рік ще без семестрів);
    - якщо активного року немає — розглядаються всі семестри;
    - спершу семестр, що охоплює дату, далі найближчий наступний, далі останній.
    """

    def __init__(self, semesters=None, active_year_ids=None):
        self._semesters = list(semesters) if semesters is not None else None
        self._active_year_ids = set(active_year_ids) if active_year_ids is not None else None
        self._cache = {}

    @property
    def semesters(self):
        if self._semesters is None:
            from .models import Semester
            self._semesters = list(
                Semester.objects.select_related('academic_year').order_by('start_date', 'number', 'id')
            )
        return self._semesters

    @property
    def active_year_ids(self):
        if self._active_year_ids is None:
            from .models import AcademicYear
            self._active_year_ids = set(
                AcademicYear.objects.filter(is_active=True).values_list('id', flat=True)
            )
        return self._active_year_ids

    def for_date(self, ref_date=None):
        ref = ref_date or timezone.localdate()
        if ref not in self._cache:
            self._cache[ref] = self._resolve(ref)
        return self._cache[ref]

    def _resolve(self, ref):
        semesters = self.semesters
        if not semesters:
            return None

        active_ids = self.active_year_ids
        if active_ids:
            pool = [sem for sem in semesters if sem.academic_year_id in active_ids]
            if not pool:
                # Активний навчальний рік існує, але семестрів у ньому ще немає:
                # не підставляємо семестр іншого (минулого) року.
                return None
        else:
            pool = semesters

        containing = [sem for sem in pool if sem.start_date <= ref <= sem.end_date]
        if containing:
            return sorted(
                containing,
                key=lambda sem: (sem.start_date, sem.number, sem.id),
            )[0]

        upcoming = [sem for sem in pool if sem.start_date > ref]
        if upcoming:
            return sorted(upcoming, key=lambda sem: (sem.start_date, sem.number, sem.id))[0]

        return max(pool, key=lambda sem: (sem.end_date, sem.number, sem.id))


def get_current_or_target_semester(ref_date=None):
    """
    Повертає поточний семестр для ref_date, або найближчий наступний
    (наприклад, у міжсеместрову перерву), або останній завершений.
    Якщо семестри ще не створені — повертає None.
    """
    return SemesterLookup().for_date(ref_date)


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
                # У семестрі вже є урок на цей день/дзвінок: зберігаємо семестровий
                # запис, а дубльований legacy-слот прибираємо (він недосяжний у UI).
                logger.warning(
                    'Legacy-слот розкладу %s вчителя %s конфліктує з семестром %s; '
                    'видалено дубль.',
                    slot.pk, teacher.pk, semester.pk,
                )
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
        _lock_teacher_row(teacher)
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


def _find_source_semester(teacher, target_sem, ref, semesters):
    """Останній завершений семестр до target_sem, у якому вчитель має уроки."""
    from .models import TeacherLessonSchedule

    ended_before_target = [
        sem for sem in semesters
        if sem.end_date < ref and (
            sem.start_date < target_sem.start_date
            or (sem.start_date == target_sem.start_date and sem.number < target_sem.number)
            or (
                sem.start_date == target_sem.start_date
                and sem.number == target_sem.number
                and sem.id < target_sem.id
            )
        )
    ]
    for candidate in reversed(ended_before_target):
        if TeacherLessonSchedule.objects.filter(teacher=teacher, semester=candidate).exists():
            return candidate
    return None


def ensure_teacher_semester_rollover(teacher, ref_date=None):
    """
    Перевіряє, чи завершився попередній семестр (ref_date > prev.end_date),
    і якщо для нового/поточного семестру ще немає розкладу та запису ініціалізації —
    автоматично копіює розклад з останнього завершеного семестру і позначає його
    для перегляду та редагування вчителем (needs_review=True).

    Читання стану виконується без блокувань; блокування рядка вчителя беруть лише
    запити, які справді змінюють розклад, щоб уникнути гонки двох перших запитів
    після завершення семестру.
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

    target_sem = get_current_or_target_semester(ref)
    if target_sem is None:
        # Активний навчальний рік без семестрів: не переносимо розклад у чужий рік.
        return None

    legacy_exists = TeacherLessonSchedule.objects.filter(
        teacher=teacher, semester__isnull=True
    ).exists()
    existing_state = TeacherSemesterScheduleState.objects.filter(
        teacher=teacher, semester=target_sem
    ).select_related('semester__academic_year', 'copied_from_semester__academic_year').first()
    if not legacy_exists:
        if existing_state:
            return existing_state if existing_state.needs_review else None
        if TeacherLessonSchedule.objects.filter(teacher=teacher, semester=target_sem).exists():
            return None

    # Далі — рідкісний шлях із записом: legacy-слоти або автокопіювання.
    with transaction.atomic():
        _lock_teacher_row(teacher)
        if legacy_exists:
            bind_legacy_schedules_to_semester(teacher, target_sem)

        existing_state = TeacherSemesterScheduleState.objects.filter(
            teacher=teacher, semester=target_sem
        ).select_related('semester__academic_year', 'copied_from_semester__academic_year').first()
        if existing_state:
            return existing_state if existing_state.needs_review else None
        if TeacherLessonSchedule.objects.filter(teacher=teacher, semester=target_sem).exists():
            return None

        source_sem = _find_source_semester(teacher, target_sem, ref, semesters)
        if not source_sem:
            return None

        copied = copy_semester_schedule(
            teacher,
            source_sem,
            target_sem,
            mark_for_review=True,
            overwrite=False,
        )
        if not copied:
            return None
        return TeacherSemesterScheduleState.objects.filter(
            teacher=teacher, semester=target_sem, needs_review=True
        ).select_related('semester__academic_year', 'copied_from_semester__academic_year').first()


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


def ensure_teacher_semester_rollover_for_request(teacher, request=None, ref_date=None):
    """
    Виконує автокопіювання не більше одного разу на HTTP-запит для вчителя.

    Контекстний процесор, сторінка розкладу й live-status викликають перевірку
    з різних місць; без цього прапорця rollover виконувався 4 рази за запит.
    """
    if not teacher:
        return None
    teacher_id = getattr(teacher, 'pk', None)
    if request is not None:
        if getattr(request, '_semester_rollover_teacher_id', None) == teacher_id:
            return None
        result = ensure_teacher_semester_rollover(teacher, ref_date=ref_date)
        request._semester_rollover_teacher_id = teacher_id
        return result
    return ensure_teacher_semester_rollover(teacher, ref_date=ref_date)


def get_teacher_pending_schedule_review(teacher, ref_date=None, request=None):
    """
    Запускає перевірку автокопіювання та повертає стан семестру,
    що потребує перегляду для редагування (або None).
    """
    from .models import TeacherSemesterScheduleState
    if not teacher:
        return None
    ensure_teacher_semester_rollover_for_request(teacher, request=request, ref_date=ref_date)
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
            outside = year.semesters.exclude(
                start_date__gte=start_date,
                end_date__lte=end_date,
            )
            if outside.exists():
                names = ', '.join(
                    f'«{sem.name}» ({sem.start_date.strftime("%d.%m.%Y")} – '
                    f'{sem.end_date.strftime("%d.%m.%Y")})'
                    for sem in outside
                )
                raise ValidationError(
                    'Нові дати навчального року не охоплюють наявні семестри: ' + names
                )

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
    from .models import AcademicYear, Semester, School, TeacherLessonSchedule

    action = (request.POST.get('action') or '').strip()
    period_actions = {
        'create_academic_year',
        'update_academic_year',
        'delete_academic_year',
        'create_semester',
        'update_semester',
        'delete_semester',
    }
    if action not in period_actions:
        return False, {}

    if not request.user.is_superuser:
        messages.error(
            request,
            'Керування навчальними роками та семестрами доступне лише супер-адміністратору. '
            'Зверніться до адміністратора закладу.',
        )
        return True, {}

    force_delete = request.POST.get('force_delete') in ('1', 'true', 'on', 'yes')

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
                affected = TeacherLessonSchedule.objects.filter(semester__academic_year=year).count()
                if affected and not force_delete:
                    messages.error(
                        request,
                        f'У навчальному році «{year.name}» є {affected} уроків розкладу всіх учителів. '
                        'Підтвердіть видалення ще раз.',
                    )
                    return True, {'academic_year': year.id}
                year_name = year.name
                logger.warning(
                    'Видалення навчального року id=%s name=%s; уроків розкладу: %s; ініціатор: %s',
                    year.id, year_name, affected, request.user.pk,
                )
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
                affected = TeacherLessonSchedule.objects.filter(semester=sem).count()
                if affected and not force_delete:
                    messages.error(
                        request,
                        f'У семестрі «{sem.name}» є {affected} уроків розкладу всіх учителів. '
                        'Підтвердіть видалення ще раз.',
                    )
                    return True, {'academic_year': sem.academic_year_id}
                sem_name = sem.name
                year_id = sem.academic_year_id
                logger.warning(
                    'Видалення семестру id=%s name=%s; уроків розкладу: %s; ініціатор: %s',
                    sem.id, sem_name, affected, request.user.pk,
                )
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

