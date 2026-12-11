import os, secrets, string, json, re, time, threading
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import timedelta, datetime
from django.utils import timezone
from django.db import transaction
from django.db.models import Count, Avg, Q, Min, Max
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from django.contrib.auth.hashers import make_password, check_password
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from docx import Document
from io import BytesIO
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError
from rest_framework_simplejwt.tokens import AccessToken
from .models import *


# ---------------------------------------------------------------- helpers
def err(msg, code=400):
    return Response({'error': msg}, status=code)


def user_payload(u):
    if u.role == 'student':
        s = Student.objects.select_related('school_class').get(user=u)
        return {'role': 'student', 'studentId': s.id, 'firstName': s.first_name, 'lastName': s.last_name,
                'fullName': u.full_name, 'classId': s.school_class_id, 'className': s.school_class.name,
                'studentCode': s.student_code}
    if u.role == 'teacher':
        t = Teacher.objects.get(user=u)
        return {'role': 'teacher', 'userId': u.id, 'teacherId': t.id, 'username': u.username,
                'fullName': u.full_name, 'firstName': t.first_name, 'lastName': t.last_name,
                'subjectNames': t.subject_names, 'assignedClasses': t.assigned_classes,
                'bio': t.bio, 'phone': t.phone}
    return {'role': 'admin', 'fullName': u.full_name}


def _student_login_lock_key(student_id: int) -> str:
    return f'student_login_lock_until_{student_id}'


def _student_login_lock_minutes() -> int:
    setting = Setting.objects.filter(key='student_login_lock_minutes').first()
    try:
        return max(0, int(setting.value)) if setting and setting.value.strip() else 25
    except (AttributeError, TypeError, ValueError):
        return 25


def _student_login_locked(student_id: int):
    setting = Setting.objects.filter(key=_student_login_lock_key(student_id)).first()
    if not setting or not setting.value:
        return None
    try:
        locked_until = datetime.fromisoformat(setting.value.replace('Z', '+00:00'))
    except ValueError:
        return None
    if timezone.is_naive(locked_until):
        locked_until = timezone.make_aware(locked_until)
    if locked_until > timezone.now():
        return locked_until
    return None


def token_for(u):
    tok = AccessToken()
    tok['uid'] = u.id
    tok['role'] = u.role
    return str(tok)


def actor(request, role=None):
    uid = request.user if request.user.is_authenticated else None
    if not uid:
        return None
    try:
        u = User.objects.get(id=uid.id)
    except User.DoesNotExist:
        return None
    if role and u.role != role:
        return None
    return u


def current_user(request):
    try:
        return User.objects.get(id=request.user.id)
    except Exception:
        return None


def log(role, name, action, details=''):
    Activity.objects.create(actor_role=role, actor_name=name, action=action, details=details)


def bootstrap_data():
    if not SchoolClass.objects.exists():
        for g in range(5, 12):
            for sec in ['A', 'B', 'D']:
                SchoolClass.objects.get_or_create(name=f'{g}-{sec}', defaults={'grade_level': g, 'section': sec})
    if not Subject.objects.exists():
        for n, d in [('Matematika', 'Algebra va geometriya'), ('Fizika', 'Fizika'), ('Kimyo', 'Kimyo'),
                     ('Biologiya', 'Biologiya'), ('Informatika', 'Axborot texnologiyalari'),
                     ('Ona tili va adabiyot', ''), ('Ingliz tili', ''), ('Tarix', ''), ('Geografiya', '')]:
            Subject.objects.get_or_create(name=n, defaults={'description': d})
    Setting.objects.get_or_create(key='school_name', defaults={'value': 'SCHOOL TEST SYSTEM Maktabi'})
    admin_name = os.getenv('ADMIN_USERNAME', 'admin')
    admin_pass = os.getenv('ADMIN_PASSWORD', '')
    if admin_pass and not User.objects.filter(role='admin').exists():
        u = User(username=admin_name, role='admin', full_name='Administrator',
                 password_hash=make_password(admin_pass))
        u.save()


def grade_attempt(a, terminated=False, reason=''):
    if a.status != 'in_progress':
        return
    qs = list(a.test.questions.prefetch_related('options').all())
    correct = 0
    earned = 0
    maximum = 0
    for q in qs:
        maximum += q.points
        try:
            ans = a.answers.get(question=q)
        except StudentAnswer.DoesNotExist:
            ans = StudentAnswer.objects.create(attempt=a, question=q)
        ok = False
        if q.question_type in ['single_choice', 'multiple_choice']:
            expected = sorted(q.options.filter(is_correct=True).values_list('id', flat=True))
            actual = sorted(set(ans.selected_option_ids or []))
            ok = bool(expected) and expected == actual
        else:
            expected = [x.strip().lower() for x in q.correct_text_answer.split('|') if x.strip()]
            actual = ans.text_answer.strip().lower()
            ok = bool(actual and actual in expected)
        ans.is_correct = ok
        ans.earned_points = q.points if ok else 0
        ans.save()
        correct += int(ok)
        earned += ans.earned_points
    pct = round(earned * 1000 / maximum) / 10 if maximum else 0
    grade = '5' if pct >= 86 else '4' if pct >= 71 else '3' if pct >= 56 else '2'
    now = timezone.now()
    a.status = 'timed_out' if a.expires_at <= now else 'submitted'
    a.submitted_at = now
    a.duration_seconds = max(1, int((now - a.started_at).total_seconds()))
    a.is_terminated = terminated
    a.terminated_reason = reason
    a.save()
    TestResult.objects.update_or_create(attempt=a, defaults={
        'test': a.test, 'student': a.student, 'teacher': a.test.teacher,
        'school_class': a.student.school_class, 'total_questions': len(qs), 'correct_count': correct,
        'wrong_count': len(qs) - correct, 'earned_points': earned, 'max_points': maximum,
        'percentage': pct, 'grade': grade, 'time_spent_seconds': a.duration_seconds,
        'is_terminated': terminated, 'submitted_at': now})


def test_card(t, student):
    attempts = list(Attempt.objects.filter(test=t, student=student).order_by('-id'))
    active = next((a for a in attempts if a.status == 'in_progress' and a.expires_at > timezone.now()), None)
    done = sum(1 for a in attempts if a.status != 'in_progress' or a.expires_at <= timezone.now())
    if t.status in ['blocked', 'draft', 'archived']:
        av = 'unavailable'
    elif t.starts_at and t.starts_at > timezone.now():
        av = 'upcoming'
    elif t.ends_at and t.ends_at < timezone.now():
        av = 'expired'
    else:
        av = 'active'
    return {'id': t.id, 'title': t.title, 'description': t.description, 'subjectName': t.subject.name,
            'teacherName': t.teacher.first_name + ' ' + t.teacher.last_name,
            'questionCount': t.questions.count(), 'durationMinutes': t.duration_minutes,
            'maxAttempts': t.max_attempts, 'completedAttempts': done,
            'inProgressAttemptId': active.id if active else None, 'startsAt': t.starts_at,
            'endsAt': t.ends_at, 'availability': av,
            'canStart': av == 'active' and (active is not None or done < t.max_attempts)}


# ---------------------------------------------------------------- health / public
@require_http_methods(["GET", "HEAD"])
def health(request):
    return JsonResponse({"status": "ok"})


@api_view(['GET'])
def public_bootstrap(r):
    bootstrap_data()
    return Response({
        'classes': list(SchoolClass.objects.filter(is_active=True).values('id', 'name', 'grade_level', 'section')),
        'subjects': list(Subject.objects.filter(is_active=True).values('id', 'name', 'description')),
        'schoolName': Setting.objects.get(key='school_name').value})


# ---------------------------------------------------------------- auth
@api_view(['GET'])
def admin_status(r):
    return Response({'configured': User.objects.filter(role='admin').exists(),
                     'envManaged': bool(os.getenv('ADMIN_PASSWORD'))})


