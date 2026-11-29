"""Unit tests for evaluation-plan criteria matching (no AI calls)."""
from django.test import SimpleTestCase

from .gemini_service import best_criteria_match, crit_tokens


class CriteriaTokenTests(SimpleTestCase):
    def test_ukrainian_inflections_share_stem(self):
        self.assertEqual(crit_tokens('тегів'), crit_tokens('теги'))
        self.assertEqual(crit_tokens('коментарів'), crit_tokens('коментарі'))
        self.assertNotEqual(crit_tokens('циклів'), crit_tokens('умов'))


class BestCriteriaMatchTests(SimpleTestCase):
    def test_rephrased_tags_and_comments_match(self):
        rows = [{'criterion': 'HTML-теги h1, p, b та коментарі', 'status': 'completed'}]
        index = best_criteria_match('Використання тегів h1, p, b, коментарів', rows)
        self.assertEqual(index, 0)

    def test_exact_substring_matches_long_names(self):
        rows = [{'criterion': 'Формат файлу .html', 'status': 'completed'}]
        self.assertEqual(best_criteria_match('Формат .html', rows), 0)

    def test_unrelated_criteria_do_not_match(self):
        rows = [{'criterion': 'Використання умов', 'status': 'completed'}]
        self.assertIsNone(best_criteria_match('Використання циклів', rows))

    def test_shared_generic_words_do_not_match(self):
        rows = [{'criterion': 'Використання тегів для структури', 'status': 'completed'}]
        self.assertIsNone(best_criteria_match('Використання тегів для форматування', rows))

    def test_single_normalized_token_matches(self):
        rows = [{'criterion': 'Коментарі', 'status': 'completed'}]
        self.assertEqual(best_criteria_match('Коментарів', rows), 0)

    def test_used_raw_result_is_not_reused(self):
        rows = [{'criterion': 'Теги HTML'}, {'criterion': 'HTML-теги'}]
        self.assertEqual(best_criteria_match('HTML-теги', rows, {0}), 1)

    def test_rephrased_multiword_criteria_with_extra_detail_still_match(self):
        rows = [{'criterion': 'Теги h1, h6, p, b, i, заголовки та HTML-коментарі', 'status': 'completed'}]
        self.assertEqual(
            best_criteria_match('Використання тегів h1, h6, p, b, i, коментарів', rows),
            0,
        )
