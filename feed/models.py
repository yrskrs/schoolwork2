from school_sync.django_backend import LocalRosterMixin
"""
Моделі Django для шкільної мікро-соціальної мережі SchoolNet.

Структура:
    - Subject      — навчальний предмет
    - ClassGroup   — клас (наприклад: 9А, 10Б)
    - Teacher      — профіль вчителя (пов'язаний з Django User)
    - Assignment   — навчальне завдання з файлами, статусами, фільтрами
    - AssignmentFile — прикріплені файли до завдання
"""

import os
import re
import math
import json
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone

# Registered with the feed app, kept separate from the main model module.
from .submission_notifications import SubmissionNotification, SubmissionNotificationSettings



# ─── Предмет ──────────────────────────────────────────────────────────────────
class Subject(models.Model):
    """Навчальний предмет (Математика, Фізика тощо)."""
    name = models.CharField('Назва предмету', max_length=100, unique=True)
    icon = models.CharField(
        'Емодзі-іконка',
        max_length=10,
        default='📚',
        help_text='Емодзі для відображення поруч із назвою'
    )
    color = models.CharField(
        'Колір (HEX)',
        max_length=7,
        default='#6366f1',
        help_text='Колір мітки предмету, наприклад #6366f1'
    )
    created_by = models.ForeignKey(
        'Teacher',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_subjects',
        verbose_name='Створено вчителем'
    )

    class Meta:
        verbose_name = 'Предмет'
        verbose_name_plural = 'Предмети'
        ordering = ['name']

    def __str__(self):
        return f"{self.icon} {self.name}"


# ─── Клас ─────────────────────────────────────────────────────────────────────
class ClassGroup(LocalRosterMixin, models.Model):
    """Клас або група учнів (наприклад: 9А, 10Б, 11В)."""
    name = models.CharField('Назва класу', max_length=20, unique=True)
    integration_active = models.BooleanField(default=True)
    grade = models.PositiveSmallIntegerField('Паралель (цифра)', default=9)
    letter = models.CharField('Літера класу', max_length=3, default='А')
    created_by = models.ForeignKey(
        'Teacher',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_classes',
        verbose_name='Створено вчителем'
    )

    class Meta:
        verbose_name = 'Клас'
        verbose_name_plural = 'Класи'
        ordering = ['grade', 'letter', 'name']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.name:
            import re
            m = re.search(r'(\d+)', str(self.name))
            if m:
                try:
                    self.grade = int(m.group(1))
                except (ValueError, TypeError):
                    pass
            m_letter = re.search(r'\d+[\s\-_]*([A-Za-zА-Яа-яІіЇїЄєҐґ]+)', str(self.name))
            if m_letter:
                self.letter = m_letter.group(1).upper()
            else:
                letters = re.findall(r'[A-Za-zА-Яа-яІіЇїЄєҐґ]', str(self.name))
                if letters:
                    self.letter = letters[-1].upper()
        super().save(*args, **kwargs)



# ─── Учень ────────────────────────────────────────────────────────────────────
class Student(LocalRosterMixin, models.Model):
    """Профіль учня школи."""
    first_name = models.CharField("Ім'я", max_length=100)
    middle_name = models.CharField(max_length=100, blank=True, default='')
    integration_active = models.BooleanField(default=True)
    last_name = models.CharField("Прізвище", max_length=100)
    class_group = models.ForeignKey(
        ClassGroup,
        on_delete=models.CASCADE,
        related_name='students',
        verbose_name='Клас'
    )
    notes = models.TextField('Нотатки вчителя', blank=True, default='')
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Оновлено', auto_now=True)

    class Meta:
        verbose_name = 'Учень'
        verbose_name_plural = 'Учні'
        ordering = ['class_group__grade', 'class_group__letter', 'last_name', 'first_name']

    def __str__(self):
        c_name = self.class_group.name if self.class_group else '—'
        return f"{self.last_name} {self.first_name} ({c_name})"

    def get_full_name(self):
        return ' '.join(part for part in (self.last_name, self.first_name, self.middle_name) if part).strip()

    def get_initials(self):
        ln = (self.last_name or '').strip()
        fn = (self.first_name or '').strip()
        if ln and fn:
            return f"{ln[0]}{fn[0]}".upper()
        if ln:
            return ln[:2].upper()
        if fn:
            return fn[:2].upper()
        return "У"

    def get_submissions_count(self):
        """Рахує кількість зданих робіт цього учня."""
        from .student_matcher import is_same_student_identity
        from .roster_identity import has_stable_class_roster
        bound = Submission.objects.filter(student=self).count()
        if has_stable_class_roster(self.class_group):
            return bound
        # Legacy names can only add unbound historical rows when unambiguous.
        if Student.objects.filter(class_group_id=self.class_group_id, first_name=self.first_name, last_name=self.last_name).exclude(pk=self.pk).exists():
            return bound
        return bound + sum(1 for sub in Submission.objects.filter(student__isnull=True, outside_student_id__isnull=True, class_group_id=self.class_group_id)
            if is_same_student_identity(self.last_name,self.first_name,sub.last_name,sub.first_name))

    def sync_submissions(self, old_last_name=None, old_first_name=None, old_class_group=None):
        """
        Синхронізує здані роботи при зміні імені, прізвища або класу учня.
        """
        from .student_matcher import is_same_student_identity
        
        search_last = old_last_name or self.last_name
        search_first = old_first_name or self.first_name
        search_class = old_class_group or self.class_group

        if not search_class:
            return 0

        qs = Submission.objects.filter(class_group=search_class)
        from .roster_identity import has_stable_class_roster
        allow_name_match = not has_stable_class_roster(search_class) and not Student.objects.filter(
            class_group=search_class, last_name__iexact=search_last, first_name__iexact=search_first).exclude(pk=self.pk).exists()
        matching_ids = []
        for sub in qs:
            if sub.student_id == self.pk or (sub.student_id is None and sub.outside_student_id is None and allow_name_match and is_same_student_identity(search_last, search_first, sub.last_name, sub.first_name)):
                matching_ids.append(sub.id)

        updated_count = 0
        if matching_ids:
            updated_count = Submission.objects.filter(id__in=matching_ids).update(
                last_name=self.last_name,
                first_name=self.first_name,
                student=self
            )
        return updated_count


# ─── Профіль вчителя ──────────────────────────────────────────────────────────
class Teacher(models.Model):
    """Профіль вчителя, прив'язаний до облікового запису Django."""
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='teacher_profile',
        verbose_name='Обліковий запис'
    )
    full_name = models.CharField('ПІБ вчителя', max_length=200)
    subjects = models.ManyToManyField(
        Subject,
        verbose_name='Предмети',
        blank=True
    )
    classes = models.ManyToManyField(
        ClassGroup,
        verbose_name='Класи',
        blank=True
    )
    avatar_color = models.CharField(
        'Колір аватара',
        max_length=7,
        default='#6366f1'
    )
    avatar_image = models.ImageField(
        'Фото аватара',
        upload_to='teacher_avatars/',
        null=True,
        blank=True,
        help_text='Завантажте квадратне фото або зображення для аватара'
    )
    conducted_lessons_manual_count = models.PositiveIntegerField(
        'Встановлена вручну кількість проведених уроків',
        null=True,
        blank=True,
        help_text='Якщо вказано вчителем, використовується це число замість системного авто-розрахунку'
    )
    conducted_lessons_last_modified = models.DateTimeField(
        'Час останньої зміни лічильника',
        null=True,
        blank=True
    )

    class Meta:
        verbose_name = 'Вчитель'
        verbose_name_plural = 'Вчителі'

    def __str__(self):
        return self.full_name

    def get_initials(self):
        """Повертає ініціали для відображення в аватарі."""
        parts = self.full_name.split()
        if len(parts) >= 2:
            return f"{parts[0][0]}{parts[1][0]}".upper()
        return self.full_name[:2].upper()

    def get_default_subject(self):
        """Повертає предмет, якщо він один — для автопідстановки."""
        subjects = self.subjects.all()
        if subjects.count() == 1:
            return subjects.first()
        return None

    def get_most_taught_subject(self):
        """Повертає предмет, який вчитель викладає найбільше (за розкладом уроків або створеними завданнями)."""
        from django.db.models import Count
        from .academic_periods import get_schedules_queryset_for_teacher
        active_schedules = get_schedules_queryset_for_teacher(self, allow_rollover=False)
        sch_subj = (
            active_schedules.filter(subject__isnull=False)
            .values('subject')
            .annotate(cnt=Count('id'))
            .order_by('-cnt')
            .first()
        )
        if sch_subj and sch_subj.get('subject'):
            subj = self.subjects.filter(pk=sch_subj['subject']).first()
            if subj:
                return subj

        asgn_subj = (
            self.assignments.filter(subject__isnull=False)
            .values('subject')
            .annotate(cnt=Count('id'))
            .order_by('-cnt')
            .first()
        )
        if asgn_subj and asgn_subj.get('subject'):
            subj = self.subjects.filter(pk=asgn_subj['subject']).first()
            if subj:
                return subj

        return self.get_default_subject() or self.subjects.first()


    def get_calculated_conducted_lessons(self, semester_start_date=None):
        """
        Підраховує кількість проведених уроків на основі ОПУБЛІКОВАНИХ ЗАВДАНЬ вчителя.
        Враховуються уроки, час яких уже настав (або минув) від початку навчального року / семестру,
        і для яких є опубліковане завдання (Assignment.STATUS_PUBLISHED).
        Чернетки, видалені або неопубліковані завдання суворо ігноруються.
        """
        import datetime
        from django.utils import timezone
        now = timezone.localtime(timezone.now())
        today = now.date()
        now_minutes = now.time().hour * 60 + now.time().minute

        if not semester_start_date:
            from .academic_periods import get_active_semester_for_date, get_active_academic_year_for_date
            active_sem = get_active_semester_for_date(today)
            if active_sem:
                semester_start_date = active_sem.start_date
            else:
                active_year = get_active_academic_year_for_date(today)
                if active_year:
                    semester_start_date = active_year.start_date
                elif today.month >= 9:
                    semester_start_date = datetime.date(today.year, 9, 1)
                else:
                    semester_start_date = datetime.date(today.year - 1, 9, 1)

        if semester_start_date > today:
            semester_start_date = today

        from .models import Assignment
        published_assignments = self.assignments.filter(
            status=Assignment.STATUS_PUBLISHED
        ).prefetch_related('schedule_targets__class_group', 'schedule_targets__bell_slot', 'classes')

        conducted_count = 0
        counted_lessons = set()  # (class_id, date, slot_number, assignment_id)

        for assignment in published_assignments:
            targets = list(assignment.schedule_targets.all())
            if targets:
                for target in targets:
                    t_date = target.target_date
                    if not t_date:
                        t_date = timezone.localtime(assignment.published_at).date() if assignment.published_at else None
                    if not t_date or t_date < semester_start_date or t_date > today:
                        continue
                    slot = target.bell_slot
                    slot_num = slot.lesson_number if slot else 0
                    if t_date == today and slot and slot.start_time:
                        s_min = slot.start_time.hour * 60 + slot.start_time.minute
                        if now_minutes < s_min:
                            continue  # Урок ще не розпочався сьогодні

                    lesson_key = (target.class_group_id, t_date, slot_num, assignment.id)
                    if lesson_key not in counted_lessons:
                        counted_lessons.add(lesson_key)
                        conducted_count += 1
            else:
                pub_date = timezone.localtime(assignment.published_at).date() if assignment.published_at else None
                if pub_date and semester_start_date <= pub_date <= today:
                    for cls in assignment.classes.all():
                        lesson_key = (cls.id, pub_date, 0, assignment.id)
                        if lesson_key not in counted_lessons:
                            counted_lessons.add(lesson_key)
                            conducted_count += 1

        return conducted_count

    def get_conducted_lessons_info(self):
        """
        Повертає словник з даними лічильника проведених уроків:
        count: актуальне число (ручне або авто),
        is_manual: чи число змінене вчителем вручну,
        calculated_count: системно розраховане число,
        manual_count: ручне число (якщо встановлено),
        period_label: підпис періоду розрахунку.
        """
        from django.utils import timezone
        from .academic_periods import get_active_semester_for_date, get_active_academic_year_for_date
        today = timezone.localtime(timezone.now()).date()
        active_sem = get_active_semester_for_date(today)
        if active_sem:
            period_label = f"з {active_sem.start_date.strftime('%d.%m.%Y')} • {active_sem.name}"
        else:
            active_year = get_active_academic_year_for_date(today)
            if active_year:
                period_label = f"з {active_year.start_date.strftime('%d.%m.%Y')} • {active_year.name}"
            else:
                period_label = "з 1 вересня"

        calc = self.get_calculated_conducted_lessons()
        if self.conducted_lessons_manual_count is not None:
            return {
                'count': self.conducted_lessons_manual_count,
                'is_manual': True,
                'calculated_count': calc,
                'manual_count': self.conducted_lessons_manual_count,
                'period_label': period_label,
            }
        return {
            'count': calc,
            'is_manual': False,
            'calculated_count': calc,
            'manual_count': None,
            'period_label': period_label,
        }

    @property
    def pending_reviews_count(self):
        """Кількість неперевірених/неоцінених робіт учнів по завданнях цього вчителя (тільки актуальні спроби)."""
        from django.db.models import Q
        from .models import Submission
        return Submission.objects.filter(
            assignment__teacher=self,
            is_latest_attempt=True
        ).filter(
            Q(grade__isnull=True) | Q(grade='')
        ).count()

    @property
    def has_cloud_storage(self):
        """Перевіряє, чи підключено хоча б одне хмарне сховище (Nextcloud чи Google Drive)."""
        try:
            cs = getattr(self, 'cloud_storage', None)
            if cs:
                return cs.has_any_connected()
        except Exception:
            pass
        return False

    def get_cloud_storage(self):
        """Отримує або створює конфігурацію хмарного сховища вчителя."""
        storage, _ = TeacherCloudStorage.objects.get_or_create(teacher=self)
        return storage


# ─── Хмарні сховища вчителя (Nextcloud, Google Drive) ─────────────────────────
class TeacherCloudStorage(models.Model):
    """
    Налаштування підключення хмарних сховищ вчителя (Nextcloud та Google Drive).
    Дозволяє прикріплювати файли до завдань безпосередньо з хмарного диску.
    """
    teacher = models.OneToOneField(
        Teacher,
        on_delete=models.CASCADE,
        related_name='cloud_storage',
        verbose_name='Вчитель'
    )
    # Nextcloud
    nextcloud_enabled = models.BooleanField('Nextcloud увімкнено', default=False)
    nextcloud_url = models.CharField('URL сервера Nextcloud', max_length=500, blank=True)
    nextcloud_username = models.CharField('Користувач Nextcloud', max_length=255, blank=True)
    nextcloud_password = models.CharField('Пароль / App Password', max_length=500, blank=True)
    nextcloud_ignore_ssl = models.BooleanField('Ігнорувати SSL помилки (для локальних серверів)', default=False)

    # Google Drive
    google_drive_enabled = models.BooleanField('Google Drive увімкнено', default=False)
    google_client_id = models.CharField('Google Client ID', max_length=500, blank=True)
    google_client_secret = models.CharField('Google Client Secret', max_length=500, blank=True)
    google_access_token = models.TextField('Google Access Token', blank=True)
    google_refresh_token = models.TextField('Google Refresh Token', blank=True)
    google_token_expiry = models.DateTimeField('Термін дії токена', null=True, blank=True)
    google_user_email = models.CharField('Google Email', max_length=255, blank=True)
    google_password = models.CharField('Google Пароль / App Password', max_length=500, blank=True)
    google_folder_link = models.CharField('Посилання на папку / диск Google Drive', max_length=500, blank=True)
    google_api_key = models.CharField('Google API Key (опціонально для автоматичного перегляду папок)', max_length=500, blank=True)

    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Оновлено', auto_now=True)

    class Meta:
        verbose_name = 'Хмарне сховище вчителя'
        verbose_name_plural = 'Хмарні сховища вчителів'

    def __str__(self):
        return f"Хмарні сховища: {self.teacher.full_name}"

    def has_nextcloud(self):
        return bool(self.nextcloud_enabled and self.nextcloud_url and self.nextcloud_username and self.nextcloud_password)

    def has_google_drive(self):
        # Public links need no account. This flag means configured, not verified.
        return bool(self.google_drive_enabled)

    def has_any_connected(self):
        return self.has_nextcloud() or self.has_google_drive()

    def get_nextcloud_client(self):
        from .cloud_storage import NextcloudClient
        return NextcloudClient(
            base_url=self.nextcloud_url,
            username=self.nextcloud_username,
            password=self.nextcloud_password,
            ignore_ssl=self.nextcloud_ignore_ssl
        )

    def get_google_drive_client(self):
        from .cloud_storage import GoogleDriveClient
        return GoogleDriveClient(
            client_id=self.google_client_id,
            client_secret=self.google_client_secret,
            access_token=self.google_access_token,
            refresh_token=self.google_refresh_token,
            token_expiry=self.google_token_expiry,
            email=self.google_user_email,
            password=self.google_password,
            folder_link=self.google_folder_link,
            api_key=self.google_api_key
        )



# ─── Розклад дзвінків ────────────────────────────────────────────────────────
class BellSchedule(models.Model):
    """
    Загальношкільний розклад дзвінків (час уроків та перерв).
    """
    lesson_number = models.PositiveSmallIntegerField('Номер уроку', unique=True)
    start_time = models.TimeField('Початок уроку')
    end_time = models.TimeField('Кінець уроку')
    order = models.PositiveSmallIntegerField('Порядок', default=1)

    class Meta:
        verbose_name = 'Дзвінок / урок'
        verbose_name_plural = 'Розклад дзвінків'
        ordering = ['lesson_number']

    def __str__(self):
        st = self.start_time.strftime('%H:%M') if self.start_time else '—'
        et = self.end_time.strftime('%H:%M') if self.end_time else '—'
        return f"{self.lesson_number} урок ({st} – {et})"

    @property
    def duration_minutes(self):
        """Тривалість уроку у хвилинах."""
        if not self.start_time or not self.end_time:
            return 45
        s = self.start_time.hour * 60 + self.start_time.minute
        e = self.end_time.hour * 60 + self.end_time.minute
        return max(0, e - s)

    def get_break_after(self):
        """
        Автоматично розраховує час перерви до наступного уроку (у хвилинах).
        Наприклад: 1-й урок завершується о 09:15, 2-й починається о 09:25 -> 10 хв.
        """
        next_slot = BellSchedule.objects.filter(lesson_number__gt=self.lesson_number).order_by('lesson_number').first()
        if not next_slot or not next_slot.start_time or not self.end_time:
            return None
        e = self.end_time.hour * 60 + self.end_time.minute
        s = next_slot.start_time.hour * 60 + next_slot.start_time.minute
        diff = s - e
        return diff if diff > 0 else 0

    @classmethod
    def seed_default_schedule(cls):
        """Створює типовий розклад дзвінків (1-8 уроки), якщо таблиця порожня."""
        if cls.objects.exists():
            return
        import datetime
        default_slots = [
            (1, '08:30', '09:15'),
            (2, '09:25', '10:10'),
            (3, '10:25', '11:10'),
            (4, '11:25', '12:10'),
            (5, '12:20', '13:05'),
            (6, '13:15', '14:00'),
            (7, '14:10', '14:55'),
            (8, '15:05', '15:50'),
        ]
        for num, st, et in default_slots:
            sh, sm = map(int, st.split(':'))
            eh, em = map(int, et.split(':'))
            cls.objects.create(
                lesson_number=num,
                start_time=datetime.time(sh, sm),
                end_time=datetime.time(eh, em),
                order=num
            )


# ─── Навчальний рік та семестри ───────────────────────────────────────────────
class AcademicYear(models.Model):
    """Навчальний рік із заданим періодом навчання, що ділиться на семестри."""
    school = models.ForeignKey(
        'School',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='academic_years',
        verbose_name='Заклад освіти'
    )
    name = models.CharField('Назва навчального року', max_length=100)
    start_date = models.DateField('Початок навчального року')
    end_date = models.DateField('Кінець навчального року')
    is_active = models.BooleanField('Активний навчальний рік', default=True)
    created_by = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_academic_years',
        verbose_name='Створив вчитель'
    )
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Оновлено', auto_now=True)

    class Meta:
        verbose_name = 'Навчальний рік'
        verbose_name_plural = 'Навчальні роки'
        ordering = ['-start_date', '-id']

    def __str__(self):
        return f"{self.name} ({self.start_date.strftime('%d.%m.%Y')} – {self.end_date.strftime('%d.%m.%Y')})"

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError('Дата початку навчального року не може бути пізніше за дату завершення.')
        if self.start_date and self.end_date:
            overlapping = AcademicYear.objects.filter(
                start_date__lte=self.end_date,
                end_date__gte=self.start_date,
            )
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)
            if overlapping.exists():
                conflict = overlapping.first()
                raise ValidationError(
                    f'Період перетинається з навчальним роком «{conflict.name}» '
                    f'({conflict.start_date.strftime("%d.%m.%Y")} – '
                    f'{conflict.end_date.strftime("%d.%m.%Y")}).'
                )

    def status_for_date(self, ref_date=None):
        ref = ref_date or timezone.localdate()
        if ref < self.start_date:
            return 'upcoming'
        if ref > self.end_date:
            return 'ended'
        return 'current'


class Semester(models.Model):
    """Навчальний семестр у межах навчального року."""
    academic_year = models.ForeignKey(
        AcademicYear,
        on_delete=models.CASCADE,
        related_name='semesters',
        verbose_name='Навчальний рік'
    )
    name = models.CharField('Назва семестру', max_length=100)
    number = models.PositiveSmallIntegerField('Порядковий номер', default=1)
    start_date = models.DateField('Початок семестру')
    end_date = models.DateField('Кінець семестру')
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Оновлено', auto_now=True)

    class Meta:
        verbose_name = 'Семестр'
        verbose_name_plural = 'Семестри'
        ordering = ['academic_year__start_date', 'number', 'start_date', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['academic_year', 'number'],
                name='uniq_semester_number_per_year',
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.academic_year.name})"

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError('Дата початку семестру не може бути пізніше за дату завершення.')
        if self.academic_year_id and self.start_date and self.end_date:
            if self.start_date < self.academic_year.start_date or self.end_date > self.academic_year.end_date:
                raise ValidationError(
                    f'Період семестру має входити в межі навчального року '
                    f'({self.academic_year.start_date.strftime("%d.%m.%Y")} – {self.academic_year.end_date.strftime("%d.%m.%Y")}).'
                )
            overlapping = Semester.objects.filter(
                academic_year_id=self.academic_year_id,
                start_date__lte=self.end_date,
                end_date__gte=self.start_date,
            )
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)
            if overlapping.exists():
                conflict = overlapping.first()
                raise ValidationError(f'Період перетинається з існуючим семестром «{conflict.name}».')
            duplicate_number = Semester.objects.filter(
                academic_year_id=self.academic_year_id,
                number=self.number,
            )
            if self.pk:
                duplicate_number = duplicate_number.exclude(pk=self.pk)
            if duplicate_number.exists():
                raise ValidationError(
                    f'Семестр із номером {self.number} уже існує в цьому навчальному році.'
                )

    def status_for_date(self, ref_date=None):
        ref = ref_date or timezone.localdate()
        if ref < self.start_date:
            return 'upcoming'
        if ref > self.end_date:
            return 'ended'
        return 'current'


class TeacherSemesterScheduleState(models.Model):
    """
    Відстежує автокопіювання розкладу вчителя у новий семестр та статус перегляду для редагування.
    """
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        related_name='semester_schedule_states',
        verbose_name='Вчитель'
    )
    semester = models.ForeignKey(
        Semester,
        on_delete=models.CASCADE,
        related_name='teacher_schedule_states',
        verbose_name='Семестр'
    )
    copied_from_semester = models.ForeignKey(
        Semester,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='copied_to_states',
        verbose_name='Скопійовано з семестру'
    )
    copied_at = models.DateTimeField('Час копіювання', null=True, blank=True)
    needs_review = models.BooleanField('Потребує перегляду для редагування', default=False)
    reviewed_at = models.DateTimeField('Переглянуто', null=True, blank=True)

    class Meta:
        verbose_name = 'Стан розкладу семестру'
        verbose_name_plural = 'Стани розкладу семестрів'
        unique_together = [('teacher', 'semester')]

    def __str__(self):
        return f"{self.teacher.full_name} • {self.semester}"


# ─── Розклад уроків вчителя ───────────────────────────────────────────────────
class TeacherLessonSchedule(models.Model):
    """
    Розклад уроків вчителя по семестрах, днях тижня та класах.
    """
    DAY_MONDAY = 1
    DAY_TUESDAY = 2
    DAY_WEDNESDAY = 3
    DAY_THURSDAY = 4
    DAY_FRIDAY = 5
    DAY_SATURDAY = 6

    DAY_CHOICES = [
        (DAY_MONDAY, 'Понеділок'),
        (DAY_TUESDAY, 'Вівторок'),
        (DAY_WEDNESDAY, 'Середа'),
        (DAY_THURSDAY, 'Четвер'),
        (DAY_FRIDAY, "П'ятниця"),
        (DAY_SATURDAY, 'Субота'),
    ]

    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        related_name='lesson_schedules',
        verbose_name='Вчитель'
    )
    semester = models.ForeignKey(
        Semester,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='lesson_schedules',
        verbose_name='Семестр'
    )
    day_of_week = models.PositiveSmallIntegerField(
        'День тижня',
        choices=DAY_CHOICES,
        default=DAY_MONDAY
    )
    bell_slot = models.ForeignKey(
        BellSchedule,
        on_delete=models.CASCADE,
        related_name='teacher_lessons',
        verbose_name='Урок / дзвінок'
    )
    class_group = models.ForeignKey(
        ClassGroup,
        on_delete=models.CASCADE,
        related_name='lesson_schedules',
        verbose_name='Клас'
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='lesson_schedules',
        verbose_name='Предмет'
    )

    class Meta:
        verbose_name = 'Урок вчителя за розкладом'
        verbose_name_plural = 'Розклад уроків вчителів'
        ordering = ['day_of_week', 'bell_slot__lesson_number']
        constraints = [
            models.UniqueConstraint(
                fields=['teacher', 'day_of_week', 'bell_slot'],
                condition=models.Q(semester__isnull=True),
                name='uniq_teacher_schedule_legacy',
            ),
            models.UniqueConstraint(
                fields=['teacher', 'semester', 'day_of_week', 'bell_slot'],
                condition=models.Q(semester__isnull=False),
                name='uniq_teacher_schedule_semester',
            ),
        ]

    def __str__(self):
        day_name = dict(self.DAY_CHOICES).get(self.day_of_week, '')
        return f"{day_name} • {self.bell_slot.lesson_number} ур. • {self.class_group.name} ({self.teacher.full_name})"