@api_view(['POST'])
def admin_claim(r):
    if User.objects.filter(role='admin').exists():
        return err('Administrator paroli allaqachon o‘rnatilgan.', 409)
    p = str(r.data.get('password', ''))
    if len(p) < 8:
        return err('Parol kamida 8 ta belgidan iborat bo‘lishi kerak.')
    u = User(username='admin', role='admin', full_name='Administrator', password_hash=make_password(p))
    u.save()
    return Response({'token': token_for(u), 'user': user_payload(u)})


@api_view(['POST'])
def admin_login(r):
    p = str(r.data.get('password', ''))
    u = User.objects.filter(role='admin', is_active=True).first()
    if not u or not check_password(p, u.password_hash):
        return err('Administrator paroli noto‘g‘ri.', 401)
    return Response({'token': token_for(u), 'user': user_payload(u)})


@api_view(['POST'])
@permission_classes([])
def teacher_register(r):
    username = str(r.data.get('username', '')).strip().lower()
    password = str(r.data.get('password', ''))
    full_name = str(r.data.get('fullName', '')).strip()
    class_id = r.data.get('classId')
    subject_id = r.data.get('subjectId')

    if not username or len(username) < 3:
        return err('Login kamida 3 ta belgidan iborat bo‘lsin.')

    if len(password) < 8:
        return err('Parol kamida 8 ta belgidan iborat bo‘lsin.')

    if not full_name:
        return err('Ism-familiyani kiriting.')

    if User.objects.filter(username=username).exists():
        return err('Bu login band.')

    try:
        cls = SchoolClass.objects.get(id=class_id, is_active=True)
        subj = Subject.objects.get(id=subject_id, is_active=True)
    except (SchoolClass.DoesNotExist, Subject.DoesNotExist, ValueError, TypeError):
        return err('Sinf yoki fan noto‘g‘ri tanlangan.')

    parts = full_name.split()

    with transaction.atomic():
        user = User(
            username=username,
            role='teacher',
            full_name=full_name,
            is_active=True,
            is_approved=False
        )
        user.set_password(password)
        user.save()

        Teacher.objects.create(
            user=user,
            first_name=parts[0],
            last_name=' '.join(parts[1:]) or parts[0],
            subject_names=[subj.name],
            assigned_classes=[cls.name]
        )

    return Response({
        'registered': True,
        'message': 'Ro‘yxatdan o‘tildi. Admin tasdiqlashini kuting.'
    }, status=201)


@api_view(['POST'])
def teacher_login(r):
    username = str(r.data.get('username', '')).strip().lower()
    password = str(r.data.get('password', ''))

    u = User.objects.filter(username=username, role='teacher').first()

    if not u or not check_password(password, u.password_hash):
        return err('Login yoki parol noto‘g‘ri.', 401)

    if not u.is_active:
        return err('Hisobingiz bloklangan.', 403)

    if not u.is_approved:
        return err('Hisobingiz hali administrator tomonidan tasdiqlanmagan.', 403)

    return Response({
        'token': token_for(u),
        'user': user_payload(u)
    })
@api_view(['POST'])
def student_login(r):
    fn = str(r.data.get('firstName', '')).strip()
    ln = str(r.data.get('lastName', '')).strip()
    code = str(r.data.get('studentCode', '')).strip().upper()
    try:
        cls = SchoolClass.objects.get(id=r.data.get('classId'), is_active=True)
    except Exception:
        return err('Tanlangan sinf topilmadi.')
    if len(fn) < 2 or len(ln) < 2:
        return err('Ism va familiyani kiriting.')
    st = Student.objects.filter(student_code__iexact=code).first() if code else None
    if st and (st.first_name.lower() != fn.lower() or st.last_name.lower() != ln.lower()
               or st.school_class_id != cls.id):
        return err('O‘quvchi kodi boshqa o‘quvchiga tegishli.', 403)
    if not st:
        st = Student.objects.filter(first_name__iexact=fn, last_name__iexact=ln, school_class=cls).first()
    if st and code and st.student_code != code:
        return err('O‘z individual kodingizni kiriting yoki kod maydonini bo‘sh qoldiring.', 403)
    if not st:
        code = code or 'STS-' + ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))
        u = User(username='student_' + secrets.token_hex(6), role='student', full_name=fn + ' ' + ln,
                 password_hash=make_password(secrets.token_urlsafe(24)))
        u.save()
        st = Student.objects.create(user=u, first_name=fn, last_name=ln, school_class=cls, student_code=code)
    locked_until = _student_login_locked(st.id)
    if locked_until:
        retry_after = max(1, int((locked_until - timezone.now()).total_seconds()))
        return Response({
            'error': f'Login {_student_login_lock_minutes()} daqiqaga yopilgan. {locked_until.strftime("%H:%M")} da qayta urinib ko‘ring.',
            'lockedUntil': locked_until.isoformat(),
            'retryAfterSeconds': retry_after,
        }, status=423)
    u = st.user
    return Response({'token': token_for(u), 'user': user_payload(u)})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def auth_me(r):
    u = current_user(r)
    return Response({'user': user_payload(u)})


