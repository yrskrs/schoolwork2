# План виправлень за аудитом 29.11.2026 (релізи 4.18.0–4.21.0)

**Пов’язаний звіт:** [REVIEW_2026-11-29_RELEASES_4_18_4_21.md](../audits/REVIEW_2026-11-29_RELEASES_4_18_4_21.md)  
**Статус:** виконано в `4.22.0` (F-01…F-15); результати й залишкові рекомендації — у [FIXES_2026-11-29_RELEASES_4_18_4_21.md](../audits/FIXES_2026-11-29_RELEASES_4_18_4_21.md). Подальші пункти — у [BACKLOG_2026-11-29_4_22_0.md](BACKLOG_2026-11-29_4_22_0.md).
**Принцип:** спочатку закрити те, що впливає на приватність/дані/надійність резервних копій, потім — UX і документацію. Кожен пункт має тест і критерій приймання.

---

## 1. Пріоритети та порядок

| Черга | ID | Проблема | Вплив | Орієнтовні зусилля |
|---|---|---|---|---|
| **P0 — негайно** | F-01 | URL видно на `/submission/<id>/` попри маскування в порталі | Приватність, доступ до чужих робіт | S–M |
| **P0 — негайно** | F-02 | Зведення об’єднує різних учнів через нечіткий ПІБ | Неправильні дані, приватність | S |
| **P0 — негайно** | F-03 | Збій prune робить успішну копію «failed» | Надійність/довіра до бекапів | S |
| **P1 — наступний реліз** | F-04 | Історія 30 рядків до фільтра за обсягом | Порожня/неповна історія, статистика | S–M |
| **P1** | F-05 | Сповіщення не мають обсягу | Втрата серверних сповіщень | M |
| **P1** | F-06 | Зменшення ліміту копій видаляє старі без підтвердження | Ризик втрати точок відновлення | S |
| **P1** | F-07 | Fuzzy-зіставлення критеріїв не працює для відмінювання | Якість оцінки, хибні докази | M |
| **P1** | F-08 | Пріоритет ГР надто широкий; промпт розходиться | Політика оцінки, довіра вчителя | M |
| **P2 — hardening** | F-09 | Повільний/необмежений пошук на публічній сторінці | Стабільність, DoS | S–M |
| **P2** | F-10 | Публічна профілізація за `student_id` | Приватність | S–M |
| **P2** | F-11 | «Доопрацювати!» = `graded` | Неправильний статус | XS |
| **P2** | F-12 | Фільтр класів веде з зведення на портал | UX | XS |
| **P2** | F-13 | Очищення історії ховає список знімків | UX | S |
| **P3 — дрібне** | F-14 | HTML-розмітка в порадах як текст | UX | S |
| **P3** | F-15 | Дрібні помилки/документація | Стійкість | XS–S |

**Рекомендований порядок виконання:** F-01 → F-02 → F-03 → F-04 → F-05 → F-06 → F-07 → F-08 → решта.  
**Мінімальний реліз:** F-01, F-02, F-03, F-04, F-05, F-06.

---

## 2. P0 — виправити першими

### 2.1 F-01. Централізувати маскування URL на всіх публічних поверхнях

**Файли:**
- `feed/access_control.py` — новий helper;
- `feed/views.py:3505-3534` — контекст `submission_detail`;
- `templates/feed/submission_detail.html:431-440`;
- тести: `feed/test_access_links.py`, `feed/tests_submission_layout.py`.

**Кроки:**
1. Додати в `feed/access_control.py`:
   ```python
   def can_view_raw_submission_link(request, submission):
       """True лише для вчителя, власника за персональним посиланням або сесії останньої здачі."""
       if is_teacher(request):
           return True
       link = link_for(request)
       if link and getattr(link, 'kind', '') == 'student':
           if link.student_id and link.student_id == submission.student_id:
               return True
           # для ручних здач без student_id — лише точний збіг ПІБ, без difflib
           if (not submission.student_id and link.student_id
                   and _exact_name_match(link.student, submission)):
               return True
       return request.session.get('last_submission_id') == submission.pk
   ```
   `_exact_name_match` — строга нормалізація (див. F-02), а не `is_same_student_identity`.