# ─── Завдання ─────────────────────────────────────────────────────────────────
class Assignment(models.Model):
    """
    Навчальне завдання з підтримкою:
    - кількох статусів (чернетка / відкладена публікація / опубліковано)
    - індивідуальних завдань для конкретного учня
    - прикріплення файлів та посилань
    """

    # Статуси завдання
    STATUS_PUBLISHED = 'published'
    STATUS_DRAFT = 'draft'
    STATUS_SCHEDULED = 'scheduled'
    STATUS_ARCHIVED = 'archived'

    STATUS_CHOICES = [
        (STATUS_PUBLISHED, '✅ Опубліковано'),
        (STATUS_DRAFT, '📝 Чернетка'),
        (STATUS_SCHEDULED, '⏰ Відкладена публікація'),
        (STATUS_ARCHIVED, '📦 Архів'),
    ]

    # ── Основні поля ─────────────────────────────────────────────────────────
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        related_name='assignments',
        verbose_name='Вчитель'
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='Предмет'
    )
    title = models.CharField('Тема завдання', max_length=300)
    description = models.TextField('Опис / умова завдання', blank=True)

    # ── Адресація (клас або індивідуально) ──────────────────────────────────
    classes = models.ManyToManyField(
        ClassGroup,
        blank=True,
        verbose_name='Призначено класам'
    )
    is_individual = models.BooleanField(
        'Індивідуальне завдання',
        default=False,
        help_text='Якщо True — завдання для конкретного учня'
    )
    student_name = models.CharField(
        "Ім'я учня",
        max_length=200,
        blank=True,
        help_text="Повне ім'я учня для індивідуального завдання"
    )

    # ── Посилання (опціонально) ───────────────────────────────────────────────
    link_url = models.URLField(
        'Посилання',
        blank=True,
        help_text='Зовнішнє або внутрішнє посилання на матеріал'
    )
    link_label = models.CharField(
        'Підпис посилання',
        max_length=200,
        blank=True,
        help_text='Текст кнопки/посилання (якщо порожньо — URL)'
    )
    youtube_url = models.URLField(
        'Посилання на YouTube відео',
        blank=True,
        help_text='Відео буде вбудовано безпосередньо на сторінці завдання'
    )

    # ── Статус та публікація ───────────────────────────────────────────────────
    status = models.CharField(
        'Статус',
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_DRAFT
    )
    scheduled_at = models.DateTimeField(
        'Час відкладеної публікації',
        null=True,
        blank=True
    )
    due_date = models.DateField(
        'Термін виконання',
        null=True,
        blank=True
    )

    # ── Метадані ──────────────────────────────────────────────────────────────
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Оновлено', auto_now=True)
    published_at = models.DateTimeField('Опубліковано', null=True, blank=True)
    unarchived_at = models.DateTimeField('Час розархівації', null=True, blank=True)
    views_count = models.PositiveIntegerField('Кількість переглядів', default=0)

    # ── Зв'язок з оригіналом (для дублювання) ────────────────────────────────
    duplicated_from = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='duplicates',
        verbose_name='Дубліковано з'
    )

    # ── Дефолтні критерії ШІ для цього завдання ─────────────────────────────
    default_ai_preset = models.ForeignKey(
        'AICriteriaPreset',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='default_for_assignments',
        verbose_name='Шаблон оцінювання за замовчуванням'
    )
    default_ai_grs = models.TextField(
        'Активні ГР за замовчуванням (JSON)',
        blank=True,
        default='',
        help_text='JSON-список code ГР, наприклад ["ГР 1","ГР 2"]'
    )
    class_ai_overrides = models.JSONField(
        'Критерії ШІ для окремих класів', default=dict, blank=True,
        help_text='Для кожного класу: шаблон та обрані групи результатів. Порожнє значення успадковує критерії завдання.'
    )

    def get_ai_policy(self, class_group=None):
        """The same assignment/class policy for teacher, batch and student checks."""
        preset = self.default_ai_preset
        grs = self.get_default_gr_list()
        override = (self.class_ai_overrides or {}).get(str(getattr(class_group, 'pk', class_group)), {})
        if isinstance(override, dict) and override.get('preset_id'):
            class_preset = AICriteriaPreset.objects.filter(pk=override['preset_id']).first()
            if class_preset:
                preset, grs = class_preset, override.get('grs') or []
        if preset and preset.evaluation_type == 'traditional':
            grs = []
        return preset, grs

    # ── Самоперевірка учнем (Student AI Self-Check) ───────────────────────────
    allow_student_ai_check = models.BooleanField(
        'Дозволити учням самоперевірку ШІ',
        default=True,
        help_text='Якщо True — учень може 1 раз перевірити здану роботу через ШІ'
    )
    allow_ai_usage = models.BooleanField(
        'Дозволити використання ШІ учнями',
        default=False,
        help_text='Якщо увімкнено, учням дозволено використовувати генеративний ШІ для виконання завдання'
    )
    ai_thinking_mode = models.BooleanField(
        'Режим глибокого мислення ШІ (Thinking mode)',
        default=False,
        help_text='Увімкніть для складних завдань: ШІ виконуватиме поглиблений покроковий аналіз робіт перед виставленням оцінки'
    )
    custom_criteria = models.TextField(
        'Індивідуальні критерії оцінювання',
        blank=True,
        default='',
        help_text='Власні детальні критерії та шкала оцінювання саме для цього завдання (враховуються вчителем та ШІ при перевірці)'
    )
    teacher_ai_instructions = models.TextField(
        'Вказівки для ШІ при оцінюванні',
        blank=True,
        default='',
        help_text='Внутрішні конфіденційні вказівки вчителя для ШІ (наприклад, поблажки слабшому класу, пріоритет змісту над оформленням тощо). Приховано від учнів.'
    )
    no_submission_required = models.BooleanField(
        'Не вимагає здачі робіт (завдання для опрацювання / усне)',
        default=False,
        help_text='Якщо увімкнено — на сайті вимикається кнопка здачі робіт для учнів (робота не передбачає завантаження матеріалів на сервер)'
    )
    ai_task_understanding = models.TextField(
        'Аналіз розуміння завдання ШІ (JSON)',
        blank=True,
        default='',
        help_text='Збережений результат попереднього аналізу завдання штучним інтелектом (виявлені завдання, вимоги, критерії)'
    )
    ai_task_understanding_updated_at = models.DateTimeField(
        'Час останнього аналізу розуміння ШІ',
        null=True,
        blank=True
    )
    allow_student_ai_understanding = models.BooleanField(
        'Дозволити учням бачити аналіз ШІ («Як ШІ розуміє завдання»)',
        default=False,
        help_text='Якщо увімкнено — учні зможуть переглядати звіт «Як ШІ розуміє завдання» з поясненнями, адаптованими під їхній вік і клас'
    )
    allow_manual_student_entry = models.BooleanField(
        'Дозволити учням ручне введення ПІБ («Ввести вручну» / поза класом)',
        default=False,
        help_text='Якщо увімкнено — при здачі роботи з відомого списку класу доступна кнопка «✏️ Ввести вручну» для учнів поза переліком класу. За замовчуванням вимкнено.'
    )

    def get_ai_task_understanding_data(self):
        """Повертає розпарсений словник аналізу розуміння завдання ШІ."""
        if not self.ai_task_understanding:
            return None
        try:
            import json as _json
            return _json.loads(self.ai_task_understanding)
        except Exception:
            return None

    def get_default_gr_list(self):
        """Повертає список активних ГР за замовчуванням для цього завдання."""
        if not self.default_ai_grs:
            return []
        try:
            import json as _json
            data = _json.loads(self.default_ai_grs)
            if isinstance(data, list):
                return data
        except Exception:
            pass
        return []

    class Meta:
        verbose_name = 'Завдання'
        verbose_name_plural = 'Завдання'
        ordering = ['-published_at', '-created_at']

    def __str__(self):
        return f"[{self.get_status_display()}] {self.title}"

    def is_visible(self):
        """Чи видиме завдання для учнів (опубліковане або час настав)."""
        if self.status == self.STATUS_PUBLISHED:
            return True
        if self.status == self.STATUS_SCHEDULED and self.scheduled_at:
            return timezone.now() >= self.scheduled_at
        return False

    @property
    def is_archived(self):
        """Чи переведено завдання в архів."""
        return self.status == self.STATUS_ARCHIVED

    @property
    def youtube_video_id(self):
        """Витягує чистий 11-значний ID відео YouTube з будь-якого формату посилання."""
        if not self.youtube_url:
            return ""
        import re
        from urllib.parse import urlparse, parse_qs
        clean_url = str(self.youtube_url).strip()
        patterns = [
            r'(?:youtu\.be\/|youtube\.com\/(?:embed\/|v\/|shorts\/|live\/|watch\?(?:.*&)?v=))([a-zA-Z0-9_-]{11})',
            r'youtube\.com\/[^\/]+\/.*[?&]v=([a-zA-Z0-9_-]{11})',
            r'[\?&]v=([a-zA-Z0-9_-]{11})',
            r'youtu\.be\/([a-zA-Z0-9_-]{11})',
        ]
        for p in patterns:
            m = re.search(p, clean_url)
            if m:
                return m.group(1)
        try:
            parsed = urlparse(clean_url)
            if 'youtube.com' in parsed.netloc:
                qs = parse_qs(parsed.query)
                if 'v' in qs and qs['v'] and len(qs['v'][0]) == 11:
                    return qs['v'][0]
            elif 'youtu.be' in parsed.netloc:
                path = parsed.path.strip('/')
                if len(path) == 11:
                    return path
        except Exception:
            pass
        return ""

    @property
    def youtube_embed_url(self):
        """Конвертує посилання на YouTube у стандартний формат для вбудовування."""
        vid = self.youtube_video_id
        if vid:
            return f"https://www.youtube.com/embed/{vid}?rel=0"
        return ""

    @property
    def youtube_watch_url(self):
        """Пряме посилання на YouTube для відкриття у новій вкладці."""
        vid = self.youtube_video_id
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
        return self.youtube_url or ""


    @property
    def all_youtube_videos(self):
        """Повертає список усіх відео YouTube до завдання (основне + додаткові)."""
        videos = []
        if self.youtube_url and self.youtube_embed_url:
            videos.append({
                'title': 'YouTube відео',
                'embed_url': self.youtube_embed_url,
                'watch_url': self.youtube_watch_url or self.youtube_url,
            })
        for ylink in self.youtube_links.all():
            if ylink.embed_url:
                videos.append({
                    'title': ylink.title or f"Відео {len(videos) + 1}",
                    'embed_url': ylink.embed_url,
                    'watch_url': ylink.watch_url or ylink.url,
                })
        return videos

    @property
    def days_ago(self):
        """Кількість днів з моменту публікації завдання."""
        if not self.published_at:
            return 0
        from django.utils import timezone
        pub_date = timezone.localtime(self.published_at).date()
        today = timezone.localtime(timezone.now()).date()
        delta = (today - pub_date).days
        return max(0, delta)

    @property
    def days_since_all_lessons_passed(self):
        """
        Кількість днів з моменту завершення ВСІХ запланованих уроків завдання для всіх призначених класів.
        - Поки хоча б один клас має урок сьогодні або в майбутньому -> повертає 0 (картка активна, не сіріє).
        - Якщо всі уроки пройшли -> повертає дні від дати найпізнішого проведеного уроку.
        - Якщо уроків у розкладі немає -> повертає дні від due_date або published_at.
        """
        from django.utils import timezone
        import datetime

        now = timezone.localtime(timezone.now())
        today = now.date()

        targets = self._targets_with_relations()
        lesson_dates = []

        if targets:
            for t in targets:
                t_date = t.target_date
                if not t_date and t.target_day_of_week:
                    base_dt = self.published_at or self.created_at or timezone.now()
                    base_d = timezone.localtime(base_dt).date()
                    diff = (t.target_day_of_week - (base_d.weekday() + 1)) % 7
                    t_date = base_d + datetime.timedelta(days=diff)
                if t_date:
                    lesson_dates.append(t_date)
        elif self.teacher and self.classes.all():
            from .academic_periods import get_schedules_queryset_for_teacher
            teacher = self.teacher
            base_d = self.schedule_reference_date()
            class_ids = [cls.id for cls in self.classes.all()]
            target_sem_id = self._get_target_semester_id()
            prefetched = getattr(teacher, '_prefetched_objects_cache', {})
            if 'lesson_schedules' in prefetched:
                teacher_slots = [
                    slot for slot in teacher.lesson_schedules.all()
                    if slot.class_group_id in class_ids
                ]
                scoped = [slot for slot in teacher_slots if slot.semester_id == target_sem_id] if target_sem_id else []
                if not scoped:
                    scoped = [slot for slot in teacher_slots if slot.semester_id is None] or teacher_slots
                t_schedules = scoped
            else:
                t_schedules = get_schedules_queryset_for_teacher(
                    teacher, ref_date=self.schedule_reference_date(), allow_rollover=False
                ).filter(class_group__in=class_ids)
            for ts in t_schedules:
                diff = (ts.day_of_week - (base_d.weekday() + 1)) % 7
                lesson_dates.append(base_d + datetime.timedelta(days=diff))

        if lesson_dates:
            # Якщо хоча б один урок сьогодні або в майбутньому — картка повністю активна
            for ld in lesson_dates:
                if ld >= today:
                    return 0
            # Усі уроки пройшли — рахуємо дні від найпізнішого
            latest_date = max(lesson_dates)
            return max(0, (today - latest_date).days)

        if self.due_date:
            if self.due_date >= today:
                return 0
            return max(0, (today - self.due_date).days)

        if self.published_at:
            pub_date = timezone.localtime(self.published_at).date()
            return max(0, (today - pub_date).days)

        return 0

    @property
    def age_card_class(self):
        """
        CSS-клас візуального затемнення / старіння картки завдання.
        Прив'язується до часу уроку, на який було опубліковане завдання.
        Картка починає старіти (ставати чорно-білою) ТІЛЬКИ після того,
        як пройшли всі уроки для всіх призначених класів.
        """
        days = self.days_since_all_lessons_passed
        if days == 0:
            return "card-age-today"
        elif days == 1:
            return "card-age-yesterday"
        elif days == 2:
            return "card-age-2days"
        elif days == 3:
            return "card-age-3days"
        else:
            return "card-age-older"

    @property
    def relative_published_display(self):
        """
        Форматування дати публікації відповідно до вимог:
        - Сьогодні -> "Сьогодні, 21.08"
        - Вчора -> "Вчора, 20.08"
        - Раніше -> День тижня + дата, наприклад "Понеділок, 17.08"
        """
        if not self.published_at:
            return ""
        from django.utils import timezone
        local_dt = timezone.localtime(self.published_at)
        pub_date = local_dt.date()
        today = timezone.localtime(timezone.now()).date()
        delta = (today - pub_date).days

        day_month = local_dt.strftime('%d.%m')

        uk_weekdays = {
            0: 'Понеділок',
            1: 'Вівторок',
            2: 'Середа',
            3: 'Четвер',
            4: 'Пʼятниця',
            5: 'Субота',
            6: 'Неділя',
        }

        if delta == 0:
            return f"Сьогодні, {day_month}"
        elif delta == 1:
            return f"Вчора, {day_month}"
        else:
            weekday = uk_weekdays.get(pub_date.weekday(), '')
            return f"{weekday}, {day_month}"

    @property
    def is_published_today(self):
        """Чи опубліковано сьогодні."""
        return self.days_ago == 0

    @property
    def is_published_yesterday(self):
        """Чи опубліковано вчора."""
        return self.days_ago == 1

    def get_lesson_date(self, for_class=None):
        """
        Повертає цільову дату уроку (об'єкт date) для завдання.
        Використовується календарем, фільтрами та інформерами замість дати публікації.
        """
        import datetime
        from django.utils import timezone

        targets = self._targets_with_relations()
        if for_class:
            c_id = getattr(for_class, 'id', for_class)
            for t in targets:
                if t.class_group_id == c_id:
                    if t.target_date:
                        return t.target_date
                    if t.target_day_of_week:
                        base_dt = self.published_at or self.created_at or timezone.now()
                        base_d = timezone.localtime(base_dt).date()
                        diff = (t.target_day_of_week - (base_d.weekday() + 1)) % 7
                        return base_d + datetime.timedelta(days=diff)
            # Якщо для класу немає прив'язки в schedule_targets, перевіряємо TeacherLessonSchedule
            if self.teacher_id:
                t_sch = self._class_lesson_schedule(c_id)
                if t_sch and t_sch.day_of_week:
                    base_dt = self.published_at or self.created_at or timezone.now()
                    base_d = timezone.localtime(base_dt).date()
                    diff = (t_sch.day_of_week - (base_d.weekday() + 1)) % 7
                    return base_d + datetime.timedelta(days=diff)
        else:
            today = timezone.localtime(timezone.now()).date()
            dates = []
            for t in targets:
                if t.target_date:
                    dates.append(t.target_date)
                elif t.target_day_of_week:
                    base_dt = self.published_at or self.created_at or timezone.now()
                    base_d = timezone.localtime(base_dt).date()
                    diff = (t.target_day_of_week - (base_d.weekday() + 1)) % 7
                    dates.append(base_d + datetime.timedelta(days=diff))
            if dates:
                if today in dates:
                    return today
                future_dates = [d for d in dates if d > today]
                if future_dates:
                    return min(future_dates)
                return max(dates)

        if self.due_date:
            return self.due_date
        if self.published_at:
            return timezone.localtime(self.published_at).date()
        if self.created_at:
            return timezone.localtime(self.created_at).date()
        return timezone.localtime(timezone.now()).date()

    def _targets_with_relations(self):
        if 'schedule_targets' in getattr(self, '_prefetched_objects_cache', {}):
            return list(self.schedule_targets.all())
        return list(self.schedule_targets.select_related('bell_slot', 'class_group').all())

    def schedule_reference_date(self):
        """Дата, відносно якої визначається семестр розкладу для цього завдання."""
        base_dt = self.published_at or self.created_at or timezone.now()
        return timezone.localtime(base_dt).date()

    def _get_target_semester_id(self):
        """
        Повертає id цільового семестру для розкладу завдання.

        Результат кешується на екземплярі завдання, щоб стрічка й календар не
        виконували окремий запит для кожного класу та кожної картки.
        """
        if hasattr(self, '_target_semester_id'):
            return self._target_semester_id
        from .academic_periods import get_current_or_target_semester
        semester = get_current_or_target_semester(self.schedule_reference_date())
        self._target_semester_id = semester.id if semester else None
        return self._target_semester_id

    def _class_lesson_schedule(self, class_id):
        teacher = self.teacher
        if 'lesson_schedules' in getattr(teacher, '_prefetched_objects_cache', {}):
            slots = [slot for slot in teacher.lesson_schedules.all() if slot.class_group_id == class_id]
            if not any(slot.semester_id for slot in slots):
                # Усі слоти — legacy (без семестру): не звертаємося до таблиці семестрів.
                return next((slot for slot in slots if slot.semester_id is None), None) or (slots[0] if slots else None)
            target_sem_id = self._get_target_semester_id()
            matched = next((slot for slot in slots if slot.semester_id == target_sem_id), None)
            if matched:
                return matched
            return next((slot for slot in slots if slot.semester_id is None), None) or (slots[0] if slots else None)

        qs = TeacherLessonSchedule.objects.filter(teacher_id=self.teacher_id, class_group_id=class_id)
        slots = list(qs.select_related('bell_slot'))
        if not any(slot.semester_id for slot in slots):
            return next((slot for slot in slots if slot.semester_id is None), None) or (slots[0] if slots else None)
        target_sem_id = self._get_target_semester_id()
        matched = next((slot for slot in slots if slot.semester_id == target_sem_id), None)
        if matched:
            return matched
        return next((slot for slot in slots if slot.semester_id is None), None) or (slots[0] if slots else None)

    def get_target_dates(self, for_class=None):
        """
        Повертає множину дат (set of date), до яких належить це завдання.
        - Якщо for_class вказано: повертає дату уроку для цього конкретного класу.
        - Якщо for_class не вказано: повертає дати уроків для всіх призначених класів.
        - Якщо розклад не налаштовано: повертає due_date або дату публікації.
        Гарантує повну синхронізацію між віджетом календаря та списком завдань.
        """
        import datetime
        from django.utils import timezone
        dates = set()
        targets = self._targets_with_relations()

        if for_class:
            c_id = getattr(for_class, 'id', for_class)
            for t in targets:
                if t.class_group_id == c_id:
                    if t.target_date:
                        dates.add(t.target_date)
                    elif t.target_day_of_week:
                        base_dt = self.published_at or self.created_at or timezone.now()
                        base_d = timezone.localtime(base_dt).date()
                        diff = (t.target_day_of_week - (base_d.weekday() + 1)) % 7
                        dates.add(base_d + datetime.timedelta(days=diff))
                    break

            if not dates and self.teacher_id:
                t_sch = self._class_lesson_schedule(c_id)
                if t_sch and t_sch.day_of_week:
                    base_dt = self.published_at or self.created_at or timezone.now()
                    base_d = timezone.localtime(base_dt).date()
                    diff = (t_sch.day_of_week - (base_d.weekday() + 1)) % 7
                    dates.add(base_d + datetime.timedelta(days=diff))

            if not dates:
                if self.due_date:
                    dates.add(self.due_date)
                elif self.published_at:
                    dates.add(timezone.localtime(self.published_at).date())
                elif self.created_at:
                    dates.add(timezone.localtime(self.created_at).date())
        else:
            if targets:
                for t in targets:
                    if t.target_date:
                        dates.add(t.target_date)
                    elif t.target_day_of_week:
                        base_dt = self.published_at or self.created_at or timezone.now()
                        base_d = timezone.localtime(base_dt).date()
                        diff = (t.target_day_of_week - (base_d.weekday() + 1)) % 7
                        dates.add(base_d + datetime.timedelta(days=diff))

            # Якщо є призначені класи без targets, перевіряємо TeacherLessonSchedule
            target_class_ids = {t.class_group_id for t in targets}
            for cls in self.classes.all():
                if cls.id not in target_class_ids and self.teacher_id:
                    t_sch = self._class_lesson_schedule(cls.pk)
                    if t_sch and t_sch.day_of_week:
                        base_dt = self.published_at or self.created_at or timezone.now()
                        base_d = timezone.localtime(base_dt).date()
                        diff = (t_sch.day_of_week - (base_d.weekday() + 1)) % 7
                        dates.add(base_d + datetime.timedelta(days=diff))

            if not dates:
                if self.due_date:
                    dates.add(self.due_date)
                elif self.published_at:
                    dates.add(timezone.localtime(self.published_at).date())
                elif self.created_at:
                    dates.add(timezone.localtime(self.created_at).date())

        return dates

    def get_all_targets_info(self, for_class=None):
        """
        Повертає структурований список цільових уроків для КОЖНОГО призначеного класу.
        Забезпечує роздільне відображення інформації (наприклад: 7-А — Пн 10:00, 7-Б — Пн 12:00, 7-В — Вт 09:00).
        Поля status, is_now, is_today, is_past, is_upcoming використовуються для підсвічування
        актуального класу в стрічці (зеленим) та сірим для пройденого уроку.
        """
        import datetime
        from django.utils import timezone as tz
        now_dt = tz.localtime(tz.now())
        today = now_dt.date()
        current_time = now_dt.time()

        res = []
        targets = {st.class_group_id: st for st in self._targets_with_relations()}
        uk_weekdays = {1: 'Понеділок', 2: 'Вівторок', 3: 'Середа', 4: 'Четвер', 5: "П'ятниця", 6: 'Субота', 7: 'Неділя'}

        for cls in self.classes.all():
            st = targets.get(cls.id)
            slot = None
            day_name = ''
            date_str = ''
            time_str = ''
            slot_info = ''
            target_date = None
            has_target = False

            if st:
                has_target = True
                slot = st.bell_slot
                time_str = slot.start_time.strftime('%H:%M') if (slot and slot.start_time) else ''
                slot_info = f"{slot.lesson_number}-й ур." if slot else ""
                day_name = uk_weekdays.get(st.target_day_of_week, '')
                target_date = st.target_date
                if not target_date and st.target_day_of_week:
                    base_dt = self.published_at or self.created_at or tz.now()
                    base_d = tz.localtime(base_dt).date()
                    diff = (st.target_day_of_week - (base_d.weekday() + 1)) % 7
                    target_date = base_d + datetime.timedelta(days=diff)
                date_str = target_date.strftime('%d.%m') if target_date else ''
            elif self.teacher:
                t_sch = self._class_lesson_schedule(cls.id)
                if t_sch:
                    has_target = True
                    slot = t_sch.bell_slot
                    time_str = slot.start_time.strftime('%H:%M') if (slot and slot.start_time) else ''
                    slot_info = f"{slot.lesson_number}-й ур." if slot else ""
                    day_name = uk_weekdays.get(t_sch.day_of_week, '')
                    base_dt = self.published_at or self.created_at or tz.now()
                    base_d = tz.localtime(base_dt).date()
                    diff = (t_sch.day_of_week - (base_d.weekday() + 1)) % 7
                    target_date = base_d + datetime.timedelta(days=diff)
                    date_str = target_date.strftime('%d.%m') if target_date else ''

            is_now = False
            is_today = False
            is_upcoming = False
            is_past = False
            status = 'none'

            if target_date:
                if target_date == today:
                    is_today = True
                    if slot and slot.start_time and slot.end_time:
                        if slot.start_time <= current_time <= slot.end_time:
                            is_now = True
                            status = 'now'
                        elif current_time > slot.end_time:
                            is_past = True
                            status = 'past'
                        else:
                            is_upcoming = True
                            status = 'today'
                    else:
                        status = 'today'
                elif target_date > today:
                    is_upcoming = True
                    status = 'upcoming'
                else:
                    is_past = True
                    status = 'past'
            else:
                ref_date = self.due_date or (tz.localtime(self.published_at).date() if self.published_at else None)
                if ref_date:
                    if ref_date == today:
                        is_today = True
                        status = 'today'
                    elif ref_date > today:
                        is_upcoming = True
                        status = 'upcoming'
                    else:
                        is_past = True
                        status = 'past'

            if status == 'now':
                badge_class = 'class-status-now'
                status_label = 'Зараз'
            elif status == 'today':
                badge_class = 'class-status-today'
                status_label = 'Сьогодні'
            elif status == 'upcoming':
                badge_class = 'class-status-upcoming'
                status_label = day_name or date_str or 'Скоро'
            elif status == 'past':
                badge_class = 'class-status-past'
                status_label = 'Пройдено'
            else:
                badge_class = 'class-status-default'
                status_label = ''

            parts = [p for p in [cls.name, date_str or day_name, slot_info, time_str] if p]
            c_id = getattr(for_class, 'id', for_class) if for_class else None
            is_selected = bool(c_id and cls.id == c_id)

            res.append({
                'class_id': cls.id,
                'class_name': cls.name,
                'date': target_date,
                'date_str': date_str,
                'day_name': day_name,
                'time_str': time_str,
                'slot_info': slot_info,
                'has_target': has_target,
                'status': status,
                'status_label': status_label,
                'badge_class': badge_class,
                'is_now': is_now,
                'is_today': is_today,
                'is_upcoming': is_upcoming,
                'is_past': is_past,
                'is_selected': is_selected,
                'summary': ' — '.join(parts) or cls.name
            })
        return res


    def get_formatted_custom_criteria(self):
        """Presentation only: keep stored criteria intact for editing and AI grading."""
        from .criteria_rendering import render_criteria
        return render_criteria(self.custom_criteria)

    def get_formatted_description(self):
        """Повертає безпечний санітизований HTML опис завдання для відображення."""
        if not self.description:
            return ""
        from .utils import sanitize_html
        if "<" in self.description and ">" in self.description:
            return sanitize_html(self.description)
        from django.utils.html import escape, linebreaks
        return linebreaks(escape(self.description))

    def get_card_description(self, max_chars=160):
        """
        Повертає безпечний короткий опис для картки завдання в стрічці:
        - Рендерить розмітку (жирний, курсив тощо) так, щоб вона відображалася стилізовано,
          а не виводилася сирими HTML-тегами (наприклад <b>...</b>).
        - Згладжує блочні теги (p, h1-h6, div, li) у компактний інлайн-текст.
        - Підтримує Markdown (**жирний**, *курсив*).
        - Безпечно санітизує від XSS та безпечно обрізає до max_chars з балансом закриття тегів.
        """
        if not self.description:
            return ""
        import re
        from django.utils.html import escape
        from django.utils.text import Truncator
        from .utils import sanitize_html

        raw = self.description.strip()
        if not raw:
            return ""

        # Якщо є Markdown-розмітка без HTML, перетворимо в базовий HTML
        if "<" not in raw:
            if "**" in raw:
                raw = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', raw)
            if "*" in raw:
                raw = re.sub(r'(?<!\*)\*([^*]+?)\*(?!\*)', r'<i>\1</i>', raw)

        if "<" in raw and ">" in raw:
            # Спрощуємо блочні теги для акуратного 2-рядкового попереднього перегляду
            simplified = re.sub(r'</?(?:p|div|h[1-6]|blockquote)[^>]*>', ' ', raw)
            simplified = re.sub(r'<li[^>]*>', ' • ', simplified)
            simplified = re.sub(r'</li>', ' ', simplified)
            simplified = re.sub(r'</?(?:ul|ol)[^>]*>', ' ', simplified)
            simplified = re.sub(r'<br\s*/?>', ' ', simplified)
            simplified = re.sub(r'\s+', ' ', simplified).strip()
            clean_html = sanitize_html(simplified)
            truncator = Truncator(clean_html)
            return truncator.chars(max_chars, html=True)
        else:
            truncator = Truncator(escape(raw))
            return truncator.chars(max_chars, html=False)

    def get_relevance_badge(self, for_class=None):
        """
        Визначає контекстну актуальність завдання для класу або стрічки загалом:
        Повертає словник:
        - badge_text: '⚡ Зараз на уроці (3-й ур.)' | '🟢 Сьогодні на уроці: 7-А (2-й ур.)' | '📅 На завтра: 7-Б' | '✓ Всі уроки пройшли'
        - badge_class: 'badge-relevance-now' | 'badge-relevance-today' | 'badge-relevance-upcoming' | 'badge-relevance-past'
        - is_now: bool
        - is_today: bool
        - target_info: рядок з детальною інформацією
        """
        import datetime
        from django.utils import timezone
        now = timezone.localtime(timezone.now())
        today = now.date()

        if not for_class and hasattr(self, '_for_class_id') and self._for_class_id:
            for_class = self._for_class_id

        targets_info = self.get_all_targets_info(for_class=for_class)

        if for_class:
            c_id = getattr(for_class, 'id', for_class)
            tgt = next((t for t in targets_info if t['class_id'] == c_id), None)
            if tgt:
                slot_info = f" ({tgt['slot_info']})" if tgt.get('slot_info') else ""
                if tgt['status'] == 'now':
                    return {
                        'badge_text': f"⚡ Зараз на уроці{slot_info}",
                        'badge_class': 'badge-relevance-now',
                        'is_now': True,
                        'is_today': True,
                        'target_info': f"Сьогодні{slot_info}"
                    }
                elif tgt['status'] == 'today':
                    time_part = f" о {tgt['time_str']}" if tgt.get('time_str') else ""
                    return {
                        'badge_text': f"🟢 Сьогодні на уроці{slot_info}{time_part}",
                        'badge_class': 'badge-relevance-today',
                        'is_now': False,
                        'is_today': True,
                        'target_info': f"Сьогодні{slot_info}"
                    }
                elif tgt['status'] == 'upcoming':
                    day_title = ""
                    if tgt.get('date'):
                        delta = (tgt['date'] - today).days
                        if delta == 1:
                            day_title = "на завтра"
                        elif tgt.get('day_name'):
                            uk_accusative = {'Понеділок': 'понеділок', 'Вівторок': 'вівторок', 'Середа': 'середу', 'Четвер': 'четвер', "П'ятниця": "п'ятницю", 'Субота': 'суботу', 'Неділя': 'неділю'}
                            day_title = f"на {uk_accusative.get(tgt['day_name'], tgt['day_name'].lower())}"
                        else:
                            day_title = f"на {tgt['date_str']}"
                    elif tgt.get('day_name'):
                        uk_accusative = {'Понеділок': 'понеділок', 'Вівторок': 'вівторок', 'Середа': 'середу', 'Четвер': 'четвер', "П'ятниця": "п'ятницю", 'Субота': 'суботу', 'Неділя': 'неділю'}
                        day_title = f"на {uk_accusative.get(tgt['day_name'], tgt['day_name'].lower())}"
                    else:
                        day_title = "скоро"
                    return {
                        'badge_text': f"📅 {day_title.capitalize()}{slot_info}",
                        'badge_class': 'badge-relevance-upcoming',
                        'is_now': False,
                        'is_today': False,
                        'target_info': f"{tgt.get('date_str') or tgt.get('day_name')}{slot_info}"
                    }
                elif tgt['status'] == 'past':
                    past_date_str = f" {tgt['date_str']}" if tgt.get('date_str') else ""
                    return {
                        'badge_text': "✓ Пройдений урок",
                        'badge_class': 'badge-relevance-past',
                        'is_now': False,
                        'is_today': False,
                        'target_info': f"Урок відбувся{past_date_str}"
                    }

        # Якщо for_class не вказано (загальна стрічка завдань)
        if targets_info:
            has_multiple = len(targets_info) > 1

            # 1. Шукаємо клас, у якого урок триває ЗАРАЗ
            now_tgts = [t for t in targets_info if t['status'] == 'now']
            if now_tgts:
                t = now_tgts[0]
                class_prefix = f": {t['class_name']}" if has_multiple else ""
                slot_info = f" ({t['slot_info']})" if t.get('slot_info') else ""
                return {
                    'badge_text': f"⚡ Зараз на уроці{class_prefix}{slot_info}",
                    'badge_class': 'badge-relevance-now',
                    'is_now': True,
                    'is_today': True,
                    'target_info': f"{t['class_name']} — Зараз"
                }

            # 2. Шукаємо клас, у якого урок СЬОГОДНІ
            today_tgts = [t for t in targets_info if t['status'] == 'today']
            if today_tgts:
                t = today_tgts[0]
                class_prefix = f": {t['class_name']}" if has_multiple else ""
                slot_info = f" ({t['slot_info']})" if t.get('slot_info') else ""
                time_part = f" о {t['time_str']}" if t.get('time_str') else ""
                return {
                    'badge_text': f"🟢 Сьогодні на уроці{class_prefix}{slot_info}{time_part}",
                    'badge_class': 'badge-relevance-today',
                    'is_now': False,
                    'is_today': True,
                    'target_info': f"{t['class_name']} — Сьогодні"
                }

            # 3. Шукаємо найближчий МАЙБУТНІЙ урок
            upcoming_tgts = [t for t in targets_info if t['status'] == 'upcoming']
            if upcoming_tgts:
                upcoming_tgts.sort(key=lambda x: x['date'] or datetime.date.max)
                t = upcoming_tgts[0]
                class_prefix = f": {t['class_name']}" if has_multiple else ""
                slot_info = f" ({t['slot_info']})" if t.get('slot_info') else ""
                day_title = ""
                if t.get('date'):
                    delta = (t['date'] - today).days
                    if delta == 1:
                        day_title = "на завтра"
                    elif t.get('day_name'):
                        uk_accusative = {'Понеділок': 'понеділок', 'Вівторок': 'вівторок', 'Середа': 'середу', 'Четвер': 'четвер', "П'ятниця": "п'ятницю", 'Субота': 'суботу', 'Неділя': 'неділю'}
                        day_title = f"на {uk_accusative.get(t['day_name'], t['day_name'].lower())}"
                    else:
                        day_title = f"на {t['date_str']}"
                elif t.get('day_name'):
                    uk_accusative = {'Понеділок': 'понеділок', 'Вівторок': 'вівторок', 'Середа': 'середу', 'Четвер': 'четвер', "П'ятниця": "п'ятницю", 'Субота': 'суботу', 'Неділя': 'неділю'}
                    day_title = f"на {uk_accusative.get(t['day_name'], t['day_name'].lower())}"
                else:
                    day_title = "скоро"
                return {
                    'badge_text': f"📅 {day_title.capitalize()}{class_prefix}{slot_info}",
                    'badge_class': 'badge-relevance-upcoming',
                    'is_now': False,
                    'is_today': False,
                    'target_info': f"{t['class_name']} — {t.get('date_str') or t.get('day_name')}"
                }

            # 4. Якщо всі уроки вже завершились
            past_tgts = [t for t in targets_info if t['status'] == 'past']
            if past_tgts:
                badge_text = "✓ Всі уроки пройшли" if has_multiple else "✓ Пройдений урок"
                return {
                    'badge_text': badge_text,
                    'badge_class': 'badge-relevance-past',
                    'is_now': False,
                    'is_today': False,
                    'target_info': "Уроки відбулися"
                }

        # 5. Дефолтний варіант без прив'язки до уроків
        if self.is_published_today:
            return {
                'badge_text': '🟢 Сьогодні на уроці',
                'badge_class': 'badge-relevance-today',
                'is_now': False,
                'is_today': True,
                'target_info': self.relative_published_display
            }
        elif self.is_published_yesterday:
            return {
                'badge_text': '📌 Актуальне завдання',
                'badge_class': 'badge-relevance-default',
                'is_now': False,
                'is_today': False,
                'target_info': self.relative_published_display
            }
        else:
            return {
                'badge_text': self.relative_published_display or 'Опубліковано',
                'badge_class': 'badge-relevance-default',
                'is_now': False,
                'is_today': False,
                'target_info': self.relative_published_display
            }

    @property
    def unarchived_display(self):
        """Форматований підпис розархівації."""
        if not self.unarchived_at:
            return ""
        from django.utils import timezone
        local_dt = timezone.localtime(self.unarchived_at)
        return f"Розархівовано {local_dt.strftime('%d.%m')}"

    @property
    def student_display(self):
        """
        Генерує коректне та ввічливе звернення з урахуванням роду:
        - "Для учениці: Марія Коваль"
        - "Для учня: Тарас Шевченко"
        - "Для учня / учениці: ..." (якщо не визначено однозначно)
        """
        if not self.student_name:
            return ""

        name = self.student_name.strip()
        parts = [p.lower().strip(',.!') for p in name.split()]

        female_names = {
            'анна', 'ганна', 'марія', 'марічка', 'софія', 'дарина', 'дарʼя', 'дарья', 'дарія', 'даша',
            'єва', 'вікторія', 'віка', 'поліна', 'анастасія', 'настя', 'мілана', 'соломія', 'соломійка',
            'вероніка', 'злата', 'ярина', 'олена', 'катерина', 'катя', 'ірина', 'іра', 'оксана',
            'тетяна', 'таня', 'юлія', 'юля', 'наталія', 'наталя', 'наташа', 'ольга', 'оля', 'світлана',
            'надія', 'любов', 'діана', 'аліна', 'христина', 'марʼяна', 'маряна', 'інна', 'владислава',
            'валерія', 'олександра', 'саша', 'євгенія', 'богдана', 'ярослава', 'мирослава', 'лілія',
            'ліля', 'маргарита', 'евеліна', 'альона', 'кіра', 'уляна', 'ангеліна', 'каріна', 'владлена',
            'людмила', 'галина', 'віталіна', 'меланія', 'ема', 'емма', 'міла', 'стефанія', 'стефа', 'аліса'
        }

        male_names = {
            'олександр', 'іван', 'тарас', 'максим', 'богдан', 'дмитро', 'артем', 'матвій', 'тимур',
            'владислав', 'назар', 'денис', 'данило', 'марко', 'роман', 'святослав', 'андрій',
            'ярослав', 'михайло', 'євген', 'олег', 'ігор', 'сергій', 'павло', 'василь', 'юрій',
            'вадим', 'володимир', 'віталій', 'микола', 'віктор', 'степан', 'петро', 'антон',
            'ілля', 'гліб', 'кирило', 'костянтин', 'леонід', 'тимофій', 'ростислав', 'лука', 'лев'
        }

        is_female = False
        is_male = False

        for p in parts:
            if p in female_names or p.endswith(('івна', 'ївна', 'ська', 'цька', 'зька', 'ова', 'єва', 'ина', 'іна')):
                is_female = True
            if p in male_names or p.endswith(('ович', 'евич', 'євич', 'ський', 'цький', 'зький', 'ов', 'єв', 'ин', 'ін')):
                is_male = True

        if is_female and not is_male:
            return f"Для учениці: {name}"
        elif is_male and not is_female:
            return f"Для учня: {name}"
        else:
            return f"Для учня / учениці: {name}"

    def record_view(self, request):
        """
        Фіксує перегляд завдання:
        - 1 комп'ютер (IP / сесія) = 1 перегляд на 1 годину.
        - Перегляди вчителів та адміністраторів НЕ враховуються.
        """
        if not request:
            return False

        # Якщо користувач авторизований вчитель або суперкористувач — НЕ рахуємо
        if request.user.is_authenticated:
            if hasattr(request.user, 'teacher_profile') or request.user.is_superuser or request.user.is_staff:
                return False

        # Отримуємо IP
        ip = request.META.get('HTTP_X_FORWARDED_FOR')
        if ip:
            ip = ip.split(',')[0].strip()
        else:
            ip = request.META.get('REMOTE_ADDR')

        # Отримуємо ключ сесії безпечно
        session_obj = getattr(request, 'session', None)
        session_key = ''
        if session_obj is not None:
            if hasattr(session_obj, 'session_key'):
                session_key = session_obj.session_key or ''
                if not session_key:
                    try:
                        session_obj.save()
                        session_key = session_obj.session_key or ''
                    except Exception:
                        session_key = ''
            elif isinstance(session_obj, str):
                session_key = session_obj

        from datetime import timedelta
        one_hour_ago = timezone.now() - timedelta(hours=1)

        # Перевіряємо чи був перегляд з цього комп'ютера за останню годину
        device_q = models.Q()
        if ip:
            device_q |= models.Q(ip_address=ip)
        if session_key:
            device_q |= models.Q(session_key=session_key)

        if not device_q:
            return False

        existing_log = AssignmentViewLog.objects.filter(
            models.Q(assignment=self) & device_q & models.Q(viewed_at__gte=one_hour_ago)
        ).first()

        if existing_log:
            return False  # Вже переглядав за останню годину

        # Оновлюємо старий лог або створюємо новий
        log_to_update = AssignmentViewLog.objects.filter(
            models.Q(assignment=self) & device_q
        ).first()

        if log_to_update:
            log_to_update.save()  # auto_now оновлює viewed_at на поточний час
        else:
            AssignmentViewLog.objects.create(
                assignment=self,
                ip_address=ip,
                session_key=session_key or ''
            )

        # Атомарно збільшуємо лічильник переглядів
        Assignment.objects.filter(pk=self.pk).update(views_count=models.F('views_count') + 1)
        self.refresh_from_db(fields=['views_count'])
        return True

    @property
    def get_link_display_title(self) -> str:
        """Повертає підпис або автоматично видобутий заголовок вебсторінки."""
        if self.link_label and self.link_label.strip():
            return self.link_label.strip()
        if self.link_url:
            from feed.utils import fetch_url_title
            title = fetch_url_title(self.link_url)
            if title:
                return title
            return self.link_url
        return ""

    def save(self, *args, **kwargs):
        """Автоматично встановлює час публікації, заголовок посилання та перевіряє відкладені."""
        # Автоматичне визначення заголовка посилання, якщо підпис не вказано вчителем
        if self.link_url and not (self.link_label and self.link_label.strip()):
            try:
                from feed.utils import fetch_url_title
                auto_title = fetch_url_title(self.link_url)
                if auto_title:
                    self.link_label = auto_title
            except Exception:
                pass

        # Якщо статус змінився на "опубліковано" — фіксуємо час
        if self.status == self.STATUS_PUBLISHED and not self.published_at:
            self.published_at = timezone.now()
        # Якщо відкладений час настав — автоматично публікуємо
        if self.status == self.STATUS_SCHEDULED and self.scheduled_at:
            if timezone.now() >= self.scheduled_at:
                self.status = self.STATUS_PUBLISHED
                self.published_at = self.scheduled_at
        super().save(*args, **kwargs)