# ---------------------------------------------------------------- student
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def student_tests(r):
    u = actor(r, 'student')
    if not u:
        return err('Faqat o‘quvchi uchun.', 403)
    st = Student.objects.get(user=u)
    ts = Test.objects.filter(school_class=st.school_class, status__in=['active', 'scheduled']).select_related(
        'subject', 'teacher')
    return Response({'tests': [test_card(t, st) for t in ts if t.questions.exists()]})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def start_test(r, test_id):
    u = actor(r, 'student')
    if not u:
        return err('Ruxsat yo‘q.', 403)
    st = Student.objects.get(user=u)
    locked_until = _student_login_locked(st.id)
    if locked_until:
        retry_after = max(1, int((locked_until - timezone.now()).total_seconds()))
        return Response({
            'error': f'Login {_student_login_lock_minutes()} daqiqaga yopilgan. {locked_until.strftime("%H:%M")} da qayta urinib ko‘ring.',
            'lockedUntil': locked_until.isoformat(),
            'retryAfterSeconds': retry_after,
        }, status=423)
    try:
        t = Test.objects.select_related('teacher', 'subject').get(id=test_id, school_class=st.school_class)
    except Exception:
        return err('Ushbu sinf uchun test topilmadi.', 404)
    if (t.status not in ['active', 'scheduled'] or (t.starts_at and t.starts_at > timezone.now())
            or (t.ends_at and t.ends_at < timezone.now())):
        return err('Test hozir faol emas.', 403)
    attempts = list(Attempt.objects.filter(test=t, student=st).order_by('-id'))
    a = next((x for x in attempts if x.status == 'in_progress' and x.expires_at > timezone.now()), None)
    if not a:
        if sum(1 for x in attempts if x.status != 'in_progress' or x.expires_at <= timezone.now()) >= t.max_attempts:
            return err('Urinishlar soni tugagan.', 403)
        a = Attempt.objects.create(test=t, student=st, attempt_number=len(attempts) + 1,
                                   expires_at=timezone.now() + timedelta(minutes=t.duration_minutes))
    questions = []
    saved = []
    for q in t.questions.prefetch_related('options').order_by('order_index', 'id'):
        questions.append({'id': q.id, 'orderIndex': q.order_index, 'questionType': q.question_type,
                          'questionText': q.question_text, 'points': q.points,
                          'options': [{'id': o.id, 'optionText': o.option_text, 'orderIndex': o.order_index}
                                      for o in q.options.all()]})
    for an in a.answers.all():
        saved.append({'questionId': an.question_id, 'selectedOptionIds': an.selected_option_ids,
                      'textAnswer': an.text_answer, 'isFlagged': an.is_flagged})
    return Response({
        'attemptId': a.id, 'expiresAt': a.expires_at, 'serverNow': timezone.now(),
        'test': {'id': t.id, 'title': t.title, 'description': t.description, 'subjectName': t.subject.name,
                 'teacherName': t.teacher.first_name + ' ' + t.teacher.last_name,
                 'durationMinutes': t.duration_minutes, 'questionCount': len(questions)},
        'questions': questions,
        'savedAnswers': {str(x['questionId']): {'selectedOptionIds': x['selectedOptionIds'],
                                                'textAnswer': x['textAnswer'],
                                                'isFlagged': x['isFlagged']} for x in saved}})


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def save_answer(r, attempt_id):
    u = actor(r, 'student')
    try:
        a = Attempt.objects.get(id=attempt_id, student__user=u)
    except Exception:
        return err('Urinishga kirish huquqi yo‘q.', 403)
    if a.status != 'in_progress':
        return err('Test yakunlangan.', 409)
    if a.expires_at + timedelta(seconds=10) < timezone.now():
        grade_attempt(a)
        return err('Ajratilgan vaqt tugadi.', 409)
    try:
        q = Question.objects.get(id=r.data.get('questionId'), test=a.test)
    except Exception:
        return err('Savol topilmadi.')
    ids = r.data.get('selectedOptionIds', [])
    ids = [int(x) for x in ids if str(x).isdigit()]
    StudentAnswer.objects.update_or_create(attempt=a, question=q, defaults={
        'selected_option_ids': ids, 'text_answer': str(r.data.get('textAnswer', ''))[:1000],
        'is_flagged': bool(r.data.get('isFlagged'))})
    return Response({'saved': True})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def submit_attempt(r, attempt_id):
    u = actor(r, 'student')
    try:
        a = Attempt.objects.get(id=attempt_id, student__user=u)
    except Exception:
        return err('Urinish topilmadi.', 403)
    grade_attempt(a)
    result = TestResult.objects.get(attempt=a)
    lock_minutes = _student_login_lock_minutes()
    locked_until = timezone.now() + timedelta(minutes=lock_minutes)
    Setting.objects.update_or_create(
        key=_student_login_lock_key(a.student_id),
        defaults={'value': locked_until.isoformat()},
    )
    return Response({'success': True, 'message': 'Test muvaffaqiyatli yakunlandi.',
                     'loginLockMinutes': lock_minutes, 'loginLockedUntil': locked_until.isoformat(),
                     'result': {'totalQuestions': result.total_questions, 'correctCount': result.correct_count,
                                'wrongCount': result.wrong_count, 'earnedPoints': result.earned_points,
                                'maxPoints': result.max_points, 'percentage': result.percentage,
                                'grade': result.grade, 'timeSpentSeconds': result.time_spent_seconds}})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def violation(r, attempt_id):
    u = actor(r, 'student')
    try:
        a = Attempt.objects.get(id=attempt_id, student__user=u)
    except Exception:
        return err('Urinish topilmadi.', 403)
    Violation.objects.create(attempt=a, test=a.test, student=a.student, teacher=a.test.teacher,
                             event_type=str(r.data.get('eventType', 'tab_hidden')),
                             details=str(r.data.get('details', ''))[:500])
    return Response({'saved': True})


# ---------------------------------------------------------------- teacher helpers
def teacher_required(r):
    u = actor(r, 'teacher')
    if not u:
        return None, None
    try:
        return u, Teacher.objects.get(user=u)
    except Teacher.DoesNotExist:
        return None, None


def test_json(t):
    return {'id': t.id, 'teacher_id': t.teacher_id, 'subject_id': t.subject_id, 'class_id': t.school_class_id,
            'title': t.title, 'description': t.description, 'duration_minutes': t.duration_minutes,
            'max_attempts': t.max_attempts, 'starts_at': t.starts_at, 'ends_at': t.ends_at,
            'status': t.status, 'subject_name': t.subject.name, 'class_name': t.school_class.name,
            'teacher_name': t.teacher.first_name + ' ' + t.teacher.last_name,
            'question_count': t.questions.count(),
            'submission_count': TestResult.objects.filter(test=t).count(), 'created_at': t.created_at}


def teacher_tests(r):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    return Response({'tests': [test_json(x) for x in Test.objects.filter(teacher=t).select_related(
        'subject', 'school_class', 'teacher').order_by('-created_at')]})


def teacher_test_detail(r, pk):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    try:
        x = Test.objects.get(id=pk, teacher=t)
    except Exception:
        return err('Test topilmadi.', 404)
    qs = []
    for q in x.questions.prefetch_related('options').order_by('order_index', 'id'):
        qs.append({'id': q.id, 'orderIndex': q.order_index, 'questionType': q.question_type,
                   'questionText': q.question_text, 'points': q.points,
                   'correctTextAnswer': q.correct_text_answer,
                   'options': [{'id': o.id, 'optionText': o.option_text, 'isCorrect': o.is_correct,
                                'orderIndex': o.order_index} for o in q.options.all()]})
    return Response({'test': test_json(x), 'questions': qs})


def save_test(r, pk=None):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    d = r.data
    try:
        subj = Subject.objects.get(id=d.get('subjectId'))
        cls = SchoolClass.objects.get(id=d.get('classId'))
    except Exception:
        return err('Fan yoki sinf topilmadi.')
    questions = d.get('questions', [])
    if not str(d.get('title', '')).strip() or not questions:
        return err('Test nomi va kamida bitta savol majburiy.')
    with transaction.atomic():
        if pk:
            try:
                x = Test.objects.get(id=pk, teacher=t)
            except Exception:
                return err('Test topilmadi.', 404)
        else:
            x = Test(teacher=t)
        x.subject = subj
        x.school_class = cls
        x.title = str(d['title'])[:200]
        x.description = str(d.get('description', ''))[:1000]
        x.duration_minutes = max(1, min(300, int(d.get('durationMinutes') or 30)))
        x.max_attempts = max(1, min(20, int(d.get('maxAttempts') or 1)))
        x.status = d.get('status') if d.get('status') in ['draft', 'scheduled', 'active'] else 'draft'
        x.starts_at = d.get('startsAt') or None
        x.ends_at = d.get('endsAt') or None
        x.save()
        x.questions.all().delete()
        for i, q in enumerate(questions):
            qq = Question.objects.create(test=x, order_index=i, question_type=q.get('questionType', 'single_choice'),
                                         question_text=str(q.get('questionText', '')),
                                         points=max(1, int(q.get('points', 1))),
                                         correct_text_answer=str(q.get('correctTextAnswer', '')))
            for j, o in enumerate(q.get('options', [])):
                AnswerOption.objects.create(question=qq, option_text=str(o.get('optionText', '')),
                                            is_correct=bool(o.get('isCorrect')), order_index=j)
    return Response({'testId': x.id})


def _dash_payload(t):
    tests = Test.objects.filter(teacher=t)
    results = TestResult.objects.filter(teacher=t)
    avg = round(results.aggregate(v=Avg('percentage'))['v'] or 0, 1)
    participants = results.values('student').distinct().count()
    class_stats = []
    for row in results.values('school_class__name').annotate(avg=Avg('percentage'), cnt=Count('id')):
        a = round(row['avg'] or 0, 1)
        class_stats.append({'class_name': row['school_class__name'], 'avg_percentage': a,
                            'submissions': row['cnt']})
    grades = [{'grade': g, 'count': results.filter(grade=g).count()} for g in ['5', '4', '3', '2']]
    return {
        'stats': {'totalTests': tests.count(), 'activeTests': tests.filter(status='active').count(),
                  'archivedTests': tests.filter(status='archived').count(),
                  'finishedTests': results.values('test').distinct().count(),
                  'totalStudents': participants, 'totalParticipants': participants,
                  'totalSubmissions': results.count(), 'averagePercentage': avg, 'avgPercentage': avg},
        'recentTests': [test_json(x) for x in tests.select_related('subject', 'school_class', 'teacher').order_by(
            '-created_at')[:5]],
        'classStats': class_stats,
        'gradeDistribution': grades,
    }




