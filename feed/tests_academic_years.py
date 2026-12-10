"""Тести для навчальних років, семестрів, розкладу по семестрах та автокопіювання."""
import datetime
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .academic_periods import (
    ensure_teacher_semester_rollover,
    get_current_or_target_semester,
    get_teacher_pending_schedule_review,
)
from .middleware import set_has_admin
from .models import (
    AcademicYear,
    Assignment,
    BellSchedule,
    ClassGroup,
    School,
    Semester,
    Subject,
    Teacher,
    TeacherLessonSchedule,
    TeacherSemesterScheduleState,
)
from .utils import get_teacher_live_lesson_status, get_teacher_upcoming_notifications


class AcademicYearAndSemesterScheduleTests(TestCase):
    def setUp(self):
        User.objects.create_superuser('admin_setup', password='password123')
        set_has_admin(True)
        self.user = User.objects.create_superuser('schedule_teacher', password='password123')
        self.teacher = Teacher.objects.create(user=self.user, full_name='Іван Коваленко')
        self.plain_user = User.objects.create_user('plain_teacher', password='password123')
        self.plain_teacher = Teacher.objects.create(user=self.plain_user, full_name='Звичайний Вчитель')
        self.school = School.objects.create(name='Ліцей №1', admin=self.user)
        self.subject = Subject.objects.create(name='Інформатика')
        self.subject2 = Subject.objects.create(name='Математика')
        self.class_9a = ClassGroup.objects.create(name='9-А', grade=9, letter='А')
        self.class_9b = ClassGroup.objects.create(name='9-Б', grade=9, letter='Б')
        self.teacher.subjects.add(self.subject, self.subject2)
        self.teacher.classes.add(self.class_9a, self.class_9b)
        self.plain_teacher.classes.add(self.class_9a)
        self.slot1 = BellSchedule.objects.create(
            lesson_number=1,
            start_time=datetime.time(8, 30),
            end_time=datetime.time(9, 15),
            order=1,
        )
        self.slot2 = BellSchedule.objects.create(
            lesson_number=2,
            start_time=datetime.time(9, 25),
            end_time=datetime.time(10, 10),
            order=2,
        )
        self.client.force_login(self.user)

    def test_create_and_edit_academic_year_and_semesters(self):
        resp = self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_academic_year',
                'name': '2026–2027',
                'start_date': '2026-09-01',
                'end_date': '2027-05-31',
                'is_active': '1',
            },
        )
        self.assertEqual(resp.status_code, 302)
        year = AcademicYear.objects.get()
        self.assertEqual(year.name, '2026–2027')
        self.assertEqual(year.start_date, datetime.date(2026, 9, 1))

        # Редагування періоду навчального року
        resp = self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'update_academic_year',
                'academic_year_id': str(year.id),
                'name': '2026–2027 (оновлений)',
                'start_date': '2026-09-01',
                'end_date': '2027-06-05',
                'is_active': '1',
            },
        )
        self.assertEqual(resp.status_code, 302)
        year.refresh_from_db()
        self.assertEqual(year.name, '2026–2027 (оновлений)')
        self.assertEqual(year.end_date, datetime.date(2027, 6, 5))

        # Створення І та ІІ семестрів
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_semester',
                'academic_year_id': str(year.id),
                'name': 'I семестр',
                'number': '1',
                'start_date': '2026-09-01',
                'end_date': '2026-12-25',
            },
        )
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_semester',
                'academic_year_id': str(year.id),
                'name': 'II семестр',
                'number': '2',
                'start_date': '2027-01-11',
                'end_date': '2027-06-05',
            },
        )
        self.assertEqual(year.semesters.count(), 2)
        sem1 = year.semesters.get(number=1)

        # Редагування семестру
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'update_semester',
                'semester_id': str(sem1.id),
                'academic_year_id': str(year.id),
                'name': 'I семестр (зимовий)',
                'number': '1',
                'start_date': '2026-09-01',
                'end_date': '2026-12-24',
            },
        )
        sem1.refresh_from_db()
        self.assertEqual(sem1.name, 'I семестр (зимовий)')
        self.assertEqual(sem1.end_date, datetime.date(2026, 12, 24))

        # Валідація перетину семестрів (не має створити 3-й семестр, що перетинається)
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_semester',
                'academic_year_id': str(year.id),
                'name': 'Помилковий семестр',
                'number': '3',
                'start_date': '2026-12-20',
                'end_date': '2027-01-20',
            },
        )
        self.assertEqual(year.semesters.count(), 2)

    def test_auto_create_semesters_binds_legacy_schedule_without_loss(self):
        legacy = TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            day_of_week=1,
            bell_slot=self.slot1,
            class_group=self.class_9a,
            subject=self.subject,
        )
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_academic_year',
                'name': '2026–2027',
                'start_date': '2026-09-01',
                'end_date': '2027-05-31',
                'is_active': '1',
                'auto_create_semesters': '1',
            },
        )
        year = AcademicYear.objects.get()
        sems = list(year.semesters.order_by('number'))
        self.assertEqual(len(sems), 2)
        legacy.refresh_from_db()
        self.assertEqual(legacy.semester_id, sems[0].id)

    def test_per_semester_schedule_isolation(self):
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        sem1 = Semester.objects.create(
            academic_year=year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        sem2 = Semester.objects.create(
            academic_year=year,
            name='II семестр',
            number=2,
            start_date=datetime.date(2027, 1, 11),
            end_date=datetime.date(2027, 5, 31),
        )

        # Зберігаємо розклад для 1 семестру
        self.client.post(
            reverse('teacher_students') + f'?tab=schedule&semester={sem1.id}',
            {
                'action': 'save_teacher_schedule',
                'semester_id': str(sem1.id),
                f'cell_1_{self.slot1.id}_class': str(self.class_9a.id),
                f'cell_1_{self.slot1.id}_subject': str(self.subject.id),
            },
        )
        # Зберігаємо інший розклад для 2 семестру
        self.client.post(
            reverse('teacher_students') + f'?tab=schedule&semester={sem2.id}',
            {
                'action': 'save_teacher_schedule',
                'semester_id': str(sem2.id),
                f'cell_1_{self.slot1.id}_class': str(self.class_9b.id),
                f'cell_1_{self.slot1.id}_subject': str(self.subject2.id),
            },
        )

        s1_slot = TeacherLessonSchedule.objects.get(teacher=self.teacher, semester=sem1)
        s2_slot = TeacherLessonSchedule.objects.get(teacher=self.teacher, semester=sem2)
        self.assertEqual(s1_slot.class_group_id, self.class_9a.id)
        self.assertEqual(s2_slot.class_group_id, self.class_9b.id)

        with patch('feed.views.timezone.now', return_value=timezone.make_aware(datetime.datetime(2026, 10, 12, 9, 0))):
            resp1 = self.client.get(reverse('teacher_students') + f'?tab=schedule&semester={sem1.id}')
            resp2 = self.client.get(reverse('teacher_students') + f'?tab=schedule&semester={sem2.id}')
        self.assertContains(resp1, '9-А')
        self.assertContains(resp2, '9-Б')

    def test_automatic_rollover_after_semester_ends_and_review_workflow(self):
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        sem1 = Semester.objects.create(
            academic_year=year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        sem2 = Semester.objects.create(
            academic_year=year,
            name='II семестр',
            number=2,
            start_date=datetime.date(2027, 1, 11),
            end_date=datetime.date(2027, 5, 31),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            semester=sem1,
            day_of_week=1,
            bell_slot=self.slot1,
            class_group=self.class_9a,
            subject=self.subject,
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            semester=sem1,
            day_of_week=3,
            bell_slot=self.slot2,
            class_group=self.class_9b,
            subject=self.subject2,
        )

        # Поки триває І семестр — автокопіювання не спрацьовує
        self.assertIsNone(ensure_teacher_semester_rollover(self.teacher, ref_date=datetime.date(2026, 11, 10)))
        self.assertFalse(TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=sem2).exists())

        # І семестр завершився (26 грудня / січень) -> автоматичне копіювання у ІІ семестр + пропозиція перегляду
        jan_dt = timezone.make_aware(datetime.datetime(2027, 1, 12, 8, 45))
        with patch('django.utils.timezone.now', return_value=jan_dt):
            self.client.force_login(self.user)
            dash_resp = self.client.get(reverse('teacher_dashboard'))
            self.assertEqual(dash_resp.status_code, 200)
            self.assertContains(dash_resp, 'dashboard-semester-review-banner')
            self.assertContains(dash_resp, 'II семестр')

            # Розклад скопійовано автоматично
            copied_slots = TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=sem2)
            self.assertEqual(copied_slots.count(), 2)
            state = TeacherSemesterScheduleState.objects.get(teacher=self.teacher, semester=sem2)
            self.assertTrue(state.needs_review)
            self.assertEqual(state.copied_from_semester_id, sem1.id)

            # Сповіщення про новий семестр
            notifs = get_teacher_upcoming_notifications(self.teacher, now_dt=jan_dt)
            self.assertTrue(any(n['type'] == 'semester_schedule_review' for n in notifs))

            # Живий статус також містить пропозицію перегляду
            live_json = self.client.get(reverse('teacher_live_status')).json()
            self.assertIsNotNone(live_json['pending_schedule_review'])
            self.assertEqual(live_json['pending_schedule_review']['semester_id'], sem2.id)

            # На сторінці розкладу є банер перегляду
            sch_resp = self.client.get(reverse('teacher_students') + '?tab=schedule')
            self.assertEqual(sch_resp.status_code, 200)
            self.assertContains(sch_resp, 'semester-review-banner')

            # Підтвердження або збереження знімає прапорець needs_review
            self.client.post(
                reverse('teacher_students') + f'?tab=schedule&semester={sem2.id}',
                {'action': 'confirm_semester_schedule_review', 'semester_id': str(sem2.id)},
            )
            state.refresh_from_db()
            self.assertFalse(state.needs_review)
            self.assertIsNone(get_teacher_pending_schedule_review(self.teacher, ref_date=jan_dt.date()))

            # Навіть якщо вчитель очистить II семестр вручну, повторного перезапису з I семестру не буде
            self.client.post(
                reverse('teacher_students') + f'?tab=schedule&semester={sem2.id}',
                {'action': 'clear_teacher_schedule', 'semester_id': str(sem2.id)},
            )
            self.assertEqual(TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=sem2).count(), 0)
            self.assertIsNone(ensure_teacher_semester_rollover(self.teacher, ref_date=jan_dt.date()))
            self.assertEqual(TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=sem2).count(), 0)

    def test_saving_edited_rollover_clears_review_prompt(self):
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
        )
        sem1 = Semester.objects.create(
            academic_year=year, name='I семестр', number=1,
            start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2026, 12, 25),
        )
        sem2 = Semester.objects.create(
            academic_year=year, name='II семестр', number=2,
            start_date=datetime.date(2027, 1, 11), end_date=datetime.date(2027, 5, 31),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher, semester=sem1, day_of_week=1,
            bell_slot=self.slot1, class_group=self.class_9a, subject=self.subject,
        )
        ensure_teacher_semester_rollover(self.teacher, ref_date=datetime.date(2027, 1, 15))
        self.assertTrue(TeacherSemesterScheduleState.objects.get(teacher=self.teacher, semester=sem2).needs_review)

        self.client.post(
            reverse('teacher_students') + f'?tab=schedule&semester={sem2.id}',
            {
                'action': 'save_teacher_schedule',
                'semester_id': str(sem2.id),
                f'cell_2_{self.slot1.id}_class': str(self.class_9b.id),
                f'cell_2_{self.slot1.id}_subject': str(self.subject2.id),
            },
        )
        state = TeacherSemesterScheduleState.objects.get(teacher=self.teacher, semester=sem2)
        self.assertFalse(state.needs_review)
        # Старий розклад I семестру залишився недоторканим
        self.assertEqual(
            TeacherLessonSchedule.objects.get(teacher=self.teacher, semester=sem1).class_group_id,
            self.class_9a.id,
        )
        # Новий розклад II семестру оновлено
        self.assertEqual(
            TeacherLessonSchedule.objects.get(teacher=self.teacher, semester=sem2).day_of_week,
            2,
        )

    def test_year_to_year_rollover_and_active_semester_apis(self):
        y1 = AcademicYear.objects.create(
            school=self.school, name='2025–2026',
            start_date=datetime.date(2025, 9, 1), end_date=datetime.date(2026, 5, 31), is_active=False,
        )
        y1_s2 = Semester.objects.create(
            academic_year=y1, name='II семестр', number=2,
            start_date=datetime.date(2026, 1, 12), end_date=datetime.date(2026, 5, 31),
        )
        y2 = AcademicYear.objects.create(
            school=self.school, name='2026–2027',
            start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2027, 5, 31), is_active=True,
        )
        y2_s1 = Semester.objects.create(
            academic_year=y2, name='I семестр', number=1,
            start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2026, 12, 25),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher, semester=y1_s2, day_of_week=1,
            bell_slot=self.slot1, class_group=self.class_9a, subject=self.subject,
        )

        # Початок нового навчального року (понеділок, 7 вересня 2026, 08:40 — 1-й урок триває)
        sept_dt = timezone.make_aware(datetime.datetime(2026, 9, 7, 8, 40))
        with patch('django.utils.timezone.now', return_value=sept_dt):
            self.client.force_login(self.user)
            live_status = get_teacher_live_lesson_status(self.teacher, now_dt=sept_dt)
            self.assertTrue(live_status['has_schedule'])
            self.assertEqual(live_status['status_type'], 'in_lesson')
            self.assertEqual(live_status['current_lesson'].semester_id, y2_s1.id)

            next_resp = self.client.get(reverse('api_next_lesson_slot'), {'class_id': self.class_9a.id}).json()
            self.assertTrue(next_resp['has_schedule'])
            self.assertEqual(next_resp['next_date'], '2026-09-07')

            today_resp = self.client.get(reverse('api_today_schedule')).json()
            self.assertEqual(today_resp['lessons'][0]['class_name'], '9-А')

            # Тест підрахунку проведених уроків з початку активного семестру
            Assignment.objects.create(
                teacher=self.teacher,
                subject=self.subject,
                title='Минулий рік',
                status=Assignment.STATUS_PUBLISHED,
                published_at=timezone.make_aware(datetime.datetime(2026, 5, 10, 9, 0)),
            ).classes.add(self.class_9a)
            Assignment.objects.create(
                teacher=self.teacher,
                subject=self.subject,
                title='Цей семестр',
                status=Assignment.STATUS_PUBLISHED,
                published_at=timezone.make_aware(datetime.datetime(2026, 9, 2, 9, 0)),
            ).classes.add(self.class_9a)
            self.assertEqual(self.teacher.get_calculated_conducted_lessons(), 1)

    def test_rollover_runs_once_per_page_request(self):
        """Контекстний процесор, live-status і сповіщення не дублюють rollover."""
        from .academic_periods import ensure_teacher_semester_rollover as real_rollover
        from .middleware import set_has_admin

        set_has_admin(True)
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        sem = Semester.objects.create(
            academic_year=year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            semester=sem,
            day_of_week=1,
            bell_slot=self.slot1,
            class_group=self.class_9a,
            subject=self.subject,
        )
        with patch('feed.academic_periods.ensure_teacher_semester_rollover',
                   wraps=real_rollover) as mocked_rollover:
            response = self.client.get(reverse('teacher_dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mocked_rollover.call_count, 1)

        with patch('feed.academic_periods.ensure_teacher_semester_rollover',
                   wraps=real_rollover) as mocked_rollover:
            live_response = self.client.get(reverse('teacher_live_status'))
        self.assertEqual(live_response.status_code, 200)
        self.assertEqual(mocked_rollover.call_count, 1)

    def test_active_year_without_semesters_is_not_replaced_by_old_year(self):
        """Активний рік без семестрів не повинен підставляти семестр минулого року."""
        old_year = AcademicYear.objects.create(
            school=self.school,
            name='2025–2026',
            start_date=datetime.date(2025, 9, 1),
            end_date=datetime.date(2026, 5, 31),
            is_active=False,
        )
        Semester.objects.create(
            academic_year=old_year,
            name='II семестр',
            number=2,
            start_date=datetime.date(2026, 1, 12),
            end_date=datetime.date(2026, 5, 31),
        )
        new_year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        ref = datetime.date(2026, 12, 1)
        self.assertIsNone(get_current_or_target_semester(ref))
        self.assertIsNone(ensure_teacher_semester_rollover(self.teacher, ref_date=ref))

        response = self.client.get(reverse('teacher_students') + '?tab=schedule')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['selected_semester'])
        self.assertEqual(response.context['selected_academic_year'].id, new_year.id)

    def test_legacy_schedule_binds_to_current_target_semester(self):
        """Legacy-розклад переноситься в поточний/наступний семестр активного року."""
        old_year = AcademicYear.objects.create(
            school=self.school,
            name='2025–2026',
            start_date=datetime.date(2025, 9, 1),
            end_date=datetime.date(2026, 5, 31),
            is_active=False,
        )
        old_sem = Semester.objects.create(
            academic_year=old_year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2025, 9, 1),
            end_date=datetime.date(2025, 12, 25),
        )
        new_year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        new_sem = Semester.objects.create(
            academic_year=new_year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        legacy = TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            day_of_week=1,
            bell_slot=self.slot1,
            class_group=self.class_9a,
            subject=self.subject,
        )
        ensure_teacher_semester_rollover(self.teacher, ref_date=datetime.date(2026, 10, 1))
        legacy.refresh_from_db()
        self.assertEqual(legacy.semester_id, new_sem.id)
        self.assertFalse(
            TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=old_sem).exists()
        )

    def test_rollover_is_idempotent(self):
        """Повторний rollover не дублює слоти й не створює другий стан."""
        old_year = AcademicYear.objects.create(
            school=self.school,
            name='2025–2026',
            start_date=datetime.date(2025, 9, 1),
            end_date=datetime.date(2026, 5, 31),
            is_active=False,
        )
        old_sem = Semester.objects.create(
            academic_year=old_year,
            name='II семестр',
            number=2,
            start_date=datetime.date(2026, 1, 12),
            end_date=datetime.date(2026, 5, 31),
        )
        new_year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        new_sem = Semester.objects.create(
            academic_year=new_year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            semester=old_sem,
            day_of_week=1,
            bell_slot=self.slot1,
            class_group=self.class_9a,
            subject=self.subject,
        )
        ref = datetime.date(2026, 10, 1)
        first = ensure_teacher_semester_rollover(self.teacher, ref_date=ref)
        second = ensure_teacher_semester_rollover(self.teacher, ref_date=ref)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(
            TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=new_sem).count(), 1
        )
        self.assertEqual(
            TeacherSemesterScheduleState.objects.filter(teacher=self.teacher, semester=new_sem).count(), 1
        )

    def test_regular_teacher_cannot_manage_academic_periods(self):
        """Звичайний учитель бачить періоди, але не може їх створювати/видаляти."""
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        self.client.force_login(self.plain_user)
        response = self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_academic_year',
                'name': 'Заборонений рік',
                'start_date': '2027-09-01',
                'end_date': '2028-05-31',
                'is_active': '1',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(AcademicYear.objects.filter(name='Заборонений рік').exists())

        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {'action': 'delete_academic_year', 'academic_year_id': str(year.id), 'force_delete': '1'},
        )
        self.assertTrue(AcademicYear.objects.filter(pk=year.id).exists())

    def test_delete_requires_confirmation_when_schedule_exists(self):
        """Видалення періоду з уроками вимагає явного force_delete."""
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        sem = Semester.objects.create(
            academic_year=year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            semester=sem,
            day_of_week=1,
            bell_slot=self.slot1,
            class_group=self.class_9a,
            subject=self.subject,
        )
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {'action': 'delete_semester', 'semester_id': str(sem.id)},
        )
        self.assertTrue(Semester.objects.filter(pk=sem.id).exists())

        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {'action': 'delete_semester', 'semester_id': str(sem.id), 'force_delete': '1'},
        )
        self.assertFalse(Semester.objects.filter(pk=sem.id).exists())

    def test_overlapping_academic_years_and_semester_numbers_are_rejected(self):
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_academic_year',
                'name': 'Дубль',
                'start_date': '2027-01-01',
                'end_date': '2027-08-31',
                'is_active': '1',
            },
        )
        self.assertEqual(AcademicYear.objects.count(), 1)

        Semester.objects.create(
            academic_year=year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'create_semester',
                'academic_year_id': str(year.id),
                'name': 'Другий з тим самим номером',
                'number': '1',
                'start_date': '2027-02-01',
                'end_date': '2027-03-01',
            },
        )
        self.assertEqual(Semester.objects.filter(academic_year=year).count(), 1)

    def test_update_year_cannot_leave_semesters_outside(self):
        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        sem = Semester.objects.create(
            academic_year=year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'update_academic_year',
                'academic_year_id': str(year.id),
                'name': year.name,
                'start_date': '2026-11-01',
                'end_date': '2027-05-31',
                'is_active': '1',
            },
        )
        year.refresh_from_db()
        self.assertEqual(year.start_date, datetime.date(2026, 9, 1))
        self.assertTrue(Semester.objects.filter(pk=sem.pk).exists())

    def test_api_and_schedule_post_reject_unknown_semester(self):
        """Некоректний semester_id не повинен тихо зберігати розклад в інший семестр."""
        response = self.client.get(reverse('api_teacher_schedules'), {'semester_id': 'abc'})
        self.assertEqual(response.status_code, 400)
        response = self.client.get(reverse('api_teacher_schedules'), {'semester_id': '999999'})
        self.assertEqual(response.status_code, 404)

        response = self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {
                'action': 'save_teacher_schedule',
                'semester_id': '999999',
                f'cell_1_{self.slot1.id}_class': str(self.class_9a.id),
                f'cell_1_{self.slot1.id}_subject': str(self.subject.id),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TeacherLessonSchedule.objects.filter(teacher=self.teacher).exists())

    def test_feed_query_count_stays_flat_with_semester_schedule(self):
        """Стрічка не повинна робити запит до семестрів на кожну картку/клас."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        sem = Semester.objects.create(
            academic_year=year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            semester=sem,
            day_of_week=1,
            bell_slot=self.slot1,
            class_group=self.class_9a,
            subject=self.subject,
        )
        self.client.get(reverse('index'))
        for index in range(30):
            item = Assignment.objects.create(
                teacher=self.teacher,
                subject=self.subject,
                title=f'Робота {index}',
                status=Assignment.STATUS_PUBLISHED,
                published_at=timezone.now(),
            )
            item.classes.add(self.class_9a)
        with CaptureQueriesContext(connection) as first_page:
            response = self.client.get(reverse('index'))
        for index in range(30, 60):
            item = Assignment.objects.create(
                teacher=self.teacher,
                subject=self.subject,
                title=f'Робота {index}',
                status=Assignment.STATUS_PUBLISHED,
                published_at=timezone.now(),
            )
            item.classes.add(self.class_9a)
        with CaptureQueriesContext(connection) as second_page:
            response = self.client.get(reverse('index'))
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(second_page), len(first_page) + 12)

    def test_settings_environment_shows_academic_years_and_supports_crud(self):
        resp = self.client.post(
            reverse('teacher_settings') + '?tab=environment',
            {
                'action': 'create_academic_year',
                'name': '2026–2027',
                'start_date': '2026-09-01',
                'end_date': '2027-05-31',
                'auto_create_semesters': '1',
            },
        )
        self.assertEqual(resp.status_code, 302)
        get_resp = self.client.get(reverse('teacher_settings') + '?tab=environment')
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'academic-years-section')
        self.assertContains(get_resp, '2026–2027')
        self.assertContains(get_resp, 'I семестр')

    def test_manual_copy_mode_edit_and_delete_year_semester(self):
        year = AcademicYear.objects.create(
            school=self.school, name='2026–2027',
            start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2027, 5, 31),
        )
        sem1 = Semester.objects.create(
            academic_year=year, name='I семестр', number=1,
            start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2026, 12, 25),
        )
        sem2 = Semester.objects.create(
            academic_year=year, name='II семестр', number=2,
            start_date=datetime.date(2027, 1, 11), end_date=datetime.date(2027, 5, 31),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher, semester=sem1, day_of_week=2,
            bell_slot=self.slot1, class_group=self.class_9a, subject=self.subject,
        )

        # Ручне копіювання з 1 семестру в 2 семестр завчасно
        resp = self.client.post(
            reverse('teacher_students') + f'?tab=schedule&semester={sem2.id}',
            {
                'action': 'copy_semester_schedule',
                'source_semester_id': str(sem1.id),
                'target_semester_id': str(sem2.id),
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn('mode=edit', resp['Location'])
        self.assertEqual(TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=sem2).count(), 1)

        # Режим ?mode=edit активує forceEditMode
        edit_page = self.client.get(reverse('teacher_students') + f'?tab=schedule&semester={sem2.id}&mode=edit')
        self.assertEqual(edit_page.status_code, 200)
        self.assertContains(edit_page, 'var forceEditMode = true;')

        # Видалення семестру та навчального року
        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {'action': 'delete_semester', 'semester_id': str(sem2.id), 'force_delete': '1'},
        )
        self.assertFalse(Semester.objects.filter(pk=sem2.id).exists())

        self.client.post(
            reverse('teacher_students') + '?tab=schedule',
            {'action': 'delete_academic_year', 'academic_year_id': str(year.id), 'force_delete': '1'},
        )
        self.assertFalse(AcademicYear.objects.filter(pk=year.id).exists())


class AcademicYearCloudBackupRestoreTests(TestCase):
    def test_schema_compatibility_accepts_pre_4_23_backup(self):
        from .cloud_backups import schema, schema_compatibility
        current = schema()
        legacy = {
            k: list(v)
            for k, v in current.items()
            if k not in ('feed.academicyear', 'feed.semester', 'feed.teachersemesterschedulestate')
        }
        legacy['feed.teacherlessonschedule'] = [
            f for f in legacy['feed.teacherlessonschedule'] if f != 'semester'
        ]
        compatible, ignored, reason = schema_compatibility(legacy, current)
        self.assertTrue(compatible, reason)
        self.assertIn('feed.teacherlessonschedule.semester', ignored)


class AcademicYearCloudBackupRoundtripTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        import tempfile
        from pathlib import Path
        from django.db import connection
        from django.test import override_settings

        self.work = tempfile.TemporaryDirectory(prefix='schoolwork-ay-backup-')
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)
        self.override = override_settings(MEDIA_ROOT=self.root / 'source-media')
        self.override.enable()
        self.addCleanup(self.override.disable)
        with connection.cursor() as c:
            c.execute('DROP TABLE IF EXISTS cloud_restore_receipts')

        self.admin_user = User.objects.create_superuser('admin_bk', password='admin-pass')
        self.admin = Teacher.objects.create(user=self.admin_user, full_name='Admin')
        self.user = User.objects.create_user('teacher_bk', password='teacher-pass')
        self.teacher = Teacher.objects.create(user=self.user, full_name='Вчитель')
        self.school = School.objects.create(name='Школа №1', admin=self.admin_user)
        self.group = ClassGroup.objects.create(name='10-А', created_by=self.teacher)
        self.subject = Subject.objects.create(name='Фізика', created_by=self.teacher)
        self.teacher.classes.add(self.group)
        self.teacher.subjects.add(self.subject)
        self.slot = BellSchedule.objects.create(
            lesson_number=1,
            start_time=datetime.time(8, 30),
            end_time=datetime.time(9, 15),
        )
        self.year = AcademicYear.objects.create(
            school=self.school,
            name='2026–2027',
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2027, 5, 31),
            is_active=True,
            created_by=self.teacher,
        )
        self.sem1 = Semester.objects.create(
            academic_year=self.year,
            name='I семестр',
            number=1,
            start_date=datetime.date(2026, 9, 1),
            end_date=datetime.date(2026, 12, 25),
        )
        self.sem2 = Semester.objects.create(
            academic_year=self.year,
            name='II семестр',
            number=2,
            start_date=datetime.date(2027, 1, 11),
            end_date=datetime.date(2027, 5, 31),
        )
        self.schedule = TeacherLessonSchedule.objects.create(
            teacher=self.teacher,
            semester=self.sem1,
            day_of_week=1,
            bell_slot=self.slot,
            class_group=self.group,
            subject=self.subject,
        )
        self.state = TeacherSemesterScheduleState.objects.create(
            teacher=self.teacher,
            semester=self.sem2,
            copied_from_semester=self.sem1,
            copied_at=timezone.now(),
            needs_review=True,
        )

    def _reset_target(self):
        from django.test import override_settings
        from .cloud_backups import models as backup_models
        for model in reversed(list(backup_models().values())):
            model.objects.all().delete()
        User.objects.all().delete()
        user = User.objects.create_superuser(id=1, username='new-admin', password='new-login')
        teacher = Teacher.objects.create(id=1, user=user, full_name='New Admin')
        School.objects.create(name='Школа №1', admin=user)
        target_media = override_settings(MEDIA_ROOT=self.root / 'target-media')
        target_media.enable()
        self.addCleanup(target_media.disable)
        return teacher

    def _run_roundtrip(self, scope, owner_id):
        from .cloud_backups import Adapter
        from .tests_cloud_backups import Remote
        from cloud_backup.archive import Repository
        from cloud_backup.staging import recovery

        adapter = Adapter()
        repo = Repository(Remote(), 'schoolwork', 'b' * 32, 'пароль')
        config = {
            'repository': 'b' * 32,
            'scope': scope,
            'materials': True,
            'students': True,
            'student_files': True,
            'format': 'incremental',
        }
        with adapter.snapshot(owner_id, config) as entries:
            result = repo.backup(entries, scope=scope)
        snapshot = result['snapshot']
        config['_snapshot'] = snapshot

        target = self._reset_target()
        with recovery(self.root, repo, snapshot, scope) as directory:
            validation = adapter.validate(target.pk, config, directory)
            self.assertGreater(validation['records'], 0)
            adapter.restore(target.pk, config, directory)

        self.assertEqual(AcademicYear.objects.count(), 1)
        self.assertEqual(Semester.objects.count(), 2)
        self.assertEqual(TeacherLessonSchedule.objects.count(), 1)
        restored_slot = TeacherLessonSchedule.objects.get()
        self.assertEqual(restored_slot.semester.name, 'I семестр')
        restored_state = TeacherSemesterScheduleState.objects.get()
        self.assertTrue(restored_state.needs_review)
        self.assertEqual(restored_state.semester.name, 'II семестр')

    def test_personal_backup_restore_preserves_academic_years_and_semesters(self):
        self._run_roundtrip('personal', self.teacher.pk)

    def test_server_backup_restore_preserves_academic_years_and_semesters(self):
        self._run_roundtrip('server', self.admin.pk)



@skipUnless(connection.vendor == 'postgresql', 'Перевірка гонки потребує PostgreSQL')
class AcademicPeriodConcurrencyTests(TransactionTestCase):
    """Два паралельні запити після завершення семестру не створюють дублів."""

    reset_sequences = True

    def setUp(self):
        User.objects.create_superuser('race_admin', password='password123')
        self.user = User.objects.create_user('race_teacher', password='password123')
        self.teacher = Teacher.objects.create(user=self.user, full_name='Гонка')
        self.school = School.objects.create(name='Школа', admin=self.user)
        self.subject = Subject.objects.create(name='Фізика')
        self.cls = ClassGroup.objects.create(name='10-А', grade=10, letter='А')
        self.slot = BellSchedule.objects.create(
            lesson_number=1, start_time=datetime.time(8, 30),
            end_time=datetime.time(9, 15), order=1,
        )
        old_year = AcademicYear.objects.create(
            school=self.school, name='2025–2026',
            start_date=datetime.date(2025, 9, 1), end_date=datetime.date(2026, 5, 31),
            is_active=False,
        )
        self.old_sem = Semester.objects.create(
            academic_year=old_year, name='II семестр', number=2,
            start_date=datetime.date(2026, 1, 12), end_date=datetime.date(2026, 5, 31),
        )
        new_year = AcademicYear.objects.create(
            school=self.school, name='2026–2027',
            start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2027, 5, 31),
            is_active=True,
        )
        self.new_sem = Semester.objects.create(
            academic_year=new_year, name='I семестр', number=1,
            start_date=datetime.date(2026, 9, 1), end_date=datetime.date(2026, 12, 25),
        )
        TeacherLessonSchedule.objects.create(
            teacher=self.teacher, semester=self.old_sem, day_of_week=1,
            bell_slot=self.slot, class_group=self.cls, subject=self.subject,
        )

    def test_parallel_rollover_copies_once(self):
        barrier = Barrier(2)
        errors = []

        def run():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                ensure_teacher_semester_rollover(self.teacher, ref_date=datetime.date(2026, 10, 1))
            except Exception as exc:  # noqa: BLE001 - потрібен повний список помилок
                errors.append(exc)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: run(), range(2)))

        self.assertEqual(errors, [])
        self.assertEqual(
            TeacherLessonSchedule.objects.filter(teacher=self.teacher, semester=self.new_sem).count(), 1
        )
        self.assertEqual(
            TeacherSemesterScheduleState.objects.filter(teacher=self.teacher, semester=self.new_sem).count(), 1
        )