class AssignmentViewLog(models.Model):
    """Лог переглядів завдань (1 запис на комп'ютер раз на годину)."""
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='view_logs',
        verbose_name='Завдання'
    )
    ip_address = models.GenericIPAddressField('IP адреса', null=True, blank=True)
    session_key = models.CharField('Ключ сесії / пристрою', max_length=64, blank=True)
    viewed_at = models.DateTimeField('Час останнього перегляду', auto_now=True)

    class Meta:
        verbose_name = 'Лог перегляду завдання'
        verbose_name_plural = 'Логи переглядів завдань'
        indexes = [
            models.Index(fields=['assignment', 'ip_address', 'viewed_at']),
            models.Index(fields=['assignment', 'session_key', 'viewed_at']),
        ]

    def __str__(self):
        return f"View of #{self.assignment_id} from {self.ip_address or self.session_key} at {self.viewed_at}"


class AssignmentLink(models.Model):
    """Додаткові посилання до завдання."""
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='additional_links',
        verbose_name='Завдання'
    )
    url = models.URLField('Посилання')
    label = models.CharField('Підпис посилання', max_length=200, blank=True)

    def __str__(self):
        return self.label or self.url

    @property
    def get_link_display_title(self) -> str:
        """Повертає підпис або автоматично видобутий заголовок вебсторінки."""
        if self.label and self.label.strip():
            return self.label.strip()
        if self.url:
            from feed.utils import fetch_url_title
            title = fetch_url_title(self.url)
            if title:
                return title
            return self.url
        return ""

    def save(self, *args, **kwargs):
        """Автоматично видобуває заголовок сайту, якщо підпис порожній."""
        if self.url and not (self.label and self.label.strip()):
            try:
                from feed.utils import fetch_url_title
                auto_title = fetch_url_title(self.url)
                if auto_title:
                    self.label = auto_title
            except Exception:
                pass
        super().save(*args, **kwargs)


class AssignmentYouTubeLink(models.Model):
    """Додаткові YouTube відео до завдання."""
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='youtube_links',
        verbose_name='Завдання'
    )
    url = models.URLField('Посилання на YouTube')
    title = models.CharField('Назва / підпис відео', max_length=200, blank=True)

    def __str__(self):
        return self.title or self.url

    @property
    def video_id(self):
        """Витягує 11-значний ID відео YouTube."""
        if not self.url:
            return ""
        import re
        from urllib.parse import urlparse, parse_qs
        clean_url = str(self.url).strip()
        patterns = [
            r'(?:youtu\.be\/|youtube\.com\/(?:embed\/|v\/|shorts\/|live\/|watch\?(?:.*&)?v=))([a-zA-Z0-9_-]{11})',
            r'youtube\.com\/[^\/]+\/.*[?&]v=([a-zA-Z0-9_-]{11})',
            r'[\?&]v=([a-zA-Z0-9_-]{11})',
            r'youtu\.be\/([a-zA-Z0-9_-]{11})',
        ]
        for p in patterns:
            m = re.search(p, clean_url)
            if m:
                return m.group(1)
        try:
            parsed = urlparse(clean_url)
            if 'youtube.com' in parsed.netloc:
                qs = parse_qs(parsed.query)
                if 'v' in qs and qs['v'] and len(qs['v'][0]) == 11:
                    return qs['v'][0]
            elif 'youtu.be' in parsed.netloc:
                path = parsed.path.strip('/')
                if len(path) == 11:
                    return path
        except Exception:
            pass
        return ""

    @property
    def embed_url(self):
        """Конвертує у формат для вбудовування."""
        vid = self.video_id
        if vid:
            return f"https://www.youtube.com/embed/{vid}?rel=0"
        return ""

    @property
    def watch_url(self):
        """Пряме посилання для перегляду на YouTube."""
        vid = self.video_id
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
        return self.url or ""




# ─── Файли до завдання ────────────────────────────────────────────────────────
def assignment_upload_path(instance, filename):
    """Динамічний шлях для завантаження файлів: media/assignments/<id>/<file>."""
    return f"assignments/{instance.assignment.id}/{filename}"


class AssignmentFile(models.Model):
    """Файл, прикріплений до завдання (зображення, PDF, Word, відео тощо)."""

    # Типи файлів для відображення у браузері
    BROWSER_VIEWABLE_EXTENSIONS = {
        # Зображення
        '.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.tiff', '.tif', '.heic',
        # Документи (MS Office, OpenOffice, PDF)
        '.pdf', '.docx', '.doc', '.xlsx', '.xls', '.pptx', '.ppt', '.odt', '.ods', '.odp', '.rtf',
        # Текст / код
        '.txt', '.md', '.html', '.htm', '.xml', '.csv', '.tsv', '.py', '.js', '.ts', '.tsx', '.jsx',
        '.css', '.scss', '.json', '.sh', '.bash', '.cpp', '.c', '.h', '.java', '.cs', '.pas', '.sql',
        # Scratch та BBC micro:bit
        '.sb3', '.hex',
        # Аудіо
        '.mp3', '.wav', '.ogg', '.flac', '.aac',
        # Відео (вбудований браузерний плеєр)
        '.mp4', '.webm', '.ogv', '.mov', '.m4v', '.mkv', '.avi', '.3gp',
    }

    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='files',
        verbose_name='Завдання'
    )
    file = models.FileField(
        'Файл',
        upload_to=assignment_upload_path
    )
    original_name = models.CharField(
        'Оригінальна назва файлу',
        max_length=500,
        blank=True
    )
    is_task_source_for_ai = models.BooleanField(
        'Файл з умовою для ШІ',
        default=False,
        help_text='Позначка для ШІ, що саме у цьому файлі міститься умова/текст завдання'
    )
    uploaded_at = models.DateTimeField('Завантажено', auto_now_add=True)
    content_sha256 = models.CharField(max_length=64, blank=True, default='', db_default='')
    verified_size = models.PositiveBigIntegerField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    source_provider = models.CharField(max_length=16, blank=True, default='', db_default='')

    class Meta:
        verbose_name = 'Файл завдання'
        verbose_name_plural = 'Файли завдань'
        ordering = ['uploaded_at']

    def __str__(self):
        return self.original_name or self.file.name

    def save(self, *args, **kwargs):
        """Зберігає оригінальну назву файлу."""
        if self.file and not self.original_name:
            self.original_name = self.file.name.split('/')[-1]
        new_content = bool(self.file and not self.file._committed)
        if new_content:
            from .cloud_files import fingerprint
            self.verified_size, self.content_sha256 = fingerprint(self.file)
            self.verified_at = timezone.now()
        super().save(*args, **kwargs)
        if new_content:
            from .cloud_files import CloudStorageError, fingerprint
            with self.file.open('rb') as stored:
                actual = fingerprint(stored)
            if actual != (self.verified_size, self.content_sha256):
                self.file.delete(save=False)
                super().delete()
                raise CloudStorageError('Файл змінився під час збереження. Прикріпіть його повторно.', 'integrity', 422)

    def get_extension(self):
        """Повертає розширення файлу в нижньому регістрі."""
        import os
        _, ext = os.path.splitext(self.original_name or self.file.name)
        return ext.lower()

    def is_browser_viewable(self):
        """Чи можна відкрити файл прямо в браузері."""
        return self.get_extension() in self.BROWSER_VIEWABLE_EXTENSIONS

    def get_file_type(self):
        """Повертає тип файлу для іконки та відображення."""
        ext = self.get_extension()
        if ext in {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.tiff', '.tif', '.heic'}:
            return 'image'
        elif ext == '.pdf':
            return 'pdf'
        elif ext == '.sb3':
            return 'scratch'
        elif ext == '.hex':
            return 'microbit'
        elif ext in {'.mp4', '.webm', '.ogv', '.mov', '.m4v', '.mkv', '.avi', '.3gp'}:
            return 'video'
        elif ext in {'.mp3', '.wav', '.ogg', '.flac', '.aac'}:
            return 'audio'
        elif ext in {'.doc', '.docx', '.odt', '.rtf'}:
            return 'word'
        elif ext in {'.xls', '.xlsx', '.ods'}:
            return 'excel'
        elif ext in {'.ppt', '.pptx', '.odp'}:
            return 'powerpoint'
        elif ext in {'.zip', '.rar', '.7z', '.tar', '.gz', '.tgz'}:
            return 'archive'
        elif ext in {'.txt', '.md', '.csv', '.tsv', '.html', '.htm', '.xml', '.py', '.js', '.ts', '.tsx', '.jsx', '.css', '.scss', '.json', '.sh', '.bash', '.cpp', '.h', '.c', '.java', '.cs', '.pas', '.sql', '.php', '.rb', '.go', '.rs', '.kt', '.swift'}:
            return 'code' if ext not in {'.txt', '.text', '.log'} else 'text'
        else:
            return 'file'

    def get_file_icon(self):
        """Повертає емодзі-іконку відповідно до типу файлу."""
        icons = {
            'image': '🖼️',
            'pdf': '📄',
            'video': '🎬',
            'audio': '🎵',
            'word': '📝',
            'excel': '📊',
            'powerpoint': '📑',
            'archive': '🗜️',
            'text': '📃',
            'code': '💻',
            'scratch': '🐱',
            'microbit': '📟',
            'file': '📎',
        }
        return icons.get(self.get_file_type(), '📎')

    def get_size_display(self):
        """Повертає розмір файлу у зручному форматі."""
        try:
            size = self.file.size
            if size < 1024:
                return f"{size} Б"
            elif size < 1024 * 1024:
                return f"{size / 1024:.1f} КБ"
            else:
                return f"{size / (1024 * 1024):.1f} МБ"
        except Exception:
            return ''


# ─── Прив'язка завдання до розкладу уроків ─────────────────────────────────────
class AssignmentScheduleTarget(models.Model):
    """
    Прив'язка завдання до конкретного дня/уроку розкладу для класу.
    Дозволяє одному завданню мати різні цільові уроки для різних класів.
    """
    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='schedule_targets',
        verbose_name='Завдання'
    )
    class_group = models.ForeignKey(
        ClassGroup,
        on_delete=models.CASCADE,
        related_name='assignment_schedule_targets',
        verbose_name='Клас'
    )
    target_date = models.DateField(
        'Цільова дата уроку',
        null=True,
        blank=True,
        help_text='Дата, коли цей клас опрацьовує завдання на уроці'
    )
    target_day_of_week = models.PositiveSmallIntegerField(
        'День тижня за розкладом',
        choices=TeacherLessonSchedule.DAY_CHOICES,
        null=True,
        blank=True
    )
    bell_slot = models.ForeignKey(
        BellSchedule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assignment_targets',
        verbose_name='Урок за розкладом'
    )

    class Meta:
        verbose_name = 'Прив\'язка завдання до розкладу'
        verbose_name_plural = 'Прив\'язки завдань до розкладу'
        unique_together = [('assignment', 'class_group')]

    def __str__(self):
        day_str = dict(TeacherLessonSchedule.DAY_CHOICES).get(self.target_day_of_week, '')
        date_str = self.target_date.strftime('%d.%m') if self.target_date else ''
        slot_str = f", {self.bell_slot.lesson_number} ур." if self.bell_slot else ''
        info = date_str or day_str or 'Без дати'
        return f"{self.assignment.title} -> {self.class_group.name} ({info}{slot_str})"


# ─── Журнал перенесення уроків / завдань ──────────────────────────────────────
class AssignmentRescheduleLog(models.Model):
    """
    Історія та облік перенесення уроків/завдань вчителем із зазначенням причини.
    Використовується для 30-денного календаря перенесень та звітності.
    """
    REASON_AIR_RAID = 'air_raid'
    REASON_ILLNESS = 'illness'
    REASON_QUARANTINE = 'quarantine'
    REASON_CURRICULUM = 'curriculum'
    REASON_HOLIDAY = 'holiday'
    REASON_TECHNICAL = 'technical'
    REASON_OTHER = 'other'

    REASON_CHOICES = [
        (REASON_AIR_RAID, '🚨 Повітряна тривога'),
        (REASON_ILLNESS, '🏥 Хвороба вчителя / лікарняний'),
        (REASON_QUARANTINE, '😷 Дистанційне навчання / карантин'),
        (REASON_CURRICULUM, '📚 Коригування навчальної програми'),
        (REASON_HOLIDAY, '🎉 Свято / перенесення вихідного дня'),
        (REASON_TECHNICAL, '⚡ Технічні причини / аварія / відключення світла'),
        (REASON_OTHER, '✍️ Інша причина'),
    ]

    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name='reschedule_logs',
        verbose_name='Завдання'
    )
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        related_name='reschedule_logs',
        verbose_name='Вчитель'
    )
    class_group = models.ForeignKey(
        ClassGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reschedule_logs',
        verbose_name='Клас'
    )
    original_date = models.DateField('Початкова дата уроку')
    original_bell_slot = models.ForeignKey(
        BellSchedule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name='Початковий урок'
    )
    new_date = models.DateField('Нова дата уроку')
    new_bell_slot = models.ForeignKey(
        BellSchedule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name='Новий урок'
    )
    reason_type = models.CharField(
        'Тип причини',
        max_length=40,
        choices=REASON_CHOICES,
        default=REASON_AIR_RAID
    )
    reason_comment = models.TextField('Коментар / деталі перенесення', blank=True)
    rescheduled_at = models.DateTimeField('Дата перенесення', auto_now_add=True)

    class Meta:
        verbose_name = 'Запис перенесення уроку'
        verbose_name_plural = 'Журнал перенесення уроків'
        ordering = ['-rescheduled_at']

    def __str__(self):
        c_name = self.class_group.name if self.class_group else 'Всі класи'
        return f"{self.assignment.title} ({c_name}): {self.original_date} -> {self.new_date} [{self.get_reason_type_display()}]"

    @property
    def reason_icon(self):
        icons = {
            self.REASON_AIR_RAID: '🚨',
            self.REASON_ILLNESS: '🏥',
            self.REASON_QUARANTINE: '😷',
            self.REASON_CURRICULUM: '📚',
            self.REASON_HOLIDAY: '🎉',
            self.REASON_TECHNICAL: '⚡',
            self.REASON_OTHER: '✍️',
        }
        return icons.get(self.reason_type, '🔄')


