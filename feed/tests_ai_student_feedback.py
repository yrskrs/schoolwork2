"""Student comments stay concise and grade-free, including historical records."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from .ai_student_feedback import AI_COMMENT_TAG, compact_student_feedback, get_student_feedback_sections, public_ai_comment
from .models import AIErrorLog, SubmissionComment
from . import tests_ai_assessment_v4 as fixtures


class StudentFeedbackTextTests(SimpleTestCase):
    def test_grade_words_fractions_groups_and_json_are_excluded_but_task_numbers_remain(self):
        for grade in ['Оцінка: 8.', 'Результат — 10 балів.', 'ГР 1: 9.', 'Отримано 8/12.',
                      'Ваш результат 8 із 12.', 'Score: 10.', '**Оцінка:** 10', 'Отримано 8 б.', 'Оцінено на 10.']:
            text=compact_student_feedback(text=grade+'\n💡 Додай 2 приклади до вправи 6.')
            self.assertEqual(text,'💡 Додай 2 приклади до вправи 6.')
        self.assertNotIn('suggested_grade',compact_student_feedback(text='{"suggested_grade":10'))

    def test_only_main_summary_one_strength_and_two_actions_are_kept(self):
        result={'summary':'Зміст правильний.', 'strengths':['Є приклади.']*8,
                'weaknesses':['Додай джерела.']*8,
                'revision_advice':['Додай джерела.','Уточни висновок.','Перевір оформлення.'],
                'feedback_comment':'Додай джерела.', 'grade_explanation':'Оцінка 8 балів.'}
        text=compact_student_feedback(result)
        self.assertEqual(text.count('Додай джерела.'),1)
        self.assertEqual(len(text.splitlines()),4)
        self.assertNotIn('Перевір оформлення',text)
        self.assertNotIn('8',text)
        self.assertEqual(compact_student_feedback(text=text),text)

    def test_very_long_feedback_is_bounded_and_broken_json_is_hidden(self):
        text=compact_student_feedback({'summary':'Важливий висновок. '*100,
             'strengths':['Є приклади. '*100], 'revision_advice':['Додай джерела. '*100,'Уточни висновок. '*100]})
        self.assertLessEqual(len(text),700)
        self.assertEqual(compact_student_feedback(text='{"suggested_grade":8,"feedback_comment":"broken'), '')

    def test_teacher_grading_sections_removed_while_advice_survives(self):
        text='📌 **Висновок:**\nЗміст зрозумілий.\n🎯 **Чому така оцінка:**\n8 балів за зміст.\n📋 **Перевірка критеріїв:**\nПриватний критерій.\n🛠️ **Як покращити роботу:**\n1. Додай джерела.'
        public=public_ai_comment(AI_COMMENT_TAG+'\n'+text)
        self.assertIn('Додай джерела',public)
        for phrase in ['8','критерій','Чому така оцінка']:
            self.assertNotIn(phrase,public)

    def test_manual_teacher_comment_is_preserved(self):
        text='Оцінка 8. Зателефонуй учителю.'
        self.assertEqual(public_ai_comment(text),text)

    def test_html_tag_mentions_are_preserved_in_student_feedback(self):
        payload = {
            'summary': 'Сторінка створена правильно.',
            'grade_explanation': 'Використано <h1>, але бракує <p>.',
            'feedback_comment': 'Додай тег <b> та закрий </html>.',
            'revision_advice': ['Додай абзаци за допомогою тегу <p>.'],
        }
        compact = compact_student_feedback(payload)
        self.assertIn('<p>', compact)
        sections = get_student_feedback_sections(payload, grade='9', level='Достатній (7-9)')
        self.assertIn('<h1>', sections['grade_reason'])
        self.assertIn('<p>', sections['grade_reason'])
        self.assertIn('<b>', sections['recommendation'])
        self.assertIn('</html>', sections['recommendation'])
        self.assertIn('<p>', ' '.join(sections['improvement']))

    def test_truncation_does_not_leave_unclosed_html_tag(self):
        from .ai_student_feedback import _truncate_text
        value = 'Опис ' * 40 + '<h1>Заголовок</h1>'
        self.assertNotIn('<h1', _truncate_text(value, 120))
        self.assertTrue(_truncate_text(value, 120).endswith('…'))


class StudentFeedbackBoundaryTests(TestCase):
    setUp=fixtures.AssessmentV4Tests.setUp
    evaluate=fixtures.AssessmentV4Tests.evaluate
    result=fixtures.AssessmentV4Tests.result

    def test_teacher_assessment_retained_but_student_check_is_short_and_grade_free(self):
        from .views import _perform_student_ai_check
        # Активна ГР пресета має бути оцінена, інакше complete_result_groups
        # позначить її як unverifiable і коректно заблокує числову оцінку.
        result,_=self.evaluate(self.result(summary='Зміст правильний. Оцінка 8 балів.',
            feedback_comment='Оцінка 8. Додай приклади.',
            revision_advice=['Додай джерела.','Уточни висновок.','Перевір оформлення.'],
            gr_results=[{'code':'ГР 1','name':'Зміст','grade':'8','level':'Достатній (7-9)',
                         'status':'completed','comment':'Зміст виконано.'}]))
        with patch('feed.views.check_submission_duplicates',return_value={}):
            response=_perform_student_ai_check(self.sub,result)
        data=json.loads(response.content)
        self.sub.refresh_from_db()
        self.assertTrue(self.sub.student_ai_checked)
        self.assertEqual(self.sub.student_ai_grade,result['suggested_grade'])
        self.assertNotIn('grade_explanation',data)
        self.assertNotIn('балів',data['feedback'])
        self.assertLessEqual(len(data['feedback']),700)
        self.assertEqual(self.sub.student_ai_feedback,data['feedback'])
        self.assertIn('Чому така оцінка',self.sub.ai_feedback)

    def test_historical_ai_comment_is_clean_on_read_without_changing_record(self):
        comment=SubmissionComment.objects.create(submission=self.sub,text='initial',author=self.user)
        original=AI_COMMENT_TAG+'\n🎯 **Чому така оцінка:**\n8 балів.\n🛠️ **Як покращити роботу:**\nДодай джерела.'
        SubmissionComment.objects.filter(pk=comment.pk).update(text=original)
        comment.refresh_from_db()
        self.assertNotIn('8',comment.get_public_text())
        self.assertIn('Додай джерела',comment.get_public_text())
        self.assertEqual(comment.text,original)

    def test_apply_ai_grade_saves_short_public_comment_and_preserves_teacher_result(self):
        self.sub.ai_suggested_grade='8'
        self.sub.ai_feedback='📌 **Висновок:**\nЗміст зрозумілий.\n🎯 **Чому така оцінка:**\n8 балів.\n🛠️ **Як покращити роботу:**\nДодай джерела.'
        # P0-4: публічний коментар будується лише зі student_ai_feedback;
        # teacher-only ai_feedback (з оцінками) не є джерелом fallback.
        self.sub.student_ai_feedback='📌 **Висновок:**\nЗміст зрозумілий.\n🛠️ **Як покращити роботу:**\nДодай джерела.'
        self.sub.save()
        self.client.force_login(self.user)
        response=self.client.post(reverse('ai_apply_suggested_grade',args=[self.sub.pk]))
        self.assertEqual(response.status_code,200)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.grade,'8')
        self.assertIn('8 балів',self.sub.ai_feedback)
        comment=self.sub.comments.get()
        self.assertTrue(comment.text.startswith(AI_COMMENT_TAG))
        self.assertNotIn('8',comment.text)
        self.assertIn('Додай джерела',comment.text)

    def test_error_log_respects_selected_period(self):
        recent=AIErrorLog.objects.create(error_message='recent error')
        old=AIErrorLog.objects.create(error_message='old error')
        AIErrorLog.objects.filter(pk=old.pk).update(created_at=timezone.now()-timedelta(days=10))
        self.client.force_login(self.user)
        page=self.client.get(reverse('teacher_settings'),{'tab':'ai','ai_section':'errors','stats_days':'7'})
        self.assertEqual(page.context['total_ai_errors_count'],1)
        self.assertEqual([r.pk for r in page.context['ai_error_logs']],[recent.pk])
        page=self.client.get(reverse('teacher_settings'),{'tab':'ai','ai_section':'errors','stats_days':'all'})
        self.assertEqual(page.context['total_ai_errors_count'],2)

    def test_teacher_ai_feedback_groups_parsing_and_model_method(self):
        from .ai_student_feedback import parse_teacher_ai_feedback_groups
        # 1. From dictionary
        result = {
            'summary': 'Робота виконана добре.',
            'strengths': ['Охайне оформлення', 'Правильні формули'],
            'weaknesses': ['Немає джерел'],
            'feedback_comment': 'Зверни увагу на список літератури.',
            'format_warning': 'Файл без розширення .docx',
            'grade_explanation': 'Оцінка 10 за повноту змісту.'
        }
        groups = parse_teacher_ai_feedback_groups(result=result)
        self.assertEqual(len(groups), 6)
        titles = [g['title'] for g in groups]
        self.assertIn('Загальний висновок', titles)
        self.assertIn('Сильні сторони роботи', titles)
        self.assertIn('Зауваження та неточності', titles)
        self.assertIn('Рекомендація учню', titles)
        self.assertIn('Зауваження до формату файлу', titles)
        self.assertIn('Чому така оцінка / Обґрунтування', titles)

        # 2. From markdown text
        md_text = (
            "📌 **Висновок:**\nУсі завдання вирішено.\n\n"
            "✅ **Сильні сторони:**\n• Пункт 1\n• Пункт 2\n\n"
            "💡 **Зауваження та неточності:**\n• Додай пояснення\n\n"
            "💬 **Рекомендація учню:**\nПрактикуйся більше."
        )
        md_groups = parse_teacher_ai_feedback_groups(text=md_text)
        self.assertEqual(len(md_groups), 4)
        self.assertEqual(md_groups[0]['icon'], '📌')
        self.assertEqual(md_groups[1]['icon'], '✅')
        self.assertEqual(md_groups[1]['badge'], '2 пункти')

        # 3. Model method
        self.sub.ai_feedback = md_text
        self.sub.save()
        model_groups = self.sub.get_teacher_ai_feedback_groups()
        self.assertEqual(len(model_groups), 4)
        self.assertEqual(model_groups[0]['title'], 'Висновок')

    def test_blocked_student_check_renders_teacher_review_notice_instead_of_blank_grade_block(self):
        from .views import _perform_student_ai_check
        result = self.result(status='success', assessment_blocked=True, suggested_grade=None, summary='Коментар готовий.')
        with patch('feed.views.check_submission_duplicates', return_value={}):
            response = _perform_student_ai_check(self.sub, result)
        data = json.loads(response.content)
        self.assertTrue(data['assessment_blocked'])
        self.assertEqual(data['grade'], '')
        session = self.client.session
        session['last_submission_id'] = self.sub.pk
        session.save()
        page = self.client.get(reverse('submit_success', args=[self.assignment.pk]))
        self.assertContains(page, 'Попередню оцінку не виставлено')
        from .models import Submission
        unchecked = Submission.objects.create(
            assignment=self.assignment, teacher=self.teacher, class_group=self.group,
            first_name='Інший', last_name='Учень',
        )
        session['last_submission_id'] = unchecked.pk
        session.save()
        unchecked_page = self.client.get(reverse('submit_success', args=[self.assignment.pk]))
        self.assertContains(unchecked_page, 'var alertColor = isAllowed')

    def test_html_submission_with_rephrased_eval_plan_and_assessed_grs_keeps_grade(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.sub.file = SimpleUploadedFile(
            'page.html',
            '<!DOCTYPE html><html><body><h1>Привіт</h1><p>Текст</p></body></html>'.encode('utf-8'),
            content_type='text/html',
        )
        self.sub.save()
        response, _ = self.evaluate(self.result(
            suggested_grade='9',
            evaluation_plan={'criteria': [
                {'name': 'Використання тегів h1, p, b, коментарів'},
                {'name': 'Додавання гіперпосилання'},
                {'name': 'Формат .html'},
            ]},
            criteria_results=[
                {'criterion': 'HTML-теги h1, p, b та коментарі', 'status': 'completed', 'evidence': 'Є h1 і p', 'recommendation': ''},
            ],
            gr_results=[
                {'code': 'ГР 1', 'name': 'Зміст', 'grade': '9', 'level': 'Достатній (7-9)',
                 'status': 'assessed', 'comment': 'Робота виконана добре.'},
            ],
        ))
        self.assertFalse(response['assessment_blocked'])
        self.assertEqual(response['suggested_grade'], '9')

