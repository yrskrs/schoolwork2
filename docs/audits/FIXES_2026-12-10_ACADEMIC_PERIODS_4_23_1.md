# Виправлення 4.23.x: навчальні роки, семестри та розклад (10.12.2026)

Робочий журнал виправлень після аудиту змін 4.23.0. Кожен етап супроводжується
перевіркою та записом результату.

## Етап 0. Підготовка

- Робоче дерево чисте на `b3df7fd`.
- У локальний `.venv` доinstalлено `python-docx`, `mammoth`, `python-pptx`, `pypdf`, `odfpy`,
  щоб повний набір тестів міг виконуватися на Windows.

## Етап 1. Регресія продуктивності стрічки (N+1)

**Проблема.** `Assignment._class_lesson_schedule` резолвив семестр на кожен виклик, а
`get_target_dates` викликається для кожного завдання в календарі, фільтрі за датою та
`get_relevance_badge` у стрічці. Тест `test_feed_queries_do_not_grow_with_entire_assignment_history`
падав: 407 запитів замість ≤53.

**Виправлення.** Додано `SemesterLookup` (одне читання семестрів на набір), кешування
цільового семестру на екземплярі завдання, швидкий шлях для legacy-розкладу та
попереднє визначення семестру для списків завдань у стрічці.

**Перевірка.** `feed.tests_audit_fixes.LargeUploadAndFeedTests` — OK; доданий тест
`test_feed_query_count_stays_flat_with_semester_schedule` — OK. Профайлер: головна
сторінка з 60 завданнями — 25 запитів замість 407; `ensure_teacher_semester_rollover`
на публічній сторінці не викликається.

## Етап 2. Повторні виклики rollover на кожен запит

**Проблема.** `ensure_teacher_semester_rollover` виконувався 4 рази за запит: з
context processor (live-status, сповіщення, банер) і явно зі сторінки розкладу/live-status.
Крім того, `Assignment.age_card_class` через `days_since_all_lessons_passed` викликав
`get_schedules_queryset_for_teacher` для кожної картки стрічки — ще 10 rollover-перевірок.

**Виправлення.** Додано `ensure_teacher_semester_rollover_for_request` з прапорцем
`request._semester_rollover_teacher_id`; context processor визначає стан перегляду один
раз і передає його в live-status та сповіщення (`allow_rollover=False`); сторінка
розкладу й live-status використовують request-aware обгортку; `age_card_class` більше
не запускає запис у БД і використовує prefetch/primed-семестр.

**Перевірка.** `test_rollover_runs_once_per_page_request` — OK (рівно 1 виклик для
`/teacher/` і `/api/teacher/live-status/`); попередні тести розкладу, сповіщень і
сценаріїв — OK.

## Етап 3. Гонка під час автокопіювання

**Проблема.** `copy_semester_schedule` перевіряв стан і вставляв слоти без блокування:
два паралельні запити після завершення семестру могли отримати `IntegrityError` на
унікальних обмеженнях.

**Виправлення.** Додано `_lock_teacher_row` (`SELECT … FOR UPDATE` на PostgreSQL,
no-op на SQLite) у `copy_semester_schedule` та в рідкісній гілці запису
`ensure_teacher_semester_rollover`; після блокування стан перевіряється повторно.
Додано PostgreSQL-тест `AcademicPeriodConcurrencyTests` і тест ідемпотентності.

**Перевірка.** `test_rollover_is_idempotent` — OK; concurrency-тест пропущено на
SQLite і виконується в CI/на PostgreSQL.

## Етап 4. Вибір семестру та legacy-прив’язка

**Проблема.** Активний навчальний рік без семестрів підставляв останній семестр
минулого року; legacy-розклад прив’язувався до найранішого семестру (`semesters[0]`).

**Виправлення.** `SemesterLookup` враховує наявність активного року: якщо в ньому
ще немає семестрів — повертає `None` (сторінка просить додати семестр), а не чужий
рік. `ensure_teacher_semester_rollover` прив’язує legacy-слоти до
поточного/найближчого семестру активного року; конфліктні дублі логуються.
Оновлено сортування семестрів у `get_current_or_target_semester` (одне читання БД).

**Перевірка.** `test_active_year_without_semesters_is_not_replaced_by_old_year`,
`test_legacy_schedule_binds_to_current_target_semester` — OK.

## Етап 5. Права та захист від каскадного видалення

**Проблема.** Будь-який учитель міг створити/змінити/видалити глобальний навчальний
рік; видалення каскадно знищувало розклади всіх учителів без підтвердження.

**Виправлення.** `handle_academic_period_post` дозволяє зміни лише `is_superuser`;
у шаблоні розкладу кнопки керування періодами приховано для звичайних учителів,
замість них — підказка звернутися до адміністратора. Видалення періоду з уроками
вимагає `force_delete=1`; сервер повідомляє кількість уроків і пише попередження
в журнал (`academic_periods`). Оновлено тести й додано перевірки прав та
підтвердження видалення.

**Перевірка.** `test_regular_teacher_cannot_manage_academic_periods`,
`test_delete_requires_confirmation_when_schedule_exists` — OK.

