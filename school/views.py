import os, secrets, string, json, re, time, threading
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import timedelta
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
import threading as _threading
_LOGIN_ATTEMPTS = {}
_LOGIN_ATTEMPTS_LOCK = _threading.Lock()


def _rate_limit(key: str, max_attempts: int = 12, window_seconds: int = 300) -> bool:
    import time as _time
    now = _time.time()
    with _LOGIN_ATTEMPTS_LOCK:
        hits = [t for t in _LOGIN_ATTEMPTS.get(key, []) if now - t < window_seconds]
        if len(hits) >= max_attempts:
            _LOGIN_ATTEMPTS[key] = hits
            return False
        hits.append(now)
        _LOGIN_ATTEMPTS[key] = hits
        if len(_LOGIN_ATTEMPTS) > 5000:
            for k in list(_LOGIN_ATTEMPTS):
                if not [t for t in _LOGIN_ATTEMPTS[k] if now - t < window_seconds]:
                    del _LOGIN_ATTEMPTS[k]
        return True


def _client_key(r, label: str) -> str:
    xff = r.META.get('HTTP_X_FORWARDED_FOR', '')
    ip = xff.split(',')[0].strip() if xff else (r.META.get('REMOTE_ADDR') or 'unknown')
    return f"{label}:{ip}"


def err(msg, code=400):
    return Response({'error': msg}, status=code)


def user_payload(u):
    if u.role == 'student':
        s = Student.objects.select_related('school_class').get(user=u)
        return {'role': 'student', 'userId': u.id, 'studentId': s.id, 'firstName': s.first_name, 'lastName': s.last_name,
                'fullName': u.full_name, 'classId': s.school_class_id, 'className': s.school_class.name,
                'studentCode': s.student_code}
    if u.role == 'teacher':
        t = Teacher.objects.get(user=u)
        return {'role': 'teacher', 'userId': u.id, 'teacherId': t.id, 'username': u.username,
                'fullName': u.full_name, 'firstName': t.first_name, 'lastName': t.last_name,
                'subjectNames': t.subject_names, 'assignedClasses': t.assigned_classes,
                'bio': t.bio, 'phone': t.phone}
    return {'role': 'admin', 'fullName': u.full_name}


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
            if getattr(q, 'has_dual_variant', False):
                vg = int(getattr(ans, 'assigned_variant_group', 1) or 1)
                if vg == 2:
                    expected = sorted(q.options.filter(variant_group=2, is_correct=True).values_list('id', flat=True))
                else:
                    expected = sorted(q.options.filter(variant_group=1, is_correct=True).values_list('id', flat=True))
            else:
                expected = sorted(q.options.filter(is_correct=True).values_list('id', flat=True))
            actual = sorted(set(ans.selected_option_ids or []))
            ok = bool(expected) and expected == actual
        else:
            expected = [x.strip().lower() for x in q.correct_text_answer.split('|') if x.strip()]
            actual = (ans.text_answer or '').strip().lower()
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
    if not _rate_limit(_client_key(r, 'admin_claim'), 10):
        return err('Juda ko??~p urinish. Keyinroq qayta urinib ko??~ring.', 429)
    with transaction.atomic():
        if User.objects.filter(role='admin').exists():
            return err('Administrator paroli allaqachon o??~rnatilgan.', 409)
        p = str(r.data.get('password', ''))
        if len(p) < 8:
            return err('Parol kamida 8 ta belgidan iborat bo??~lishi kerak.')
        u = User(username='admin', role='admin', full_name='Administrator', password_hash=make_password(p))
        u.save()
    return Response({'token': token_for(u), 'user': user_payload(u)})


@api_view(['POST'])
def admin_login(r):
    if not _rate_limit(_client_key(r, 'admin_login'), 12):
        return err('Juda ko`p urinish. Keyinroq qayta urinib ko`ring.', 429)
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
    if not _rate_limit(_client_key(r, 'teacher_login') + ':' + str(r.data.get('username', ''))[:100], 15):
        return err('Juda ko`p urinish. Keyinroq qayta urinib ko`ring.', 429)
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
    if not _rate_limit(_client_key(r, 'student_login'), 40):
        return err('Juda ko`p urinish. Keyinroq qayta urinib ko`ring.', 429)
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
        return err('O??~quvchi kodi boshqa o??~quvchiga tegishli.', 403)
    if not st and not code:
        existing = Student.objects.filter(first_name__iexact=fn, last_name__iexact=ln, school_class=cls).first()
        if existing:
            return err('Bu o??~quvchi allaqachon ro??~yxatdan o??~tgan. Individual o??~quvchi kodingizni kiriting.', 403)
    if not st:
        st = Student.objects.filter(first_name__iexact=fn, last_name__iexact=ln, school_class=cls).first()
    if st and code and st.student_code.upper() != code:
        return err('Individual o??~quvchi kodingizni kiriting.', 403)
    if st and st.user and not st.user.is_active:
        return err('Hisobingiz bloklangan. Administrator yoki o`qituvchiga murojaat qiling.', 403)
    if not st:
        code = code or 'STS-' + ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))
        u = User(username='student_' + secrets.token_hex(6), role='student', full_name=fn + ' ' + ln,
                 password_hash=make_password(secrets.token_urlsafe(24)))
        u.save()
        st = Student.objects.create(user=u, first_name=fn, last_name=ln, school_class=cls, student_code=code)
    u = st.user
    return Response({'token': token_for(u), 'user': user_payload(u)})


def _validate_password(p, label, min_len=8):
    p = str(p or '')
    if len(p) < min_len:
        return f'{label} kamida {min_len} ta belgidan iborat bo`lishi kerak.'
    if len(p) > 128:
        return f'{label} juda uzun.'
    return None


def _unique_login(login: str):
    login = str(login or '').strip().lower()
    if not re.match(r'^[a-z0-9_.-]{3,40}$', login):
        return 'Login faqat lotin harflari, raqam, _, . yoki - dan iborat, kamida 3 ta belgi bo`lishi kerak.'
    if User.objects.filter(username__iexact='stu_' + login).exists() or Student.objects.filter(login__iexact=login).exists():
        return 'Bu login band. Boshqa login tanlang.'
    return None


@api_view(['POST'])
def student_register(r):
    """Sign up with login + 1 main password + 2 backup passwords."""
    if not _rate_limit(_client_key(r, 'student_register'), 20):
        return err('Juda ko`p urinish. Keyinroq qayta urinib ko`ring.', 429)
    fn = str(r.data.get('firstName', '')).strip()
    ln = str(r.data.get('lastName', '')).strip()
    login = str(r.data.get('login', '')).strip().lower()
    pwd = str(r.data.get('password', ''))
    bp1 = str(r.data.get('backup1', ''))
    bp2 = str(r.data.get('backup2', ''))
    if len(fn) < 2 or len(ln) < 2:
        return err('Ism va familiyani kiriting.')
    try:
        cls = SchoolClass.objects.get(id=r.data.get('classId'), is_active=True)
    except Exception:
        return err('Sinf tanlanmadi yoki faol emas.')
    bad = _unique_login(login)
    if bad:
        return err(bad)
    for val, label, m in [(pwd, 'Asosiy parol', 8), (bp1, '1-zaxiraviy parol', 6), (bp2, '2-zaxiraviy parol', 6)]:
        e = _validate_password(val, label, m)
        if e:
            return err(e)
    if pwd == bp1 or pwd == bp2 or bp1 == bp2:
        return err('Asosiy va zaxiraviy parollar bir-biridan farq qilishi kerak.')
    code = 'STS-' + ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))
    with transaction.atomic():
        u = User(username='stu_' + login, role='student', full_name=fn + ' ' + ln,
                 password_hash=make_password(pwd))
        u.save()
        st = Student.objects.create(
            user=u, first_name=fn, last_name=ln, school_class=cls, student_code=code,
            login=login, password_hash=make_password(pwd),
            backup_hash_1=make_password(bp1), backup_hash_2=make_password(bp2),
        )
    return Response({'token': token_for(u), 'user': user_payload(u), 'studentCode': code}, status=201)