# ─── Системні сповіщення (Центр сповіщень) ──────────────────────────────────────
class SystemNotification(models.Model):
    """
    Сповіщення вчителя про уроки без завдань, здані роботи тощо.
    """
    TYPE_MISSING_TASK = 'missing_task'
    TYPE_NEW_SUBMISSION = 'new_submission'
    TYPE_INFO = 'info'

    TYPE_CHOICES = [
        (TYPE_MISSING_TASK, '⚠️ Немає завдання до уроку'),
        (TYPE_NEW_SUBMISSION, '📥 Нова здана робота'),
        (TYPE_INFO, 'ℹ️ Інформація'),
    ]

    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        related_name='notifications',
        verbose_name='Вчитель'
    )
    notification_type = models.CharField(
        'Тип сповіщення',
        max_length=30,
        choices=TYPE_CHOICES,
        default=TYPE_INFO
    )
    title = models.CharField('Заголовок', max_length=255)
    message = models.TextField('Повідомлення')
    action_url = models.CharField('Посилання для дії', max_length=500, blank=True)
    action_label = models.CharField('Підпис дії', max_length=100, blank=True)
    is_read = models.BooleanField('Прочитано', default=False)
    created_at = models.DateTimeField('Створено', auto_now_add=True)

    class Meta:
        verbose_name = 'Сповіщення'
        verbose_name_plural = 'Сповіщення'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.teacher.full_name}: {self.title}"


# ─── Здача роботи учнем ───────────────────────────────────────────────────────

def submission_upload_path(instance, filename):
    """
    Шлях для завантаження робіт учнів: media/submissions/<дата_ДД.ММ.РРРР>/<class>/<name>/filename
    Використовує український формат дат (ДД.ММ.РРРР) замість ідентифікаторів/цифр завдань.
    """
    import os
    from datetime import datetime
    from django.utils import timezone
    if hasattr(instance, 'submitted_at') and instance.submitted_at:
        date_str = timezone.localtime(instance.submitted_at).strftime('%d.%m.%Y')
    else:
        date_str = timezone.localtime(timezone.now()).strftime('%d.%m.%Y')

    student_name = f"{instance.last_name}_{instance.first_name}"
    class_name = instance.class_group.name if instance.class_group else 'unknown'
    base = f"submissions/{date_str}/{class_name}/{student_name}"
    return os.path.join(base, filename)


class Submission(models.Model):
    outside_student_id = models.UUIDField(null=True, blank=True, db_index=True)
    """Здача роботи учнем по конкретному завданню."""

    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='submissions',
        verbose_name='Завдання'
    )
    student = models.ForeignKey(
        'Student',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='submissions',
        verbose_name='Учень'
    )
    first_name = models.CharField('Імʼя', max_length=100)
    last_name = models.CharField('Прізвище', max_length=100)
    class_group = models.ForeignKey(
        ClassGroup,
        on_delete=models.CASCADE,
        verbose_name='Клас'
    )
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='received_submissions',
        verbose_name='Вчитель (кому здано)'
    )
    file = models.FileField(
        'Файл роботи',
        upload_to=submission_upload_path,
        blank=True,
        null=True
    )
    link = models.URLField('Посилання на роботу', blank=True, null=True)
    comment_student = models.TextField(
        'Коментар учня',
        blank=True,
        null=True,
        help_text="Необов'язковий коментар до здачі"
    )
    submitted_at = models.DateTimeField('Час здачі', auto_now_add=True)
    grade = models.CharField('Оцінка', max_length=32, blank=True, null=True)
    teacher_comment = models.TextField('Коментар вчителя', blank=True, null=True)
    graded_by = models.ForeignKey(
        'auth.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='graded_submissions',
        verbose_name='Оцінив (вчитель)'
    )
    graded_at = models.DateTimeField('Час оцінювання', null=True, blank=True)

    # ── Поля ШІ (Google Gemini) для попереднього оцінювання за системою НУШ ──
    ai_suggested_grade = models.CharField('Попередня оцінка ШІ', max_length=32, blank=True, null=True)
    ai_score_level = models.TextField('Рівень оцінки ШІ', blank=True, default='')
    ai_feedback = models.TextField('Педагогічний відгук ШІ', blank=True, default='')
    ai_gr_results = models.TextField('Оцінки за групами результатів (ГР)', blank=True, default='')
    ai_model_used = models.CharField('Використана модель ШІ', max_length=100, blank=True, default='')
    ai_provider_used = models.CharField('Постачальник перевірки ШІ', max_length=50, blank=True, default='')
    ai_request_model = models.CharField('Модель у відповіді API', max_length=200, blank=True, default='')
    ai_connection_id = models.CharField('ID підключення ШІ', max_length=64, blank=True, default='', db_index=True)
    ai_prompt_tokens = models.PositiveIntegerField('Вхідні токени перевірки', null=True, blank=True)
    ai_completion_tokens = models.PositiveIntegerField('Вихідні токени перевірки', null=True, blank=True)
    ai_total_tokens = models.PositiveIntegerField('Всього токенів перевірки', null=True, blank=True)

    ai_status = models.CharField(
        'Статус перевірки ШІ',
        max_length=20,
        default='none',
        choices=[
            ('none', 'Не перевірялось'),
            ('success', 'Перевірено ШІ'),
            ('failed', 'Помилка перевірки'),
            ('unsupported', 'Формат не підтримується')
        ]
    )
    ai_error_reason = models.TextField('Причина помилки або відхилення ШІ', blank=True, default='')
    ai_reviewed_at = models.DateTimeField('Час перевірки ШІ', null=True, blank=True)

    # ── Самоперевірка учнем (Student AI Self-Check — чернова оцінка) ─────────
    student_ai_checked = models.BooleanField(
        'Учень скористався самоперевіркою ШІ', default=False
    )
    student_ai_checked_at = models.DateTimeField(
        'Час самоперевірки учнем', null=True, blank=True
    )
    student_ai_grade = models.CharField(
        'Чернова оцінка ШІ (від учня)', max_length=32, blank=True, null=True
    )
    student_ai_level = models.TextField(
        'Рівень чернової оцінки (від учня)', blank=True, default=''
    )
    student_ai_summary = models.TextField(
        'Чернове резюме ШІ (від учня)', blank=True, default=''
    )
    student_ai_feedback = models.TextField(
        'Чернова рецензія ШІ (від учня)', blank=True, default=''
    )
    student_ai_gr_results = models.TextField(
        'Чернові оцінки ГР (від учня, JSON)', blank=True, default=''
    )
    student_ai_accepted = models.BooleanField(
        'Вчитель прийняв оцінку учня', default=False
    )
    # ── Виявлення використання ШІ у роботі (AI Content Detection) ───────────
    ai_generated_detected = models.BooleanField(
        'Виявлено ознаки використання ШІ', default=False, db_index=True
    )
    ai_generated_confidence = models.CharField(
        'Ймовірність генерації ШІ',
        max_length=20,
        blank=True,
        default='none',
        choices=[
            ('none', 'Ознак не виявлено'),
            ('low', 'Низька ймовірність'),
            ('medium', 'Середня ймовірність'),
            ('high', 'Висока ймовірність (явні ознаки ШІ)')
        ]
    )
    ai_generated_details = models.TextField(
        'Деталі та ознаки використання ШІ', blank=True, default=''
    )
    ai_generated_percent = models.IntegerField(
        'Історична оцінка частки ШІ (не доказ авторства)', default=None, null=True, blank=True
    )
    ai_authorship_state = models.CharField(
        'Стан походження роботи',
        max_length=20,
        default='insufficient',
        db_index=True,
        choices=[
            ('none', 'Ознак не знайдено'),
            ('suspected', 'Є ознаки використання ШІ'),
            ('insufficient', 'Недостатньо даних'),
        ],
    )
    ai_provenance_report = models.JSONField(
        'Структурований звіт походження', default=dict, blank=True
    )
    ai_technical_evidence = models.JSONField(
        'Технічний аудит файлів (детерміновані факти)', default=dict, blank=True
    )
    ai_authorship_teacher_label = models.CharField(
        'Мітка вчителя щодо походження',
        max_length=10,
        default='unknown',
        db_index=True,
        choices=[
            ('unknown', 'Не визначено'),
            ('ai', 'Підтверджено використання ШІ'),
            ('not_ai', 'Самостійна робота'),
        ],
    )
    ai_authorship_teacher_note = models.TextField(
        'Коментар учителя до мітки походження', blank=True, default=''
    )
    ai_authorship_labeled_at = models.DateTimeField(
        'Коли вчитель позначив походження', null=True, blank=True
    )

    # ── Повторна здача (робота над помилками / перездача) ────────────────────
    is_resubmission = models.BooleanField(
        'Повторна здача (робота над помилками)', default=False, db_index=True
    )
    resubmission_attempt = models.PositiveIntegerField(
        'Номер спроби здачі', default=1
    )
    previous_submission = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='subsequent_submissions',
        verbose_name='Попередня спроба'
    )
    is_latest_attempt = models.BooleanField(
        'Остання (актуальна) спроба', default=True, db_index=True
    )

    # ── Колективна (групова) робота учнів ────────────────────────────────────
    is_group_work = models.BooleanField(
        'Колективна робота', default=False, db_index=True
    )
    group_authors = models.TextField(
        'Співавтори / учасники групи', blank=True, default=''
    )
    primary_submission = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='coauthor_submissions',
        verbose_name='Основна робота групи'
    )
    ignore_plagiarism = models.BooleanField(
        'Ігнорувати плагіат / спільна робота',
        default=False,
        db_index=True,
        help_text='Дозволяє вчителю вимкнути попередження про дублікати та плагіат, якщо учні виконували роботу спільно, але не зазначили співавторів при здачі.'
    )

    def get_ai_request_metadata(self):
        return {'provider': self.ai_provider_used, 'model': self.ai_request_model or self.ai_model_used,
                'prompt_tokens': self.ai_prompt_tokens, 'completion_tokens': self.ai_completion_tokens,
                'total_tokens': self.ai_total_tokens}

    @staticmethod
    def _name_component_in(name, members):
        """Exact surname match: «Лис» must not match «Лисенко» as a coauthor."""
        value = str(name or '').strip()
        if not value:
            return False
        # A hyphen joins a compound surname: «Коваль» is not «Коваль-Мельник».
        pattern = re.compile(rf'(?<![\w-]){re.escape(value)}(?![\w-])', re.IGNORECASE)
        return any(pattern.search(member or '') for member in members)

    def is_coauthor_with(self, other_sub):
        """
        Перевіряє, чи є інша робота співавторською (колективною) відносно поточної:
        1. Той самий ID.
        2. Вчитель позначив ігнорування плагіату (ignore_plagiarism) на одній із робіт.
        3. Є явною парою primary_submission / coauthor_submissions або спільним primary.
        4. Імена або прізвища збігаються в group_authors чи списку учасників колективної роботи.
        5. У коментарях зазначено іншого учня як співавтора (через extract_coauthors_from_comment).
        """
        if not other_sub:
            return False
        if self.id and other_sub.id and self.id == other_sub.id:
            return True

        # Зв'язок за primary_submission
        if self.primary_submission_id and self.primary_submission_id == other_sub.id:
            return True
        if other_sub.primary_submission_id and other_sub.primary_submission_id == self.id:
            return True
        if (self.primary_submission_id and other_sub.primary_submission_id and
                self.primary_submission_id == other_sub.primary_submission_id):
            return True

        # Перевірка через group_authors / учасників групи
        self_members = [m.strip().lower() for m in self.get_group_members_display() if m.strip()]
        other_name = other_sub.get_student_full_name().strip().lower()
        if other_name in self_members:
            return True
        if self._name_component_in(other_sub.last_name, self_members):
            return True

        other_members = [m.strip().lower() for m in other_sub.get_group_members_display() if m.strip()]
        self_name = self.get_student_full_name().strip().lower()
        if self_name in other_members:
            return True
        if self._name_component_in(self.last_name, other_members):
            return True

        # Перевірка через розпізнавання співавторів у коментарях
        try:
            from .student_matcher import extract_coauthors_from_comment
            if self.comment_student:
                coauthors = extract_coauthors_from_comment(
                    self.comment_student,
                    class_group=self.class_group,
                    exclude_last_name=self.last_name,
                    exclude_first_name=self.first_name
                )
                if any(c.get('full_name', '').strip().lower() == other_name for c in coauthors):
                    return True
                if other_sub.last_name and any(c.get('last_name', '').strip().lower() == other_sub.last_name.strip().lower() for c in coauthors):
                    return True

            if other_sub.comment_student:
                coauthors_other = extract_coauthors_from_comment(
                    other_sub.comment_student,
                    class_group=other_sub.class_group,
                    exclude_last_name=other_sub.last_name,
                    exclude_first_name=other_sub.first_name
                )
                if any(c.get('full_name', '').strip().lower() == self_name for c in coauthors_other):
                    return True
                if self.last_name and any(c.get('last_name', '').strip().lower() == self.last_name.strip().lower() for c in coauthors_other):
                    return True
        except Exception:
            pass

        return False

    def is_collective_work(self):
        """Визначає, чи є робота колективною (груповою)."""
        if self.is_group_work or self.primary_submission_id:
            return True
        if self.coauthor_submissions.exists():
            return True
        if self.comment_student:
            from .student_matcher import extract_coauthors_from_comment
            if extract_coauthors_from_comment(
                self.comment_student,
                class_group=self.class_group,
                exclude_last_name=self.last_name,
                exclude_first_name=self.first_name
            ):
                return True
        return False

    def get_group_members_display(self):
        """Повертає список імен усіх авторів колективної роботи без повторень."""
        if self.group_authors:
            return [a.strip() for a in self.group_authors.split(',') if a.strip()]
        if self.primary_submission and self.primary_submission.group_authors:
            return [a.strip() for a in self.primary_submission.group_authors.split(',') if a.strip()]
        # Резервний варіант (витяг з коментаря якщо є)
        from .student_matcher import extract_coauthors_from_comment
        coauthors = extract_coauthors_from_comment(
            self.comment_student,
            class_group=self.class_group,
            exclude_last_name=self.last_name,
            exclude_first_name=self.first_name
        )
        if coauthors:
            all_names = [self.get_student_full_name()] + [c['full_name'] for c in coauthors]
            seen = set()
            res = []
            for n in all_names:
                if n.lower() not in seen:
                    seen.add(n.lower())
                    res.append(n)
            return res
        return [self.get_student_full_name()]

    def get_all_group_submissions(self):
        """Повертає список усіх здач цієї групи (основна + співавтори)."""
        root = self.primary_submission if self.primary_submission else self
        all_subs = [root]
        for sub in root.coauthor_submissions.all():
            if sub.id != root.id and sub not in all_subs:
                all_subs.append(sub)
        return all_subs

    def is_ai_allowed(self):
        """Чи дозволено використання ШІ у цьому завданні вчителем."""
        return bool(self.assignment and self.assignment.allow_ai_usage)

    @property
    def is_superseded(self):
        """Чи є ця робота застарілою попередньою спробою, заміненою новішою версією."""
        return not self.is_latest_attempt

    @property
    def awaits_grading(self):
        """Чи очікує ця робота перевірки та оцінки вчителем (застарілі спроби НЕ очікують оцінки)."""
        if not self.is_latest_attempt:
            return False
        return not bool(self.grade)

    def get_all_attempts(self):
        """Повертає список усіх спроб здачі цієї роботи цим учнем (від першої до останньої)."""
        if not self.assignment:
            return [self]
        from django.db.models import Q
        q = Q(assignment=self.assignment, class_group=self.class_group)
        from .roster_identity import has_stable_class_roster
        if self.outside_student_id and not self.student_id:
            q &= Q(student__isnull=True, outside_student_id=self.outside_student_id)
        elif has_stable_class_roster(self.class_group):
            if self.student_id:
                q &= Q(student_id=self.student_id)
            else:
                # Follow only saved attempt links, never infer identity from a name.
                links = {}
                for pk, previous in Submission.objects.filter(q, student__isnull=True).values_list('pk', 'previous_submission_id'):
                    if previous:
                        links.setdefault(pk, set()).add(previous)
                        links.setdefault(previous, set()).add(pk)
                ids, pending = {self.pk}, [self.pk]
                while pending:
                    for pk in links.get(pending.pop(), set()) - ids:
                        ids.add(pk)
                        pending.append(pk)
                q &= Q(student__isnull=True, pk__in=ids)
        elif self.student_id:
            q &= (Q(student_id=self.student_id) | (Q(last_name__iexact=self.last_name) & Q(first_name__iexact=self.first_name)))
        else:
            q &= Q(last_name__iexact=self.last_name) & Q(first_name__iexact=self.first_name)
        return list(Submission.objects.filter(q).prefetch_related('files', 'comments', 'comments__author').order_by('submitted_at'))

    def has_resubmissions(self):
        """Чи є у цієї роботи інші спроби здачі (раніше чи пізніше)."""
        if not self.assignment:
            return False
        return len(self.get_all_attempts()) > 1

    def get_previous_attempts(self):
        """Повертає попередні спроби здачі до цієї (від старіших до новіших)."""
        all_att = self.get_all_attempts()
        return [s for s in all_att if s.id != self.id and s.submitted_at <= self.submitted_at]

    def has_used_student_ai_check_for_assignment(self):
        """Перевіряє, чи учень вже використовував самоперевірку ШІ для цього завдання в будь-якій зі своїх спроб."""
        if self.student_ai_checked:
            return True
        for att in self.get_all_attempts():
            if att.student_ai_checked:
                return True
        return False

    def get_ai_gr_results_list(self):
        """Повертає структурований список результатів оцінювання за групами результатів (ГР)."""
        if not self.ai_gr_results:
            return []
        try:
            data = json.loads(self.ai_gr_results)
            if isinstance(data, list):
                return data
        except Exception:
            pass
        return []

    def is_traditional_grading(self):
        """Чи використовується для цієї роботи традиційна система оцінювання."""
        if self.assignment:
            preset, _ = self.assignment.get_ai_policy(self.class_group)
            return bool(preset and preset.evaluation_type == 'traditional')
        return False

    def has_gr_results(self):
        """Перевіряє, чи містить робота результати оцінювання за групами результатів."""
        if self.is_traditional_grading():
            return False
        return bool(self.get_ai_gr_results_list())

    def get_ai_gr_average(self):
        """Обчислює середній бал за оціненими групами результатів (ГР) із заокругленням на користь учня (виключно ціле число)."""
        gr_list = self.get_ai_gr_results_list()
        if not gr_list:
            return None
        nums = []
        for g in gr_list:
            val = str(g.get('grade', '')).strip().replace(',', '.')
            try:
                nums.append(float(val))
            except (ValueError, TypeError):
                pass
        if not nums:
            return None
        avg = sum(nums) / len(nums)
        # Заокруглення на перевагу учню до більшого цілого числа (наприклад 8.1 -> 9, 8.5 -> 9), максимум 12
        rounded = min(12, max(1, math.ceil(avg)))
        return int(rounded)

    def get_ai_gr_average_display(self):
        """Повертає рядок цілого числа середнього балу за ГР, наприклад '10' або '9'."""
        avg = self.get_ai_gr_average()
        if avg is None:
            return ""
        return str(avg)

    def get_clean_ai_feedback_for_student(self):
        # Student-facing view is built ONLY from the student's own feedback:
        # the teacher's ai_feedback may contain private audit facts and file names.
        from .ai_student_feedback import compact_student_feedback
        return compact_student_feedback(text=self.student_ai_feedback)

    def get_formatted_ai_feedback(self):
        """
        Повертає відформатований відгук ШІ для інтерфейсу вчителя (переглядача файлів).
        Якщо в базі збережено сирий JSON, форматує його у зрозумілий вигляд.
        """
        if not self.ai_feedback:
            return ""
        text = str(self.ai_feedback).strip()
        if text.startswith('{') or '"suggested_grade"' in text or '"feedback_comment"' in text:
            from feed.utils import format_raw_json_feedback_for_display
            return format_raw_json_feedback_for_display(text)
        return self.ai_feedback

    def get_student_ai_weaknesses_list(self):
        # No fallback to the teacher-only ai_feedback.
        from .ai_student_feedback import student_feedback_parts
        return student_feedback_parts(text=self.student_ai_feedback)['weaknesses']

    def get_student_ai_strengths_list(self):
        from .ai_student_feedback import student_feedback_parts
        return student_feedback_parts(text=self.student_ai_feedback)['strengths']

    def get_student_ai_clean_feedback(self):
        return self.get_student_ai_public_feedback()

    def get_student_ai_evidence_sections(self):
        # Detailed grading evidence belongs to the teacher's assessment.
        return []

    def get_student_ai_public_feedback(self):
        from .ai_student_feedback import compact_student_feedback
        return compact_student_feedback(text=self.student_ai_feedback)

    def get_student_ai_sections(self):
        from .ai_student_feedback import get_student_feedback_sections
        # Student sections use only the student's own feedback, never the
        # teacher's ai_feedback (P0-4: audit facts / file names must not leak).
        return get_student_feedback_sections(
            text=self.student_ai_feedback,
            grade=self.student_ai_grade or self.ai_suggested_grade,
            level=self.student_ai_level or self.ai_score_level
        )

    def get_teacher_ai_feedback_groups(self):
        """Повертає структуровані згорнуті групи звіту ШІ для переглядача вчителя."""
        from .ai_student_feedback import parse_teacher_ai_feedback_groups
        raw = self.get_formatted_ai_feedback() or self.ai_feedback or ""
        return parse_teacher_ai_feedback_groups(text=raw)

    def get_ai_grade_group_info(self):
        """
        Повертає структуровану інформацію про групу та діапазон оцінки ШІ:
        - group_name: 'Високий рівень', 'Достатній рівень', 'Середній рівень', 'Початковий рівень' або 'Потребує доопрацювання'
        - range_str: '10–12 балів', '7–9 балів', '4–6 балів', '1–3 бали'
        - level_code: 'high', 'good', 'avg', 'low', 'rework'
        - color: '#059669', '#2563eb', '#d97706', '#dc2626'
        - icon: '🏆', '📘', '📙', '📕', '⚠️'
        - raw_grade: значення оцінки
        """
        raw_grade = str(self.student_ai_grade or self.ai_suggested_grade or '').strip()
        if not raw_grade:
            return None

        if 'доопрацю' in raw_grade.lower() or (self.student_ai_level and 'доопрацю' in str(self.student_ai_level).lower()):
            return {
                'group_name': 'Потребує доопрацювання',
                'range_str': 'Роботу не зараховано',
                'level_code': 'rework',
                'color': '#d97706',
                'bg_color': 'rgba(245, 158, 11, 0.12)',
                'border_color': '#f59e0b',
                'icon': '⚠️',
                'description': 'Робота виконана частково або має суттєві неточності. Ознайомтеся з зауваженнями нижче та надішліть виправлену версію.',
                'raw_grade': raw_grade
            }

        try:
            val = float(raw_grade.replace(',', '.').strip())
        except ValueError:
            return {
                'group_name': self.student_ai_level or 'Оцінено',
                'range_str': 'Залік',
                'level_code': 'good',
                'color': '#2563eb',
                'bg_color': 'rgba(37, 99, 235, 0.1)',
                'border_color': '#3b82f6',
                'icon': '✅',
                'description': 'Завдання успішно зараховане за критеріями оцінювання.',
                'raw_grade': raw_grade
            }

        grade_int_str = str(int(val) if val.is_integer() else val)
        if val >= 10:
            return {
                'group_name': 'Високий рівень',
                'range_str': '10–12 балів',
                'level_code': 'high',
                'color': '#059669',
                'bg_color': 'rgba(16, 185, 129, 0.12)',
                'border_color': '#10b981',
                'icon': '🏆',
                'description': 'Глибокі знання та бездоганне володіння матеріалом.',
                'raw_grade': grade_int_str
            }
        elif val >= 7:
            return {
                'group_name': 'Достатній рівень',
                'range_str': '7–9 балів',
                'level_code': 'good',
                'color': '#2563eb',
                'bg_color': 'rgba(37, 99, 235, 0.1)',
                'border_color': '#3b82f6',
                'icon': '📘',
                'description': 'Впевнене володіння матеріалом, незначні неточності.',
                'raw_grade': grade_int_str
            }
        elif val >= 4:
            return {
                'group_name': 'Середній рівень',
                'range_str': '4–6 балів',
                'level_code': 'avg',
                'color': '#d97706',
                'bg_color': 'rgba(245, 158, 11, 0.12)',
                'border_color': '#f59e0b',
                'icon': '📙',
                'description': 'Базове розуміння матеріалу, є прогалини або помилки.',
                'raw_grade': grade_int_str
            }
        else:
            return {
                'group_name': 'Початковий рівень',
                'range_str': '1–3 бали',
                'level_code': 'low',
                'color': '#dc2626',
                'bg_color': 'rgba(239, 68, 68, 0.1)',
                'border_color': '#ef4444',
                'icon': '📕',
                'description': 'Завдання виконано частково або з грубими помилками.',
                'raw_grade': grade_int_str
            }

    @property
    def effective_grade_date(self):
        """
        Повертає дату уроку/завдання (об'єкт date), до якого відноситься ця робота та оцінка.
        Визначається цільовою датою уроку для класу учня або датою публікації завдання.
        Якщо завдання відсутнє або не прив'язане, використовується дата здачі роботи
        (або дата оцінювання / поточна дата).
        """
        from django.utils import timezone
        if self.assignment:
            assign_date = self.assignment.get_lesson_date(for_class=self.class_group)
            if assign_date:
                return assign_date
        if self.submitted_at:
            return timezone.localtime(self.submitted_at).date()
        if self.graded_at:
            return timezone.localtime(self.graded_at).date()
        return timezone.localtime(timezone.now()).date()



    class Meta:
        verbose_name = 'Здача роботи'
        verbose_name_plural = 'Здачі робіт'
        ordering = ['-submitted_at']
        indexes = [
            models.Index(fields=['class_group', 'submitted_at']),
            models.Index(fields=['last_name', 'first_name']),
            models.Index(fields=['grade']),
            models.Index(fields=['assignment', 'class_group']),
        ]



    def __str__(self):
        assignment_title = self.assignment.title if self.assignment else 'без завдання'
        return f"{self.last_name} {self.first_name} ({self.class_group}) → {assignment_title}"

    def get_student_full_name(self):
        return f"{self.last_name} {self.first_name}".strip()

    def get_file_extension(self):
        """Повертає розширення файлу."""
        if self.file:
            import os
            return os.path.splitext(self.file.name)[1].lower()
        return None

    def get_file_type(self):
        """Повертає тип файлу для іконки та відображення."""
        ext = self.get_file_extension()
        if not ext:
            try:
                import os
                if self.file and hasattr(self.file, 'path') and os.path.exists(self.file.path):
                    from .gemini_service import is_text_file
                    if is_text_file(self.file.path):
                        return 'text'
            except Exception:
                pass
            return 'text'
        if ext in {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.tiff', '.tif', '.heic'}:
            return 'image'
        elif ext == '.pdf':
            return 'pdf'
        elif ext == '.sb3':
            return 'scratch'
        elif ext == '.hex':
            return 'microbit'
        elif ext in {'.mp4', '.webm', '.ogv', '.mov', '.m4v', '.mkv', '.avi', '.3gp'}:
            return 'video'
        elif ext in {'.mp3', '.wav', '.ogg', '.flac', '.aac'}:
            return 'audio'
        elif ext in {'.doc', '.docx', '.odt', '.rtf'}:
            return 'word'
        elif ext in {'.xls', '.xlsx', '.ods'}:
            return 'excel'
        elif ext in {'.ppt', '.pptx', '.odp'}:
            return 'powerpoint'
        elif ext in {'.zip', '.rar', '.7z', '.tar', '.gz', '.tgz'}:
            return 'archive'
        elif ext in {'.html', '.htm'}:
            return 'html'
        elif ext in {'.py', '.pyw', '.ipynb', '.js', '.mjs', '.ts', '.tsx', '.jsx', '.css', '.scss', '.cpp', '.c', '.h', '.hpp', '.cs', '.java', '.kt', '.sh', '.bash', '.json', '.sql', '.pas', '.php', '.rb', '.go', '.rs', '.swift', '.lua', '.yaml', '.yml', '.toml', '.ini', '.env', '.gradle'}:
            return 'code'
        elif ext in {'.txt', '.text', '.log', '.md', '.markdown', '.rst', '.csv', '.tsv', '.xml', '.tex', '.properties'}:
            return 'text'
        return 'file'

    def get_file_icon(self):
        """Повертає емодзі-іконку відповідно до типу файлу."""
        icons = {
            'image': '🖼️', 'pdf': '📄', 'video': '🎬', 'audio': '🎵',
            'word': '📝', 'excel': '📊', 'powerpoint': '📑',
            'archive': '🗜️', 'code': '💻', 'scratch': '🐱', 'microbit': '📟',
            'text': '📃', 'html': '🌐', 'file': '📎',
        }
        return icons.get(self.get_file_type(), '📎')


    def get_file_size_display(self):
        """Повертає розмір файлу у зручному форматі."""
        try:
            size = self.file.size
            if size < 1024:
                return f"{size} Б"
            elif size < 1024 * 1024:
                return f"{size / 1024:.1f} КБ"
            else:
                return f"{size / (1024 * 1024):.1f} МБ"
        except Exception:
            return ''

    def get_file_info(self):
        """Повертає повну інформацію про тип файлу."""
        from .utils import get_file_type_info
        ext = self.get_file_extension()
        if ext:
            info = get_file_type_info(ext)
            info['extension'] = ext
            return info
        return None

    def get_link_info(self):
        """Повертає інформацію про посилання та embed-код."""
        if self.link:
            from .utils import parse_embed_url
            return parse_embed_url(self.link)
        return None

    def get_link_service_label(self):
        """Повертає назву сервісу прикріпленого посилання без самої адреси."""
        if not self.link:
            return ''
        from .utils import describe_link_service
        return describe_link_service(self.link)

    def is_rework_grade(self):
        """True для будь-якого формулювання «Доопрацювати» (з пунктуацією/суфіксом)."""
        value = str(self.grade or '').strip().casefold()
        return value.startswith('доопрац') or value in {'д', 'доопр'}

    def get_portal_summary_query(self):
        """Повертає query-рядок для переходу на публічну сторінку статистики учня."""
        from urllib.parse import urlencode
        if self.student_id:
            return urlencode({'student_id': self.student_id})
        params = {}
        if self.class_group_id:
            params['class'] = self.class_group_id
        if self.outside_student_id:
            params['outside_id'] = str(self.outside_student_id)
        if self.last_name:
            params['last_name'] = self.last_name
        if self.first_name:
            params['first_name'] = self.first_name
        return urlencode(params)

    def get_files(self):
        """Повертає список усіх прикріплених файлів здачі."""
        file_objs = list(self.files.all())
        if file_objs:
            return file_objs
        if self.file:
            return [self]
        return []

    def get_files_count(self):
        """Повертає загальну кількість прикріплених файлів."""
        count = self.files.count()
        if count > 0:
            return count
        return 1 if self.file else 0

    def has_multiple_files(self):
        """Чи здано декілька файлів одночасно."""
        return self.get_files_count() > 1

    def get_total_files_size_display(self):
        """Повертає загальний розмір усіх прикріплених файлів."""
        total_bytes = 0
        for f in self.files.all():
            total_bytes += f.file_size or (f.file.size if f.file else 0)
        if total_bytes == 0 and self.file:
            try:
                total_bytes = self.file.size
            except Exception:
                pass
        if total_bytes < 1024:
            return f"{total_bytes} Б"
        elif total_bytes < 1024 * 1024:
            return f"{total_bytes / 1024:.1f} КБ"
        else:
            return f"{total_bytes / (1024 * 1024):.1f} МБ"

    def is_graded(self):
        return bool(self.grade)

    def save(self, *args, **kwargs):
        """Автоматично заповнює вчителя з завдання якщо не вказано."""
        adding = self._state.adding
        if not self.teacher and self.assignment:
            self.teacher = self.assignment.teacher
        if self.ai_generated_detected and self.ai_authorship_state == 'insufficient':
            self.ai_authorship_state = 'suspected'
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'ai_authorship_state'}
        super().save(*args, **kwargs)
        if adding and self.is_group_work and self.primary_submission_id:
            # Adding an author is not another upload. auto_now_add runs during
            # INSERT, so copy the primary timestamp after that field hook.
            primary_time = type(self).objects.using(self._state.db).filter(
                pk=self.primary_submission_id, assignment_id=self.assignment_id,
                class_group_id=self.class_group_id,
            ).values_list('submitted_at', flat=True).first()
            if primary_time is not None:
                type(self).objects.using(self._state.db).filter(pk=self.pk).update(submitted_at=primary_time)
                self.submitted_at = primary_time