2. У `submission_detail` додати:
   ```python
   show_raw_link = can_view_raw_submission_link(request, submission)
   ```
   і передати в контекст.
3. У шаблоні:
   ```django
   {% if show_raw_link %}
     <a href="{{ submission.link }}" ...>{{ submission.link }} ↗</a>
   {% else %}
     <span>🔗 {{ submission.get_link_service_label }}</span>
     <span class="muted">Адресу приховано</span>
   {% endif %}
   ```
4. Перевірити інші публічні шаблони на `submission.link`: `student_submissions_portal.html` уже маскує; `submit_success.html` лише посилається на деталі; `all_submissions_dashboard.html`, `assignment_submissions.html`, `file_viewer.html`, `student_detail.html` — teacher-only (переконатися, що не додані в `public_names`).
5. Додати тести:
   - клас-посилання → у `/submission/<peer_id>/` немає `bit.ly/...`, є назва сервісу;
   - персональне посилання власника → URL є;
   - персональне посилання на однокласника → URL немає;
   - учитель → URL є;
   - `submit_success` з клас-посиланням не містить URL (лише ім’я → деталі, де вже маска).

**Критерій приймання:** у публічному HTML жодного разу не зустрічається повний URL чужої здачі; власник і вчитель бачать URL; тести зелені.

**Ризик:** якщо власник без персонального посилання (відкритий доступ) відкриє деталі пізніше, URL буде приховано; для цього й потрібен `last_submission_id` у сесії. Якщо це неприйнятно — додати окрему кнопку «Показати моє посилання» з підтвердженням.

---

### 2.2 F-02. Строге зіставлення учнів для зведення

**Файли:**
- `feed/student_matcher.py` — новий `normalized_student_key` / `same_student_exact`;
- `feed/views.py:791-793`, `:817-819` — замінити `is_same_student_identity` на строгий матчер;
- тести: `feed/tests_submission_layout.py`.