def _parse_json_content(content: str):
    content = (content or '').strip()
    if content.startswith('```'):
        content = content.strip('`')
        if content.lower().startswith('json'):
            content = content[4:].strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        start = content.find('{')
        end = content.rfind('}')
        if start != -1 and end != -1 and end > start:
            return json.loads(content[start:end + 1])
        raise


def _retry_after_seconds(detail: str, exc=None) -> float:
    match = re.search(r'try again in ([0-9.]+)(ms|s)', detail or '')
    if match:
        value = float(match.group(1))
        return (value / 1000.0 if match.group(2) == 'ms' else value) + 0.1
    if exc is not None and exc.headers.get('Retry-After'):
        try:
            return float(exc.headers.get('Retry-After'))
        except (TypeError, ValueError):
            pass
    return float(os.getenv('GROQ_RETRY_SLEEP_SECONDS', '60'))


def _split_text_chunks(text: str, max_chars: int = 2000):
    chunks = []
    current = ''
    for line in (text or '').splitlines():
        while len(line) > max_chars:
            head = line[:max_chars]
            line = line[max_chars:]
            if current:
                chunks.append(current)
                current = ''
            chunks.append(head)
        if current and len(current) + 1 + len(line) > max_chars:
            chunks.append(current)
            current = line
        else:
            current = current + ('\n' if current else '') + line
    if current:
        chunks.append(current)
    return chunks or [text]


def _fallback_json_from_text(source_text: str):
    questions = []
    current = None
    for line in (source_text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        question_match = re.match(r'^\d{1,3}\.\s*(?!\d)\S', line)
        if question_match:
            if current:
                questions.append(current)
            current = {'questionText': line, 'options': [], 'correct_index': None, 'questionType': 'single_choice'}
            continue
        option_match = re.match(r'^([A-Ea-eA-Яа-я])\s*[).]\s*(.+)', line)
        if current is not None and option_match:
            current['options'].append(option_match.group(2).strip())
            continue
        if current is not None:
            current['questionText'] += ' ' + line
    if current:
        questions.append(current)
    for question in questions:
        if len(question['options']) < 2:
            question['questionType'] = 'text'
            question['options'] = []
    return {'title': '', 'questions': questions, 'warnings': ['AI JSON xatosi sababli fayl matni oddiy bo‘laklarga ajratildi. To‘g‘ri javoblarni qo‘lda belgilang.']}


def _gemini_generate_json(system_prompt: str, source_text: str, api_key: str):
    model = (os.getenv('GEMINI_MODEL', '') or 'gemini-2.0-flash').strip()
    base_url = (os.getenv('GEMINI_API_URL', '') or 'https://generativelanguage.googleapis.com/v1beta').rstrip('/')
    url = f"{base_url}/models/{model}:generateContent?key={api_key}"
    full_prompt = system_prompt + "\n\nQuyidagi Word hujjati matnidan test savollarini ajrat (faqat JSON):\n\n" + source_text
    payload = {
        'contents': [{'parts': [{'text': full_prompt}]}],
        'generationConfig': {'temperature': 0, 'maxOutputTokens': 8192, 'responseMimeType': 'application/json'},
    }
    try:
        req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                      headers={'Content-Type': 'application/json', 'User-Agent': 'school-test-system/1.0'}, method='POST')
        with urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        candidates = data.get('candidates') or []
        if not candidates:
            raise ValueError('Gemini javob bermadi.')
        parts = (candidates[0].get('content') or {}).get('parts') or []
        raw = ''.join(p.get('text', '') for p in parts if isinstance(p, dict))
        if not raw.strip():
            raise ValueError('Gemini bo\'sh javob qaytardi.')
        return _parse_json_content(raw)
    except HTTPError as exc:
        try:
            detail = exc.read().decode('utf-8')[:400]
        except Exception:
            detail = ''
        raise ValueError('Gemini xatosi: ' + (detail or str(exc)))
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError('Gemini bilan ulanishda xatolik: ' + str(exc)[:300])


def _groq_verify_json(system_prompt: str, gemini_json_text: str, api_key: str):
    model = (getattr(settings, 'GROQ_MODEL', '') or os.getenv('GROQ_MODEL', '') or 'openai/gpt-oss-120b').strip()
    url = (getattr(settings, 'GROQ_API_URL', '') or os.getenv('GROQ_API_URL', '') or 'https://api.groq.com/openai/v1/chat/completions').strip()
    try:
        max_tokens = max(256, int(os.getenv('GROQ_MAX_TOKENS', '2048')))
    except (TypeError, ValueError):
        max_tokens = 2048
    verify_prompt = (
        "Quyidagi JSON test savollari to'plamini tekshir va to'g'rila. Agar variantlar bitta matnga yopishgan bo'lsa, alohida options massiviga ajrat. "
        "Faqat to'g'ri JSON qaytar (title, questions, warnings). Boshqa matn yozma.\n\nJSON:\n" + gemini_json_text
    )
    payload = {
        'model': model,
        'temperature': 0,
        'max_tokens': max_tokens,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': verify_prompt},
        ]
    }
    try:
        req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                      headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json',
                               'Accept': 'application/json', 'User-Agent': 'school-test-system/1.0'}, method='POST')
        with urlopen(req, timeout=90) as resp:
            ai_data = json.loads(resp.read().decode('utf-8'))
        raw = ai_data['choices'][0]['message']['content']
        return _parse_json_content(raw)
    except Exception:
        return None


def _drafts_from_source_questions(source_questions) -> list:
    drafts = []
    for item in source_questions[:80]:
        if not isinstance(item, dict):
            continue
        question_text = str(item.get('questionText') or '').strip()
        if not question_text:
            continue
        kind = item.get('questionType')
        if kind not in ['single_choice', 'multiple_choice', 'true_false', 'text']:
            kind = 'single_choice'
        raw_options = item.get('options') or []
        if isinstance(raw_options, str):
            raw_options = [raw_options]
        elif not isinstance(raw_options, list):
            raw_options = []
        options = []
        correct_index = item.get('correct_index')
        for option in raw_options[:8]:
            option_text = str(option or '').strip()
            if not option_text:
                continue
            # If AI returned "A) foo B) bar" inside one element, split it
            parts = _split_inline_options_blob(option_text)
            if len(parts) >= 2:
                for ptxt in parts:
                    options.append({'optionText': ptxt, 'isCorrect': False})
            else:
                options.append({'optionText': option_text, 'isCorrect': False})
        # Apply correct_index if valid
        if isinstance(correct_index, int) and not isinstance(correct_index, bool) and 0 <= correct_index < len(options):
            for i, o in enumerate(options):
                o['isCorrect'] = (i == correct_index)
        if kind in ['single_choice', 'multiple_choice'] and len(options) < 2:
            kind = 'text'
            options = []
        correct_text = str(item.get('correct_text_answer') or '').strip()
        if kind == 'true_false' and isinstance(correct_index, int) and 0 <= correct_index <= 1 and len(options) >= 2:
            # try to infer from options if possible; otherwise keep as is
            if options and options[0].get('isCorrect'):
                correct_text = 'ha'
            elif len(options) > 1 and options[1].get('isCorrect'):
                correct_text = 'yoq'
            else:
                correct_text = correct_text or ('ha' if correct_index == 0 else 'yoq')
        drafts.append({
            'questionType': kind,
            'questionText': question_text,
            'points': 1,
            'correctTextAnswer': correct_text,
            'options': options
        })
    return drafts


_WORD_JOBS = {}
_WORD_JOBS_LOCK = threading.Lock()


def _word_job_set(job_id: str, **values) -> None:
    with _WORD_JOBS_LOCK:
        job = _WORD_JOBS.get(job_id)
        if job is not None:
            job.update(values)