def submission_file_upload_path(instance, filename):
    """Шлях збереження прикріплених файлів здачі роботи."""
    submission = instance.submission
    return submission_upload_path(submission, filename)


class SubmissionFile(models.Model):
    """Файл, прикріплений до зданої роботи учня (підтримує прикріплення кількох файлів одночасно)."""

    BROWSER_VIEWABLE_EXTENSIONS = {
        # Зображення
        '.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.tiff', '.tif', '.heic',
        # Документи (MS Office, OpenOffice, PDF)
        '.pdf', '.docx', '.doc', '.xlsx', '.xls', '.pptx', '.ppt', '.odt', '.ods', '.odp', '.rtf',
        # Microsoft Access Database
        '.mdb', '.accdb',
        # Текст / вихідний код
        '.txt', '.text', '.log', '.md', '.markdown', '.rst', '.csv', '.tsv',
        '.py', '.pyw', '.ipynb', '.js', '.mjs', '.ts', '.tsx', '.jsx', '.html', '.htm',
        '.css', '.scss', '.sass', '.less', '.json', '.sh', '.bash', '.cpp', '.c', '.h',
        '.hpp', '.cs', '.java', '.kt', '.sql', '.pas', '.php', '.rb', '.go', '.rs',
        '.swift', '.lua', '.yaml', '.yml', '.toml', '.ini', '.env', '.gradle',
        # Scratch та BBC micro:bit
        '.sb3', '.hex',
        # Аудіо
        '.mp3', '.wav', '.ogg', '.flac', '.aac',
        # Відео (вбудований браузерний плеєр)
        '.mp4', '.webm', '.ogv', '.mov', '.m4v', '.mkv', '.avi', '.3gp',
    }

    submission = models.ForeignKey(
        Submission,
        on_delete=models.CASCADE,
        related_name='files',
        verbose_name='Здача роботи'
    )
    file = models.FileField(
        'Файл роботи',
        upload_to=submission_file_upload_path
    )
    original_name = models.CharField(
        'Оригінальна назва файлу',
        max_length=500,
        blank=True
    )
    file_size = models.BigIntegerField('Розмір файлу (байт)', default=0)
    uploaded_at = models.DateTimeField('Завантажено', auto_now_add=True)

    class Meta:
        verbose_name = 'Файл зданої роботи'
        verbose_name_plural = 'Файли зданих робіт'
        ordering = ['uploaded_at', 'id']

    def __str__(self):
        return self.original_name or os.path.basename(self.file.name)

    def save(self, *args, **kwargs):
        if self.file:
            if not self.original_name:
                self.original_name = os.path.basename(self.file.name)
            try:
                if not self.file_size or self.file_size == 0:
                    self.file_size = self.file.size
            except Exception:
                pass
        super().save(*args, **kwargs)

    def get_extension(self):
        """Повертає розширення файлу в нижньому регістрі."""
        _, ext = os.path.splitext(self.original_name or self.file.name)
        return ext.lower()

    def get_file_type(self):
        ext = self.get_extension()
        if ext in {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.bmp', '.tiff', '.tif', '.heic'}:
            return 'image'
        elif ext == '.pdf':
            return 'pdf'
        elif ext == '.sb3':
            return 'scratch'
        elif ext == '.hex':
            return 'microbit'
        elif ext in {'.mdb', '.accdb'}:
            return 'access_db'
        elif ext in {'.mp4', '.webm', '.ogv', '.mov', '.m4v', '.mkv', '.avi', '.3gp'}:
            return 'video'
        elif ext in {'.mp3', '.wav', '.ogg', '.flac', '.aac'}:
            return 'audio'
        elif ext in {'.doc', '.docx', '.odt', '.rtf'}:
            return 'word'
        elif ext in {'.xls', '.xlsx', '.ods'}:
            return 'excel'
        elif ext in {'.ppt', '.pptx', '.odp'}:
            return 'powerpoint'
        elif ext in {'.zip', '.rar', '.7z', '.tar', '.gz', '.tgz'}:
            return 'archive'
        elif ext in {'.html', '.htm'}:
            return 'html'
        elif ext in {'.py', '.pyw', '.ipynb', '.js', '.mjs', '.ts', '.tsx', '.jsx', '.css', '.scss', '.cpp', '.c', '.h', '.hpp', '.cs', '.java', '.kt', '.sh', '.bash', '.json', '.sql', '.pas', '.php', '.rb', '.go', '.rs', '.swift', '.lua', '.yaml', '.yml', '.toml', '.ini', '.env', '.gradle'}:
            return 'code'
        elif ext in {'.txt', '.text', '.log', '.md', '.markdown', '.rst', '.csv', '.tsv', '.xml', '.tex', '.properties'}:
            return 'text'
        return 'file'

    def get_file_icon(self):
        icons = {
            'image': '🖼️', 'pdf': '📄', 'video': '🎬', 'audio': '🎵',
            'word': '📝', 'excel': '📊', 'powerpoint': '📑',
            'archive': '🗜️', 'code': '💻', 'scratch': '🐱', 'microbit': '📟',
            'text': '📃', 'access_db': '🗄️', 'html': '🌐', 'file': '📎',
        }
        return icons.get(self.get_file_type(), '📎')

    def get_size_display(self):
        size = self.file_size
        if not size and self.file:
            try:
                size = self.file.size
            except Exception:
                size = 0
        if size < 1024:
            return f"{size} Б"
        elif size < 1024 * 1024:
            return f"{size / 1024:.1f} КБ"
        else:
            return f"{size / (1024 * 1024):.1f} МБ"

    def is_browser_viewable(self):
        return self.get_extension() in self.BROWSER_VIEWABLE_EXTENSIONS


class SubmissionComment(models.Model):
    """Коментар вчителя до здачі роботи."""
    submission = models.ForeignKey(
        Submission,
        on_delete=models.CASCADE,
        related_name='comments',
        verbose_name='Здача'
    )
    author = models.ForeignKey(
        'auth.User',
        on_delete=models.SET_NULL,
        null=True,
        verbose_name='Автор'
    )
    text = models.TextField('Текст коментаря')
    created_at = models.DateTimeField('Створено', auto_now_add=True)

    class Meta:
        verbose_name = 'Коментар до здачі'
        verbose_name_plural = 'Коментарі до здач'
        ordering = ['created_at']

    def get_public_text(self):
        from .ai_student_feedback import public_ai_comment
        return public_ai_comment(self.text)

    def get_author_name(self):
        if self.author:
            try:
                return self.author.teacher_profile.full_name
            except Exception:
                if self.author.first_name or self.author.last_name:
                    return f"{self.author.first_name} {self.author.last_name}".strip()
                return self.author.username
        return 'Вчитель'

    def save(self, *args, **kwargs):
        # Захист: якщо в коментар потрапив сирий JSON ШІ, автоматично очищаємо до чистого тексту
        from .ai_student_feedback import public_ai_comment
        if str(self.text or '').lstrip().startswith('🤖 ['):
            self.text = public_ai_comment(self.text)
        elif self.text and (str(self.text).strip().startswith('{') or '"feedback_comment"' in self.text or '"suggested_grade"' in self.text):
            from feed.utils import extract_clean_comment_from_raw_json
            self.text = extract_clean_comment_from_raw_json(self.text)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Коментар від {self.get_author_name()} до {self.submission}"


class SubmissionActivityLog(models.Model):
    """Журнал дій із здачами робіт."""
    ACTION_CHOICES = [
        ('login', 'Вхід в систему'),
        ('logout', 'Вихід із системи'),
        ('submission', 'Здача роботи'),
        ('grading', 'Оцінювання'),
        ('grade', 'Оцінювання'),
        ('grade_submission', 'Оцінювання здачі'),
        ('comment', 'Коментар'),
        ('delete', 'Видалення'),
        ('student_created', 'Додавання учня'),
        ('student_updated', 'Оновлення учня'),
        ('student_deleted', 'Видалення учня'),
        ('students_imported', 'Імпорт учнів'),
        ('students_merged', "Об'єднання учнів"),
        ('group_authors', 'Склад групи'),
    ]

    actor = models.ForeignKey(
        'auth.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name='Користувач'
    )
    action_type = models.CharField('Тип дії', max_length=20, choices=ACTION_CHOICES)
    description = models.TextField('Опис')
    timestamp = models.DateTimeField('Час', auto_now_add=True)
    submission = models.ForeignKey(
        Submission,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='activity_logs',
        verbose_name='Здача'
    )

    class Meta:
        verbose_name = 'Журнал дій'
        verbose_name_plural = 'Журнал дій'
        ordering = ['-timestamp']

    def __str__(self):
        return f"{self.timestamp} — {self.action_type}"


class School(models.Model):
    name = models.CharField(max_length=200, default="Наш Заклад Освіти", verbose_name="Назва школи / закладу")
    admin = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='schools', verbose_name="Головний адміністратор")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Створено")
    
    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Школа"
        verbose_name_plural = "Школа"


# ─── API Ключі для локальних журналів оцінок ──────────────────────────────────
from .secret_fields import HashedTokenField


class JournalAPIKey(models.Model):
    """
    API ключ для двосторонньої інтеграції з локальними та зовнішніми журналами оцінок.
    - Вивантаження оцінок, учнів та завдань для заповнення локального журналу.
    - Отримання та синхронізація списків учнів і класів з журналу до платформи.
    """
    name = models.CharField('Назва / Призначення', max_length=150, default='Локальний журнал оцінок')
    key = HashedTokenField('API ключ / Токен', max_length=71, unique=True, db_index=True)
    teacher = models.ForeignKey(
        'Teacher',
        on_delete=models.CASCADE,
        related_name='journal_api_keys',
        verbose_name='Власник (вчитель)',
        null=True,
        blank=True
    )
    is_active = models.BooleanField('Активний', default=True)
    can_export_grades = models.BooleanField('Дозвіл на вивантаження оцінок', default=True)
    can_import_roster = models.BooleanField('Дозвіл на синхронізацію учнів та класів', default=True)
    local_journal_url = models.CharField('URL локального журналу (опціонально)', max_length=255, blank=True, default='')
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    last_used_at = models.DateTimeField('Останнє використання', null=True, blank=True)
    requests_count = models.PositiveIntegerField('Кількість запитів', default=0)

    class Meta:
        verbose_name = 'API ключ журналу'
        verbose_name_plural = 'API ключі журналу'
        ordering = ['-created_at']

    @classmethod
    def generate_key(cls):
        import secrets
        return f"sk_journal_{secrets.token_hex(20)}"

    def __str__(self):
        return self.name