@api_view(['POST'])
def student_password_login(r):
    """Login with login + main or one of two backup passwords."""
    if not _rate_limit(_client_key(r, 'student_pass_login') + ':' + str(r.data.get('login', ''))[:60], 15):
        return err('Juda ko`p urinish. Keyinroq qayta urinib ko`ring.', 429)
    login = str(r.data.get('login', '')).strip().lower()
    pwd = str(r.data.get('password', ''))
    st = Student.objects.select_related('user', 'school_class').filter(login__iexact=login).first()
    if not st or not st.user or not st.user.is_active:
        return err('Login yoki parol noto`g`ri.', 401)
    used = None
    if st.password_hash and check_password(pwd, st.password_hash):
        used = 'main'
    elif st.backup_hash_1 and check_password(pwd, st.backup_hash_1):
        used = 'backup1'
    elif st.backup_hash_2 and check_password(pwd, st.backup_hash_2):
        used = 'backup2'
    if not used:
        return err('Login yoki parol noto`g`ri.', 401)
    return Response({'token': token_for(st.user), 'user': user_payload(st.user), 'usedPassword': used})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def student_change_password(r):
    u = actor(r, 'student')
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        st = Student.objects.get(user=u)
    except Student.DoesNotExist:
        return err('O`quvchi profili topilmadi.', 404)
    cur = str(r.data.get('currentPassword', ''))
    new_pwd = str(r.data.get('newPassword', ''))
    bp1 = r.data.get('backup1')
    bp2 = r.data.get('backup2')
    ok = (
        (st.password_hash and check_password(cur, st.password_hash))
        or (st.backup_hash_1 and check_password(cur, st.backup_hash_1))
        or (st.backup_hash_2 and check_password(cur, st.backup_hash_2))
    )
    if not ok:
        return err('Joriy parol noto`g`ri.', 403)
    e = _validate_password(new_pwd, 'Yangi asosiy parol', 8)
    if e:
        return err(e)
    new_hashes = {'password_hash': make_password(new_pwd)}
    if bp1 is not None and str(bp1) != '':
        e = _validate_password(bp1, '1-zaxiraviy parol', 6)
        if e:
            return err(e)
        new_hashes['backup_hash_1'] = make_password(str(bp1))
    if bp2 is not None and str(bp2) != '':
        e = _validate_password(bp2, '2-zaxiraviy parol', 6)
        if e:
            return err(e)
        new_hashes['backup_hash_2'] = make_password(str(bp2))
    final_p1 = new_hashes.get('backup_hash_1', st.backup_hash_1)
    final_p2 = new_hashes.get('backup_hash_2', st.backup_hash_2)
    if check_password(new_pwd, final_p1) or check_password(new_pwd, final_p2):
        return err('Yangi asosiy parol zaxiraviy parollardan farq qilishi kerak.')
    for k, v in new_hashes.items():
        setattr(st, k, v)
    st.save(update_fields=list(new_hashes.keys()))
    u.password_hash = new_hashes['password_hash']
    u.save(update_fields=['password_hash'])
    return Response({'success': True, 'message': 'Parollar yangilandi.'})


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
    ts = Test.objects.filter(Q(school_class=st.school_class) | Q(for_all_classes=True), status__in=['active', 'scheduled']).select_related(
        'subject', 'teacher').distinct()
    return Response({'tests': [test_card(t, st) for t in ts if t.questions.exists()]})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def start_test(r, test_id):
    u = actor(r, 'student')
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        st = Student.objects.select_related('school_class').get(user=u)
    except Student.DoesNotExist:
        return err('O`quvchi profili topilmadi.', 403)
    with transaction.atomic():
        try:
            t = Test.objects.select_related('teacher', 'subject').select_for_update().filter(Q(school_class=st.school_class) | Q(for_all_classes=True)).get(id=test_id)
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
        if getattr(q, 'has_dual_variant', False):
            import random
            existing_ans = a.answers.filter(question=q).first()
            if existing_ans and existing_ans.assigned_variant_group in (1, 2):
                vg = existing_ans.assigned_variant_group
            else:
                vg = random.choice([1, 2])
                StudentAnswer.objects.update_or_create(attempt=a, question=q, defaults={'assigned_variant_group': vg})
            opts_qs = q.options.filter(variant_group=vg).order_by('order_index', 'id')
        else:
            opts_qs = q.options.all().order_by('variant_group', 'order_index', 'id')
        correct_ids = list(opts_qs.filter(is_correct=True).values_list('id', flat=True))
        questions.append({'id': q.id, 'orderIndex': q.order_index, 'questionType': q.question_type,
                          'questionText': q.question_text, 'image': getattr(q, 'image', '') or '',
                          'points': q.points, 'hasDualVariant': bool(getattr(q, 'has_dual_variant', False)),
                          'correctOptionIds': correct_ids,
                          'correctTextAnswer': q.correct_text_answer or '',
                          'options': [{'id': o.id, 'optionText': o.option_text, 'orderIndex': o.order_index}
                                      for o in opts_qs]})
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
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        a = Attempt.objects.select_for_update().get(id=attempt_id, student__user=u)
    except Exception:
        return err('Urinishga kirish huquqi yo`q.', 403)
    with transaction.atomic():
        if a.status != 'in_progress':
            return err('Test yakunlangan.', 409)
        if a.expires_at + timedelta(seconds=10) < timezone.now():
            grade_attempt(a)
            return err('Ajratilgan vaqt tugadi.', 409)
        try:
            q = Question.objects.get(id=r.data.get('questionId'), test=a.test)
        except Exception:
            return err('Savol topilmadi.')
        raw = r.data.get('selectedOptionIds', [])
        if not isinstance(raw, list):
            raw = []
        ids = [int(x) for x in raw if str(x).isdigit()]
        # validate options belong to this question and assigned variant group
        ans_existing = a.answers.filter(question=q).first()
        if getattr(q, 'has_dual_variant', False):
            vg = (ans_existing.assigned_variant_group if ans_existing and ans_existing.assigned_variant_group in (1, 2) else 1)
            valid_ids = set(q.options.filter(variant_group=vg).values_list('id', flat=True))
        else:
            valid_ids = set(q.options.values_list('id', flat=True))
        ids = [x for x in dict.fromkeys(ids) if x in valid_ids]
        StudentAnswer.objects.update_or_create(attempt=a, question=q, defaults={
            'selected_option_ids': ids, 'text_answer': str(r.data.get('textAnswer', ''))[:1000],
            'is_flagged': bool(r.data.get('isFlagged'))})
    return Response({'saved': True})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def submit_attempt(r, attempt_id):
    u = actor(r, 'student')
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        a = Attempt.objects.get(id=attempt_id, student__user=u)
    except Exception:
        return err('Urinish topilmadi.', 403)
    grade_attempt(a)
    result = TestResult.objects.get(attempt=a)
    return Response({'success': True, 'message': 'Test muvaffaqiyatli yakunlandi.',
                     'result': {'totalQuestions': result.total_questions, 'correctCount': result.correct_count,
                                'wrongCount': result.wrong_count, 'earnedPoints': result.earned_points,
                                'maxPoints': result.max_points, 'percentage': result.percentage,
                                'grade': result.grade, 'timeSpentSeconds': result.time_spent_seconds}})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def violation(r, attempt_id):
    u = actor(r, 'student')
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        a = Attempt.objects.get(id=attempt_id, student__user=u)
    except Exception:
        return err('Urinish topilmadi.', 403)
    etype = str(r.data.get('eventType', 'tab_hidden'))[:30]
    Violation.objects.create(attempt=a, test=a.test, student=a.student, teacher=a.test.teacher,
                             event_type=etype,
                             details=str(r.data.get('details', ''))[:500])
    if a.status == 'in_progress':
        grade_attempt(a, terminated=True, reason=str(r.data.get('details', ''))[:500])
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
            'status': t.status, 'subject_name': t.subject.name,
            'class_name': (t.school_class.name if t.school_class else 'Barcha sinflar'),
            'for_all_classes': bool(getattr(t, 'for_all_classes', False)),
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
        opts = []
        for o in q.options.all().order_by('variant_group', 'order_index', 'id'):
            opts.append({'id': o.id, 'optionText': o.option_text, 'isCorrect': o.is_correct,
                         'orderIndex': o.order_index, 'variantGroup': getattr(o, 'variant_group', 1)})
        qs.append({'id': q.id, 'orderIndex': q.order_index, 'questionType': q.question_type,
                   'questionText': q.question_text, 'image': getattr(q, 'image', '') or '',
                   'points': q.points,
                   'correctTextAnswer': q.correct_text_answer,
                   'hasDualVariant': bool(getattr(q, 'has_dual_variant', False)),
                   'options': opts})
    return Response({'test': test_json(x), 'questions': qs})