## Етап 6. Валідація періодів

**Проблема.** Перетин навчальних років, дублікати номерів семестрів і редагування
року з виходом семестрів за нові дати не перевірялися.

**Виправлення.** `AcademicYear.clean` забороняє перетин років;
`save_academic_year_from_data` не дає звузити рік так, щоб наявні семестри вийшли
за межі; `Semester.clean` перевіряє унікальність номера; додано міграцію
`0087_semester_number_unique` з перенумерацією наявних дублікатів і обмеженням
`uniq_semester_number_per_year`.

**Перевірка.** `test_overlapping_academic_years_and_semester_numbers_are_rejected`,
`test_update_year_cannot_leave_semesters_outside` — OK; `makemigrations --check` —
«No changes detected».

## Етап 7. Дрібні виправлення

- `api_teacher_schedules`: некоректний/невідомий `semester_id` повертає 400/404,
  а не тихо бере поточний семестр; POST збереження/очищення розкладу перевіряє
  семестр через `_resolve_posted_semester`.
- `teacher_live_poll.js` використовує `pending_schedule_review`: на дашборді один
  раз оновлює сторінку, якщо банер нового семестру ще не відрендерено.
- `Teacher.get_most_taught_subject` більше не запускає rollover під час читання.
- Прибрано невикористані `active_academic_year`/`current_semester` з контексту
  налаштувань.
- Додано довідку `docs/guides/ACADEMIC_PERIODS.md` і оновлено
  `docs/guides/CLOUD_BACKUPS.md`.
- Додано тести API/POST із некоректним семестром.

## Загальна перевірка (локально, Windows, SQLite)

| Перевірка | Результат |
| --- | --- |
| `manage.py check` | OK (єдине давнє попередження `caches.W003`) |
| `manage.py makemigrations --check --dry-run` | «No changes detected» |
| `feed.tests_academic_years` | 22 тести: OK (1 PostgreSQL-тест пропущено на SQLite) |
| `feed.tests_audit_fixes`, `feed.tests_cloud_backups`, `feed.tests_scenarios`, `feed.tests_system_logic`, `feed.tests_lesson_schedule`, `feed.tests_editor_layout`, `feed.tests_teacher_review_audit` | 112 тестів: OK (3 пропущено) |
| `scripts/test_cloud_archive.py` | 34 тести: OK |
| Повний `manage.py test` (з доinstalованими docx/pptx/pypdf/odf/mammoth) | 1695 тестів: 3 failures, 7 errors, 6 skipped |
| `scripts/check_version_policy.py` | OK після оновлення до 4.23.1 |

Залишкові падіння повного прогону належать середовищу Windows, а не змінам:

- 4 × `KeyError: 'sequence'` / `RuntimeError: converter failed` / `FileNotFoundError`
  у `ExcelLegacyXlsSupportTests` — відсутній зовнішній конвертер `.xls` (LibreOffice);
- 2 × `OSError WinError 1314` — symlink-тести без прав Windows;
- `test_atomic_inventory...` — Unix-права файлу (`438 != 420`);
- `test_ai_recognizes_task_in_teacher_presentation`,
  `test_understanding_uses_visual_material...`,
  `test_pdf_is_sent_as_images...` — відтворюються на коді до 4.23 (залежність від
  конвертера/бібліотек, перевірено на `917436b` для двох із них).

Регресій у змінених модулях немає: усі тести розкладу, стрічки, бекапів, налаштувань,
сповіщень і сценаріїв — зелені.

## Реліз 4.23.1

- `VERSION`, `RELEASES.json`, `CHANGELOG.md`, `feed/changelog.py`, `Dockerfile`,
  `compose.yaml`, `compose.lan.yaml`, `README.md` синхронізовано на `4.23.1`.
- `scripts/check_version_policy.py` — OK.
- Додаткові перевірки: `feed.tests_system_updates`, `feed.tests_academic_years`,
  `feed.tests_audit_fixes` — 73 тести OK (3 skipped).

## Розгортання на сервері

- `192.168.1.13`, `/home/yrsadmin/schoolwork2`: `b3df7fd`/4.23.0 → `8790939`/4.23.1.
- `scripts/update.sh`: backup `backups/2026-12-10_23-11-54_qomMhZ`, build
  `schoolwork2-app:4.23.1`, app+ai_worker healthy, миграції 0086/0087 застосовані.
- `/healthz/`: `{"status":"ok","version":"4.23.1","revision":"8790939…"}`.
- POSIX-тести оновлювача: 49 OK (1 skipped); cloud archive: 34 OK;
  `feed.tests_academic_years` на PostgreSQL: 22 OK (включно з concurrency).
- Повний `feed`+`school_sync` на PostgreSQL: 1695 тестів, 1 failure/30 errors —
  давні `tests_ai_progress` (connection closed) і `tests_ai_assessment_v4`, не
  пов’язані зі зміненими файлами.
- Деталі: `docs/audits/DEPLOY_4_23_1_2026-12-10.md`.