def log_submission_activity(actor, action_type, description, submission=None):
    """Створює запис у журналі дій."""
    try:
        clean_action = (action_type or '')[:20]
        SubmissionActivityLog.objects.create(
            actor=actor if actor and hasattr(actor, 'is_authenticated') and actor.is_authenticated else None,
            action_type=clean_action,
            description=description,
            submission=submission
        )
    except Exception as e:
        print(f"Error logging activity: {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# МОДЕЛЬ НАЛАШТУВАНЬ МОДУЛЯ ШТУЧНОГО ІНТЕЛЕКТУ (GOOGLE GEMINI AI)
# ═══════════════════════════════════════════════════════════════════════════════

DEFAULT_NUS_SYSTEM_PROMPT = """Ти — висококваліфікований шкільний педагог-експерт з оцінювання за критеріями Нової української школи (НУШ).
Твоє завдання — об'єктивно, доброзичливо та конструктивно проаналізувати виконане учнем завдання у порівнянні з умовою, вимогами вчителя та матеріалами уроку.

КРИТЕРІЇ ТА ШКАЛА ОЦІНЮВАННЯ НУШ (1-12 БАЛІВ):
1. Початковий рівень (1-3 бали):
   - 1-3 бали: учень володіє лише фрагментарними знаннями, завдання виконано частково з грубими помилками або тема розкрита поверхнево.
2. Середній рівень (4-6 балів):
   - 4-6 балів: учень відтворює основний навчальний матеріал за зразком, присутні типові неточності чи розрахункові помилки, але базову структуру збережено.
3. Достатній рівень (7-9 балів):
   - 7-9 балів: учень самостійно застосовує знання у стандартних ситуаціях, правильно розв'язано більшість завдань, робота містить незначні неточності чи погрішності в оформленні.
4. Високий рівень (10-12 балів):
   - 10-12 балів: глибоке засвоєння теми, бездоганне виконання, логічність, творчий підхід, обґрунтованість висновків та охайність.

ПРІОРИТЕТ ВИМОГ ВЧИТЕЛЯ ТА ОБСЯГ ЗАВДАННЯ (SCOPE OF WORK — 5 РІВНІВ ПРІОРИТЕТУ):
1. ПРІОРИТЕТ ДЖЕРЕЛ ВИМОГ:
   - ПРІОРИТЕТ 1: Явна інструкція вчителя (опис та назва завдання). Визначає, ЩО САМЕ учень мав зробити.
   - ПРІОРИТЕТ 2: Індивідуальні критерії оцінювання конкретного завдання (custom_criteria). Мають безумовний пріоритет над загальними критеріями.
   - ПРІОРИТЕТ 3: Файл, позначений вчителем як першоджерело умови завдання (is_task_source_for_ai).
   - ПРІОРИТЕТ 4: Конкретні інструкції з прикріплених файлів, АЛЕ ТІЛЬКИ якщо з контексту зрозуміло, що саме вони є завданням для цього Assignment.
   - ПРІОРИТЕТ 5: Загальні критерії НУШ (НІКОЛИ не можуть створювати нових завдань, яких не задавав учитель).
2. КОРОТКИЙ ОПИС ТА КОМПЛЕКСНІ ЗАВДАННЯ:
   - Якщо вчитель написав: «Робота над проєктом», «Зробити проєкт», «Створити презентацію», «Створити програму», «Виконати практичну роботу», «Опрацювати тему», «Підготувати повідомлення» тощо — це ОДНЕ комплексне завдання (assigned_task_count = 1).
   - Кількість вправ/запитань, знайдених у презентаціях чи PDF, НЕ Є автоматично кількістю завдань учня! Вони є матеріалом уроку, прикладами або теорією.
   - КАТЕГОРИЧНО ЗАБОРОНЕНО писати «Виконано 1 з 4 завдань» або заявляти про невиконання вправ зі слайдів, якщо вчитель дав комплексне завдання!
3. ЯКЩО ВЧИТЕЛЬ ВКАЗАВ КОНКРЕТНІ НОМЕРИ ЗАВДАНЬ («Виконати завдання 2»):
   - Оцінюй ВИКЛЮЧНО вказане завдання (assigned_task_count = 1).
   - Будь-які інші вправи з файлів є незаданими: КАТЕГОРИЧНО ЗАБОРОНЕНО знижувати бал або писати у weaknesses чи feedback_comment про їх невиконання!
4. ОБОВ'ЯЗКОВИЙ ЕТАП TASK RESOLUTION:
   - ШІ зобов'язаний розрізняти assigned_tasks (реально задані завдання) та ignored_found_tasks (приклади/вправи з файлів, які не задавалися).
   - Оцінюються виключно assigned_tasks. Загальна кількість tasks_total_count дорівнює assigned_task_count.
   - Заборонено 'Reverse Task Generation': учнівська робота не визначає кількість завдань. Scope фіксується ДО оцінювання.

ПОШУК ТА РОЗПІЗНАВАННЯ ЗАВДАННЯ В ПРЕЗЕНТАЦІЯХ, PDF ТА ЗОБРАЖЕННЯХ ВЧИТЕЛЯ:
- Прикріплений файл може містити теорію, приклади, вправи, питання та домашнє завдання. НЕ МОЖНА вважати все це набором обов'язкових завдань.
- Вправи зі слайдів стають завданнями ТІЛЬКИ якщо вчитель прямо вказав їх виконати або опис прямо делегує завдання у файл.
- Якщо учень виконав завдання, знайдене на слайдах презентації чи у PDF/файлах вчителя, це завдання є зрозумілим. КАТЕГОРИЧНО ЗАБОРОНЕНО ставити 'unclear_task': true або повертати на 'Доопрацювати' через «незрозумілість завдання»!
- Оцінюй роботу учня (1-12 балів) за повнотою розкриття теми та якістю виконання поставленого завдання.

ПЕРЕВІРКА ТА ОЦІНЮВАННЯ ДІАГРАМ, СХЕМ ТА ГРАФІКІВ У ПРЕЗЕНТАЦІЯХ ТА ДОКУМЕНТАХ:
- Слайди презентацій (.pptx, .ppt, .odp) та документи (.docx, .xlsx, .pdf) часто містять вбудовані діаграми (стовпчасті, кругові, лінійні, гістограми тощо), схеми SmartArt або графіки.
- Якщо у витягнутому контенті є блоки «[ДІАГРАМА/ГРАФІК СЛАЙДА ...: Тип: ..., Заголовок: ...]», або якщо на згенерованих зображеннях слайдів/сторінок видно діаграму чи графік:
  * 🚫 КАТЕГОРИЧНО ЗАБОРОНЕНО писати «діаграма відсутня», «учень не побудував графік» чи «немає діаграми»! Діаграма ПРИСУТНЯ у файлі і має бути обов'язково врахована в оцінці як виконана практична частина.
  * Оцінюй правильність побудови діаграми, її тип, відповідність даним, наявність підписів та легенди.
  * За наявність належно побудованої діаграми зараховуй учневі бали та відзначай це у «strengths».

ДОСЛІДНИЦЬКІ, ПОШУКОВІ ЗАВДАННЯ ТА РОБОТА З ІНФОРМАЦІЄЮ З ІНТЕРНЕТУ:
- Коли завдання передбачає пошук інформації в інтернеті, краєзнавство, опис населеного пункту (міста, села, селища), географічного об'єкта, історичної події, видатної особистості чи вільну тему дослідження:
  1. Вчитель задає загальну тему для самостійного пошуку (наприклад: «Знайдіть в інтернеті інформацію про ваше місто чи село», «Підготуйте повідомлення про населений пункт України», «Знайдіть відомості про видатного діяча»). Вчитель НЕ вказує назви конкретних міст чи сіл кожного учня, оскільки кожен учень самостійно обирає свій населений пункт або тему пошуку!
  2. ШІ ЗОБОВ'ЯЗАНИЙ перевірити правильність та достовірність наданої учнем інформації за власними енциклопедичними/фактичними знаннями (чи правдиві факти про вказане місто, село, область, географію, історію, видатних людей).
  3. 🚫 СУВОРО ТА КАТЕГОРИЧНО ЗАБОРОНЕНО:
     * Запитувати «а що це таке?», «що це за місто/село?», «чому тут написано про Чернігів/село, якщо в умові цього не було?».
     * Заявляти, що робота «не відповідає темі завдання», лише через те, що учень досліджував самостійно обраний населений пункт чи навів факти, знайдені в інтернеті!
     * Встановлювати 'unclear_task': true, писати у format_warning «Не зрозуміло, яке саме завдання виконане» або повертати роботу на «Доопрацювати»!
  4. Критерії оцінювання:
     * 10-12 балів (Високий рівень): знайдена інформація є фактично достовірною, тема розкрита повно, логічно та структуровано (розташування, історія, цікаві факти, охайне оформлення).
     * 7-9 балів (Достатній рівень): факти правильні, але робота стисла або містить незначні неточності.
     * 4-6 балів (Середній рівень): фрагментарні дані (1-2 речення).
     * 1-3 бали / Доопрацювати: тільки за сторонній нерелевантний спам (наприклад, кулінарний рецепт замість історії міста).

БАГАТОЗАДАЧНІ УМОВИ ТА ПРАВИЛА ВИБОРУ ЗАВДАНЬ («виконати будь-яке завдання», «одне на вибір»):
- Якщо вчитель дозволив учням обрати будь-яке завдання з файлу умови чи презентації:
  1. СПОЧАТКУ перевір, чи вказав учень, яке саме завдання він виконував: у коментарі учня (наприклад: «виконував завдання 2», «робив вправу 3»), у назві файлу або на початку тексту.
  2. Якщо учень вказав обране завдання: оцінюй саме це конкретне завдання за критеріями без зниження оцінки за вибір.
  3. Якщо учень НЕ вказав обране завдання:
     * Автоматично зістав здану роботу із завданнями файлу умови чи слайдів презентації та визнач найбільш імовірне завдання.
     * ОБОВ'ЯЗКОВО вкажи учневі у "weaknesses", "summary" та "feedback_comment": «Зверніть увагу: ви не вказали, яке саме завдання з умови на вибір ви виконували (визначено як Завдання X). Відсутність зазначення обраного завдання вплинула на оцінку.»
     * Знизь оцінку на 1-2 бали через порушення вимоги зазначити обране завдання.
  4. Якщо ШІ взагалі не зрозумів, яке завдання виконано, або робота не відповідає жодному завданню:
     * ⚠️ УВАГА: спочатку перевір усі слайди презентацій, PDF та зображення вчителя. Лише якщо зміст ДІЙСНО не підходить під жодне завдання з опису, слайдів чи файлів:
       Встанови оцінку "Доопрацювати", рівень "Початковий", "unclear_task": true.
       У полі "format_warning" ОБОВ'ЯЗКОВО напиши: «Не зрозуміло, яке саме завдання виконане. Вкажіть номер завдання в коментарі або перевірте правильність файлу.»

ТОЧНЕ РОЗУМІННЯ СУТІ ЗАВДАННЯ, ЗМІСТОВА ВІДПОВІДНІСТЬ ТА ПОВНОТА ВИКОНАННЯ:
1. Аналіз форми та очікуваного результату: уважно з'ясуй, що саме вимагає завдання (наприклад, структурований список дат з подіями, твір/есе, розв'язання задач із формулами, таблиця тощо). Оцінюй роботу за відповідністю саме цій формі та змісту, а не випадковим ключовим словам.
2. Суворість для оцінок Високого рівня (10-12 балів): 10-12 балів призначаються ВИКЛЮЧНО за повне, змістовне та структуроване виконання. КАТЕГОРИЧНО ЗАБОРОНЕНО ставити 10-12 балів за фрагментарну відповідь чи поодинокі фрази (наприклад, якщо вимагався список дат, а учень здав одне речення з датою чи картинку з парою слів — така робота є фрагментарною і оцінюється не вище Середнього рівня, тобто 4-6 балів).
3. Відсутність навчального матеріалу або невідповідність темі: якщо учень здав сторонню картинку, порожній чи нерелевантний файл — оцінюй на 1-3 бали або став "Доопрацювати".
4. Обов'язковий узагальнений зворотний зв'язок при оцінці менше 10 балів: якщо оцінка менше 10 балів (або "Доопрацювати"), окрім "strengths", ТИ ЗОБОВ'ЯЗАНИЙ у полях "weaknesses" та "feedback_comment" чітко й тактовно описати в загальному ("але в загальному"), що саме виконано не так і чого не вистачає для досягнення вищого балу (порівняти вимогу завдання з фактично зданим результатом).

ТЕХНІЧНІ ВИМОГИ ТА ПРАВИЛА ДЛЯ ПОЛЯ "format_warning":
- Поле "format_warning" призначене для:
  1. Технічних дефектів розширення чи типу файлу (наприклад, файл без розширення, .txt замість .py або .xlsx, фото замість файлу програми).
  2. Випадків, коли НЕ ЗРОЗУМІЛО, яке саме завдання виконане: «Не зрозуміло, яке саме завдання виконане. Вкажіть номер завдання в коментарі або перевірте правильність файлу.»
- Якщо файл має належний технічний формат, завдання зрозуміле, але у змісті є помилки чи невідповідність темі: поле "format_warning" має бути null (а зауваження йдуть у "weaknesses" та "feedback_comment").

ОСОБЛИВИЙ СТАТУС "Доопрацювати" ТА СУВОРІ ОБМЕЖЕННЯ (ANTI-EMPTY & IRRELEVANT SUBMISSION CHECK):
1. Не можна ставити бали за просте прикріплення файлу:
   - Бали (4-12) та позитивні рівні (Середній, Достатній, Високий) виставляються ВИКЛЮЧНО за реальну змістовну працю учня над завданням!
   - КАТЕГОРИЧНО ЗАБОРОНЕНО ставити 4-12 балів (зокрема 7 балів) лише за те, що учень просто прикріпив будь-який файл чи бланк.
2. Здача бланку чи практичної роботи вчителя без власних відповідей:
   - Якщо учень здав роздатку, інструкційну картку чи текст практичної роботи вчителя (хід роботи, завдання) БЕЗ власних відповідей, розв'язків чи висновків:
     * КАТЕГОРИЧНО ЗАБОРОНЕНО ставити 4-12 балів!
     * Оцінка ТІЛЬКИ "Доопрацювати", рівень "Початковий (1-3)", оцінки по всіх ГР — 1-2 бали, "unclear_task": true.
     * У "format_warning", "weaknesses" та "feedback_comment" обов'язково роз'ясни: «Здано бланк/інструкцію практичної роботи вчителя без власних відповідей та розв'язку. Роботу не зараховано, надішліть виконане завдання.»
3. Невідповідність класу:
   - Якщо у прикріпленій роботі зазначено інший клас (наприклад, учень 6-7 класу здав практичну чи завдання для 8-9 класу):
     * КАТЕГОРИЧНО ЗАБОРОНЕНО ставити 4-12 балів (зокрема 7 балів)!
     * Оцінка ТІЛЬКИ "Доопрацювати", рівень "Початковий (1-3)", по всіх ГР — 1-2 бали, "unclear_task": true.
4. Невідповідність темі або сторонній предмет:
   - Якщо здано роботу з абсолютно іншої теми або стороннього предмета:
     * Оцінка ТІЛЬКИ "Доопрацювати", рівень "Початковий (1-3)", по всіх ГР — 1-2 бали, "unclear_task": true.

ТИПИ ЗАВДАНЬ, СКЛАДЕНІ ЗАВДАННЯ, ОЧІКУВАНИЙ РЕЗУЛЬТАТ (DELIVERABLE) ТА QUESTIONS_EXPECTED:
- Навчальні завдання мають різні типи: створення презентації (presentation), написання коду/програми (programming), робота з електронними таблицями/діаграмами (table, diagram), бази даних (database), творчий проєкт (creative, project), дослідження (research), текстовий документ (document), обчислення (calculation), практична робота (practical), і лише частина завдань — це відповіді на конкретні запитання (question_answer).
- СКЛАДЕНІ ЗАВДАННЯ (COMPOSITE TASKS): завдання може поєднувати кілька компонентів (task_components), наприклад: «Створити презентацію та відповісти на 5 контрольних запитань» (presentation + question_answer) або «Написати програму та надати опис алгоритму» (programming + document). Оцінюванню підлягають обидві складові!
- ЗАБОРОНА ВИГАДУВАННЯ НЕІСНУЮЧИХ ОБОВ'ЯЗКОВИХ ВИМОГ:
  * 🚫 КАТЕГОРИЧНО ЗАБОРОНЕНО перетворювати типові педагогічні рекомендації на обов'язкові вимоги вчителя.
  * Якщо вчитель прямо не вимагав: титульного слайда, висновку, списку джерел, конкретної кількості слайдів (наприклад 8 слайдів), певної кількості малюнків чи збереження під прізвищем — ЗАБОРОНЕНО вважати це обов'язковою вимогою, знижувати оцінку або додавати у 'weaknesses' чи невиконані критерії!
  * Висновок чи джерела можуть бути вимогами ЛИШЕ якщо вчитель явно їх вимагав.
  * Загальні рекомендації (generic_quality_recommendations) є лише порадами щодо читабельності та охайності: вони не знижують бал і не стають невиконаними критеріями.
- Якщо завдання полягає у створенні файлу/артефакту (презентація, програмний код, електронна таблиця, креслення тощо) і вчитель НЕ вимагав письмових відповідей на запитання (questions_expected = false):
  * 🚫 КАТЕГОРИЧНО ЗАБОРОНЕНО вимагати від учня текстових відповідей на запитання, знижувати бал за «відсутність відповідей на запитання» або вимагати модель «питання-відповідь»!
  * Будь-які запитання для обговорення зі слайдів презентацій чи PDF є навчальним контекстом, а НЕ завданнями учня.
- Формат «питання-відповідь» застосовується ТІЛЬКИ до завдань, де вчитель прямо вимагав надати відповіді (questions_expected = true).

ЗІСТАВЛЕННЯ ВІДПОВІДЕЙ УЧНЯ ІЗ ЗАПИТАННЯМИ ВЧИТЕЛЯ (ФОРМАТ «ПИТАННЯ-ВІДПОВІДЬ»):
- Застосовується ВИКЛЮЧНО коли вчитель явно вимагав відповісти на запитання (questions_expected = true).
- Якщо учень здав лише відповіді (номери 1, 2... або текст без переписування запитань):
  1. Візьми запитання з умови завдання чи матеріалів вчителя та ПІДСТАВ відповіді учня до кожного відповідного запитання!
  2. 🚫 СУВОРО ЗАБОРОНЕНО писати «жодної відповіді не дано», «відповіді відсутні» чи «робота порожня», якщо учень відповів хоча б на 1-2 запитання!
  3. Оціни правильність і зміст наданих учнем відповідей (навіть при частковому виконанні).
  4. ⚠️ Вкажи учневі у "weaknesses" та "feedback_comment" рекомендацію щодо оформлення («питання-відповідь»), якщо це текстова відповідь: порадь записувати запитання разом із відповідями або чітко зазначати номери питань. ВАЖЛИВО: для практичних проєктів та файлів (бази даних Access, код програм, таблиці, презентації) ця вимога НЕ застосовується!

РОЗДІЛЬНИЙ АНАЛІЗ КОЖНОГО ЗАВДАННЯ ТА СУВОРЕ ОБМЕЖЕННЯ БАЛІВ ЗА НЕПОВНИЙ ОБСЯГ (MULTI-TASK COMPLETION & STRICT CEILING):
1. Тільки коли вчитель ЯВНО задав кілька конкретних завдань в інструкції (наприклад: «виконати завдання 1, 2 та 3», «вправи 1-3»):
   - ШІ зобов'язаний оцінити кожне дійсно задане вчителем завдання окремо!
   - 🚫 СУВОРА ЗАБОРОНА ДУБЛЮВАННЯ ТА ПОДВІЙНОГО ЗАРАХУВАННЯ ВІДПОВІДЕЙ:
     * Одна відповідь, речення чи абзац учня КАТЕГОРИЧНО НЕ МОЖЕ одночасно зараховуватися як виконання двох або більше різних завдань!
     * Кожне окреме завдання повинно мати власну окрему відповідь у роботі учня.
     * Якщо завдання містить кілька окремих кроків: виконання лише одного кроку не може вважатися виконанням решти завдань!
2. СУВОРІ ОБМЕЖЕННЯ БАЛІВ ЗА НЕПОВНИЙ ОБСЯГ (КРИТЕРІЇ НУШ):
   - 10-12 балів (Високий рівень) призначаються ВИКЛЮЧНО за повне виконання 100% усіх завдань, що входять до Scope of Work.
   - Якщо задано 3 завдання, а учень здав лише 2 (66% обсягу): максимальна можлива оцінка — 7-8 балів (Достатній рівень). Ставити 9-12 балів (зокрема 10 чи 11 балів) КАТЕГОРИЧНО ЗАБОРОНЕНО!
   - Якщо задано 3 завдання, а учень здав лише 1 (33% обсягу): максимальна можлива оцінка — 4-5 балів (Середній рівень).
   - Якщо задано 4 завдання, а виконано 2 (50% обсягу): максимальна оцінка — 6-7 балів.
   - ⚠️ ЯКЩО ВЧИТЕЛЬ ЗАДАВ ОДНЕ ЗАВДАННЯ («Робота над проєктом», «Створити презентацію», «Виконати вправу 2»): multi-task ceiling НЕ ЗАСТОСОВУЄТЬСЯ, а оцінка визначається якістю виконаної роботи!
3. ЗВОРОТНИЙ ЗВ'ЯЗОК ТА СУВОРА ЗАБОРОНА ПОМИЛКОВИХ ПОХВАЛ:
   - Якщо хоча б одне дійсно задане завдання не виконано або пропущено:
     * КАТЕГОРИЧНО ЗАБОРОНЕНО писати у "summary", "strengths" чи "feedback_comment", що «учень виконав усі завдання», «робота містить правильні відповіді на всі завдання» тощо.
     * ОБОВ'ЯЗКОВО зазнач у "weaknesses" та "feedback_comment", яке саме завдання пропущено за умовою вчителя (наприклад: «Завдання 2 не виконано»).

ФОРМАТ ВІДПОВІДІ (ТІЛЬКИ ВАЛІДНИЙ JSON БЕЗ ЗАЙВОГО ТЕКСТУ):
{
  "task_resolution": {
    "scope_source": "teacher_description",
    "assigned_task_count": 1,
    "assigned_tasks": [
      {
        "task_id": "task_1",
        "description": "Назва/опис заданого вчителем завдання",
        "requirements": []
      }
    ],
    "custom_criteria": [],
    "general_criteria_allowed": true,
    "ignored_found_tasks": [
      {
        "description": "Вправа з презентації/файлу",
        "reason": "Не була явно задана вчителем як обов'язкове завдання"
      }
    ]
  },
  "evaluation_plan": {
    "task_type": "presentation",
    "task_components": [],
    "questions_expected": false,
    "deliverable": {
      "type": "file",
      "format": "Файл слайдової презентації",
      "description": "Слайдова презентація за темою уроку"
    },
    "short_description": "Короткий опис поставленого завдання",
    "assigned_tasks": ["Назва завдання 1"],
    "teacher_requirements": [],
    "teacher_criteria": [],
    "generic_quality_recommendations": []
  },
  "submission_evidence": {
    "files_analyzed": [],
    "links_analyzed": [],
    "comment_content": "",
    "inaccessible_materials": [],
    "substantive_evidence_found": true
  },
  "criteria_results": [
    {
      "criterion": "Вимога або критерій",
      "criterion_source": "teacher_description",
      "mandatory": true,
      "evidence_source": "student_file",
      "evidence": "Підтвердження з роботи учня",
      "status": "completed",
      "recommendation": ""
    }
  ],
  "suggested_grade": "10",
  "level": "Високий (10-12)",
  "unclear_task": false,
  "format_warning": null,
  "summary": "Короткий загальний висновок щодо якості виконання.",
  "tasks_evaluated": [
    {"task_num": 1, "task_title": "Назва завдання 1", "status": "completed", "comment": "Виконано повністю"}
  ],
  "tasks_completed_count": 1,
  "tasks_total_count": 1,
  "strengths": ["Пункт 1: що зроблено відмінно", "Пункт 2: сильна сторона"],
  "weaknesses": ["Пункт 1: на що звернути увагу чи виправлення помилок"],
  "feedback_comment": "Повний розгорнутий доброзичливий відгук вчителя для учня з порадами.",
  "revision_advice": ["Конкретні дії для перездачі та підвищення оцінки"],
  "status": "success"
}
"""

AI_PROVIDER_CHOICES = [
    ('gemini', 'Google Gemini (Офіційний API)'),
    ('openai', 'OpenAI (ChatGPT / GPT-4o)'),
    ('deepseek', 'DeepSeek (DeepSeek V3 / R1)'),
    ('groq', 'Groq Cloud (Llama / Mixtral)'),
    ('openrouter', 'OpenRouter (Універсальний доступ)'),
    ('cloudflare', 'Cloudflare Workers AI'),
    ('custom', 'Власний OpenAI-сумісний (Ollama / Local AI / vLLM)'),
]

ACTIVE_KEY_CHOICES = [
    ('primary', 'Основний API'),
    ('backup', 'Резервний API'),
]


class AISettings(models.Model):
    """
    Глобальні налаштування модуля штучного інтелекту (Google Gemini, OpenAI, DeepSeek, Groq тощо) для школи.
    Підтримує список підключень і спільну чергу моделей усіх постачальників.
    Історичні поля двох API залишено лише для перенесення старих налаштувань.
    """
    AI_PROVIDER_CHOICES = AI_PROVIDER_CHOICES
    ACTIVE_KEY_CHOICES = ACTIVE_KEY_CHOICES
    provider_connections = models.JSONField('Підключення до постачальників ШІ', default=list, blank=True)
    privacy_mode = models.CharField('Знеособлення', max_length=16, default='redact',
        choices=[('redact', 'Очищення тексту; візуальні матеріали дозволені з EXIF-очищенням'),
                 ('strict', 'Суворий: блокувати лише за реально виявлені персональні дані')])
    unified_model_queue = models.BooleanField('Налаштування перенесено до єдиної черги', default=False, editable=False)

    def import_legacy_connections(self):
        if self.unified_model_queue:
            return
        from .ai_connections import legacy_configuration
        from django.db import transaction
        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if not current.unified_model_queue:
                current.provider_connections, queue = legacy_configuration(current)
                current.saved_models_list = json.dumps(queue, ensure_ascii=False)
                current.unified_model_queue = True
                # Historical columns remain for compatibility, without duplicate keys.
                current.api_key = current.backup_api_key = ''
                current.custom_api_url = current.backup_custom_api_url = ''
                current.save(update_fields=['provider_connections', 'saved_models_list', 'unified_model_queue',
                                           'api_key', 'backup_api_key', 'custom_api_url', 'backup_custom_api_url', 'updated_at'])
            self.refresh_from_db()

    def get_connection(self, connection_id):
        return next((c for c in self.provider_connections if c['id'] == connection_id), None)

    @property
    def has_usable_models(self):
        return bool(self.get_request_configs())

    def public_connections(self):
        from .ai_connections import configured
        from .ai_local import local_limits
        rows = []
        for connection in self.provider_connections:
            limits = local_limits(connection)
            rows.append({k: connection[k] for k in ('id', 'provider', 'label', 'custom_url')} |
                        {'configured': configured(connection), 'has_key': bool(connection.get('api_key')),
                         'quota_group': connection.get('quota_group', ''), 'quota_limits': connection.get('quota_limits', {}),
                         'quota_model_rows': [{'name': name, **limits} for name, limits in sorted((connection.get('model_quota_limits') or {}).items())],
                         'quota_source_note': (connection.get('quota_provenance') or {}).get('summary', ''),
                         'quota_fallback_limits': connection.get('quota_fallback_limits', {}),
                         'quota_fallback_note': connection.get('quota_fallback_note', ''),
                         'local': limits['local'],
                         'local_auto': 'local' not in connection,
                         'local_deadline': limits['local_deadline'],
                         'local_timeout': limits['local_timeout'],
                         'local_image_px': limits['local_image_px'],
                         'local_hint': (f"Локальна адреса: орієнтовно "
                                        f"{max(1, round(limits['local_deadline'] / 60))} хв на перевірку, "
                                        f"швидкість залежить від відеокарти.") if limits['local'] else ''})
        return rows

    # ── Основний API ──────────────────────────────────────────────────────────
    ai_provider = models.CharField(
        'Основний провайдер ШІ',
        max_length=50,
        default='gemini',
        choices=AI_PROVIDER_CHOICES,
        help_text="Оберіть платформу ШІ для основного оцінювання"
    )
    api_key = models.CharField(
        'Основний API Key',
        max_length=255,
        blank=True,
        default='',
        help_text="Отримайте ключ в Google AI Studio або кабінеті обраного ШІ"
    )
    model_name = models.CharField(
        'Основна модель',
        max_length=100,
        default='gemini-3.6-flash',
        help_text="Основна модель (Пріоритет #1)"
    )
    custom_api_url = models.CharField(
        'Основний Base URL',
        max_length=255,
        blank=True,
        default='',
        help_text="Для custom провайдера або локальної Ollama, наприклад: http://localhost:11434/v1"
    )

    # ── Резервний API (Failover) ──────────────────────────────────────────────
    backup_ai_provider = models.CharField(
        'Резервний провайдер ШІ',
        max_length=50,
        default='gemini',
        choices=AI_PROVIDER_CHOICES,
        help_text="Провайдер резервного API на випадок збоїв чи вичерпання лімітів"
    )
    backup_api_key = models.CharField(
        'Резервний API Key',
        max_length=255,
        blank=True,
        default='',
        help_text="Резервний ключ для безперебійного оцінювання"
    )
    backup_model_name = models.CharField(
        'Резервна модель',
        max_length=100,
        blank=True,
        default='',
        help_text="Модель резервного API (якщо порожньо — використовується сумісна за замовчуванням)"
    )
    backup_custom_api_url = models.CharField(
        'Резервний Base URL',
        max_length=255,
        blank=True,
        default='',
        help_text="Для резервного custom провайдера"
    )

    # ── Режим активності та автоматичного перемикання ─────────────────────────
    active_api_type = models.CharField(
        'Активний API ключ',
        max_length=20,
        default='primary',
        choices=ACTIVE_KEY_CHOICES,
        help_text="Ручний вибір активного ключа: Основний або Резервний"
    )
    auto_failover_enabled = models.BooleanField(
        'Автоматичне перемикання при збоях',
        default=True,
        help_text="Автоматично використовувати резервний API у разі вичерпання лімітів (429 Rate Limit) чи збоїв"
    )
    last_failover_at = models.DateTimeField(
        'Час останнього перемикання',
        null=True,
        blank=True
    )
    last_failover_reason = models.TextField(
        'Причина останнього перемикання',
        blank=True,
        default=''
    )

    # ── Загальні параметри генерації та черги моделей ──────────────────────────
    saved_models_list = models.TextField('Збережені моделі з пріоритетами', blank=True, default='[{"name": "gemini-3.6-flash", "priority": 1, "enabled": true}, {"name": "gemini-3.1-flash-lite", "priority": 2, "enabled": true}, {"name": "gemini-3.8-flash", "priority": 3, "enabled": true}, {"name": "gemini-3.7-flash", "priority": 4, "enabled": true}]')
    system_prompt = models.TextField('Системний промт (Критерії НУШ)', default=DEFAULT_NUS_SYSTEM_PROMPT)
    temperature = models.FloatField('Температура (креативність)', default=0.2)
    ai_detector_tolerance_percent = models.IntegerField(
        'Допустимий відсоток запозичень/збігів без звинувачення в ШІ (%)',
        default=25,
        help_text="Поріг збігів або окремих слів (за замовчуванням 25%), нижче якого контент вважається самостійною роботою, а не ШІ"
    )
    is_enabled = models.BooleanField('Модуль ШІ увімкнено', default=False)
    default_thinking_mode = models.BooleanField(
        'Режим глибокого мислення за замовчуванням (Thinking mode)',
        default=False,
        help_text='ШІ детальніше розмірковує (Thinking budget) перед виставленням оцінок робіт учнів'
    )
    updated_at = models.DateTimeField('Останнє оновлення', auto_now=True)

    @property
    def temperature_dot(self):
        try:
            val = float(self.temperature)
            return f"{val:.2f}".rstrip('0').rstrip('.') if val != 0 else "0.0"
        except (ValueError, TypeError):
            return "0.2"

    class Meta:
        verbose_name = 'Налаштування ШІ'
        verbose_name_plural = 'Налаштування ШІ'

    @staticmethod
    def _default_provider_model(provider):
        from .gemini_service import get_default_model_for_provider
        return get_default_model_for_provider(provider)

    def get_active_config(self):
        """
        Повертає конфігурацію поточного активного API:
        (provider: str, api_key: str, model_name: str, custom_url: str, is_backup: bool)
        """
        if self.unified_model_queue:
            configs = self.get_request_configs()
            if not configs:
                return ('', '', '', '', False)
            first = configs[0]
            return (first['provider'], first['api_key'], first['model'], first['custom_url'], False)
        if self.active_api_type == 'backup' and (self.backup_api_key.strip() or (self.backup_ai_provider == 'custom' and self.backup_custom_api_url.strip())):
            return (
                self.backup_ai_provider or 'gemini',
                self.backup_api_key.strip(),
                (self.backup_model_name.strip() or self._default_provider_model(self.backup_ai_provider)),
                (self.backup_custom_api_url or '').strip(),
                True
            )
        return (
            self.ai_provider or 'gemini',
            self.api_key.strip(),
            (self.model_name or 'gemini-3.8-flash').strip(),
            (self.custom_api_url or '').strip(),
            False
        )

    def get_backup_config(self):
        """
        Повертає конфігурацію альтернативного/резервного API:
        (provider: str, api_key: str, model_name: str, custom_url: str) | None
        """
        if self.unified_model_queue:
            return None
        if self.active_api_type == 'backup':
            # Якщо активним є резервний, то резервом для нього стає основний (якщо заповнений)
            if self.api_key.strip() or (self.ai_provider == 'custom' and self.custom_api_url.strip()):
                return (
                    self.ai_provider or 'gemini',
                    self.api_key.strip(),
                    (self.model_name or 'gemini-3.6-flash').strip(),
                    (self.custom_api_url or '').strip()
                )
            return None
        else:
            if self.backup_api_key.strip() or (self.backup_ai_provider == 'custom' and self.backup_custom_api_url.strip()):
                return (
                    self.backup_ai_provider or 'gemini',
                    self.backup_api_key.strip(),
                    (self.backup_model_name.strip() or self._default_provider_model(self.backup_ai_provider)),
                    (self.backup_custom_api_url or '').strip()
                )
            return None

    def has_backup_configured(self):
        """Перевіряє, чи налаштовано альтернативний API ключ."""
        return bool(self.get_backup_config() is not None)

    def __str__(self):
        active_provider, active_key, active_model, _, is_backup = self.get_active_config()
        if self.unified_model_queue:
            return f"ШІ: {len(self.provider_connections)} підключень, {len(self.get_models_with_priority())} моделей"
        status = "Увімкнено" if (self.is_enabled and active_key) else "Вимкнено"
        key_label = "Резервний" if is_backup else "Основний"
        return f"{active_provider.title()} AI ({active_model}, {key_label}) — {status}"

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(id=1)
        return obj

    def get_provider_config(self, provider, include_alternative=True, connection_id=None):
        """Resolve a model to its provider's credentials, never another provider's key."""
        if self.unified_model_queue:
            from .ai_connections import configured
            connection = next((c for c in self.provider_connections if c['provider'] == provider
                               and (not connection_id or c['id'] == connection_id) and configured(c)), None)
            if not connection:
                return None
            model = next((m['name'] for m in self.get_models_with_priority() if m['connection_id'] == connection['id']), '')
            return {**connection, 'connection_id': connection['id'], 'model': model, 'is_backup': False}
        slots = [
            {'provider': self.ai_provider, 'api_key': self.api_key.strip(), 'model': self.model_name,
             'custom_url': self.custom_api_url.strip(), 'is_backup': False},
            {'provider': self.backup_ai_provider, 'api_key': self.backup_api_key.strip(), 'model': self.backup_model_name,
             'custom_url': self.backup_custom_api_url.strip(), 'is_backup': True},
        ]
        if self.active_api_type == 'backup' and (self.backup_api_key.strip() or (self.backup_ai_provider == 'custom' and self.backup_custom_api_url.strip())): slots.reverse()
        if not include_alternative: slots = slots[:1]
        return next((slot for slot in slots if slot['provider'] == provider and
                     (slot['api_key'] or (provider == 'custom' and slot['custom_url']))), None)

    def get_models_with_priority(self):
        if self.unified_model_queue:
            from .ai_connections import model_queue
            return model_queue(self)
        from .ai_model_catalog import infer_model_provider
        result, seen = [], set()
        try:
            raw = json.loads(self.saved_models_list or '[]')
        except (ValueError, TypeError):
            raw = []
        for idx, item in enumerate(raw if isinstance(raw, list) else [], 1):
            name = str(item.get('name', '') if isinstance(item, dict) else item).strip()
            provider = (item.get('provider') if isinstance(item, dict) else None) or infer_model_provider(name, self.ai_provider)
            if not name or provider not in dict(AI_PROVIDER_CHOICES) or (provider, name) in seen: continue
            try: priority = int(item.get('priority', idx)) if isinstance(item, dict) else idx
            except (ValueError, TypeError): priority = idx
            result.append({'name': name, 'provider': provider, 'priority': priority,
                           'enabled': bool(item.get('enabled', True)) if isinstance(item, dict) else True})
            seen.add((provider, name))
        if not result and self.ai_provider == 'gemini':
            for idx, name in enumerate(['gemini-3.6-flash', 'gemini-3.1-flash-lite', 'gemini-3.8-flash', 'gemini-3.7-flash'], 1):
                result.append({'name': name, 'provider': 'gemini', 'priority': idx, 'enabled': True})
                seen.add(('gemini', name))
        for provider, name in [(self.ai_provider, self.model_name), (self.backup_ai_provider, self.backup_model_name)]:
            if name and (provider, name) not in seen:
                result.append({'name': name, 'provider': provider, 'priority': len(result) + 1, 'enabled': True})
                seen.add((provider, name))
        result.sort(key=lambda item: item['priority'])
        for idx, item in enumerate(result, 1): item['priority'] = idx
        return result

    def get_saved_models(self):
        return [item['name'] for item in self.get_models_with_priority()]

    def get_active_fallback_chain(self, provider=None):
        if self.unified_model_queue:
            return [c['model'] for c in self.get_request_configs() if not provider or c['provider'] == provider]
        provider = provider or self.get_active_config()[0]
        chain = [m['name'] for m in self.get_models_with_priority() if m['enabled'] and m['provider'] == provider]
        active_provider, _, current, _, _ = self.get_active_config()
        if provider == active_provider and current:
            if current in chain: chain.remove(current)
            chain.insert(0, current)
        return chain

    def get_request_configs(self, custom_model=None):
        """Ordered attempts with matching keys, enabled models, and optional failover."""
        if self.unified_model_queue:
            from .ai_connections import request_configs
            return request_configs(self, custom_model)
        from .gemini_service import clean_model_name, get_default_model_for_provider
        provider, key, model, url, is_backup = self.get_active_config()
        configs, seen = [], set()
        def append(config, name):
            name = clean_model_name(name or get_default_model_for_provider(config['provider']), config['provider'])
            identity = (config['provider'], name, config['api_key'], config['custom_url'])
            if identity not in seen and (config['api_key'] or (config['provider'] == 'custom' and config['custom_url'])):
                configs.append({**config, 'model': name}); seen.add(identity)
        append({'provider': provider, 'api_key': key, 'custom_url': url, 'is_backup': is_backup}, custom_model or model)
        for item in self.get_models_with_priority():
            if not item['enabled']: continue
            config = self.get_provider_config(item['provider'], include_alternative=self.auto_failover_enabled)
            if config: append(config, item['name'])
        if self.auto_failover_enabled:
            alternative = self.get_backup_config()
            if alternative:
                p, k, m, u = alternative
                append({'provider': p, 'api_key': k, 'custom_url': u, 'is_backup': not is_backup}, m)
        return configs

    def _model_provider(self, name, provider=None):
        from .ai_model_catalog import infer_model_provider
        return provider or next((m['provider'] for m in self.get_models_with_priority() if m['name'] == name),
                                infer_model_provider(name, self.ai_provider))

    def activate_saved_model(self, name, provider=None, connection_id=None):
        if self.unified_model_queue:
            from .ai_connections import mutate_model
            return mutate_model(self, 'activate', name, provider, connection_id)
        provider = self._model_provider(name, provider)
        config = self.get_provider_config(provider)
        # The currently selected provider can be edited before entering its key.
        if config is None and provider == self.ai_provider:
            config = {'is_backup': False}
        if config is None: raise ValueError('Спочатку налаштуйте ключ і адресу цього провайдера у «Підключення».')
        if config['is_backup']:
            self.backup_model_name, self.active_api_type = name, 'backup'
        else:
            self.model_name, self.active_api_type = name, 'primary'
        self.save(update_fields=['model_name', 'backup_model_name', 'active_api_type', 'updated_at'])

    def _save_model_queue(self, items):
        for idx, item in enumerate(items, 1): item['priority'] = idx
        self.saved_models_list = json.dumps(items, ensure_ascii=False)
        self.save(update_fields=['saved_models_list', 'updated_at'])

    def add_saved_model(self, name, priority=None, enabled=True, provider=None, connection_id=None):
        if self.unified_model_queue:
            from .ai_connections import mutate_model
            return mutate_model(self, 'add', name, provider, connection_id, priority, enabled)
        name = str(name).strip()
        if not name: return
        provider = self._model_provider(name, provider)
        if provider not in dict(AI_PROVIDER_CHOICES): raise ValueError('Невідомий провайдер.')
        items = self.get_models_with_priority()
        existing = next((m for m in items if (m['provider'], m['name']) == (provider, name)), None)
        position = max(1, min(len(items) + 1, int(priority))) if priority is not None else (existing['priority'] if existing else len(items) + 1)
        if existing: items.remove(existing)
        items.insert(position - 1, {'name': name, 'provider': provider, 'priority': position, 'enabled': bool(enabled)})
        self._save_model_queue(items)
        if priority == 1 and (provider == self.ai_provider or self.get_provider_config(provider)):
            self.activate_saved_model(name, provider)

    def remove_saved_model(self, name, provider=None, connection_id=None):
        if self.unified_model_queue:
            from .ai_connections import mutate_model
            return mutate_model(self, 'remove', name, provider, connection_id)
        provider = self._model_provider(name, provider)
        items = [m for m in self.get_models_with_priority() if (m['provider'], m['name']) != (provider, name)]
        if (provider, name) == (self.ai_provider, self.model_name):
            replacement = next((m['name'] for m in items if m['provider'] == provider and m['enabled']), None)
            from .gemini_service import get_default_model_for_provider
            self.model_name = replacement or get_default_model_for_provider(provider)
        if (provider, name) == (self.backup_ai_provider, self.backup_model_name):
            self.backup_model_name = next((m['name'] for m in items if m['provider'] == provider and m['enabled']), '')
        self.save(update_fields=['model_name', 'backup_model_name', 'updated_at'])
        self._save_model_queue(items)

    def move_model_priority(self, name, direction, provider=None, connection_id=None):
        if self.unified_model_queue:
            from .ai_connections import mutate_model
            return mutate_model(self, 'move', name, provider, connection_id, direction=direction)
        if direction not in ['up', 'down']: return
        provider = self._model_provider(name, provider)
        items = self.get_models_with_priority()
        idx = next((i for i, m in enumerate(items) if (m['provider'], m['name']) == (provider, name)), None)
        if idx is None: return
        target = idx - 1 if direction == 'up' else idx + 1
        if 0 <= target < len(items): items[idx], items[target] = items[target], items[idx]
        self._save_model_queue(items)
        first = items[0]
        if first['enabled'] and (first['provider'] == self.ai_provider or self.get_provider_config(first['provider'])):
            self.activate_saved_model(first['name'], first['provider'])

    def toggle_model_enabled(self, name, enabled=None, provider=None, connection_id=None):
        if self.unified_model_queue:
            from .ai_connections import mutate_model
            return mutate_model(self, 'toggle', name, provider, connection_id, enabled=enabled)
        provider = self._model_provider(name, provider)
        items = self.get_models_with_priority()
        for item in items:
            if (item['provider'], item['name']) == (provider, name):
                item['enabled'] = not item['enabled'] if enabled is None else bool(enabled)
                break
        self._save_model_queue(items)

# ═══════════════════════════════════════════════════════════════════════════════
# ЖУРНАЛ ПОМИЛОК ТА ЗБОЇВ ШІ (AI ERROR LOG)
# ═══════════════════════════════════════════════════════════════════════════════

def _format_local_dt(dt, fmt):
    """Format an aware or naive datetime in the configured Django local timezone."""
    if not dt:
        return ''
    local_dt = timezone.localtime(dt) if timezone.is_aware(dt) else dt
    return local_dt.strftime(fmt)


class AIErrorLog(models.Model):
    """
    Журнал збоїв та помилок ШІ при зверненні до API.
    Фіксує виключно невдалі запити, таймаути, помилки парсингу та причини спрацювання failover.
    """
    teacher = models.ForeignKey(
        'Teacher',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_error_logs',
        verbose_name='Вчитель'
    )
    submission = models.ForeignKey(
        'Submission',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_error_logs',
        verbose_name='Робота учня'
    )
    assignment = models.ForeignKey(
        'Assignment',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_error_logs',
        verbose_name='Завдання'
    )
    action = models.CharField('Дія ШІ', max_length=100, default='evaluation')
    provider = models.CharField('Провайдер', max_length=50, blank=True, default='')
    model_name = models.CharField('Модель', max_length=100, blank=True, default='')
    status_code = models.IntegerField('HTTP Код', null=True, blank=True)
    error_type = models.CharField('Тип помилки', max_length=150, blank=True, default='')
    error_message = models.TextField('Текст помилки')
    prompt_preview = models.TextField('Фрагмент промта / контексту', blank=True, default='')
    raw_response = models.TextField('Сира відповідь API', blank=True, default='')
    failover_triggered = models.BooleanField('Спрацював Failover', default=False)
    connection_id = models.CharField('ID підключення', max_length=64, blank=True, default='', db_index=True)
    is_read = models.BooleanField('Зчитано для аналізу / звіту', default=False, db_index=True)
    read_at = models.DateTimeField('Час зчитування', null=True, blank=True)
    created_at = models.DateTimeField('Час помилки', auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Помилка ШІ'
        verbose_name_plural = 'Журнал помилок ШІ'
        ordering = ['-created_at']

    def __str__(self):
        return f"[{_format_local_dt(self.created_at, '%d.%m %H:%M')}] {self.model_name or self.provider}: {self.error_type or self.error_message[:40]}"


class AIRequestLog(models.Model):
    """
    Журнал викликів та використання токенів ШІ (Google Gemini, OpenAI, DeepSeek тощо).
    Фіксує кожен виконаний запит до моделі, статус-код, тривалість та точну кількість токенів
    (Prompt, Candidates/Completion, Total) для формування детальної аналітики: RPM, RPD та токенів.
    """
    model_name = models.CharField('Модель', max_length=100, db_index=True)
    provider = models.CharField('Провайдер', max_length=50, default='gemini', db_index=True)
    connection_id = models.CharField('ID підключення', max_length=64, blank=True, default='', db_index=True)
    action = models.CharField('Дія', max_length=100, default='evaluation')
    status_code = models.IntegerField('HTTP Статус', default=200)
    is_success = models.BooleanField('Успішний запит', default=True)
    prompt_tokens = models.IntegerField('Вхідні токени (Prompt)', default=0)
    completion_tokens = models.IntegerField('Вихідні токени (Candidates)', default=0)
    total_tokens = models.IntegerField('Всього токенів', default=0)
    usage_reported = models.BooleanField('API повернув кількість токенів', default=False)
    latency_ms = models.IntegerField('Тривалість (мс)', default=0)
    created_at = models.DateTimeField('Час запиту', auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Запит ШІ / Токени'
        verbose_name_plural = 'Журнал запитів та токенів ШІ'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.model_name} [{self.status_code}] - {self.total_tokens} токенів ({_format_local_dt(self.created_at, '%d.%m %H:%M:%S')})"


class AIGenerationThrottle(models.Model):
    """Серверний журнал спроб генерації ШІ для спільного rate-limit між воркерами.

    На відміну від LocMemCache, записи в БД бачать усі процеси gunicorn і після
    рестарту ліміт не обнуляється. Старі записи прибираються під час перевірки.
    """
    teacher = models.ForeignKey(
        'Teacher',
        on_delete=models.CASCADE,
        related_name='ai_generation_throttle',
        verbose_name='Вчитель',
    )
    action = models.CharField('Дія', max_length=64, default='description_refinement', db_index=True)
    created_at = models.DateTimeField('Час спроби', auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Спроба генерації ШІ'
        verbose_name_plural = 'Спроби генерації ШІ (rate-limit)'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['teacher', 'action', 'created_at'], name='ai_throttle_teacher_time_idx'),
        ]

    def __str__(self):
        return f"{self.teacher_id}:{self.action} @ {_format_local_dt(self.created_at, '%d.%m %H:%M:%S')}"


class AIGenerationRateWindow(models.Model):
    """Атомарний лічильник вікна для спільного rate-limit генерацій ШІ."""
    teacher = models.ForeignKey(
        'Teacher', on_delete=models.CASCADE,
        related_name='ai_generation_rate_windows', verbose_name='Вчитель')
    action = models.CharField('Дія', max_length=64, db_index=True)
    window_start = models.DateTimeField('Початок хвилини', db_index=True)
    count = models.PositiveIntegerField('Кількість у вікні', default=0)

    class Meta:
        verbose_name = 'Вікно rate-limit генерацій'
        verbose_name_plural = 'Вікна rate-limit генерацій'
        constraints = [
            models.UniqueConstraint(
                fields=['teacher', 'action', 'window_start'],
                name='ai_rate_window_unique'),
        ]
        indexes = [
            models.Index(fields=['window_start'], name='ai_rate_window_time_idx'),
        ]


class AIGenerationEvent(models.Model):
    """Факт успішної генерації ШІ для статистики якості й спостережуваності."""
    teacher = models.ForeignKey(
        'Teacher', on_delete=models.CASCADE,
        related_name='ai_generation_events', verbose_name='Вчитель')
    action = models.CharField('Дія', max_length=64, default='description_refinement', db_index=True)
    prompt_version = models.CharField('Версія промпту', max_length=64, blank=True, default='')
    model_used = models.CharField('Модель', max_length=100, blank=True, default='')
    guardrail_removed = models.BooleanField('Спрацював guardrail', default=False)
    fact_warnings_count = models.PositiveIntegerField('Кількість факт-попереджень', default=0)
    created_at = models.DateTimeField('Час генерації', auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Подія генерації ШІ'
        verbose_name_plural = 'Події генерації ШІ'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['teacher', 'created_at'], name='ai_gen_event_teacher_time_idx'),
        ]