def _normalize_question_image(image_value: str, test_id: int) -> str:
    image_value = str(image_value or '').strip()
    if not image_value:
        return ''
    # allow data URLs from old clients only if storage not configured
    if image_value.startswith('data:image/'):
        try:
            from .supabase_storage import is_configured, upload_bytes
            if not is_configured():
                return image_value
            header, b64 = image_value.split(',', 1)
            import base64
            raw = base64.b64decode(b64)
            mime = 'image/webp'
            if ';' in header:
                mime = header.split(':', 1)[1].split(';', 1)[0] or mime
            allowed_mimes = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif'}
            if mime not in allowed_mimes:
                return ''
            ext = allowed_mimes[mime]
            path = f"test_{int(test_id)}/q_{secrets.token_hex(6)}{ext}"
            return upload_bytes(raw, path, content_type=mime, upsert=True)
        except Exception:
            return image_value
    try:
        from .supabase_storage import normalize_question_image_for_test
        return normalize_question_image_for_test(image_value, test_id)
    except Exception:
        return image_value


def save_test(r, pk=None):
    u, t = teacher_required(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    d = r.data
    try:
        subj = Subject.objects.get(id=d.get('subjectId'))
    except Exception:
        return err('Fan topilmadi.')
    raw_cls = d.get('classId')
    for_all = bool(d.get('forAllClasses')) or str(raw_cls).strip().lower() in ('all', '0', 'none', '')
    cls = None
    if not for_all:
        try:
            cls = SchoolClass.objects.get(id=raw_cls)
        except Exception:
            return err('Sinf topilmadi.')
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
        # Refuse question rewrite if students have already submitted answers (preserves history/statistics)
        if pk and StudentAnswer.objects.filter(question__test=x).exists():
            return err('Ushbu testga javoblar mavjud, savollarni o`zgartirib bo`lmaydi. Yangi test yarating.', 409)
        # On PUT, keep existing status/dates when keys are omitted
        x.subject = subj
        x.school_class = cls
        x.for_all_classes = for_all
        x.title = str(d['title'])[:200]
        x.description = str(d.get('description', ''))[:1000]
        x.duration_minutes = max(1, min(300, int(d.get('durationMinutes') or 30)))
        x.max_attempts = max(1, min(20, int(d.get('maxAttempts') or 1)))
        if 'status' in d:
            x.status = d.get('status') if d.get('status') in ['draft', 'scheduled', 'active', 'blocked', 'archived'] else x.status
        if 'startsAt' in d:
            x.starts_at = d.get('startsAt') or None
        if 'endsAt' in d:
            x.ends_at = d.get('endsAt') or None
        x.save()
        x.questions.all().delete()
        for i, q in enumerate(questions):
            if not isinstance(q, dict):
                continue
            qt = q.get('questionType', 'single_choice')
            if qt not in [t[0] for t in Question.TYPES]:
                qt = 'single_choice'
            img = _normalize_question_image(q.get('image', ''), x.id)
            qq = Question.objects.create(test=x, order_index=i, question_type=qt,
                                         question_text=str(q.get('questionText', '')),
                                         image=img,
                                         points=max(1, min(100, int(q.get('points') or 1))),
                                         correct_text_answer=str(q.get('correctTextAnswer', ''))[:1000],
                                         has_dual_variant=bool(q.get('hasDualVariant') or q.get('has_dual_variant')))
            opts = q.get('options')
            if not isinstance(opts, list):
                opts = []
            for j, o in enumerate(opts):
                if not isinstance(o, dict):
                    continue
                try:
                    vg = int(o.get('variantGroup') or o.get('variant_group') or 1)
                except (TypeError, ValueError):
                    vg = 1
                if vg not in (1, 2):
                    vg = 1
                AnswerOption.objects.create(question=qq, option_text=str(o.get('optionText', ''))[:2000],
                                            is_correct=bool(o.get('isCorrect')), order_index=j, variant_group=vg)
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
        question_match = re.match(r'^\d{1,3}\.\s+\S', line)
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


def _groq_json_for_source(system_prompt: str, source_text: str, model: str, url: str, api_key: str):
    try:
        max_tokens = max(256, int(os.getenv('GROQ_MAX_TOKENS', '1024')))
    except (TypeError, ValueError):
        max_tokens = 2048

    payload = {
        'model': model,
        'temperature': 0,
        'max_tokens': max_tokens,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': 'Quyidagi Word hujjati qisminidan test savollarini ajrat:\n\n' + source_text}
        ]
    }

    last_detail = ''
    for attempt in range(4):
        try:
            request = Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                headers={
                    'Authorization': f'Bearer {api_key}',
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'User-Agent': 'school-test-system/1.0',
                },
                method='POST'
            )
            with urlopen(request, timeout=90) as response:
                ai_data = json.loads(response.read().decode('utf-8'))
            raw = ai_data['choices'][0]['message']['content']
            return _parse_json_content(raw)
        except HTTPError as exc:
            try:
                last_detail = exc.read().decode('utf-8')[:500]
            except Exception:
                last_detail = ''
            if 'json_validate_failed' in last_detail:
                payload.pop('response_format', None)
                continue
            if 'rate_limit_exceeded' in last_detail or exc.code == 429:
                sleep_seconds = max(1.0, min(120.0, _retry_after_seconds(last_detail, exc)))
                time.sleep(sleep_seconds)
                payload['max_tokens'] = max(512, payload['max_tokens'] // 2)
                continue
            raise ValueError('AI xizmatida xatolik yuz berdi. ' + last_detail)
        except json.JSONDecodeError:
            payload.pop('response_format', None)
            continue
        except (URLError, TimeoutError):
            raise ValueError('AI xizmatiga ulanib bo‘lmadi. Keyinroq qayta urinib ko‘ring.')
        except Exception:
            raise ValueError('AI hujjatni tahlil qila olmadi. Fayl tuzilishini tekshirib qayta urinib ko‘ring.')

    fallback = _fallback_json_from_text(source_text)
    if fallback['questions']:
        return fallback
    raise ValueError('AI hujjatni tahlil qila olmadi. Fayl tuzilishini tekshirib qayta urinib ko‘ring. ' + last_detail)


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
        for index, option in enumerate(raw_options[:8]):
            option_text = str(option or '').strip()
            if option_text:
                options.append({
                    'optionText': option_text,
                    'isCorrect': isinstance(correct_index, int) and not isinstance(correct_index, bool) and correct_index == index
                })
        if kind in ['single_choice', 'multiple_choice'] and len(options) < 2:
            kind = 'text'
            options = []
        correct_text = str(item.get('correct_text_answer') or '').strip()
        if kind == 'true_false' and isinstance(correct_index, int) and len(options) > correct_index:
            correct_text = 'ha' if correct_index == 0 else 'yoq'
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


def _run_word_import_job(job_id: str, system_prompt: str, source_text: str, model: str, url: str, api_key: str, fallback_title: str) -> None:
    try:
        source_questions = []
        warnings = []
        ai_title = ''
        chunk_chars = int(os.getenv('GROQ_CHUNK_CHARS', '2000'))
        chunks = _split_text_chunks(source_text, max_chars=chunk_chars)
        _word_job_set(job_id, chunksTotal=len(chunks), chunksDone=0)

        for chunk in chunks:
            parsed = _groq_json_for_source(system_prompt, chunk, model, url, api_key)
            if isinstance(parsed, dict):
                if not ai_title:
                    ai_title = str(parsed.get('title') or '').strip()
                chunk_questions = parsed.get('questions') or []
                if isinstance(chunk_questions, list):
                    source_questions.extend(chunk_questions)
                chunk_warnings = parsed.get('warnings') or []
                if isinstance(chunk_warnings, list):
                    warnings.extend(chunk_warnings)

            drafts = _drafts_from_source_questions(source_questions)
            _word_job_set(
                job_id,
                questions=drafts,
                count=len(drafts),
                warnings=[str(w)[:300] for w in warnings[:10]],
                chunksDone=_WORD_JOBS.get(job_id, {}).get('chunksDone', 0) + 1,
            )

        drafts = _drafts_from_source_questions(source_questions)
        if not source_questions or not drafts:
            _word_job_set(job_id, status='error', error='Hujjatdan yaroqli savollar ajratilmadi.', questions=[], count=0)
            return

        if any(not any(option['isCorrect'] for option in question['options']) and question['questionType'] in ['single_choice', 'multiple_choice'] for question in drafts):
            warnings.append('Ayrim savollarning to‘g‘ri javobi hujjatda aniq ko‘rsatilmagan. Ularni qo‘lda belgilang.')

        _word_job_set(
            job_id,
            status='ready',
            title=(ai_title or fallback_title or 'Word fayldan test')[:200],
            questions=drafts,
            warnings=[str(w)[:300] for w in warnings[:10]],
            count=len(drafts),
        )
    except Exception as exc:
        _word_job_set(job_id, status='error', error=str(exc))


# ---------------------------------------------------------------- Word document -> AI question drafts

# ---------------------------------------------------------------- Word document -> AI question drafts
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def teacher_import_word(r):
    u, teacher = teacher_required(r)
    if not u or not teacher:
        return err('Ruxsat yo`q.', 403)

    uploaded = r.FILES.get('file')
    if not uploaded:
        return err('Word fayl tanlanmagan.')
    name_lower = (uploaded.name or '').lower()
    if not (name_lower.endswith('.docx') or name_lower.endswith('.doc')):
        return err('Faqat .doc yoki .docx formatidagi Word fayllari qabul qilinadi.')
    if uploaded.size > 15 * 1024 * 1024:
        return err('Fayl hajmi 15 MB dan oshmasligi kerak.')

    raw_bytes = uploaded.read()
    use_ai = str(r.data.get('use_ai') or r.query_params.get('use_ai') or '').lower() in ('1', 'true', 'yes')
    fallback_title = uploaded.name.rsplit('.', 1)[0]

    # --- 1) No-AI deterministic parser (default: 0 limit, tez, aniq) ---
    try:
        from .word_test_parser import parse_docx_to_questions
        media_root = getattr(settings, 'MEDIA_ROOT', os.path.join(settings.BASE_DIR, 'media'))
        media_url = (getattr(settings, 'MEDIA_URL', '/media/').rstrip('/') + '/question_images')
        os.makedirs(os.path.join(media_root, 'question_images'), exist_ok=True)
        parsed = parse_docx_to_questions(
            raw_bytes,
            filename=uploaded.name,
            media_dir=os.path.join(media_root, 'question_images'),
            media_url_prefix=media_url,
        )
        # Word ichidagi rasmlarni Supabase Storage'ga yuklash (DEBUG=False bo'lsa /media/ ishlamaydi)
        from .supabase_storage import is_configured, upload_bytes, public_url
        if is_configured():
            local_dir = os.path.join(media_root, 'question_images')
            for _q in (parsed.get('questions') or []):
                for key in ('image', 'image_url', 'image_path', 'extra_images'):
                    val = _q.get(key)
                    if not val:
                        continue
                    items = val if isinstance(val, list) else [val]
                    out = []
                    for it in items:
                        if not isinstance(it, str) or not it.startswith('/'):
                            out.append(it)
                            continue
                        fname = os.path.basename(it)
                        fpath = os.path.join(local_dir, fname)
                        if not os.path.exists(fpath):
                            out.append(r.build_absolute_uri(it))
                            continue
                        with open(fpath, 'rb') as fh:
                            data = fh.read()
                        ct = 'image/png'
                        ext = os.path.splitext(fname)[1].lower()
                        ct = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
                              '.webp': 'image/webp', '.gif': 'image/gif'}.get(ext, ct)
                        try:
                            spath = f"test_pending/{secrets.token_hex(8)}{ext or '.png'}"
                            out.append(upload_bytes(data, spath, content_type=ct, upsert=True))
                        except Exception:
                            out.append(r.build_absolute_uri(it))
                    _q[key] = out if isinstance(val, list) else (out[0] if out else '')
        else:
            for _q in (parsed.get('questions') or []):
                img = _q.get('image')
                if img and isinstance(img, str) and img.startswith('/'):
                    _q['image'] = r.build_absolute_uri(img)
        for _q in (parsed.get('questions') or []):
            if _q.get('image_url') and not _q.get('image'):
                _q['image'] = _q['image_url']
    except Exception as e:
        return err(str(e) or 'Word faylni o`qib bo`lmadi.')

    questions = []
    for q in parsed.get('questions') or []:
        opts = []
        for o in (q.get('options') or []):
            opts.append({
                'optionText': str(o.get('text') or '').strip(),
                'isCorrect': bool(o.get('is_correct')),
                'label': o.get('label'),
            })
        questions.append({
            'questionType': 'single_choice',
            'questionText': str(q.get('question_text') or '').strip(),
            'image': q.get('image') or '',
            'points': 1,
            'correctTextAnswer': '',
            'options': opts,
            'needsReview': bool(q.get('needs_review')),
            'reviewReasons': q.get('review_reasons') or [],
            'correctAnswer': q.get('correct_answer'),
            'number': q.get('number'),
        })

    warnings = [str(w) for w in (parsed.get('warnings') or [])]
    needs_review_count = sum(1 for q in questions if q.get('needsReview'))
    if needs_review_count:
        warnings.append(f"{needs_review_count} ta savol tekshiruvni talab qiladi (variant/to'g'ri javob/format).")

    # default: parser result (AI yo'q)
    if not use_ai:
        return Response({
            'title': (parsed.get('title') or fallback_title)[:200],
            'questions': questions[:200],
            'warnings': warnings[:30],
            'count': len(questions),
            'mode': 'parser',
        })

    # --- 2) Optional AI mode (faqat so'ralganda) ---
    api_key = (getattr(settings, 'GROQ_API_KEY', '') or os.getenv('GROQ_API_KEY', '')).strip()
    if not api_key:
        warnings.append("AI sozlanmagan (GROQ_API_KEY yo'q) - parser natijasi qaytarildi.")
        return Response({'title': (parsed.get('title') or fallback_title)[:200], 'questions': questions[:200], 'warnings': warnings[:30], 'count': len(questions), 'mode': 'parser'})

    source_lines = []
    for q in questions:
        source_lines.append(q['questionText'])
        for i, o in enumerate(q.get('options') or []):
            source_lines.append(f"{chr(65+i)}) {o.get('optionText','')}")
    source_text = "\n".join(source_lines).strip()[:70000]
    if len(source_text) < 30:
        return Response({'title': (parsed.get('title') or fallback_title)[:200], 'questions': questions[:200], 'warnings': warnings[:30], 'count': len(questions), 'mode': 'parser'})

    system_prompt = """Sen maktab test hujjatlarini strukturaga ajratuvchi yordamchisan.
Faqat hujjatda bor savollarni ajrat. Yangi savol yoki variant to'qima.
Javob kaliti hujjatda aniq ko'rsatilgan bo'lsa, shundagina correct_index ber.
Aks holda correct_index null bo'lsin va warnings ichida o'qituvchi javoblarni belgilashi kerakligini yoz.
Natijani faqat JSON ko'rinishida qaytar:
{"title":"...","questions":[{"questionText":"...","options":["A...","B...","C...","D..."],"correct_index":0,"questionType":"single_choice"}],"warnings":[]}
questionType faqat single_choice, multiple_choice, true_false yoki text bo'lsin.
Savol matnida raqam va matnni saqla. Variantlarni asl tartibida saqla. Eng ko'pi bilan 80 ta savol qaytar."""

    model = (getattr(settings, 'GROQ_MODEL', '') or os.getenv('GROQ_MODEL', '') or 'openai/gpt-oss-120b').strip()
    url = (getattr(settings, 'GROQ_API_URL', '') or os.getenv('GROQ_API_URL', '') or 'https://api.groq.com/openai/v1/chat/completions').strip()
    job_id = secrets.token_hex(16)
    with _WORD_JOBS_LOCK:
        _WORD_JOBS[job_id] = {'id': job_id, 'userId': u.id, 'status': 'processing', 'title': fallback_title[:200], 'questions': [], 'warnings': [], 'count': 0, 'chunksDone': 0, 'chunksTotal': 0, 'error': None}
    worker = threading.Thread(target=_run_word_import_job, args=(job_id, system_prompt, source_text, model, url, api_key, fallback_title), daemon=True)
    worker.start()
    return Response({'jobId': job_id, 'status': 'processing', 'statusUrl': f'/api/teacher/import-word/{job_id}', 'questions': [], 'warnings': [], 'count': 0, 'mode': 'ai'}, status=202)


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
            'class_name': (x.school_class.name if x.school_class else 'Barcha sinflar'),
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


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def teacher_upload_question_image(r):
    u, t = teacher_required(r)
    if not u or not t:
        return err('Ruxsat yo`q.', 403)
    f = r.FILES.get('image') or r.FILES.get('file')
    if not f:
        return err('Rasm fayl yuborilmadi.')
    if f.size > 5 * 1024 * 1024:
        return err('Rasm hajmi 5MB dan oshmasligi kerak.')
    head = f.read(16)
    f.seek(0)
    is_png = head.startswith(b'\x89PNG\r\n\x1a\n')
    is_jpg = head.startswith(b'\xff\xd8\xff')
    is_gif = head.startswith((b'GIF87a', b'GIF89a'))
    is_webp = len(head) >= 12 and head[:4] == b'RIFF' and head[8:12] == b'WEBP'
    if not (is_png or is_jpg or is_gif or is_webp):
        return err('Faqat PNG/JPEG/WEBP/GIF rasm fayl yuklash mumkin.')
    test_id = r.data.get('testId') or r.data.get('test_id')
    try:
        test_id_int = int(test_id) if test_id else None
    except Exception:
        test_id_int = None
    if test_id_int:
        if not Test.objects.filter(id=test_id_int, teacher=t).exists():
            return err('Test topilmadi.', 404)
    try:
        from .supabase_storage import upload_question_image, is_configured
        if not is_configured():
            return err('Rasm storage sozlanmagan (SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY).', 503)
        url = upload_question_image(f, test_id=test_id_int, filename=getattr(f, 'name', 'image.webp'))
        return Response({'url': url, 'image': url})
    except ValueError as e:
        return err(str(e))
    except Exception:
        return err('Rasm yuklashda xatolik yuz berdi.')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def teacher_preview_word(r):
    u, t = teacher_required(r)
    if not u or not t:
        return err('Ruxsat yo`q.', 403)
    uploaded = r.FILES.get('file')
    if not uploaded:
        return err('Word fayl tanlanmagan.')
    name_lower = (uploaded.name or '').lower()
    if not (name_lower.endswith('.docx') or name_lower.endswith('.doc')):
        return err('Faqat .doc yoki .docx formatidagi Word fayllari qabul qilinadi.')
    if uploaded.size > 15 * 1024 * 1024:
        return err('Fayl hajmi 15 MB dan oshmasligi kerak.')
    raw_bytes = uploaded.read()

    def _upload_image(data: bytes, content_type: str, ext: str) -> str:
        from .supabase_storage import is_configured, upload_bytes
        if not is_configured():
            raise ValueError('storage not configured')
        path = f"test_pending/{secrets.token_hex(8)}{ext}"
        return upload_bytes(data, path, content_type=content_type, upsert=True)

    try:
        from .word_test_parser import render_word_to_html
        result = render_word_to_html(raw_bytes, filename=uploaded.name, image_uploader=_upload_image)
    except ValueError as e:
        return err(str(e))
    except Exception:
        return err('Word faylni ko`rsatishda xatolik yuz berdi. Fayl buzilmagan .doc/.docx ekanini tekshiring.')
    return Response({
        'html': result.get('html') or '',
        'text': result.get('text') or '',
        'imageCount': result.get('imageCount', 0),
        'title': uploaded.name.rsplit('.', 1)[0][:200],
    })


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
        try:
            from .supabase_storage import delete_test_images
            delete_test_images(x.id)
        except Exception:
            pass
        x.delete()
        return Response({'deleted': True})
    new_status = r.data.get('status', x.status)
    if new_status not in [c[0] for c in Test.STATUS]:
        return err('Test holati noto`g`ri.')
    x.status = new_status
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
    updated = Violation.objects.filter(id=pk, teacher=t).update(reviewed_by_teacher=True)
    if not updated:
        return err('Ogohlantirish topilmadi.', 404)
    return Response({'updated': True})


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