def _run_word_import_job(job_id: str, system_prompt: str, source_text: str, fallback_title: str) -> None:
    try:
        gemini_key = (os.getenv('GEMINI_API_KEY', '') or '').strip()
        groq_key = (getattr(settings, 'GROQ_API_KEY', '') or os.getenv('GROQ_API_KEY', '') or '').strip()
        warnings = []
        ai_title = ''
        if not gemini_key:
            _word_job_set(job_id, status='error', error="GEMINI_API_KEY sozlanmagan (.env ga qo'shing).")
            return
        _word_job_set(job_id, chunksTotal=1, chunksDone=0)
        try:
            parsed = _gemini_generate_json(system_prompt, source_text, gemini_key)
        except Exception as exc:
            _word_job_set(job_id, status='error', error=str(exc))
            return
        if not isinstance(parsed, dict):
            _word_job_set(job_id, status='error', error="Gemini noto'g'ri format qaytardi.")
            return
        ai_title = str(parsed.get('title') or '').strip()
        chunk_warnings = parsed.get('warnings') or []
        if isinstance(chunk_warnings, list):
            warnings.extend([str(w) for w in chunk_warnings])
        if groq_key:
            try:
                groq_out = _groq_verify_json(system_prompt, json.dumps(parsed, ensure_ascii=False), groq_key)
                if isinstance(groq_out, dict) and groq_out.get('questions'):
                    parsed = groq_out
                    gw = groq_out.get('warnings') or []
                    if isinstance(gw, list):
                        warnings.extend([str(w) for w in gw])
                    warnings.append("Groq tekshiruvi qo'llandi.")
                else:
                    warnings.append("Groq tekshiruvi o'tkazib yuborildi (javob yaroqsiz).")
            except Exception:
                warnings.append("Groq tekshiruvi o'tkazib yuborildi.")
        else:
            warnings.append("GROQ_API_KEY yo'q: faqat Gemini natijasi ishlatiladi.")
        source_questions = parsed.get('questions') or []
        if not isinstance(source_questions, list):
            source_questions = []
        drafts = _drafts_from_source_questions(source_questions)
        _word_job_set(job_id, chunksDone=1)
        if not drafts:
            _word_job_set(job_id, status='error', error='Hujjatdan yaroqli savollar ajratilmadi.', questions=[], count=0)
            return
        if any((not any(opt.get('isCorrect') for opt in q.get('options', []))) and q.get('questionType') in ['single_choice', 'multiple_choice'] for q in drafts):
            warnings.append("Ayrim savollarning to'g'ri javobi aniq emas. Qo'lda belgilang.")
        _word_job_set(
            job_id,
            status='ready',
            title=(ai_title or fallback_title or 'Word fayldan test')[:200],
            questions=drafts,
            warnings=[str(w)[:300] for w in warnings[:12]],
            count=len(drafts),
        )
    except Exception as exc:
        _word_job_set(job_id, status='error', error=str(exc))


# ---------------------------------------------------------------- Word document -> AI question drafts
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def teacher_import_word(r):
    u, teacher = teacher_required(r)
    if not u or not teacher:
        return err('Ruxsat yo‘q.', 403)

    uploaded = r.FILES.get('file')
    if not uploaded:
        return err('Word fayl tanlanmagan.')
    if not uploaded.name.lower().endswith('.docx'):
        return err('Hozircha faqat .docx formatidagi Word fayllari qo‘llab-quvvatlanadi.')
    if uploaded.size > 15 * 1024 * 1024:
        return err('Fayl hajmi 15 MB dan oshmasligi kerak.')

    api_key = (getattr(settings, 'GROQ_API_KEY', '') or os.getenv('GROQ_API_KEY', '')).strip()
    if not api_key:
        return err('AI xizmati sozlanmagan. Administrator `GROQ_API_KEY`ni qo‘shishi kerak.', 503)

    try:
        document = Document(BytesIO(uploaded.read()))
        chunks = [p.text.strip() for p in document.paragraphs if p.text.strip()]
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                line = ' | '.join(value for value in cells if value)
                if line:
                    chunks.append(line)
        source_text = '\n'.join(chunks).strip()
    except Exception:
        return err('Word faylni o‘qib bo‘lmadi. Fayl buzilmagan .docx ekanini tekshiring.')

    if len(source_text) < 30:
        return err('Hujjat ichidan yetarli matn topilmadi.')
    if len(source_text) > 70000:
        source_text = source_text[:70000]

    system_prompt = """Sen maktab test hujjatlarini strukturaga ajratuvchi yordamchisan.
Faqat hujjatda bor savollarni ajrat. Yangi savol yoki variant to'qima.

MUHIM QOIDALAR:
- Har bir savol uchun "options" alohida massivda bo'lsin. Variantlarni bitta matnga yopishtirma. Masalan "A) ... B) ..." bitta element bo'lmasin; har biri alohida: ["A) ...", "B) ..."] yoki faqat matnlar.
- Wordda variantlar bir qatorda, bir nechta bo'shliq bilan yoki ketma-ket yozilgan bo'lsa ham, ularni alohida optionlarga ajrat.
- Javob kaliti aniq bo'lsa (A/B/C/D, "Javob: A", belgilangan) correct_index = 0-based (options ro'yxati tartibida). Yo'q bo'lsa null va warnings ga "To'g'ri javobni qo'lda belgilang" degan izoh qo'sh.
- Matn va tartibni asl tilida saqla. Eng ko'pi 80 ta savol.
- Faqat JSON qaytar:
{"title":"","questions":[{"questionText":"...","options":["...","..."],"correct_index":null,"questionType":"single_choice"}],"warnings":[]}
questionType: single_choice | multiple_choice | true_false | text."""

    model = (getattr(settings, 'GROQ_MODEL', '') or os.getenv('GROQ_MODEL', '') or 'openai/gpt-oss-120b').strip()
    url = (getattr(settings, 'GROQ_API_URL', '') or os.getenv('GROQ_API_URL', '') or 'https://api.groq.com/openai/v1/chat/completions').strip()
    fallback_title = uploaded.name.rsplit('.', 1)[0]
    job_id = secrets.token_hex(16)

    with _WORD_JOBS_LOCK:
        _WORD_JOBS[job_id] = {
            'id': job_id,
            'userId': u.id,
            'status': 'processing',
            'title': fallback_title[:200],
            'questions': [],
            'warnings': [],
            'count': 0,
            'chunksDone': 0,
            'chunksTotal': 0,
            'error': None,
        }

    worker = threading.Thread(
        target=_run_word_import_job,
        args=(job_id, system_prompt, source_text, fallback_title),
        daemon=True,
    )
    worker.start()

    return Response({
        'jobId': job_id,
        'status': 'processing',
        'statusUrl': f'/api/teacher/import-word/{job_id}',
        'questions': [],
        'warnings': [],
        'count': 0,
    }, status=202)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_import_word_status(r, job_id):
    u, teacher = teacher_required(r)
    if not u or not teacher:
        return err('Ruxsat yo‘q.', 403)
    with _WORD_JOBS_LOCK:
        job = _WORD_JOBS.get(job_id)
        if not job or job.get('userId') != u.id:
            return err('Job topilmadi.', 404)
        return Response(dict(job))