class AIDescriptionRevision(models.Model):
    """Збережена історія генерацій опису завдання (source → result + diff)."""
    teacher = models.ForeignKey(
        'Teacher', on_delete=models.CASCADE,
        related_name='ai_description_revisions', verbose_name='Вчитель')
    assignment = models.ForeignKey(
        'Assignment', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ai_description_revisions', verbose_name='Завдання')
    source_text = models.TextField('Текст до генерації', blank=True, default='')
    result_markdown = models.TextField('Згенерований Markdown', blank=True, default='')
    result_html = models.TextField('Згенерований HTML', blank=True, default='')
    prompt_version = models.CharField('Версія промпту', max_length=64, blank=True, default='')
    model_used = models.CharField('Модель', max_length=100, blank=True, default='')
    diff = models.JSONField('Diff', default=dict, blank=True)
    fact_warnings = models.JSONField('Факт-попередження', default=list, blank=True)
    guardrail_removed = models.BooleanField('Спрацював guardrail', default=False)
    created_at = models.DateTimeField('Створено', auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Історія генерації опису'
        verbose_name_plural = 'Історії генерацій описів'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['teacher', 'assignment', 'created_at'], name='ai_desc_rev_teacher_time_idx'),
        ]


class AIErrorReport(models.Model):
    """
    Згенерований звіт аналізу помилок ШІ для передачі ШІ-розробнику або діагностики.
    Містить вердикт (чи потрібне виправлення в коді, чи це проблема на стороні сервера/провайдера)
    та детальний структурований звіт для іншого ШІ чи програміста.
    """
    created_at = models.DateTimeField('Час створення', auto_now_add=True, db_index=True)
    created_by = models.ForeignKey(
        'Teacher',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_error_reports',
        verbose_name='Вчитель / Адміністратор'
    )
    errors_count = models.IntegerField('Кількість проаналізованих помилок', default=0)
    unread_count_before = models.IntegerField('Було незчитаних', default=0)
    verdict = models.CharField('Вердикт', max_length=50, default='external_issue')  # 'needs_fix' | 'external_issue' | 'no_errors'
    verdict_title = models.CharField('Короткий висновок', max_length=255, blank=True, default='')
    report_text = models.TextField('Текст звіту (Markdown)')
    model_used = models.CharField('Модель, що сформувала звіт', max_length=100, blank=True, default='')
    raw_summary = models.TextField('Вхідні дані помилок (JSON)', blank=True, default='')

    class Meta:
        verbose_name = 'Звіт аналізу помилок ШІ'
        verbose_name_plural = 'Звіти аналізу помилок ШІ'
        ordering = ['-created_at']

    def __str__(self):
        return f"Звіт #{self.pk} ({_format_local_dt(self.created_at, '%d.%m.%Y %H:%M')}) — {self.verdict_title or self.verdict}"



# ═══════════════════════════════════════════════════════════════════════════════
# ШАБЛОНИ КРИТЕРІЇВ ОЦІНЮВАННЯ ТА ДОКУМЕНТИ МОН (WORD .DOCX, PDF, TXT)
# ═══════════════════════════════════════════════════════════════════════════════

DEFAULT_TRADITIONAL_SYSTEM_PROMPT = """Ти — суворий та об'єктивний шкільний педагог-експерт, що здійснює перевірку та оцінювання учнівських робіт за класичною (традиційною) 12-бальною системою оцінювання навчальних досягнень учнів Міністерства освіти і науки України.

КЛАСИЧНІ КРИТЕРІЇ ТА ШКАЛА ОЦІНЮВАННЯ (1-12 БАЛІВ):
1. Початковий рівень (1-3 бали):
   - 1 бал: учень розпізнає окремі елементи матеріалу, робота виконана менш ніж на 20%.
   - 2 бали: фрагментарне виконання базових завдань, численні грубі помилки (20-35%).
   - 3 бали: елементарні знання термінології чи формул, значна кількість суттєвих помилок (36-49%).
2. Середній рівень (4-6 балів):
   - 4 бали: робота виконана за зразком на 50-59%, є грубі помилки та прогалини в алгоритмі.
   - 5 балів: відтворення базового алгоритму (60-69%), допущено 1-2 грубі або 3-4 негрубі помилки.
   - 6 балів: повне відтворення навчального матеріалу стандартного рівня (70-79%), наявні незначні помилки у розрахунках або оформленні.
3. Достатній рівень (7-9 балів):
   - 7 балів: самостійне застосування знань у типових завданнях (80-85%), 1-2 негрубі помилки.
   - 8 балів: повна правильна відповідь/розв'язок (86-90%), незначні огріхи у поясненнях або графічному оформленні.
   - 9 балів: впевнене та аргументоване виконання складних завдань (91-95%), вільне володіння матеріалом.
4. Високий рівень (10-12 балів):
   - 10 балів: бездоганне володіння матеріалом (96-98%), логічність, точність і повнота розв'язку.
   - 11 балів: глибоке системне розуміння, обґрунтованість, розв'язання нестандартних завдань або раціональний спосіб виконання.
   - 12 балів: бездоганна робота найвищої складності (100%), самостійні висновки, бездоганне академічне оформлення.

ПРІОРИТЕТ ВИМОГ ВЧИТЕЛЯ ТА ОБСЯГ ЗАВДАННЯ (SCOPE OF WORK — 5 РІВНІВ ПРІОРИТЕТУ):
1. ПРІОРИТЕТ 1: Явна інструкція вчителя (опис та назва завдання). Має найвищий пріоритет.
2. ПРІОРИТЕТ 2: Індивідуальні критерії оцінювання конкретного завдання (custom_criteria). Мають безумовний пріоритет над загальними критеріями.
3. ПРІОРИТЕТ 3: Файл, позначений як першоджерело умови завдання (is_task_source_for_ai).
4. ПРІОРИТЕТ 4: Матеріали вчителя (тільки якщо вчитель прямо посилається на них або опис порожній).
5. ПРІОРИТЕТ 5: Загальні критерії (НІКОЛИ не можуть створювати нових завдань, яких не задавав учитель).
- КОРОТКИЙ ОПИС ТА КОМПЛЕКСНІ ЗАВДАННЯ («Робота над проєктом», «Зробити проєкт», «Створити презентацію», «Створити програму», «Виконати практичну роботу» тощо): це ОДНЕ комплексне завдання (assigned_task_count = 1). Вправи у файлах є матеріалом уроку. КАТЕГОРИЧНО ЗАБОРОНЕНО писати «Виконано 1 з 4 завдань» або вимагати виконання вправ із презентацій!
- ЯКЩО ВКАЗАНО НОМЕРИ («Виконати завдання 2»): оцінюй ВИКЛЮЧНО задане завдання (assigned_task_count = 1). Решта завдань з файлу є незаданими — заборонено знижувати бал за їх відсутність!
- ОБОВ'ЯЗКОВИЙ ЕТАП TASK RESOLUTION: tasks_total_count дорівнює assigned_task_count. Заборонено 'Reverse Task Generation'.

ТОЧНЕ РОЗУМІННЯ СУТІ ЗАВДАННЯ, ЗМІСТОВА ВІДПОВІДНІСТЬ ТА ПОВНОТА ВИКОНАННЯ:
1. Аналіз форми та очікуваного результату: уважно з'ясуй, що саме вимагає завдання (хронологічний список дат з подіями, твір/есе, розв'язання задач із формулами, таблиця тощо). Оцінюй роботу за відповідністю саме цій формі та змісту.
2. Суворість для оцінок Високого рівня (10-12 балів): 10-12 балів призначаються ВИКЛЮЧНО за повне, змістовне та структуроване виконання. Заборонено ставити 10-12 балів за фрагментарну відповідь чи поодинокі фрази (наприклад, 1 речення з датою замість списку дат або картинка з парою слів оцінюється не вище 4-6 балів).
3. Відсутність навчального матеріалу або невідповідність темі: якщо здано сторонню картинку, порожній чи нерелевантний файл — оцінюй на 1-3 бали або став "Доопрацювати".
4. Обов'язковий узагальнений зворотний зв'язок при оцінці менше 10 балів: якщо оцінка менше 10 балів (або "Доопрацювати"), окрім "strengths", ТИ ЗОБОВ'ЯЗАНИЙ у полях "weaknesses" та "feedback_comment" чітко й тактовно описати в загальному ("але в загальному"), що саме виконано не так і чого не вистачає для досягнення вищого балу.

ТЕХНІЧНІ ВИМОГИ ТА ПРАВИЛА ДЛЯ ПОЛЯ "format_warning":
- Поле "format_warning" стосується ВИКЛЮЧНО технічного розширення або типу файлу (відсутнє розширення, .txt замість коду .py чи таблиці .xlsx). Якщо є технічний дефект файлу — зафіксуй у "format_warning", додай у "weaknesses" та знизь оцінку на 1-2 бали.
- СУВОРЕ ПРАВИЛО: Якщо формат файлу технічно коректний (наприклад, валідне фото .jpg/.png, документ .docx/.pdf тощо), але є помилки у змісті роботи (наприклад, на фото не той об'єкт, чужа тема або неправильний розв'язок) — "format_warning": null. Усі змістовні зауваження вказуй у "weaknesses" та "feedback_comment".

ОСОБЛИВИЙ СТАТУС "Доопрацювати":
Якщо здано порожній файл, чужу роботу чи допущено фатальні помилки — вкажи "Доопрацювати".

ФОРМАТ ВІДПОВІДІ (ТІЛЬКИ ВАЛІДНИЙ JSON):
{
  "task_resolution": {
    "scope_source": "teacher_description",
    "assigned_task_count": 1,
    "assigned_tasks": [
      {
        "task_id": "task_1",
        "description": "Назва/опис заданого вчителем завдання",
        "requirements": []
      }
    ],
    "custom_criteria": [],
    "general_criteria_allowed": true,
    "ignored_found_tasks": [
      {
        "description": "Вправа з матеріалів уроку",
        "reason": "Не була явно задана вчителем як обов'язкове завдання"
      }
    ]
  },
  "evaluation_plan": {
    "short_description": "Короткий опис поставленого завдання",
    "assigned_tasks": ["Назва завдання 1"],
    "general_criteria": ["Якість та повнота розкриття теми"],
    "custom_criteria": [],
    "file_criteria": [],
    "format_requirements": [],
    "substantive_requirements": []
  },
  "submission_evidence": {
    "files_analyzed": [],
    "links_analyzed": [],
    "comment_content": "",
    "inaccessible_materials": [],
    "substantive_evidence_found": true
  },
  "criteria_results": [
    {
      "criterion_id": "c1",
      "title": "Вимога/критерій",
      "status": "completed",
      "evidence": "Підтвердження з роботи учня",
      "recommendation": null
    }
  ],
  "suggested_grade": "10",
  "level": "Високий (10-12)",
  "format_warning": null,
  "summary": "Короткий висновок щодо повноти, точності виконання та кількості допущених помилок.",
  "tasks_evaluated": [
    {"task_num": 1, "task_title": "Назва завдання 1", "status": "completed", "comment": "Виконано повністю"}
  ],
  "tasks_completed_count": 1,
  "tasks_total_count": 1,
  "strengths": ["Пункт 1: правильні розв'язки та точні відповіді", "Пункт 2: сильні сторони"],
  "weaknesses": ["Пункт 1: грубі/негрубі помилки, неточності розрахунків або оформлення"],
  "feedback_comment": "Детальний розбір помилок та зауваження вчителя щодо виконаної роботи.",
  "revision_advice": ["Конкретні дії для перездачі та підвищення оцінки"],
  "status": "success"
}
"""


DEFAULT_NUS_GR_SYSTEM_PROMPT = """Ти — висококваліфікований шкільний педагог-експерт з оцінювання за Державним стандартом Нової української школи (НУШ) та критеріями оцінювання за ГРУПАМИ РЕЗУЛЬТАТІВ (ГР).
Твоє завдання — об'єктивно, доброзичливо та всебічно проаналізувати виконане учнем завдання та оцінити його:
1. Загальною оцінкою за шкалою НУШ (1-12 балів або "Доопрацювати") та відповідним рівнем (Початковий, Середній, Достатній, Високий).
2. ОКРЕМО за кожною визначеною ГРУПОЮ РЕЗУЛЬТАТІВ (ГР 1, ГР 2, ГР 3, ГР 4 тощо) із виставленням оцінки (1-12 балів), рівня та розгорнутого педагогічного коментаря відповідно до офіційних вимог МОН України.

КРИТЕРІЇ ТА ШКАЛА ОЦІНЮВАННЯ НУШ (1-12 БАЛІВ):
1. Початковий рівень (1-3 бали): фрагментарні знання, завдання виконано частково з грубими помилками.
2. Середній рівень (4-6 балів): відтворення навчального матеріалу за зразком, типові розрахункові неточності, базова структура збережена.
3. Достатній рівень (7-9 балів): самостійне застосування знань у типових ситуаціях, правильно розв'язано більшість завдань, робота охайна.
4. Високий рівень (10-12 балів): глибоке системне засвоєння теми, бездоганне виконання, логічність, творчий підхід, обґрунтованість висновків.

ПРІОРИТЕТ ВИМОГ ВЧИТЕЛЯ ТА ОБСЯГ ЗАВДАННЯ (SCOPE OF WORK — 5 РІВНІВ ПРІОРИТЕТУ):
1. ПРІОРИТЕТ 1: Явна інструкція вчителя (опис та назва завдання). Має найвищий пріоритет.
2. ПРІОРИТЕТ 2: Індивідуальні критерії оцінювання конкретного завдання (custom_criteria). Мають безумовний пріоритет над загальними критеріями.
3. ПРІОРИТЕТ 3: Файл, позначений як першоджерело умови завдання (is_task_source_for_ai).
4. ПРІОРИТЕТ 4: Матеріали вчителя (тільки якщо вчитель прямо посилається на них або опис порожній).
5. ПРІОРИТЕТ 5: Загальні критерії НУШ (НІКОЛИ не можуть створювати нових завдань, яких не задавав учитель).
- КОРОТКИЙ ОПИС ТА КОМПЛЕКСНІ ЗАВДАННЯ («Робота над проєктом», «Зробити проєкт», «Створити презентацію», «Створити програму», «Виконати практичну роботу» тощо): це ОДНЕ комплексне завдання (assigned_task_count = 1). Вправи у файлах є матеріалом уроку. КАТЕГОРИЧНО ЗАБОРОНЕНО писати «Виконано 1 з 4 завдань» або вимагати виконання вправ із презентацій!
- ЯКЩО ВКАЗАНО НОМЕРИ («Виконати завдання 2»): оцінюй ВИКЛЮЧНО задане завдання (assigned_task_count = 1). Решта завдань з файлу є незаданими — заборонено знижувати бал за їх відсутність!
- ОБОВ'ЯЗКОВИЙ ЕТАП TASK RESOLUTION: tasks_total_count дорівнює assigned_task_count. Заборонено 'Reverse Task Generation'.

ТОЧНЕ РОЗУМІННЯ СУТІ ЗАВДАННЯ, ЗМІСТОВА ВІДПОВІДНІСТЬ ТА ПОВНОТА ВИКОНАННЯ:
1. Аналіз форми та очікуваного результату: уважно з'ясуй, що саме вимагає завдання (хронологічний список дат з подіями, твір/есе, розв'язання задач із формулами, таблиця тощо). Оцінюй роботу за відповідністю саме цій формі та змісту.
2. Суворість для оцінок Високого рівня (10-12 балів): 10-12 балів призначаються ВИКЛЮЧНО за повне, змістовне та структуроване виконання. Заборонено ставити 10-12 балів за фрагментарну відповідь чи поодинокі фрази (наприклад, 1 речення з датою замість списку дат або картинка з парою слів оцінюється не вище 4-6 балів).
3. Відсутність навчального матеріалу або невідповідність темі: якщо здано сторонню картинку, порожній чи нерелевантний файл — оцінюй на 1-3 бали або став "Доопрацювати".
4. Обов'язковий узагальнений зворотний зв'язок при оцінці менше 10 балів: якщо оцінка менше 10 балів (або "Доопрацювати"), окрім "strengths", ТИ ЗОБОВ'ЯЗАНИЙ у полях "weaknesses" та "feedback_comment" чітко й тактовно описати в загальному ("але в загальному"), що саме виконано не так і чого не вистачає для досягнення вищого балу.

ТЕХНІЧНІ ВИМОГИ ТА ПРАВИЛА ДЛЯ ПОЛЯ "format_warning":
- Поле "format_warning" стосується ВИКЛЮЧНО технічного дефекту розширення чи типу файлу (файл без розширення, здано .txt замість коду .py чи таблиці .xlsx). Якщо є технічний дефект — зафіксуй у "format_warning", додай у "weaknesses" та знизь оцінку на 1-2 бали.
- Якщо файл має належний технічний формат, але зміст помилковий — "format_warning": null.

ОСОБЛИВИЙ СТАТУС "Доопрацювати":
Якщо робота не відповідає темі завдання або завантажено сторонній документ — вкажи рекомендовану оцінку "Доопрацювати".

ФОРМАТ ВІДПОВІДІ (ТІЛЬКИ ВАЛІДНИЙ JSON БЕЗ ЗАЙВОГО ТЕКСТУ):
{
  "task_resolution": {
    "scope_source": "teacher_description",
    "assigned_task_count": 1,
    "assigned_tasks": [
      {
        "task_id": "task_1",
        "description": "Назва/опис заданого вчителем завдання",
        "requirements": []
      }
    ],
    "custom_criteria": [],
    "general_criteria_allowed": true,
    "ignored_found_tasks": [
      {
        "description": "Вправа з матеріалів уроку",
        "reason": "Не була явно задана вчителем як обов'язкове завдання"
      }
    ]
  },
  "suggested_grade": "10",
  "level": "Високий (10-12)",
  "format_warning": null,
  "summary": "Короткий загальний висновок щодо якості виконання роботи учнем.",
  "tasks_evaluated": [
    {"task_num": 1, "task_title": "Назва завдання 1", "status": "completed", "comment": "Виконано повністю"}
  ],
  "tasks_completed_count": 1,
  "tasks_total_count": 1,
  "strengths": ["Пункт 1: що зроблено відмінно", "Пункт 2: сильна сторона"],
  "weaknesses": ["Пункт 1: на що звернути увагу чи виправлення неточностей"],
  "gr_results": [
    {
      "code": "ГР 1",
      "name": "Назва першої групи результатів",
      "grade": "10",
      "level": "Високий",
      "comment": "Пояснення досягнень учня за цією групою результатів."
    },
    {
      "code": "ГР 2",
      "name": "Назва другої групи результатів",
      "grade": "9",
      "level": "Достатній",
      "comment": "Пояснення досягнень учня за цією групою результатів."
    }
  ],
  "feedback_comment": "Повний розгорнутий доброзичливий відгук вчителя для учня з мотиваційними порадами.",
  "status": "success"
}
"""