**Кроки:**
1. Додати:
   ```python
   def normalized_student_name(last_name, first_name):
       def norm(v):
           v = str(v or '').casefold().replace('’', "'").replace('`', "'")
           v = re.sub(r'[^\w\s\'’-]+', ' ', v)
           return re.sub(r'\s+', ' ', v).strip()
       return norm(last_name), norm(first_name)

   def same_student_exact(ln1, fn1, ln2, fn2):
       a, b = normalized_student_name(ln1, fn1), normalized_student_name(ln2, fn2)
       return a == b or (a[0], a[1]) == (b[1], b[0])
   ```
   За потреби — окремий варіант із відсіканням лише відомих відмінкових закінчень, але **без** `SequenceMatcher` і `startswith(ln[:-1])`.
2. У `student_portal_summary`:
   - для `student_id` — брати `student_id`; name-only здачі додавати лише за `same_student_exact` + той самий клас;
   - для `last_name`/`first_name` — фільтрувати `same_student_exact`; якщо збіглося кілька різних `student_id`/ПІБ — або 404 з підказкою, або показати список профілів (не зливати).
3. Замінити `is_same_student_identity` у цих двох місцях. Глобальний матчер для пошуку/співавторів не змінювати.
4. Тести:
   - «Бондар Ігор» + «Бондаренко Ігор» → два різні профілі / 404, не `total_count=2`;
   - точний збіг ПІБ → об’єднується;
   - однакове прізвище, різні імена → не об’єднується;
   - однакове ПІБ у різних класах при `class` → не об’єднується.

**Критерій приймання:** кількості зведення відповідають конкретному учню; немає змішування схожих прізвищ; тест із Бондар/Бондаренко червоний до фіксу й зелений після.

---

### 2.3 F-03. Не вважати backup failed через помилку prune

**Файли:**
- `cloud_backup/state.py:188-196`, `:221-239`;
- тест: `scripts/test_cloud_archive.py` (`QueueExecutionTests`).

**Кроки:**
1. Розділити:
   ```python
   pruned, prune_error = [], ''
   try:
       pruned = repo.prune(keep_count=keep_count)
   except Exception:
       prune_error = 'Старі знімки не очищено; повторіть пізніше.'
   result['pruned_count'] = len(pruned)
   if prune_error:
       result['prune_error'] = prune_error
   ```
2. `self.progress(row['id'], **result)` викликати **до** prune або одразу після backup, щоб `percent=100` зберігся навіть при збої очищення.
3. Статус job — `completed`; у `body` сповіщення додати:
   - успіх: «Копію створено; старі знімки очищено: N»;
   - попередження: «Копію створено, але старі знімки не очищено; повторіть пізніше».
4. Не показувати сирий текст винятку (можливі шляхи/секрети).
5. Тест:
   ```python
   with patch.object(self.remote, 'delete', side_effect=OSError('cloud delete failed')):
       self.state.tick(self.adapter)
   self.assertEqual(self.state.history(1)[0]['status'], 'completed')
   self.assertIn('prune_error', json.loads(self.state.history(1)[0]['result']))
   ```
   Додатково: наступний успішний запуск повторює prune.

**Критерій приймання:** успішна копія ніколи не стає failed через помилку видалення старих знімків; оператор бачить попередження, а не «Помилка».

---

## 3. P1 — наступний реліз

### 3.1 F-04. Фільтр за обсягом до `LIMIT`

**Файли:** `cloud_backup/state.py:82-84`, `cloud_backup/control.py:131`, `feed/views_backups.py:85-92`.

**Кроки:**
1. Змінити сигнатуру:
   ```python
   def history(self, owner, scope=None, limit=30):
       sql = 'SELECT ... FROM jobs WHERE owner=?'
       params = [str(owner)]
       if scope is not None:
           sql += ' AND scope=?'
           params.append(str(scope))
       sql += ' ORDER BY created DESC'
       if limit is not None:
           sql += ' LIMIT ?'
           params.append(limit)
   ```
2. `page_data` → `state.history(owner, scope=scope)`.
3. `views_backups.download` → `state.history(owner, limit=None)` (або `get_job`), щоб старі ZIP-джоби не зникали.
4. Тест: 1 personal + 31 server → personal `jobs=1`, `stats.total=1`; server `jobs=30`; `clear_history` видаляє лише scoped.
5. Бейджі: або рахувати окремим `COUNT(*)`, або підписати «у вікні 30».

**Критерій:** персональна/серверна історія не залежить від кількості записів іншого обсягу.

---

### 3.2 F-05. Обсяг для сповіщень

**Файли:** `cloud_backup/state.py:39-40`, `:92-108`; `cloud_backup/control.py:147-169`; `feed/views_backups.py:45-54`; call sites `self.notice(...)`.

**Кроки:**
1. У `State.__init__` після `CREATE TABLE ... notices` додати сумісну міграцію:
   ```python
   cols = {row[1] for row in db.execute('PRAGMA table_info(notices)')}
   if 'scope' not in cols:
       db.execute("ALTER TABLE notices ADD COLUMN scope TEXT NOT NULL DEFAULT 'personal'")
   ```
2. `notice(owner, title, body, notice_id=None, scope='personal')`; у `tick` передавати `row['scope']` (додати `scope` у `SELECT` для interrupted) або обсяг із config.
3. `notices(owner, scope)`, `mark_seen(owner, scope)`, `clear_notices(owner, scope)` — фільтр `scope=?`.
4. `page_data(state, owner, scope)` передає `scope`; `views_backups` read/clear — теж.
5. Для старих записів без інформації: default `'personal'`; якщо це приховає старі серверні повідомлення — додати `scope='all'` для legacy і показувати на обох вкладках.
6. Тести: personal/server notices; персональна вкладка не бачить серверних; clear personal не видаляє server; mark read — аналогічно.

**Критерій:** дії на одній вкладці не змінюють сповіщення іншої.

---

### 3.3 F-06. Підтвердження зменшення ліміту копій

**Файли:** `cloud_backup/control.py:78-92`, `templates/feed/components/cloud_backups.html:131`, `feed/views_backups.py:34-44`.

**Кроки:**
1. У `save_config` після розрахунку `keep_count`:
   ```python
   if keep_count < old.get('keep_count', DEFAULT_KEEP_SNAPSHOTS):
       if form.get('confirm_keep_reduction') not in ('1', 'on', 'true', True):
           raise ValueError(
               f'Зменшення ліміту до {keep_count} видалить '
               f'{old["keep_count"] - keep_count} старих копій під час наступного резервування. '
               'Підтвердьте зменшення.')
   ```
2. У шаблоні — чекбокс/приховане поле `confirm_keep_reduction`, який показується JS лише при зменшенні; текст із точним числом.
3. Тести: спроба 30→5 без підтвердження → 302 + config не змінено; з підтвердженням → збережено; 5→30 → без підтвердження.
4. Додати в довідку пояснення, що видалення відбувається під час наступного успішного резервування.

**Критерій:** жодне зменшення ліміту не зберігається без явного підтвердження.

---

### 3.4 F-07. Нормалізація токенів критеріїв

**Файли:** `feed/gemini_service.py:7655-7687`; нові helper-и/тести.

**Кроки:**
1. Винести матчинг із вкладеного блоку в окремі функції (`feed/ai_plan_match.py` або module-level у `gemini_service.py`):
   - `crit_tokens(text)` — токени + відсікання типових закінчень (`-ів`, `-їв`, `-ам`, `-ям`, `-ах`, `-ях`, `-ом`, `-ем`, `-ою`, `-ею`, `-и`, `-і`, `-а`, `-я`, `-у`, `-ю`, `-е`, `-о`) з мінімальною довжиною основи 4;
   - `match_score(plan, raw)` — Jaccard або `overlap / max(len)`;
   - поріг: `score >= 0.5` і `intersection >= 1`; для одного токена — тільки якщо він ≥4 символів.
2. Не використовувати простий substring для коротких назв (<3 символів).
3. Позначати `match_confidence='fuzzy'`; у політиці не вважати fuzzy-рядок підтвердженим, якщо немає `evidence`.
4. Тести:
   - «тегів» vs «теги», «коментарів» vs «коментарі» → match;
   - «цикли» vs «умови» → no match;
   - «Використання тегів h1, p, b, коментарів» vs «HTML-теги h1, p, b та коментарі» → match (після стемінгу);
   - реальний тест 4.20.0: перевірити, що `criteria_results` для плану отримали статус, а не лише що бал не заблоковано.
5. Оновити `feed/tests_ai_student_feedback.py:197+`, щоб тест перевіряв і зіставлення, і відсутність блокування.

**Критерій:** новий тест 4.20.0 проходить **завдяки** матчингу, а не лише завдяки F-08; негативні пари не матчаться.

---

### 3.5 F-08. Зафіксувати правило пріоритету ГР

**Файли:** `feed/ai_context.py:739-794`, `:630`, `:650`; `docs/guides/AI_CHECKING.md`; тести `feed/tests_ai_context_evidence.py`.

**Кроки:**
1. Обрати одне правило (рекомендація — «ГР з якорем»):
   - якщо є assessed ГР і `groups_ratio <= threshold`, оцінка доступна, **але** потрібен хоча б один підтверджений критерій або всі активні ГР мають `evidence`/`comment`;
   - якщо критерії всі `unverifiable`, а ГР assessed — `blocked=False`, `partial=True`, `needs_teacher_review=True`, у причині зазначити «формулювання критеріїв не збіглося; оцінка за ГР».
2. Оновити промпт (рядки 630/650) з точною логікою: «якщо ГР оцінені — критерії з іншим формулюванням не блокують, але мають бути позначені unverifiable; якщо жодного підтвердженого елемента немає — блокуй».
3. Тест-матриця:
   - ГР assessed + критерії unverifiable → не blocked (поточний тест);
   - ГР assessed + main_unreadable → blocked;
   - ГР unverifiable + критерії assessed → blocked (якщо ГР більшість);
   - усі ГР `not_applicable` → fallback на критерії;
   - format gap + ГР assessed → не blocked, `format_gap > 0`.
4. Додати в звіт/довідку пояснення для вчителя, чому оцінка показана попри непідтверджені критерії.

**Критерій:** поведінка політики описана в промпті, довідці й тестах однаково; жоден сценарій не показує бал без жодного підтвердженого елемента.

---

## 4. P2/P3 — hardening і UX

### 4.1 F-09. Обмеження публічного пошуку зведення

- У `student_portal_summary` обмежити `last_name`/`first_name` до 60 символів, `outside_id` — UUID, `student_id` — int.
- Вимагати `class` або обидва імені; інакше 404 з підказкою.
- Попередній фільтр у БД: `last_name__iexact`, `first_name__iexact`; `same_student_exact` лише для нормалізації.
- Пагінація 50; `@never_cache`; заголовок `Cache-Control: private, no-store`.
- Розглянути rate-limit (наприклад, 30 запитів/хв на IP) для `/my-submissions/student/`.
- Тест: 200 здач із довгими іменами — час < 1 с; сторінка пагінована.

### 4.2 F-10. Приватність зведення

- Для `public_open_access` (без посилання) показувати лише агрегати без назв завдань/вчителів; або вимагати підписаний токен.
- Для персонального посилання: `student_id`/ПІБ мають збігатися з власником, інакше 404 (не показувати «0 робіт» однокласника).
- `X-Robots-Tag: noindex, nofollow` (уже є для public), `no-store`.
- Тест: student link + classmate id → 404; class link + classmate → 200 (якщо це продуктоване рішення); open access + student id → лише агрегати.

### 4.3 F-11. Єдиний helper для «Доопрацювати»

- Додати `Submission.is_rework_grade()`:
  ```python
  def is_rework_grade(self):
      value = str(self.grade or '').strip().casefold()
      return value.startswith('доопрац') or value in {'д', 'доопр'}
  ```
- Використати в `_portal_submission_grade_status`, `cluster_submissions_by_student`, шаблонах.
- Тест: `«Доопрацювати!»`, `«Доопрацювати (повторно)»`, `«доопрацювати.»` → rework; `11` → graded.

### 4.4 F-12. Прибрати фільтр класів зі зведення

- У `student_portal_summary.html` замінити блок `mobile-filter-bar` + `student_class_filter` на кнопку «← До списку класу» та, за потреби, перемикач класів, що фільтрує саму зведену сторінку через `?class=`.
- Тест: на сторінці немає `form action="/my-submissions/"`; клік не втрачає `student_id`.

### 4.5 F-13. Зберегти список знімків після очищення історії

- Варіант A: не видаляти `list`-операції під час `clear_history` (або зберігати останній результат у `configs`/окремій таблиці).
- Варіант B: після очищення показувати «Список копій скинуто; натисніть “Знайти копії”» і кнопку.
- Діалог очищення: показати фактичну кількість (`COUNT(*)`, не 30).
- Тест: clear history → dropdown порожній, але кнопка «Знайти копії» доступна; після list — знову заповнений.

### 4.6 F-14. HTML-теги в порадах

- Варіант A (рекомендовано): перетворювати відомі теги на inline-code-згадки (`<code>&lt;p&gt;</code>`), а не показувати як сирий текст.
- Варіант B: `escape()` на вході + зберігати як текст (уже безпечно), але не різати всередині `<...>`.
- У `_short_text` не обрізати в межах тега: шукати останній `<` без `>` і відкидати хвіст.
- Тест: `<script>alert(1)</script>` у `grade_explanation` → у HTML немає виконуваного script, лише текст; тег `<p>` відображається як згадка.

### 4.7 F-15. Дрібні виправлення

| Пункт | Дія |
|---|---|
| F-15.1 | У `views_backups` ловити `sqlite3.Error` і показувати `messages.error` замість 500 |
| F-15.2 | У `state.tick` використати `_normalize_keep_count` (клемп 5–365) |
| F-15.3 | Узгодити 404/200 для пошуку за прізвищем, `outside_id` без здач, `student_id` без здач |
| F-15.4 | Прибрати дублювання `_notice_tone` у JS; сервер завжди передає `tone` |
| F-15.5 | Оновити коментар `ai_file_passport.py:33` (додати `.html/.css/.xml/.json/.yaml`) |
| F-15.6 | Вирішити долю сповіщень видалених job: soft-delete або очищення разом з історією |
| F-15.7 | `views_backups.download`: `history(..., limit=None)` або `get_job` |

---

## 5. Тест-план

### 5.1 Нові/змінені автотести

- `feed/test_access_links.py`:
  - `test_class_link_hides_raw_url_on_submission_detail`;
  - `test_student_link_shows_own_url_and_hides_peer_url`;
  - `test_teacher_sees_raw_url`;
  - `test_open_access_hides_url_without_owner_session`.
- `feed/tests_submission_layout.py`:
  - `test_summary_does_not_merge_similar_last_names`;
  - `test_summary_exact_name_merges_manual_submissions`;
  - `test_summary_student_link_rejects_classmate_id`;
  - `test_summary_name_query_length_is_bounded`.
- `feed/tests_cloud_backups.py`:
  - `test_prune_failure_keeps_backup_completed`;
  - `test_personal_history_isolated_from_server_history`;
  - `test_notices_are_scope_specific`;
  - `test_lowering_keep_count_requires_confirmation`.
- `scripts/test_cloud_archive.py`:
  - `test_queue_prune_failure_is_warning_not_failure`;
  - `test_history_scope_limit`;
  - `test_clear_history_keeps_other_scope_notices`.
- `feed/tests_ai_context_evidence.py`:
  - матриця F-08 (5 сценаріїв).
- `feed/tests_ai_student_feedback.py`:
  - `test_rework_grade_with_suffix_is_rework`;
  - `test_html_tag_mention_is_escaped_and_not_truncated`.
- Новий `feed/tests_ai_plan_match.py` (або unit-тести helper-ів):
  - позитивні/негативні пари токенів, Jaccard, відмінювання.

### 5.2 Команди (Windows, локальний venv)

```powershell
.\.venv\Scripts\python.exe manage.py test feed.tests_submission_layout feed.tests_cloud_backups feed.tests_ai_student_feedback feed.tests_ai_context_evidence feed.test_access_links feed.tests_ai_stability_policy --settings=schoolnet.test_settings