# ---------------------------------------------------------------- teacher profile management
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def teacher_people(r):
    """Teacher sees students (own classes) and other teachers with block status."""
    u, t = teacher_required(r)
    if not u or not t:
        return err('Ruxsat yo`q.', 403)
    assigned = set(t.assigned_classes or [])
    students = Student.objects.select_related('user', 'school_class').all()
    if assigned:
        students = students.filter(school_class__name__in=assigned)
    teachers = Teacher.objects.select_related('user').exclude(user=u)
    return Response({
        'students': [{
            'id': s.id, 'userId': s.user_id, 'first_name': s.first_name, 'last_name': s.last_name,
            'student_code': s.student_code, 'login': s.login, 'class_id': s.school_class_id,
            'class_name': s.school_class.name, 'is_active': bool(s.user and s.user.is_active),
        } for s in students.order_by('school_class__name', 'first_name')[:200]],
        'teachers': [{
            'id': tc.id, 'userId': tc.user_id, 'fullName': tc.first_name + ' ' + tc.last_name,
            'username': tc.user.username, 'subjectNames': tc.subject_names,
            'assignedClasses': tc.assigned_classes,
            'is_active': bool(tc.user.is_active), 'is_approved': bool(tc.user.is_approved),
        } for tc in teachers.order_by('first_name')[:100]],
    })


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def teacher_manage_person(r, kind, pk):
    """Teacher can block/unblock or delete a student (own class) or another teacher."""
    u, t = teacher_required(r)
    if not u or not t:
        return err('Ruxsat yo`q.', 403)
    if kind == 'student':
        obj = Student.objects.select_related('user', 'school_class').filter(id=pk).first()
        if not obj:
            return err('O`quvchi topilmadi.', 404)
        assigned = set(t.assigned_classes or [])
        if assigned and obj.school_class.name not in assigned:
            return err('Bu o`quvchi sizga biriktirilmagan.', 403)
        target_user = obj.user
    elif kind == 'teacher':
        obj = Teacher.objects.select_related('user').filter(id=pk).first()
        if not obj:
            return err('O`qituvchi topilmadi.', 404)
        target_user = obj.user
    else:
        return err('Noto`g`ri tur.', 400)

    if r.method == 'DELETE':
        uid = target_user.id if target_user else None
        obj.delete()
        if uid:
            User.objects.filter(id=uid).delete()
        return Response({'deleted': True})

    d = r.data
    if 'isActive' in d:
        val = d.get('isActive')
        active = val.strip().lower() in ('1', 'true', 'yes') if isinstance(val, str) else bool(val)
        if target_user:
            target_user.is_active = active
            target_user.save(update_fields=['is_active'])
    if kind == 'teacher' and 'isApproved' in d:
        val = d.get('isApproved')
        approved = val.strip().lower() in ('1', 'true', 'yes') if isinstance(val, str) else bool(val)
        if target_user:
            target_user.is_approved = approved
            target_user.save(update_fields=['is_approved'])
    return Response({'saved': True, 'is_active': bool(target_user and target_user.is_active)})