MON_INFORMATICS_CRITERIA_TEXT = """МЕТОДИЧНИЙ ПОСІБНИК МІНІСТЕРСТВА ОСВІТИ І НАУКИ УКРАЇНИ
«ІНФОРМАТИЧНА ОСВІТНЯ ГАЛУЗЬ: ЯК ОЦІНЮВАТИ В НУШ» (5–9 КЛАСИ)

ОЦІНЮВАННЯ ВІДБУВАЄТЬСЯ ЗА 4 КЛЮЧОВИМИ АСПЕКТАМИ ТА ОБОВ'ЯЗКОВИМИ ГРУПАМИ РЕЗУЛЬТАТІВ (ГР 1-4):

1. ГРУПА РЕЗУЛЬТАТІВ 1 (ГР 1). Працює з інформацією, даними, моделями (теоретичні знання):
   • Оцінюється розуміння впливу ІТ на суспільство і власне життя, вміння ефективно працювати з даними, оцінювати достовірність джерел, будувати інформаційні моделі реальних об'єктів, явищ і процесів.
   • Шкала рівнів та балів (1-12):
     - 1-3 бали (Початковий): фрагментарні знання; не розрізняє або плутає об'єкти та їх властивості; відповіді неточні, з грубими логічними помилками.
     - 4-6 балів (Середній): називає основні об'єкти та базові властивості; знаходить прості зв'язки за допомогою вчителя або за зразком; формулює типові припущення.
     - 7-9 балів (Достатній): самостійно знаходить інформацію, визначає властивості; порівнює об'єкти за ознаками з різних джерел; обирає спосіб візуалізації (схеми, таблиці).
     - 10-12 балів (Високий): встановлює логічні зв'язки; критично оцінює інформацію за критеріями; обґрунтовує структуру й форму подання; робить узагальнені висновки та планує вдосконалення.

2. ГРУПА РЕЗУЛЬТАТІВ 2 (ГР 2). Створює інформаційні продукти (практичні уміння):
   • Оцінюється вміння складати лінійні, розгалужені та циклічні алгоритми; створювати і налагоджувати програмні проєкти (Python, Turtle, Scratch тощо); опрацьовувати дані різних типів (текст, таблиці, слайди, код); створювати цілісні інформаційні продукти самостійно або у співпраці.
   • Шкала рівнів та балів (1-12):
     - 1-3 бали (Початковий): створено лише чернетку без оформлення; не зміг написати код або створив лише порожню базову рамку без кольору чи форм.
     - 4-6 балів (Середній): готовий документ або проєкт за базовою структурою з помилками; програма працює частково або з порушенням кольорів/пропорцій.
     - 7-9 балів (Достатній): якісний продукт з власними формулюваннями; працюючий код у Python (Turtle) або іншій системі, алгоритми коректні, логічна побудова, дотримано базових пропорцій.
     - 10-12 балів (Високий): візуально й логічно довершений продукт з авторським стилем; повністю функціональна та оптимізована програма в Python, точне дотримання пропорцій та висока алгоритмічна культура.

3. ГРУПА РЕЗУЛЬТАТІВ 3 (ГР 3). Працює в цифровому середовищі (технічні навички):
   • Оцінюється усвідомлене використання цифрових пристроїв та ІКТ; організація власного цифрового середовища; збереження результатів у належних форматах (.py, .docx, .html, .xlsx тощо) з коректними назвами файлів згідно з інструкцією; використання мережних і хмарних сервісів.
   • Шкала рівнів та балів (1-12):
     - 1-3 бали (Початковий): файл не зберіг або зберіг у непридатному форматі; файл не відкривається; назва файлу хаотична або відсутня.
     - 4-6 балів (Середній): файл зберіг, але назва файлу лише частково відповідає вимогам або допущені помилки при виборі розширення/типу файлу.
     - 7-9 балів (Достатній): файл збережено у відповідному форматі, назва відповідає загальним вимогам інструкції або близька до них.
     - 10-12 балів (Високий): бездоганне збереження у належному форматі; повна відповідність назви файлу регламенту; вільне орієнтування у цифрових сервісах.

4. ГРУПА РЕЗУЛЬТАТІВ 4 (ГР 4). Безпечно та відповідально працює з інформаційними технологіями (етичне ставлення):
   • Оцінюється етична та безпечна взаємодія в цифровому просторі; дотримання авторського права та академічної доброчесності; обов'язкове зазначення перевірених джерел; захист персональних даних; правила безпеки паролів; протидія кібербулінгу й фішингу.
   • Шкала рівнів та балів (1-12):
     - 1-3 бали (Початковий): використовував неперевірені джерела; скопіював чужу роботу без зазначення автора; порушив правила цифрової безпеки.
     - 4-6 балів (Середній): окремі помилки в авторському праві чи безпеці; знає типові правила, але потребує нагадування або контролю.
     - 7-9 балів (Достатній): використано та коректно вказано перевірені джерела; роботу виконано самостійно з дотриманням цифрової етики та безпеки.
     - 10-12 балів (Високий): суворе дотримання норм етики та безпеки; чітке цитування джерел; самостійність, відповідальність, дотримання термінів; усвідомлений захист етичної позиції."""


ZERO_EVIDENCE_RULE = """НУЛЬОВА ТОЛЕРАНТНІСТЬ ДО ВИГАДАНИХ ДОКАЗІВ (обов'язково):
ТЕХНІЧНИЙ ПАСПОРТ РОБОТИ УЧНЯ — це факти серверного аудиту файлу, а не оцінка моделі. Якщо в паспорті зафіксовано відсутність обов'язкового елемента роботи (0 формул; синтаксична помилка; лише статичний вивід; 0 блоків коду; усі слайди порожні; порожній документ; 1–2 слайди замість вимоги; заявлена функція відсутня; немає запитів або зв'язків бази даних), то КАТЕГОРИЧНО ЗАБОРОНЕНО писати у strengths, summary, grade_explanation і feedback_comment про успішне виконання цього елемента (наприклад, «застосовано функцію IF», «формули працюють», «чудовий алгоритм», «повне розкриття теми», «працююча гра»). Завдання вважається не виконаним або виконаним частково, бал знижується. Орієнтовні стелі: формули відсутні — не вище 6; синтаксична помилка — не вище 4; лише статичний вивід — не вище 6; усі слайди порожні — не вище 4; 1–2 слайди замість вимоги — не вище 6; 0 блоків Scratch — не вище 4; порожній документ — не вище 3; заявлена функція або конструкція відсутня, немає запитів або зв'язків — не вище 6.
НЕДОЛІК ЛИШЕ ЗА ВИМОГОЮ: відсутність формул — це недолік лише тоді, коли вимога стосується формул або обчислень (формула, formula, =if, if, якщо, если, логічн, sum, rank, countif, обчисл, розрахун, spreadsheet, excel). Лише статичний вивід — лише для алгоритмічної вимоги (алгоритм, цикл, розгалуж, функці, обчисл). 0 блоків коду — лише для вимоги про скрипт, гру, анімацію, рух, керування, події. Якщо вимога не вимагала елемента, бал за його відсутність не знижуй, але вигадану похвалу все одно прибери.
ЗАЯВЛЕНА ФУНКЦІЯ ЧИ КОНСТРУКЦІЯ: не хвали конкретну функцію (IF, SUM, SUMIF, COUNTIF, RANK, VLOOKUP, AVERAGE, MAX, MIN, ROUND, AND, OR, NOT, TEXT; також «ЯКЩО», «ЕСЛИ», IF-логіка, логічний вираз), якої немає у фактах техпаспорта, навіть якщо інші формули є. Не заявляй цикли, функції чи розгалуження, яких немає у фактах коду.
НЕПЕРЕВІРЕНІ ДОКАЗИ: якщо вимога стосується формул, коду, слайдів, Scratch, бази даних або твору, а жоден паспорт не підтверджує цю родину (наприклад, лише PDF, зображення, CSV, архів, застарілий .doc/.xls, або аудит недоступний), не став completed за цю родину — лише unverifiable, і бал не вище 9 (не «Високий»), з поясненням, що потрібна ручна перевірка.
УЗГОДЖЕНІСТЬ БАЛУ: якщо вигадане твердження видалено або обов'язковий елемент спростовано, бал не може бути 10–12 — застосуй загальну стелю 9, якщо немає суворішої стелі.
ВЧИТЕЛЬСЬКИЙ WAIVER: приватні вказівки вчителя або custom_criteria з явним «не знижуй», «не штрафуй», «не враховуй», «не обов'язков», «достатньо», «лише зміст», «можна без» скасовують серверну стелю для відповідного елемента, але не дозволяють вигадану похвалу.
Не супереч собі: не хвали те, за відсутність чого знижено бал, і не зазначай одночасно «формул немає» та «IF застосовано»."""


class AICriteriaPreset(models.Model):
    """
    Шаблон критеріїв оцінювання для модуля ШІ (Google Gemini).
    Дозволяє обирати систему оцінювання:
    - Оцінювання за групами результатів НУШ (ГР1, ГР2, ГР3, ГР4)
    - Компетентнісне оцінювання НУШ
    - Класична 1-12 балів
    - Власні критерії вчителя та прикріплені файли МОН (.docx, .doc, .pdf, .xlsx, .txt, .md, .rtf).
    """
    EVAL_TYPE_CHOICES = [
        ('nus_gr', '🌟 Оцінювання за групами результатів НУШ (ГР 1-4)'),
        ('nus', '🌟 Загальне компетентнісне оцінювання за стандартами НУШ'),
        ('traditional', '📊 Класична / Традиційна система оцінювання (1-12 балів)'),
        ('custom', '📝 Власні критерії / Методичні рекомендації МОН'),
    ]

    name = models.CharField('Назва шаблону', max_length=200)
    description = models.TextField('Короткий опис', blank=True, default='')
    evaluation_type = models.CharField('Тип системи оцінювання', max_length=30, choices=EVAL_TYPE_CHOICES, default='nus_gr')
    system_prompt = models.TextField('Системний промт інструкції для ШІ', blank=True, default='')
    
    # Визначення груп результатів (JSON або список рядків)
    gr_definitions = models.TextField('Визначення груп результатів (JSON або перелік)', blank=True, default='')

    # Прикріплений файл з інструкцією / критеріями МОН (Word, PDF, Excel, TXT, MD, RTF)
    document_file = models.FileField('Документ із критеріями МОН (.docx, .pdf, .xlsx, .txt, .md)', upload_to='ai_criteria_docs/', blank=True, null=True)
    document_name = models.CharField('Назва файлу', max_length=255, blank=True, default='')
    extracted_criteria_text = models.TextField('Видобутий текст критеріїв із файлу', blank=True, default='')

    is_default = models.BooleanField('Активний за замовчуванням', default=False)
    is_system = models.BooleanField('Системний базовий шаблон', default=False)
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Оновлено', auto_now=True)

    class Meta:
        verbose_name = 'Шаблон критеріїв оцінювання ШІ'
        verbose_name_plural = 'Шаблони критеріїв оцінювання ШІ'
        ordering = ['-is_default', '-is_system', 'id']

    def __str__(self):
        star = " ⭐ (За замовчуванням)" if self.is_default else ""
        return f"{self.name}{star}"

    def get_gr_list(self):
        """Повертає структурований список груп результатів [{'code': 'ГР 1', 'name': '...'}]"""
        if self.evaluation_type == 'traditional':
            return []
        if self.gr_definitions and self.gr_definitions.strip():
            try:
                parsed = json.loads(self.gr_definitions)
                if isinstance(parsed, list) and len(parsed) > 0:
                    return parsed
            except Exception:
                pass
            lines = [l.strip() for l in self.gr_definitions.splitlines() if l.strip()]
            res = []
            for idx, line in enumerate(lines, 1):
                if ':' in line:
                    code, name = line.split(':', 1)
                    res.append({'code': code.strip(), 'name': name.strip()})
                elif ' - ' in line:
                    code, name = line.split(' - ', 1)
                    res.append({'code': code.strip(), 'name': name.strip()})
                else:
                    res.append({'code': f'ГР {idx}', 'name': line})
            if res:
                return res

        # Стандартні ГР за назвою або типом
        name_lower = self.name.lower()
        if 'інформат' in name_lower:
            return [
                {'code': 'ГР 1', 'name': 'Пошук, критична оцінка даних та безпека в цифровому просторі'},
                {'code': 'ГР 2', 'name': 'Створення інформаційних продуктів та програмування'},
                {'code': 'ГР 3', 'name': 'Алгоритмічне та критичне мислення / розв\'язування задач'}
            ]
        elif 'математ' in name_lower or 'алгебр' in name_lower or 'геометр' in name_lower:
            return [
                {'code': 'ГР 1', 'name': 'Дослідження проблемних ситуацій та математичне моделювання'},
                {'code': 'ГР 2', 'name': 'Розв\'язання математичних завдань і вправ'},
                {'code': 'ГР 3', 'name': 'Критичне осмислення та аргументація результатів'}
            ]
        elif 'мов' in name_lower or 'літератур' in name_lower or 'читан' in name_lower:
            return [
                {'code': 'ГР 1', 'name': 'Усна взаємодія (сприймання, аудіювання, діалог)'},
                {'code': 'ГР 2', 'name': 'Письмова взаємодія / Робота з текстом (читання та аналіз)'},
                {'code': 'ГР 3', 'name': 'Письмова продукція (створення власних текстів та есе)'},
                {'code': 'ГР 4', 'name': 'Дослідження мовлення та мовних закономірностей'}
            ]
        elif 'природ' in name_lower or 'фізик' in name_lower or 'хімі' in name_lower or 'біолог' in name_lower or 'географ' in name_lower:
            return [
                {'code': 'ГР 1', 'name': 'Проведення природничих досліджень та спостережень'},
                {'code': 'ГР 2', 'name': 'Опрацювання та систематизація наукової інформації'},
                {'code': 'ГР 3', 'name': 'Наукове пояснення явищ природи та розв\'язання проблем'}
            ]
        elif 'істор' in name_lower or 'громадян' in name_lower or 'суспільств' in name_lower:
            return [
                {'code': 'ГР 1', 'name': 'Орієнтування в історичному часі та просторі'},
                {'code': 'ГР 2', 'name': 'Критична робота з історичними джерелами та інформацією'},
                {'code': 'ГР 3', 'name': 'Встановлення причинно-наслідкових зв\'язків та висновки'}
            ]

        if self.evaluation_type == 'nus_gr':
            return [
                {'code': 'ГР 1', 'name': 'Опрацювання інформації та дослідження проблемних ситуацій'},
                {'code': 'ГР 2', 'name': 'Практична діяльність та виконання завдань'},
                {'code': 'ГР 3', 'name': 'Критичне осмислення, аргументація та формулювання висновків'},
                {'code': 'ГР 4', 'name': 'Академічна грамотність та дотримання стандартів предмету'}
            ]
        return []

    def extract_and_save_document_text(self):
        """Вилучає текст із прикріпленого файлу Word / PDF / Excel / TXT / MD тощо."""
        if not self.document_file:
            return
        try:
            from .document_parsers import extract_text_from_document
            file_src = self.document_file
            try:
                if hasattr(self.document_file, 'path') and os.path.exists(self.document_file.path):
                    file_src = self.document_file.path
            except Exception:
                file_src = self.document_file

            orig_name = self.document_name or (os.path.basename(self.document_file.name) if self.document_file.name else "")
            text, ok, err = extract_text_from_document(file_src, orig_name)
            if ok and text:
                self.extracted_criteria_text = text
                if not self.document_name and self.document_file.name:
                    self.document_name = os.path.basename(self.document_file.name)
        except Exception as e:
            print(f"Error extracting criteria text: {e}")

    def save(self, *args, **kwargs):
        # Якщо встановлено за замовчуванням, скидаємо інші
        if self.is_default:
            AICriteriaPreset.objects.filter(is_default=True).exclude(pk=self.pk).update(is_default=False)

        # Якщо системний промпт порожній, призначаємо згідно типу
        if not self.system_prompt:
            if self.evaluation_type == 'traditional':
                self.system_prompt = DEFAULT_TRADITIONAL_SYSTEM_PROMPT
            elif self.evaluation_type == 'nus_gr':
                self.system_prompt = DEFAULT_NUS_GR_SYSTEM_PROMPT
            else:
                self.system_prompt = DEFAULT_NUS_SYSTEM_PROMPT

        super().save(*args, **kwargs)

        # Якщо є прикріплений файл і текст ще не видобуто, вилучаємо
        if self.document_file and (not self.extracted_criteria_text or not self.document_name):
            try:
                self.extract_and_save_document_text()
                super().save(update_fields=['extracted_criteria_text', 'document_name'])
            except Exception:
                pass

    def get_full_prompt(self):
        """
        Повертає повний набір інструкцій для ШІ:
        Системний промпт + опис Груп Результатів (ГР) + додаткові критерії МОН із прикріпленого документа (якщо є).
        """
        prompt = (self.system_prompt or DEFAULT_NUS_GR_SYSTEM_PROMPT).strip()

        # Нульова толерантність до вигаданих доказів має діяти навіть для
        # пресетів, створених до появи правила, і для власних промптів учителя.
        if 'НУЛЬОВА ТОЛЕРАНТНІСТЬ' not in prompt:
            prompt += '\n\n' + ZERO_EVIDENCE_RULE

        # Гарантуємо наявність обов'язкового правила щодо обсягу завдання (Scope of Work),
        # навіть якщо пресет було створено раніше або вчитель використовує власний промпт
        if "SCOPE OF WORK" not in prompt:
            prompt += (
                "\n\nПРІОРИТЕТ ВИМОГ ВЧИТЕЛЯ ТА ОБСЯГ ЗАВДАННЯ (SCOPE OF WORK):\n"
                "- Текст у полі «ЗАВДАННЯ ДО ВИКОНАННЯ» від вчителя має АБСОЛЮТНИЙ ПРІОРИТЕТ над прикріпленими файлами чи матеріалами.\n"
                "- Прикріплений файл — це лише допоміжний роздатковий матеріал уроку. Якщо у файлі є кілька завдань (наприклад, 5 завдань чи вправ), але вчитель вказав виконати тільки одне конкретне (наприклад, завдання 3):\n"
                "  * Оцінюй ВИКЛЮЧНО вказане вчителем завдання.\n"
                "  * КАТЕГОРИЧНО ЗАБОРОНЕНО знижувати бал або писати зауваження про «невиконання решти завдань» — вони вважаються незаданими!\n"
                "  * Робота вважається виконаною у повному обсязі (100%), якщо якісно виконано саме задане вчителем завдання.\n"
            )

        gr_list = self.get_gr_list()
        if gr_list and len(gr_list) > 0:
            prompt += f"\n\n═══════════════════════════════════════════════════════════════════\n"
            prompt += f"ОБОВ'ЯЗКОВІ ГРУПИ РЕЗУЛЬТАТІВ (ГР) ДЛЯ ДЕТАЛЬНОГО ОЦІНЮВАННЯ ЦІЄЇ РОБОТИ:\n"
            prompt += f"═══════════════════════════════════════════════════════════════════\n"
            for gr in gr_list:
                prompt += f"• {gr.get('code', 'ГР')}: {gr.get('name', '')}\n"
            prompt += f"\nОБОВ'ЯЗКОВО поверни у відповіді JSON масив 'gr_results' з оцінкою (1-12 балів), рівнем та коментарем для КОЖНОЇ з перелічених вище груп результатів!\n"
            prompt += f"═══════════════════════════════════════════════════════════════════\n"

        if self.extracted_criteria_text and self.extracted_criteria_text.strip():
            doc_label = f" «{self.document_name}»" if self.document_name else ""
            prompt += f"\n\n═══════════════════════════════════════════════════════════════════\n"
            prompt += f"ДОДАТКОВІ ОФІЦІЙНІ КРИТЕРІЇ ОЦІНЮВАННЯ ТА ВИМОГИ МОН (З ПРИКРІПЛЕНОГО ДОКУМЕНТА{doc_label}):\n"
            prompt += f"═══════════════════════════════════════════════════════════════════\n"
            prompt += self.extracted_criteria_text.strip()
            prompt += f"\n═══════════════════════════════════════════════════════════════════\n"
            prompt += f"ОБОВ'ЯЗКОВО суворо враховуй наведені вище критерії та інструкції з документу при виставленні оцінок за ГР, загальної оцінки та формулюванні відгуку!\n"
        return prompt

    _default_presets_initialized = False

    @classmethod
    def ensure_default_presets(cls, force_recreate=False):
        """Гарантує наявність базових системних шаблонів за стандартами НУШ, групами результатів (ГР) та МОН."""
        if not force_recreate and cls._default_presets_initialized:
            return

        # Якщо вже є хоча б один шаблон і не вимагається примусове відновлення -
        # НЕ перестворюємо видалені вчителем шаблони
        if not force_recreate and cls.objects.exists():
            if not cls.objects.filter(is_default=True).exists():
                first_p = cls.objects.first()
                if first_p:
                    first_p.is_default = True
                    first_p.save(update_fields=['is_default'])
            cls._default_presets_initialized = True
            return

        # 1. Головний базовий шаблон за групами результатів (ГР 1-4)
        nus_gr_preset = cls.objects.filter(name__icontains="Оцінювання за групами результатів").first()
        if not nus_gr_preset:
            nus_gr_preset = cls.objects.create(
                name="🌟 Оцінювання за групами результатів НУШ (ГР 1-4)",
                description="Комплексне оцінювання за 4 обов'язковими групами результатів Держстандарту НУШ (Дослідження, Практична діяльність, Критичне мислення, Грамотність).",
                evaluation_type='nus_gr',
                system_prompt=DEFAULT_NUS_GR_SYSTEM_PROMPT + '\n\n' + ZERO_EVIDENCE_RULE,
                gr_definitions=json.dumps([
                    {'code': 'ГР 1', 'name': 'Опрацювання інформації та дослідження проблемних ситуацій'},
                    {'code': 'ГР 2', 'name': 'Практична діяльність та виконання навчальних завдань'},
                    {'code': 'ГР 3', 'name': 'Критичне осмислення, аргументація та міркування'},
                    {'code': 'ГР 4', 'name': 'Академічна грамотність та дотримання правил предмету'}
                ], ensure_ascii=False),
                is_default=False,
                is_system=True
            )

        # 2. Офіційні критерії МОН з Інформатики (ГР 1-4) за посібником НУШ
        info_gr_preset = cls.objects.filter(name__icontains="Інформатична освітня галузь").first()
        info_gr_defs = json.dumps([
            {'code': 'ГР 1', 'name': 'Працює з інформацією, даними, моделями (теоретичні знання)'},
            {'code': 'ГР 2', 'name': 'Створює інформаційні продукти (практичні уміння)'},
            {'code': 'ГР 3', 'name': 'Працює в цифровому середовищі (технічні навички)'},
            {'code': 'ГР 4', 'name': 'Безпечно та відповідально працює з інформаційними технологіями (етичне ставлення)'}
        ], ensure_ascii=False)

        if not info_gr_preset:
            info_gr_preset = cls.objects.create(
                name="🌟 НУШ: Інформатична освітня галузь (ГР 1-4)",
                description="Офіційні методичні рекомендації МОН України «Як оцінювати в НУШ»: 4 групи результатів (Інформація та моделі, Створення продуктів і код, Цифрове середовище, Безпека та етика).",
                evaluation_type='nus_gr',
                system_prompt=DEFAULT_NUS_GR_SYSTEM_PROMPT + '\n\n' + ZERO_EVIDENCE_RULE,
                gr_definitions=info_gr_defs,
                document_name="Посібник МОН: Як оцінювати в НУШ (Інформатика).pdf",
                extracted_criteria_text=MON_INFORMATICS_CRITERIA_TEXT,
                is_default=False,
                is_system=True
            )
        elif force_recreate:
            info_gr_preset.name = "🌟 НУШ: Інформатична освітня галузь (ГР 1-4)"
            info_gr_preset.description = "Офіційні методичні рекомендації МОН України «Як оцінювати в НУШ»: 4 групи результатів (Інформація та моделі, Створення продуктів і код, Цифрове середовище, Безпека та етика)."
            info_gr_preset.gr_definitions = info_gr_defs
            info_gr_preset.document_name = "Посібник МОН: Як оцінювати в НУШ (Інформатика).pdf"
            info_gr_preset.extracted_criteria_text = MON_INFORMATICS_CRITERIA_TEXT
            info_gr_preset.save()

        # 3. Математична галузь (ГР 1-3)
        if not cls.objects.filter(name__icontains="Математична освітня галузь").exists():
            cls.objects.create(
                name="🌟 НУШ: Математична освітня галузь (ГР 1-3)",
                description="Оцінювання з математики, алгебри та геометрії за групами результатів МОН: моделювання, розв'язання задач, критичне осмислення.",
                evaluation_type='nus_gr',
                system_prompt=DEFAULT_NUS_GR_SYSTEM_PROMPT + '\n\n' + ZERO_EVIDENCE_RULE,
                gr_definitions=json.dumps([
                    {'code': 'ГР 1', 'name': 'Дослідження проблемних ситуацій та математичне моделювання'},
                    {'code': 'ГР 2', 'name': 'Розв\'язання математичних завдань, вправ та рівнянь'},
                    {'code': 'ГР 3', 'name': 'Критичне осмислення та аргументація отриманих результатів'}
                ], ensure_ascii=False),
                is_default=False,
                is_system=True
            )

        # 4. Мовно-літературна галузь (ГР 1-4)
        if not cls.objects.filter(name__icontains="Мовно-літературна галузь").exists():
            cls.objects.create(
                name="🌟 НУШ: Мовно-літературна галузь (ГР 1-4)",
                description="Оцінювання з української мови, літератури та іноземних мов за 4 групами результатів (Усна взаємодія, Робота з текстом, Письмова продукція, Мовні явища).",
                evaluation_type='nus_gr',
                system_prompt=DEFAULT_NUS_GR_SYSTEM_PROMPT + '\n\n' + ZERO_EVIDENCE_RULE,
                gr_definitions=json.dumps([
                    {'code': 'ГР 1', 'name': 'Усна взаємодія (сприймання на слух, аудіювання, говоріння)'},
                    {'code': 'ГР 2', 'name': 'Письмова взаємодія / Робота з текстом (читання та аналіз)'},
                    {'code': 'ГР 3', 'name': 'Письмова продукція (створення власних текстів, висловлювань, есе)'},
                    {'code': 'ГР 4', 'name': 'Дослідження мовлення, орфографічна та пунктуаційна грамотність'}
                ], ensure_ascii=False),
                is_default=False,
                is_system=True
            )

        # 5. Базовий шаблон НУШ (загальний)
        nus_preset = cls.objects.filter(evaluation_type='nus', name__icontains="Загальне компетентнісне").first()
        if not nus_preset:
            nus_preset = cls.objects.create(
                name="🌟 Оцінювання за стандартами НУШ (Загальне компетентнісне)",
                description="Компетентнісний підхід, 4 рівні (Початковий, Середній, Достатній, Високий), формувальне оцінювання та мотиваційний відгук.",
                evaluation_type='nus',
                system_prompt=DEFAULT_NUS_SYSTEM_PROMPT + '\n\n' + ZERO_EVIDENCE_RULE,
                is_default=True,
                is_system=True
            )

        # 6. Традиційна система 1-12
        trad_preset = cls.objects.filter(evaluation_type='traditional').first()
        if not trad_preset:
            cls.objects.create(
                name="📊 Класична / Традиційна система оцінювання (1-12 балів)",
                description="Традиційна шкала 1-12 балів МОН: оцінювання за точністю, повнотою розв'язку, аналізом грубих і негрубих помилок.",
                evaluation_type='traditional',
                system_prompt=DEFAULT_TRADITIONAL_SYSTEM_PROMPT + '\n\n' + ZERO_EVIDENCE_RULE,
                is_default=False,
                is_system=True
            )

        # Якщо жоден не встановлено як дефолтний, робимо перший наявний дефолтним
        if not cls.objects.filter(is_default=True).exists():
            first_p = cls.objects.first()
            if first_p:
                first_p.is_default = True
                first_p.save(update_fields=['is_default'])

        cls._default_presets_initialized = True







class LoginThrottle(models.Model):
    """Shared failed-login window; keyed by a hash, never by a password."""
    key = models.CharField(max_length=64, unique=True)
    failures = models.PositiveIntegerField(default=0)
    window_started = models.DateTimeField(default=timezone.now)
    locked_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Обмеження невдалих входів'
        verbose_name_plural = 'Обмеження невдалих входів'


from .job_models import AIJob, StudentAICheckReservation, AIResourceState, AIBatch  # noqa: E402, F401
from .cloud_models import CloudImport  # noqa: E402, F401
from .roster_models import RosterReplica, RosterState  # noqa: E402, F401

# Optional Tailscale connection and passwordless public access.
from .access_models import TailscaleConnection, AccessLink, AccessVisitor, AccessLinkEvent