# ---------------------------------------------------------------- teacher endpoints
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_meta(r):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    return Response({
        'teacher': user_payload(u),
        'classes': list(SchoolClass.objects.filter(is_active=True).values('id', 'name', 'grade_level', 'section')),
        'subjects': list(Subject.objects.filter(is_active=True).values('id', 'name', 'description')),
        'schoolName': Setting.objects.get(key='school_name').value})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_dashboard(r):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    return Response(_dash_payload(t))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_stats(r):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    data = _dash_payload(t)
    test_stats = []
    for x in Test.objects.filter(teacher=t).select_related('subject', 'school_class'):
        rs = TestResult.objects.filter(test=x)
        agg = rs.aggregate(a=Avg('percentage'), mn=Min('percentage'), mx=Max('percentage'))
        test_stats.append({
            'id': x.id,
            'title': x.title,
            'subject_name': x.subject.name,
            'class_name': x.school_class.name,
            'submissions': rs.count(),
            'avg_percentage': round(agg['a'] or 0, 1),
            'min_percentage': agg['mn'],
            'max_percentage': agg['mx'],
            'grade_5': rs.filter(grade='5').count(),
            'grade_4': rs.filter(grade='4').count(),
            'grade_3': rs.filter(grade='3').count(),
            'grade_2': rs.filter(grade='2').count(),
        })
    qa = []
    for row in StudentAnswer.objects.filter(question__test__teacher=t).values(
            'question_id', 'question__question_text', 'question__test__title').annotate(
            total=Count('id'), correct=Count('id', filter=Q(is_correct=True))):
        qa.append({'id': row['question_id'],
                   'question_text': row['question__question_text'],
                   'test_title': row['question__test__title'],
                   'total_answers': row['total'],
                   'correct_answers': row['correct']})
    qa.sort(key=lambda x: (x['correct_answers'] / x['total_answers']) if x['total_answers'] else 1)
    data['testStats'] = test_stats
    data['questionAccuracy'] = qa
    return Response(data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_tests_list(r):
    return teacher_tests(r)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def teacher_tests_root(r):
    return teacher_tests(r) if r.method == 'GET' else save_test(r)


@api_view(['GET', 'PUT', 'DELETE', 'PATCH'])
@permission_classes([IsAuthenticated])
def teacher_test_item(r, pk):
    if r.method == 'GET':
        return teacher_test_detail(r, pk)
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    try:
        x = Test.objects.get(id=pk, teacher=t)
    except Exception:
        return err('Test topilmadi.', 404)
    if r.method == 'PUT':
        return save_test(r, pk)
    if r.method == 'DELETE':
        x.delete()
        return Response({'deleted': True})
    x.status = r.data.get('status', x.status)
    x.save()
    return Response({'updated': True})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_results(r):
    u, t = teacher_required(r)
    if not u or not t:
        return err('Ruxsat yo‘q.', 403)

    rows = (
        TestResult.objects
        .filter(teacher=t)
        .select_related(
            'student',
            'school_class',
            'test',
            'test__subject',
            'attempt',
        )
        .annotate(violation_count=Count('attempt__violation'))
    )

    # Eski va yangi frontend parametr nomlarini qo‘llab-quvvatlaymiz.
    filter_specs = (
        (('classId', 'class_id'), 'school_class_id', 'Sinf'),
        (('subjectId', 'subject_id'), 'test__subject_id', 'Fan'),
        (('testId', 'test_id'), 'test_id', 'Test'),
    )

    for param_names, model_field, label in filter_specs:
        raw_value = None
        for param_name in param_names:
            if param_name in r.query_params:
                raw_value = r.query_params.get(param_name)
                break

        if raw_value is None:
            continue

        raw_value = str(raw_value).strip()
        if raw_value.lower() in ('', 'all', 'none', 'null', 'undefined'):
            continue

        try:
            filter_id = int(raw_value)
        except (TypeError, ValueError):
            return err(f'{label} filtri uchun ID butun son bo‘lishi kerak.')

        if filter_id <= 0:
            return err(f'{label} filtri uchun ID musbat bo‘lishi kerak.')

        rows = rows.filter(**{model_field: filter_id})

    rows = rows.order_by('-submitted_at', '-id')

    result_items = []
    for x in rows:
        result_items.append({
            'id': x.id,
            'attempt_id': x.attempt_id,
            'test_id': x.test_id,
            'student_id': x.student_id,
            'total_questions': x.total_questions,
            'correct_count': x.correct_count,
            'wrong_count': x.wrong_count,
            'earned_points': x.earned_points,
            'max_points': x.max_points,
            'percentage': x.percentage,
            'grade': x.grade,
            'time_spent_seconds': x.time_spent_seconds,
            'submitted_at': x.submitted_at,
            'started_at': x.attempt.started_at,
            'first_name': x.student.first_name,
            'last_name': x.student.last_name,
            'student_code': x.student.student_code,
            'class_id': x.school_class_id,
            'class_name': x.school_class.name,
            'test_title': x.test.title,
            'subject_id': x.test.subject_id,
            'subject_name': x.test.subject.name,
            'violation_count': x.violation_count,
            'is_terminated': x.is_terminated,
            'attempt_status': x.attempt.status,
        })

    return Response({'results': result_items})


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
def teacher_result_update(r, pk):
    u, t = teacher_required(r)
    if not u or not t:
        return err('Faqat tizimga kirgan o‘qituvchi uchun.', 403)

    # Boshqa o‘qituvchining natijasi hech qachon query'dan olinmaydi.
    try:
        with transaction.atomic():
            result = (
                TestResult.objects
                .select_for_update()
                .select_related('student', 'test', 'school_class')
                .get(pk=pk, teacher=t)
            )

            old_values = {
                'correct_count': result.correct_count,
                'wrong_count': result.wrong_count,
                'percentage': result.percentage,
                'grade': result.grade,
                'earned_points': result.earned_points,
            }

            data = r.data

            correct_count = result.correct_count
            if 'correct_count' in data:
                raw_correct = data.get('correct_count')
                if isinstance(raw_correct, bool):
                    return err('To‘g‘ri javoblar soni butun son bo‘lishi kerak.')
                try:
                    correct_count = int(raw_correct)
                except (TypeError, ValueError, OverflowError):
                    return err('To‘g‘ri javoblar soni butun son bo‘lishi kerak.')

                if str(raw_correct).strip() != str(correct_count):
                    return err('To‘g‘ri javoblar soni butun son bo‘lishi kerak.')
                if not 0 <= correct_count <= result.total_questions:
                    return err(
                        f'To‘g‘ri javoblar soni 0 dan {result.total_questions} gacha bo‘lishi kerak.'
                    )

            percentage = Decimal(str(result.percentage))
            if 'percentage' in data:
                try:
                    percentage = Decimal(str(data.get('percentage')))
                except (InvalidOperation, TypeError, ValueError):
                    return err('Foiz son bo‘lishi kerak.')

                if not percentage.is_finite() or percentage < 0 or percentage > 100:
                    return err('Foiz 0 dan 100 gacha bo‘lishi kerak.')

            raw_grade = data.get('grade', None)
            if raw_grade in (None, ''):
                grade = (
                    '5' if percentage >= Decimal('86') else
                    '4' if percentage >= Decimal('71') else
                    '3' if percentage >= Decimal('56') else
                    '2'
                )
            else:
                grade = str(raw_grade).strip()
                if grade not in ('2', '3', '4', '5'):
                    return err('Baho faqat 2, 3, 4 yoki 5 bo‘lishi mumkin.')

            percentage_value = float(percentage.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP))
            earned_points = int(
                (Decimal(result.max_points) * Decimal(str(percentage_value)) / Decimal('100'))
                .quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            )

            result.correct_count = correct_count
            result.wrong_count = result.total_questions - correct_count
            result.percentage = percentage_value
            result.grade = grade
            result.earned_points = earned_points
            result.save(update_fields=[
                'correct_count',
                'wrong_count',
                'percentage',
                'grade',
                'earned_points',
            ])

            new_values = {
                'correct_count': result.correct_count,
                'wrong_count': result.wrong_count,
                'percentage': result.percentage,
                'grade': result.grade,
                'earned_points': result.earned_points,
            }

            if old_values != new_values:
                Activity.objects.create(
                    actor_role='teacher',
                    actor_name=u.full_name,
                    action='O‘quvchi test natijasi qo‘lda tahrirlandi',
                    target_type='TestResult',
                    target_id=str(result.id),
                    details=json.dumps({
                        'result_id': result.id,
                        'student_id': result.student_id,
                        'student_name': f'{result.student.first_name} {result.student.last_name}',
                        'test_id': result.test_id,
                        'test_title': result.test.title,
                        'old': old_values,
                        'new': new_values,
                        'note': (
                            'Bu qo‘lda kiritilgan natija tuzatishidir. '
                            'StudentAnswer yozuvlari o‘zgartirilmagan.'
                        ),
                    }, ensure_ascii=False, default=str),
                )

    except TestResult.DoesNotExist:
        # 404 javobi boshqa o‘qituvchining natijasi borligini ham oshkor qilmaydi.
        return err('Natija topilmadi yoki sizga tegishli emas.', 404)

    return Response({
        'updated': True,
        'result': {
            'id': result.id,
            'correct_count': result.correct_count,
            'wrong_count': result.wrong_count,
            'percentage': result.percentage,
            'grade': result.grade,
            'earned_points': result.earned_points,
        },
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_violations(r):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    return Response({'violations': [{
        'id': v.id, 'attempt_id': v.attempt_id, 'test_id': v.test_id, 'student_id': v.student_id,
        'teacher_id': v.teacher_id, 'event_type': v.event_type, 'details': v.details,
        'occurred_at': v.occurred_at, 'reviewed_by_teacher': v.reviewed_by_teacher,
        'first_name': v.student.first_name, 'last_name': v.student.last_name,
        'student_code': v.student.student_code, 'class_name': v.student.school_class.name,
        'test_title': v.test.title} for v in Violation.objects.filter(teacher=t).select_related(
        'student', 'test').order_by('-occurred_at')]})


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
def review_violation(r, pk):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo‘q.', 403)
    Violation.objects.filter(id=pk, teacher=t).update(reviewed_by_teacher=True)
    return Response({'updated': True})


@api_view(['GET', 'PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def teacher_student_login_lock(r):
    u, teacher = teacher_required(r)
    if not u or not teacher:
        return err('Ruxsat yo‘q.', 403)
    if r.method == 'GET':
        return Response({'studentLoginLockMinutes': _student_login_lock_minutes()})

    raw_minutes = r.data.get('studentLoginLockMinutes', r.data.get('minutes', _student_login_lock_minutes()))
    try:
        minutes = int(raw_minutes)
    except (TypeError, ValueError):
        return err('Daqiqa butun son bo‘lishi kerak.')
    if minutes < 0 or minutes > 1440:
        return err('Daqiqa 0 dan 1440 gacha bo‘lishi kerak.')
    Setting.objects.update_or_create(key='student_login_lock_minutes', defaults={'value': str(minutes)})
    log('teacher', u.full_name, 'update_student_login_lock', str(minutes))
    return Response({'studentLoginLockMinutes': minutes, 'updated': True})


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def teacher_profile(r):
    u, t = teacher_required(r)
    if not u or not t:
        return err('Ruxsat yo‘q.', 403)

    first_name = str(r.data.get('firstName', t.first_name)).strip()
    last_name = str(r.data.get('lastName', t.last_name)).strip()
    bio = str(r.data.get('bio', t.bio)).strip()
    phone = str(r.data.get('phone', t.phone)).strip()

    if len(first_name) < 2 or len(last_name) < 2:
        return err('Ism va familiya kamida 2 ta belgidan iborat bo‘lishi kerak.')

    current_password = str(r.data.get('currentPassword') or '')
    new_password = str(r.data.get('newPassword') or '')

    if current_password or new_password:
        if not current_password or not new_password:
            return err('Parolni almashtirish uchun joriy va yangi parolni kiriting.')
        if not check_password(current_password, u.password_hash):
            return err('Joriy parol noto‘g‘ri.', 403)
        if len(new_password) < 8:
            return err('Yangi parol kamida 8 ta belgidan iborat bo‘lishi kerak.')

    old_profile = {
        'first_name': t.first_name,
        'last_name': t.last_name,
        'phone': t.phone,
        'bio': t.bio,
        'password_changed': False,
    }

    with transaction.atomic():
        t.first_name = first_name
        t.last_name = last_name
        t.phone = phone
        t.bio = bio
        t.save(update_fields=['first_name', 'last_name', 'phone', 'bio'])

        u.full_name = f'{first_name} {last_name}'.strip()
        if new_password:
            u.password_hash = make_password(new_password)
            old_profile['password_changed'] = True
        u.save(update_fields=['full_name', 'password_hash'])

        new_profile = {
            'first_name': t.first_name,
            'last_name': t.last_name,
            'phone': t.phone,
            'bio': t.bio,
            'password_changed': bool(new_password),
        }

        if old_profile != new_profile:
            Activity.objects.create(
                actor_role='teacher',
                actor_name=u.full_name,
                action='O‘qituvchi profilini yangiladi',
                target_type='Teacher',
                target_id=str(t.id),
                details=json.dumps({
                    'old': old_profile,
                    'new': new_profile,
                }, ensure_ascii=False),
            )

    return Response({
        'success': True,
        'saved': True,
        'fullName': u.full_name,
        'firstName': t.first_name,
        'lastName': t.last_name,
        'phone': t.phone,
        'bio': t.bio,
    })


# ---------------------------------------------------------------- admin
def admin_guard(r):
    return actor(r, 'admin')


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def admin_dashboard(r):
    if not actor(r, 'admin'):
        return err('Ruxsat yo‘q.', 403)
    return Response({
        'stats': {'teachers': Teacher.objects.count(), 'tests': Test.objects.count(),
                  'activeTests': Test.objects.filter(status='active').count(),
                  'students': Student.objects.count(), 'submissions': TestResult.objects.count()},
        'testsBySubject': [{'subject_name': s.name, 'test_count': Test.objects.filter(subject=s).count()}
                           for s in Subject.objects.all()],
        'recentActivity': list(Activity.objects.order_by('-created_at').values()[:20])})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def admin_teachers(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)

    if r.method == 'POST':
        d = r.data
        full = ' '.join(str(d.get('fullName') or d.get('full_name') or '').split())
        first_name = str(d.get('firstName') or '').strip()
        last_name = str(d.get('lastName') or '').strip()

        if not first_name and not last_name:
            parts = full.split()
            first_name = parts[0] if parts else ''
            last_name = ' '.join(parts[1:])
        elif not first_name or not last_name:
            parts = full.split()
            first_name = first_name or (parts[0] if parts else '')
            last_name = last_name or (' '.join(parts[1:]) if len(parts) > 1 else '')

        full = f'{first_name} {last_name}'.strip()
        username = str(d.get('username') or 'teacher_' + secrets.token_hex(4)).strip().lower()
        password = str(d.get('password') or secrets.token_urlsafe(16))

        if len(first_name) < 2 or len(last_name) < 2:
            return err('O‘qituvchining ism va familiyasini to‘liq kiriting.')
        if len(username) < 3:
            return err('Login kamida 3 ta belgidan iborat bo‘lsin.')
        if User.objects.filter(username=username).exists():
            return err('Bu login band.')
        if len(password) < 8:
            return err('Parol kamida 8 ta belgidan iborat bo‘lsin.')

        subject_names = d.get('subjectNames', []) or []
        assigned_classes = d.get('assignedClasses', []) or []
        if not isinstance(subject_names, list) or not isinstance(assigned_classes, list):
            return err('Fanlar va sinflar ro‘yxat shaklida yuborilishi kerak.')

        with transaction.atomic():
            u = User(
                username=username,
                role='teacher',
                full_name=full,
                password_hash=make_password(password),
                is_active=bool(d.get('isActive', True)),
                is_approved=bool(d.get('isApproved', True)),
            )
            u.save()

            t = Teacher.objects.create(
                user=u,
                first_name=first_name,
                last_name=last_name,
                subject_names=[str(x).strip() for x in subject_names if str(x).strip()],
                assigned_classes=[str(x).strip() for x in assigned_classes if str(x).strip()],
                bio=str(d.get('bio') or '').strip(),
                phone=str(d.get('phone') or '').strip(),
            )

        return Response({'id': t.id, 'username': u.username}, status=201)

    return Response({
        'teachers': [
            {
                'id': t.id,
                'fullName': t.first_name + ' ' + t.last_name,
                'firstName': t.first_name,
                'lastName': t.last_name,
                'username': t.user.username,
                'subjectNames': t.subject_names,
                'assignedClasses': t.assigned_classes,
                'phone': t.phone,
                'bio': t.bio,
                'testCount': Test.objects.filter(teacher=t).count(),
                'isActive': t.user.is_active,
                'isApproved': t.user.is_approved,
            }
            for t in Teacher.objects.select_related('user').order_by('first_name', 'last_name')
        ]
    })


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def admin_teacher_item(r, pk):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)

    try:
        t = Teacher.objects.select_related('user').get(id=pk)
    except Teacher.DoesNotExist:
        return err('O‘qituvchi topilmadi.', 404)

    u = t.user

    if r.method == 'DELETE':
        u.delete()
        return Response({'deleted': True})

    d = r.data
    first_name = str(d.get('firstName', t.first_name)).strip()
    last_name = str(d.get('lastName', t.last_name)).strip()
    if len(first_name) < 2 or len(last_name) < 2:
        return err('Ism va familiya kamida 2 ta belgidan iborat bo‘lishi kerak.')

    username = str(d.get('username', u.username)).strip().lower()
    if len(username) < 3:
        return err('Login kamida 3 ta belgidan iborat bo‘lsin.')
    if User.objects.exclude(id=u.id).filter(username=username).exists():
        return err('Bu login band.')

    new_password = str(d.get('newPassword') or '')
    if new_password and len(new_password) < 8:
        return err('Yangi parol kamida 8 ta belgidan iborat bo‘lsin.')

    with transaction.atomic():
        t.first_name = first_name
        t.last_name = last_name
        if 'subjectNames' in d:
            values = d.get('subjectNames') or []
            if not isinstance(values, list):
                return err('Fanlar ro‘yxat shaklida yuborilishi kerak.')
            t.subject_names = [str(x).strip() for x in values if str(x).strip()]
        if 'assignedClasses' in d:
            values = d.get('assignedClasses') or []
            if not isinstance(values, list):
                return err('Sinflar ro‘yxat shaklida yuborilishi kerak.')
            t.assigned_classes = [str(x).strip() for x in values if str(x).strip()]
        if 'bio' in d:
            t.bio = str(d.get('bio') or '').strip()
        if 'phone' in d:
            t.phone = str(d.get('phone') or '').strip()

        u.username = username
        u.full_name = f'{first_name} {last_name}'.strip()
        if 'isActive' in d:
            u.is_active = bool(d.get('isActive'))
        if 'isApproved' in d:
            u.is_approved = bool(d.get('isApproved'))
        if new_password:
            u.password_hash = make_password(new_password)

        t.save()
        u.save()

    return Response({'saved': True})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def admin_classes(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    if r.method == 'POST':
        d = r.data
        name = str(d.get('name', '')).strip()
        SchoolClass.objects.create(name=name, grade_level=int(d.get('gradeLevel', 1)),
                                   section=str(d.get('section', 'A')))
        return Response({'created': True})
    return Response({'classes': [{
        'id': c.id, 'name': c.name, 'grade_level': c.grade_level, 'section': c.section,
        'is_active': c.is_active, 'student_count': Student.objects.filter(school_class=c).count(),
        'test_count': Test.objects.filter(school_class=c).count()} for c in SchoolClass.objects.all()]})


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def admin_class_item(r, pk):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    try:
        c = SchoolClass.objects.get(id=pk)
    except Exception:
        return err('Sinf topilmadi.', 404)
    if r.method == 'DELETE':
        c.is_active = False
        c.save()
        return Response({'deleted': True})
    c.name = r.data.get('name', c.name)
    c.grade_level = r.data.get('gradeLevel', c.grade_level)
    c.section = r.data.get('section', c.section)
    c.is_active = r.data.get('isActive', c.is_active)
    c.save()
    return Response({'saved': True})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def admin_subjects(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    if r.method == 'POST':
        Subject.objects.create(name=str(r.data.get('name', '')).strip(),
                               description=str(r.data.get('description', '')))
        return Response({'created': True})
    return Response({'subjects': [{
        'id': s.id, 'name': s.name, 'description': s.description, 'is_active': s.is_active,
        'test_count': Test.objects.filter(subject=s).count()} for s in Subject.objects.all()]})


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def admin_subject_item(r, pk):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    try:
        s = Subject.objects.get(id=pk)
    except Exception:
        return err('Fan topilmadi.', 404)
    if r.method == 'DELETE':
        s.is_active = False
        s.save()
        return Response({'deleted': True})
    s.name = r.data.get('name', s.name)
    s.description = r.data.get('description', s.description)
    s.is_active = r.data.get('isActive', s.is_active)
    s.save()
    return Response({'saved': True})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def admin_tests(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    return Response({'tests': [test_json(t) for t in Test.objects.select_related(
        'subject', 'school_class', 'teacher')]})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def admin_results(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    return Response({'results': [{
        'id': x.id, 'test_title': x.test.title, 'first_name': x.student.first_name,
        'last_name': x.student.last_name, 'class_name': x.school_class.name,
        'subject_name': x.test.subject.name, 'percentage': x.percentage, 'grade': x.grade,
        'submitted_at': x.submitted_at, 'correct_count': x.correct_count, 'wrong_count': x.wrong_count}
        for x in TestResult.objects.select_related('test', 'student', 'school_class')]})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def admin_students(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    return Response({'students': [{
        'id': s.id, 'first_name': s.first_name, 'last_name': s.last_name, 'student_code': s.student_code,
        'class_id': s.school_class_id, 'class_name': s.school_class.name}
        for s in Student.objects.select_related('school_class')]})


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def admin_student_item(r, pk):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    try:
        s = Student.objects.get(id=pk)
    except Exception:
        return err('O‘quvchi topilmadi.', 404)
    if r.method == 'DELETE':
        s.user.delete()
        return Response({'deleted': True})
    s.first_name = r.data.get('firstName', s.first_name)
    s.last_name = r.data.get('lastName', s.last_name)
    s.save()
    return Response({'saved': True})


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def admin_test_item(r, pk):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    try:
        t = Test.objects.get(id=pk)
    except Exception:
        return err('Test topilmadi.', 404)
    if r.method == 'DELETE':
        t.delete()
        return Response({'deleted': True})
    t.status = r.data.get('status', t.status)
    t.save()
    return Response({'saved': True})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def admin_activity(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    return Response({'activityLogs': list(Activity.objects.order_by('-created_at').values()[:100]),
                     'violationLogs': list(Violation.objects.order_by('-occurred_at').values()[:100])})


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def admin_settings(r):
    if not admin_guard(r):
        return err('Ruxsat yo‘q.', 403)
    if r.method == 'PUT':
        Setting.objects.update_or_create(
            key='school_name', defaults={'value': str(r.data.get('schoolName', 'SCHOOL TEST SYSTEM'))})
        p = r.data.get('newPassword')
        if p:
            u = User.objects.filter(role='admin').first()
            if u:
                u.password_hash = make_password(str(p))
                u.save()
        return Response({'saved': True})
    return Response({
        'schoolName': Setting.objects.get_or_create(key='school_name',
                                                    defaults={'value': 'SCHOOL TEST SYSTEM'})[0].value,
        'envManagedPassword': bool(os.getenv('ADMIN_PASSWORD'))})