# ---------------------------------------------------------------- Essay exchange
def _essay_json(e, uid=None):
    return {
        'id': e.id,
        'title': e.title,
        'subject': e.subject,
        'body': e.body,
        'image_url': e.image_url,
        'created_at': e.created_at,
        'author': _zee_user_info(e.author),
        'likeCount': e.likes.count(),
        'liked': bool(uid and e.likes.filter(user_id=uid).exists()),
        'commentCount': e.comments.count(),
    }


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def essays_list(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    if r.method == 'GET':
        qs = Essay.objects.select_related('author').prefetch_related('likes').order_by('-id')[:100]
        return Response({'essays': [_essay_json(e, u.id) for e in qs]})
    title = str(r.data.get('title') or '').strip()[:200]
    subject = str(r.data.get('subject') or '').strip()[:120]
    body = str(r.data.get('body') or '').strip()[:12000]
    image_url = str(r.data.get('image_url') or '').strip()[:1000]
    if not (body or image_url):
        return err('Esse matni yoki daftardan olingan rasm kiriting.')
    if not _rate_limit(_client_key(r, 'essay_post'), 20):
        return err('Juda ko`p esse. Biroz kuting.', 429)
    e = Essay.objects.create(author=u, title=title, subject=subject, body=body, image_url=image_url)
    return Response({'essay': _essay_json(e, u.id)}, status=201)


@api_view(['POST', 'DELETE'])
@permission_classes([IsAuthenticated])
def essay_item(r, pk):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        e = Essay.objects.get(id=pk)
    except Essay.DoesNotExist:
        return err('Esse topilmadi.', 404)
    if r.method == 'DELETE':
        if e.author_id != u.id and u.role != 'admin':
            return err('Ruxsat yo`q.', 403)
        e.delete()
        return Response({'deleted': True})
    lk = EssayLike.objects.filter(essay=e, user=u).first()
    if lk:
        lk.delete(); liked = False
    else:
        EssayLike.objects.create(essay=e, user=u); liked = True
    return Response({'liked': liked, 'likeCount': e.likes.count()})


@api_view(['GET', 'POST', 'DELETE'])
@permission_classes([IsAuthenticated])
def essay_comments(r, pk):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        e = Essay.objects.get(id=pk)
    except Essay.DoesNotExist:
        return err('Esse topilmadi.', 404)
    if r.method == 'GET':
        items = e.comments.select_related('author').order_by('id')[:200]
        return Response({'comments': [{
            'id': c.id, 'text': c.text, 'created_at': c.created_at,
            'author': _zee_user_info(c.author),
            'canDelete': (c.author_id == u.id or u.role == 'admin'),
        } for c in items]})
    if r.method == 'DELETE':
        cid = r.query_params.get('id') or r.data.get('id')
        c = e.comments.filter(id=cid).first()
        if not c:
            return err('Izoh topilmadi.', 404)
        if c.author_id != u.id and u.role != 'admin':
            return err('Ruxsat yo`q.', 403)
        c.delete()
        return Response({'deleted': True})
    text = str(r.data.get('text') or '').strip()[:1000]
    if not text:
        return err('Izoh bo`sh.')
    if not _rate_limit(_client_key(r, 'essay_comment'), 40):
        return err('Juda ko`p izoh. Biroz kuting.', 429)
    c = EssayComment.objects.create(essay=e, author=u, text=text)
    return Response({'comment': {
        'id': c.id, 'text': c.text, 'created_at': c.created_at,
        'author': _zee_user_info(c.author), 'canDelete': True,
    }, 'commentCount': e.comments.count()}, status=201)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def essay_upload_image(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    f = r.FILES.get('image') or r.FILES.get('file')
    if not f:
        return err('Rasm tanlanmagan.')
    if f.size > 6 * 1024 * 1024:
        return err('Rasm 6MB dan oshmasligi kerak.')
    head = f.read(16)
    f.seek(0)
    if not (head.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'RIFF')) or (len(head) >= 6 and head[:6] in (b'GIF87a', b'GIF89a'))):
        return err('Faqat PNG/JPEG/WEBP/GIF rasm.')
    try:
        from .supabase_storage import is_configured, upload_bytes
        if not is_configured():
            return err('Rasm storage sozlanmagan.', 503)
    except Exception:
        return err('Rasm storage sozlanmagan.', 503)
    ext = '.png' if head.startswith(b'\x89PNG') else ('.jpg' if head.startswith(b'\xff\xd8') else ('.gif' if head[:6] in (b'GIF87a', b'GIF89a') else '.webp'))
    ct = {'png': 'image/png', 'jpg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp'}[ext.lstrip('.')]
    url = upload_bytes(f.read(), f"essays/{secrets.token_hex(8)}{ext}", content_type=ct, upsert=True)
    return Response({'image_url': url})