$env:PYTHONPATH='.'
.\.venv\Scripts\python.exe scripts\test_cloud_archive.py
.\.venv\Scripts\python.exe scripts\test_cloud_records.py
.\.venv\Scripts\python.exe scripts\test_cloud_transports.py
.\.venv\Scripts\python.exe scripts\test_backup_tools.py

.\.venv\Scripts\python.exe manage.py check --settings=schoolnet.test_settings
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run --settings=schoolnet.test_settings
python scripts\check_version_policy.py
```

### 5.3 Ручні перевірки (staging)

1. Клас-посилання: портал → ім’я → деталі: URL приховано; власник за персональним посиланням бачить URL; учитель бачить URL.
2. Зведення: два учні з прізвищами «Бондар»/«Бондаренко» — окремі профілі; точний збіг — один.
3. Резервні копії: 7 копій, штучний збій `delete` — job completed + попередження; наступний запуск прибирає старі.
4. Резервні копії: 31 серверна + 1 персональна — обидві вкладки показують свої операції.
5. Сповіщення: personal/server — очищення однієї не чіпає іншу.
6. Ліміт: 30→5 — без підтвердження не зберігається; з підтвердженням — зберігається, попередження про N копій.
7. Браузер: `/teacher/backups` — згортання, кольори, очищення, бейджі; `scripts/test_cloud_backup_ui.py` у сумісному оточенні.

---

## 6. Реліз і документація

1. **Версія.** F-01/F-02 змінюють публічні шаблони/сторінки → за `docs/VERSIONING_POLICY.md` це зовнішні зміни, тобто друга цифра. Рекомендовано `4.22.0` з тегом `[SEC]` (або `[UI]`, якщо продуктово це подається як UI-виправлення). Якщо робити лише серверне маскування без зміни шаблонів — можливий `4.21.1 [SEC]`; остаточно узгодити з власником продукту.
2. **Синхронізація:** `VERSION`, `RELEASES.json`, `CHANGELOG.md`, `feed/changelog.py` (`SITE_VERSION`, `SITE_VERSION_SHORT`, перший `CHANGELOG_DATA` з `is_latest: True`), `Dockerfile` (`ARG APP_VERSION`), `compose.yaml`, `compose.lan.yaml`, `README.md`.
3. **Документація:**
   - `README.md` — прибрати/уточнити формулювання «без можливості переходу іншими учнями», вказати, які поверхні захищені;
   - `feed/changelog.py` — так само;
   - `docs/guides/CLOUD_BACKUPS.md` — уточнити, що prune-помилка не робить копію невдалою; ліміт за кількістю і залишок блоків;
   - `docs/guides/AI_CHECKING.md` — нове правило ГР/критеріїв;
   - `docs/audits/REVIEW_2026-11-29_...md` — оновити статуси після фіксів.
4. **Перевірка:** `python scripts/check_version_policy.py`, `manage.py makemigrations --check`, повний набір тестів, ручний staging-чеклист.
5. **Rollback:** зміни схеми `notices` — адитивні (`ADD COLUMN`), відкат коду безпечний; перед міграцією зробити копію `control.sqlite3`. Видалення старих знімків незворотне — перед зменшенням ліміту зробити експорт/перевірку.

---

## 7. Критерії готовності (Definition of Done)

- [x] F-01: у публічному HTML немає повних URL чужих здач; тести на клас/персональне/вчителя/відкритий доступ зелені.
- [x] F-02: зведення не змішує схожі прізвища; тест Бондар/Бондаренко зелений.
- [x] F-03: збій prune → `completed` + попередження; тест зелений.
- [x] F-04: історія/статистика коректні при >30 операціях іншого обсягу.
- [x] F-05: сповіщення розділені за обсягом; очищення не перетинається.
- [x] F-06: зменшення ліміту без підтвердження відхиляється.
- [x] F-07: матчинг критеріїв працює для відмінювання; є негативні тести.
- [x] F-08: політика ГР узгоджена з промптом і тест-матрицею.
- [x] F-09/F-10: публічне зведення обмежене, пагіноване, no-store; чужий `student_id` за персональним посиланням → 404. Відкритий доступ без посилання лишається публічним за рішенням продукту (див. залишкові рекомендації).
- [x] F-11…F-15: виправлено; F-14 (показ справжньої HTML-розмітки як тексту) залишено як свідомий компроміс.
- [x] `check_version_policy.py` OK; `makemigrations --check` без змін; релевантні тести зелені (крім відсутніх локальних залежностей).
- [ ] Оновлені README/CHANGELOG/довідки; staging-чеклист — бракує реального Nextcloud/браузерного прогону в цьому середовищі.

---

## 8. Оцінка та послідовність

| Етап | Що входить | Орієнтовно |
|---|---|---|
| 1 | F-01, F-02, F-03 + тести | 1–2 дні |
| 2 | F-04, F-05, F-06 + тести | 1–2 дні |
| 3 | F-07, F-08 + тести/промпт/довідка | 2–3 дні |
| 4 | F-09…F-13 + тести | 2–3 дні |
| 5 | F-14, F-15, релізні файли, staging | 1 день |

**Разом:** орієнтовно 7–11 робочих днів одним розробником; етапи 1–2 можна випустити окремим коригувальним релізом, не чекаючи P2.