# ---------------------------------------------------------------- ZEEMIKO social
def _zee_user_info(u):
    if not u:
        return {'id': 0, 'name': 'Administrator', 'role': 'admin', 'className': ''}
    role = u.role
    class_name = ''
    subject_names = []
    try:
        if role == 'student':
            st = Student.objects.select_related('school_class').get(user=u)
            class_name = st.school_class.name
        elif role == 'teacher':
            tc = Teacher.objects.get(user=u)
            subject_names = tc.subject_names or []
    except Exception:
        pass
    prof = ZeeProfile.objects.filter(user=u).first()
    nick = (prof.nick if prof and prof.nick else '').strip()
    return {'id': u.id, 'name': u.full_name, 'nick': nick, 'displayName': nick or u.full_name,
            'avatar_url': (prof.avatar_url if prof else '') or '',
            'role': role, 'className': class_name, 'subjectNames': subject_names,
            'followersCount': ZeeFollow.objects.filter(target=u).count(),
            'followingCount': ZeeFollow.objects.filter(follower=u).count(),
            'postsCount': ZeePost.objects.filter(author=u).count()}


def _zee_post_json(p, uid=None):
    return {
        'id': p.id,
        'body': p.body,
        'image_url': p.image_url,
        'created_at': p.created_at,
        'author': _zee_user_info(p.author),
        'likeCount': p.likes.count(),
        'liked': bool(uid and p.likes.filter(user_id=uid).exists()),
        'commentCount': p.comments.count(),
        'viewCount': p.views.count(),
    }


def _zee_conv_pair(u1, u2):
    a, b = sorted([int(u1.id), int(u2.id)])
    return a, b


def _zee_conv_json(c, uid):
    other_id = c.user_b_id if c.user_a_id == uid else c.user_a_id
    other = User.objects.filter(id=other_id).first()
    last = c.messages.order_by('-id').first()
    unread = c.messages.filter(read_at__isnull=True).exclude(sender_id=uid).count()
    return {
        'id': c.id,
        'other': _zee_user_info(other),
        'lastMessage': last.text[:120] if last else '',
        'lastAt': last.created_at if last else c.created_at,
        'unread': unread,
    }


def _zee_msg_json(m):
    return {'id': m.id, 'conversationId': m.conversation_id, 'senderId': m.sender_id,
            'text': m.text, 'created_at': m.created_at, 'read_at': m.read_at}


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def zee_posts(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    if r.method == 'GET':
        qs = ZeePost.objects.select_related('author').prefetch_related('likes').order_by('-id')[:80]
        return Response({'posts': [_zee_post_json(p, u.id) for p in qs]})
    body = str(r.data.get('body') or '').strip()[:2000]
    image_url = str(r.data.get('image_url') or '').strip()[:1000]
    if not body and not image_url:
        return err('Matn yoki rasm kiriting.')
    if not _rate_limit(_client_key(r, 'zee_post'), 30):
        return err('Juda ko`p post. Biroz kuting.', 429)
    p = ZeePost.objects.create(author=u, body=body, image_url=image_url)
    return Response({'post': _zee_post_json(p, u.id)}, status=201)


@api_view(['POST', 'DELETE'])
@permission_classes([IsAuthenticated])
def zee_post_item(r, pk):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        p = ZeePost.objects.get(id=pk)
    except ZeePost.DoesNotExist:
        return err('Post topilmadi.', 404)
    if r.method == 'DELETE':
        if p.author_id != u.id and u.role != 'admin':
            return err('Ruxsat yo`q.', 403)
        p.delete()
        return Response({'deleted': True})
    lk = ZeeLike.objects.filter(post=p, user=u).first()
    if lk:
        lk.delete()
        liked = False
    else:
        ZeeLike.objects.create(post=p, user=u)
        liked = True
    return Response({'liked': liked, 'likeCount': p.likes.count()})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def zee_upload_image(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    f = r.FILES.get('image') or r.FILES.get('file')
    if not f:
        return err('Rasm tanlanmagan.')
    if f.size > 4 * 1024 * 1024:
        return err('Rasm 4MB dan oshmasligi kerak.')
    head = f.read(16)
    f.seek(0)
    if not (head.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'RIFF')) or (len(head) >= 6 and head[:6] in (b'GIF87a', b'GIF89a'))):
        return err('Faqat PNG/JPEG/WEBP/GIF rasm.')
    try:
        from .supabase_storage import is_configured, upload_bytes
        if not is_configured():
            return err('Rasm storage sozlanmagan.', 503)
    except Exception:
        return err('Rasm storage sozlanmagan.', 503)
    ext = '.png' if head.startswith(b'\x89PNG') else ('.jpg' if head.startswith(b'\xff\xd8') else ('.gif' if head[:6] in (b'GIF87a', b'GIF89a') else '.webp'))
    path = f"zeemiko/posts/{secrets.token_hex(8)}{ext}"
    url = upload_bytes(f.read(), path, content_type={'image/png': 'image/png', 'image/jpeg': 'image/jpeg', 'image/gif': 'image/gif', 'image/webp': 'image/webp'}[{'png': 'image/png', 'jpg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp'}[ext.lstrip('.')]], upsert=True)
    return Response({'image_url': url})


@api_view(['GET', 'POST', 'DELETE'])
@permission_classes([IsAuthenticated])
def zee_post_comments(r, pk):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        p = ZeePost.objects.get(id=pk)
    except ZeePost.DoesNotExist:
        return err('Post topilmadi.', 404)
    if r.method == 'GET':
        ZeePostView.objects.get_or_create(post=p, user=u)
        items = list(p.comments.select_related('author').order_by('id')[:200])
        return Response({
            'comments': [{
                'id': c.id, 'text': c.text, 'created_at': c.created_at,
                'author': _zee_user_info(c.author),
                'canDelete': (c.author_id == u.id or u.role == 'admin'),
            } for c in items],
            'viewCount': p.views.count(),
        })
    if r.method == 'DELETE':
        cid = r.query_params.get('id') or r.data.get('id')
        c = p.comments.filter(id=cid).first()
        if not c:
            return err('Izoh topilmadi.', 404)
        if c.author_id != u.id and u.role != 'admin':
            return err('Ruxsat yo`q.', 403)
        c.delete()
        return Response({'deleted': True})
    text = str(r.data.get('text') or '').strip()[:1000]
    if not text:
        return err('Izoh bo`sh.')
    if not _rate_limit(_client_key(r, 'zee_comment'), 40):
        return err('Juda ko`p izoh. Biroz kuting.', 429)
    c = ZeeComment.objects.create(post=p, author=u, text=text)
    ZeePostView.objects.get_or_create(post=p, user=u)
    return Response({
        'comment': {'id': c.id, 'text': c.text, 'created_at': c.created_at,
                    'author': _zee_user_info(c.author), 'canDelete': True},
        'commentCount': p.comments.count(),
        'viewCount': p.views.count(),
    }, status=201)


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def zee_profile(r, user_id):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        target = User.objects.get(id=user_id, is_active=True)
    except User.DoesNotExist:
        return err('Profil topilmadi.', 404)
    if r.method == 'PUT':
        if target.id != u.id:
            return err('Ruxsat yo`q.', 403)
        nick = str(r.data.get('nick') or '').strip()[:40]
        bio = str(r.data.get('bio') or '').strip()[:200]
        avatar_url = str(r.data.get('avatar_url') or '').strip()[:1000]
        prof, _ = ZeeProfile.objects.get_or_create(user=u)
        if nick:
            taken = ZeeProfile.objects.filter(nick__iexact=nick).exclude(user=u).exists()
            if taken:
                return err('Bu nik band.')
        prof.nick = nick
        prof.bio = bio
        prof.avatar_url = avatar_url
        prof.save()
        return Response({'profile': _zee_user_info(u)})
    posts = [_zee_post_json(p, u.id) for p in ZeePost.objects.filter(author=target).select_related('author').prefetch_related('likes').order_by('-id')[:80]]
    followers = [{'id': x.id, **_zee_user_info(x)} for x in User.objects.filter(zee_followers__target=target).select_related('zee_profile')[:100]]
    following = [{'id': x.id, **_zee_user_info(x)} for x in User.objects.filter(zee_following__follower=target).select_related('zee_profile')[:100]]
    return Response({
        'profile': _zee_user_info(target),
        'isFollowing': ZeeFollow.objects.filter(follower=u, target=target).exists(),
        'isMe': target.id == u.id,
        'posts': posts,
        'followers': followers,
        'following': following,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def zee_follow(r, user_id):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        target = User.objects.get(id=user_id, is_active=True)
    except User.DoesNotExist:
        return err('Foydalanuvchi topilmadi.', 404)
    if target.id == u.id:
        return err('O`zingizga obuna bo`lib bo`lmaydi.')
    f = ZeeFollow.objects.filter(follower=u, target=target).first()
    if f:
        f.delete()
        following = False
    else:
        ZeeFollow.objects.create(follower=u, target=target)
        following = True
    return Response({
        'following': following,
        'followersCount': ZeeFollow.objects.filter(target=target).count(),
        'followingCount': ZeeFollow.objects.filter(follower=target).count(),
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def zee_upload_avatar(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    f = r.FILES.get('image') or r.FILES.get('file')
    if not f:
        return err('Rasm tanlanmagan.')
    if f.size > 3 * 1024 * 1024:
        return err('Avatar 3MB dan oshmasligi kerak.')
    head = f.read(16)
    f.seek(0)
    if not head.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'RIFF')):
        return err('Faqat PNG/JPEG/WEBP rasm.')
    try:
        from .supabase_storage import is_configured, upload_bytes
        if not is_configured():
            return err('Rasm storage sozlanmagan.', 503)
    except Exception:
        return err('Rasm storage sozlanmagan.', 503)
    ext = '.png' if head.startswith(b'\x89PNG') else ('.jpg' if head.startswith(b'\xff\xd8') else '.webp')
    url = upload_bytes(f.read(), f"zeemiko/avatars/{secrets.token_hex(8)}{ext}",
                       content_type={'png': 'image/png', 'jpg': 'image/jpeg', 'webp': 'image/webp'}[ext.lstrip('.')], upsert=True)
    prof, _ = ZeeProfile.objects.get_or_create(user=u)
    prof.avatar_url = url
    prof.save(update_fields=['avatar_url'])
    return Response({'avatar_url': url})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def zee_people(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    q = str(r.query_params.get('q') or '').strip().lower()
    users = User.objects.filter(is_active=True).exclude(id=u.id)
    if u.role != 'admin':
        users = users.filter(role__in=['student', 'teacher'])
    if u.role == 'teacher':
        users = users.filter(Q(role='student') | Q(role='teacher'))
    if q:
        users = users.filter(full_name__icontains=q)
    users = users.order_by('role', 'full_name')[:100]
    return Response({'people': [_zee_user_info(x) for x in users]})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def zee_conversations(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    if r.method == 'POST':
        other_id = r.data.get('userId')
        try:
            other = User.objects.get(id=other_id, is_active=True)
        except Exception:
            return err('Foydalanuvchi topilmadi.', 404)
        if other.id == u.id:
            return err('O`zingiz bilan suhbat ochib bo`lmaydi.')
        if other.role not in ('student', 'teacher') and u.role != 'admin':
            return err('Bu foydalanuvchi bilan suhbat mumkin emas.', 403)
        a, b = _zee_conv_pair(u, other)
        c, _ = Conversation.objects.get_or_create(user_a_id=a, user_b_id=b)
        return Response({'conversation': _zee_conv_json(c, u.id)}, status=201)
    convs = Conversation.objects.filter(Q(user_a=u) | Q(user_b=u)).order_by('-id')[:60]
    return Response({'conversations': [_zee_conv_json(c, u.id) for c in convs]})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def zee_messages(r, conv_id):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    try:
        c = Conversation.objects.get(id=conv_id)
    except Conversation.DoesNotExist:
        return err('Suhbat topilmadi.', 404)
    if u.id not in (c.user_a_id, c.user_b_id) and u.role != 'admin':
        return err('Ruxsat yo`q.', 403)
    if r.method == 'POST':
        text = str(r.data.get('text') or '').strip()[:2000]
        if not text:
            return err('Xabar bo`sh.')
        if not _rate_limit(_client_key(r, 'zee_msg'), 60):
            return err('Juda ko`p xabar. Biroz kuting.', 429)
        m = ZeeMessage.objects.create(conversation=c, sender=u, text=text)
        return Response({'message': _zee_msg_json(m)}, status=201)
    after = r.query_params.get('after')
    qs = c.messages.order_by('id')
    if after and str(after).isdigit():
        qs = qs.filter(id__gt=int(after))
    msgs = list(qs[:200])
    # mark other's messages as read
    c.messages.filter(read_at__isnull=True).exclude(sender=u).update(read_at=timezone.now())
    return Response({'messages': [_zee_msg_json(m) for m in msgs]})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def zee_unread(r):
    u = current_user(r)
    if not u:
        return err('Ruxsat yo`q.', 403)
    convs = Conversation.objects.filter(Q(user_a=u) | Q(user_b=u))
    ids = list(convs.values_list('id', flat=True))
    count = ZeeMessage.objects.filter(conversation_id__in=ids, read_at__isnull=True).exclude(sender=u).count()
    return Response({'unread': count})


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def zee_admin_delete(r, kind, pk):
    if r.user is None or current_user(r).role != 'admin':
        return err('Ruxsat yo`q.', 403)
    if kind == 'post':
        ZeePost.objects.filter(id=pk).delete()
    elif kind == 'message':
        ZeeMessage.objects.filter(id=pk).delete()
    else:
        return err('Noto`g`ri tur.', 400)
    return Response({'deleted': True})


# ---------------------------------------------------------------- public posts (Khabibullayev posts)
POST_EMOJIS = ['like', 'love', 'fire', 'clap', 'wow']
POST_KINDS = ['text', 'image', 'video', 'file']
POST_MEDIA_MAX = 40 * 1024 * 1024  # 40MB for video/file, images separately compressed by client


def _post_json(p, visitor_id=None):
    counts = {}
    for row in p.reactions.values('emoji').annotate(c=Count('id')):
        counts[row['emoji']] = row['c']
    mine = []
    if visitor_id:
        mine = list(p.reactions.filter(visitor_id=visitor_id).values_list('emoji', flat=True))
    return {
        'id': p.id,
        'title': p.title,
        'body': p.body,
        'kind': p.kind,
        'media_url': p.media_url,
        'media_name': p.media_name,
        'pinned': p.pinned,
        'authorName': p.author.full_name if p.author else 'Administrator',
        'created_at': p.created_at,
        'updated_at': p.updated_at,
        'reactions': counts,
        'myReactions': mine,
        'totalReactions': sum(counts.values()),
    }


@api_view(['GET'])
def public_posts(r):
    visitor = str(r.query_params.get('visitorId') or r.META.get('HTTP_X_VISITOR_ID') or '')[:80]
    qs = Post.objects.select_related('author').order_by('-pinned', '-created_at')[:100]
    return Response({'posts': [_post_json(p, visitor) for p in qs]})


@api_view(['POST'])
def public_post_react(r, pk):
    visitor = str(r.data.get('visitorId') or r.META.get('HTTP_X_VISITOR_ID') or '').strip()[:80]
    emoji = str(r.data.get('emoji') or 'like').strip()
    if not visitor:
        return err('Visitor ID kerak.', 400)
    if emoji not in POST_EMOJIS:
        return err('Noto`g`ri reaksiya.', 400)
    try:
        post = Post.objects.get(id=pk)
    except Post.DoesNotExist:
        return err('Post topilmadi.', 404)
    existing = PostReaction.objects.filter(post=post, visitor_id=visitor, emoji=emoji).first()
    if existing:
        existing.delete()
        active = False
    else:
        PostReaction.objects.create(post=post, visitor_id=visitor, emoji=emoji)
        active = True
    return Response(_post_json(post, visitor) | {'active': active})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def admin_post_media(r):
    if not admin_guard(r):
        return err('Ruxsat yo`q.', 403)
    f = r.FILES.get('file')
    if not f:
        return err('Fayl tanlanmagan.')
    if f.size > POST_MEDIA_MAX:
        return err('Fayl hajmi 40 MB dan oshmasligi kerak.')
    kind = str(r.data.get('kind') or 'file')
    if kind not in POST_KINDS:
        kind = 'file'
    try:
        from .supabase_storage import is_configured, upload_bytes
        if not is_configured():
            return err('Media storage sozlanmagan.', 503)
    except Exception:
        return err('Media storage sozlanmagan.', 503)
    import mimetypes as _mt
    raw = f.read()
    ct = getattr(f, 'content_type', None) or _mt.guess_type(f.name or '')[0] or 'application/octet-stream'
    ext = os.path.splitext(f.name or '')[1].lower() or (_mt.guess_extension(ct) or '.bin')
    # safe ext
    if not re.match(r'^\.[a-z0-9]{1,8}$', ext):
        ext = '.bin'
    path = f"posts/{secrets.token_hex(8)}{ext}"
    url = upload_bytes(raw, path, content_type=ct, upsert=True)
    return Response({'url': url, 'name': (f.name or 'file')[:255], 'content_type': ct})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def admin_posts(r):
    if not admin_guard(r):
        return err('Ruxsat yo`q.', 403)
    if r.method == 'GET':
        qs = Post.objects.select_related('author').order_by('-pinned', '-created_at')[:100]
        return Response({'posts': [_post_json(p) for p in qs]})
    d = r.data
    title = str(d.get('title') or '').strip()[:200]
    body = str(d.get('body') or '').strip()[:5000]
    kind = str(d.get('kind') or 'text')
    media_url = str(d.get('media_url') or '').strip()
    media_name = str(d.get('media_name') or '').strip()[:255]
    pinned = bool(d.get('pinned'))
    if kind not in POST_KINDS:
        return err('Post turi noto`g`ri.')
    if not title and not body and not media_url:
        return err('Post matni, sarlavhasi yoki fayli bo`lishi kerak.')
    if kind in ('image', 'video', 'file') and not media_url:
        return err('Media fayl yuklanmagan.')
    u = current_user(r)
    p = Post.objects.create(author=u, title=title, body=body, kind=kind,
                            media_url=media_url, media_name=media_name, pinned=pinned)
    return Response({'post': _post_json(p)}, status=201)


@api_view(['PUT', 'PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def admin_post_item(r, pk):
    if not admin_guard(r):
        return err('Ruxsat yo`q.', 403)
    try:
        p = Post.objects.get(id=pk)
    except Post.DoesNotExist:
        return err('Post topilmadi.', 404)
    if r.method == 'DELETE':
        p.delete()
        return Response({'deleted': True})
    d = r.data
    if 'title' in d:
        p.title = str(d.get('title') or '').strip()[:200]
    if 'body' in d:
        p.body = str(d.get('body') or '').strip()[:5000]
    if 'pinned' in d:
        p.pinned = bool(d.get('pinned'))
    if 'media_url' in d:
        p.media_url = str(d.get('media_url') or '').strip()
    if 'media_name' in d:
        p.media_name = str(d.get('media_name') or '').strip()[:255]
    if 'kind' in d and d.get('kind') in POST_KINDS:
        p.kind = d.get('kind')
    p.save()
    return Response({'post': _post_json(p)})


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
            val = d.get('isActive')
            u.is_active = val.strip().lower() in ('1', 'true', 'yes') if isinstance(val, str) else bool(val)
        if 'isApproved' in d:
            val = d.get('isApproved')
            u.is_approved = val.strip().lower() in ('1', 'true', 'yes') if isinstance(val, str) else bool(val)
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
        'id': s.id, 'userId': s.user_id, 'first_name': s.first_name, 'last_name': s.last_name,
        'student_code': s.student_code, 'login': s.login,
        'class_id': s.school_class_id, 'class_name': s.school_class.name,
        'is_active': bool(s.user and s.user.is_active)}
        for s in Student.objects.select_related('school_class', 'user')]})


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
        uid = s.user_id
        s.delete()
        if uid:
            User.objects.filter(id=uid).delete()
        return Response({'deleted': True})
    d = r.data
    if 'isActive' in d:
        active = d.get('isActive')
        if isinstance(active, str):
            active = active.strip().lower() in ('1', 'true', 'yes')
        if s.user:
            s.user.is_active = bool(active)
            s.user.save(update_fields=['is_active'])
    s.first_name = str(d.get('firstName', s.first_name)).strip() or s.first_name
    s.last_name = str(d.get('lastName', s.last_name)).strip() or s.last_name
    s.save()
    return Response({'saved': True, 'is_active': bool(s.user and s.user.is_active)})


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
        try:
            from .supabase_storage import delete_test_images
            delete_test_images(t.id)
        except Exception:
            pass
        t.delete()
        return Response({'deleted': True})
    new_status = r.data.get('status', t.status)
    if new_status not in [c[0] for c in Test.STATUS]:
        return err('Test holati noto`g`ri.')
    t.status = new_status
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