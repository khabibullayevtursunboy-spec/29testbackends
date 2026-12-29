import os
import uuid
import mimetypes
from urllib.parse import quote

import requests
from django.conf import settings


def _cfg():
    url = (getattr(settings, 'SUPABASE_URL', '') or os.getenv('SUPABASE_URL', '')).rstrip('/')
    key = (getattr(settings, 'SUPABASE_SERVICE_ROLE_KEY', '') or os.getenv('SUPABASE_SERVICE_ROLE_KEY', '') or os.getenv('SUPABASE_KEY', '') or os.getenv('SUPABASE_SERVICE_KEY', '')).strip()
    bucket = (getattr(settings, 'SUPABASE_BUCKET', '') or os.getenv('SUPABASE_BUCKET', '') or 'rasmlar_uchun_test_platforma').strip()
    return url, key, bucket


def is_configured() -> bool:
    url, key, _ = _cfg()
    return bool(url and key)


def _headers(content_type: str = 'application/octet-stream', upsert: bool = True):
    _, key, _ = _cfg()
    h = {
        'Authorization': f'Bearer {key}',
        'apikey': key,
        'Content-Type': content_type,
    }
    if upsert:
        h['x-upsert'] = 'true'
    return h


def public_url(path: str) -> str:
    url, _, bucket = _cfg()
    path = (path or '').lstrip('/')
    encoded = '/'.join(quote(part, safe='') for part in path.split('/'))
    return f"{url}/storage/v1/object/public/{bucket}/{encoded}"


def upload_bytes(data: bytes, path: str, content_type: str = 'application/octet-stream', upsert: bool = True) -> str:
    """Upload bytes to Supabase Storage and return public URL."""
    url, key, bucket = _cfg()
    if not url or not key:
        raise ValueError('Supabase Storage sozlanmagan (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY).')
    path = path.lstrip('/')
    encoded = '/'.join(quote(part, safe='') for part in path.split('/'))
    endpoint = f"{url}/storage/v1/object/{bucket}/{encoded}"
    resp = requests.post(endpoint, headers=_headers(content_type, upsert=upsert), data=data, timeout=30)
    if not resp.ok:
        # fallback to PUT
        resp2 = requests.put(endpoint, headers=_headers(content_type, upsert=upsert), data=data, timeout=30)
        if not resp2.ok:
            detail = ''
            try:
                detail = (resp2.text or resp.text or '')[:300]
            except Exception:
                pass
            raise ValueError(f'Supabase upload xatolik: {resp2.status_code} {detail}')
    return public_url(path)


def upload_question_image(file_obj, test_id: int | None = None, filename: str = 'image.webp') -> str:
    """Upload a question image file and return its public URL."""
    data = file_obj.read()
    if not data:
        raise ValueError('Rasm fayli bo`sh.')
    content_type = getattr(file_obj, 'content_type', None) or mimetypes.guess_type(filename)[0] or 'application/octet-stream'
    ext = os.path.splitext(filename or '')[1].lower()
    allowed = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.gif': 'image/gif'}
    if ext not in allowed:
        ct_map = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif'}
        ext = ct_map.get(content_type, '.webp')
        content_type = allowed.get(ext, 'image/webp')
    else:
        content_type = allowed[ext]
    folder = f"test_{int(test_id)}" if test_id else "test_pending"
    name = f"q_{uuid.uuid4().hex[:12]}{ext}"
    path = f"{folder}/{name}"
    return upload_bytes(data, path, content_type=content_type, upsert=True)


def delete_folder(prefix: str) -> int:
    """Delete all objects under a prefix (folder) in the bucket. Returns count deleted (best-effort)."""
    url, key, bucket = _cfg()
    if not url or not key:
        return 0
    prefix = (prefix or '').strip().strip('/')
    if not prefix:
        return 0
    list_endpoint = f"{url}/storage/v1/object/list/{bucket}"
    headers = {
        'Authorization': f'Bearer {key}',
        'apikey': key,
        'Content-Type': 'application/json',
    }
    deleted = 0
    offset = 0
    while True:
        payload = {
            'prefix': prefix,
            'limit': 100,
            'offset': offset,
            'sortBy': {'column': 'name', 'order': 'asc'},
        }
        try:
            resp = requests.post(list_endpoint, headers=headers, json=payload, timeout=30)
            if not resp.ok:
                break
            items = resp.json() or []
        except Exception:
            break
        if not items:
            break
        paths = []
        for it in items:
            name = (it.get('name') or '').lstrip('/')
            if not name:
                continue
            if name.startswith(prefix + '/'):
                full = name
            else:
                full = f"{prefix}/{name}"
            paths.append(full)
        paths = list(dict.fromkeys([p for p in paths if p]))
        if paths:
            del_endpoint = f"{url}/storage/v1/object/{bucket}"
            try:
                dresp = requests.delete(del_endpoint, headers=headers, json={'prefixes': paths}, timeout=30)
                if dresp.ok:
                    deleted += len(paths)
                else:
                    for pth in paths:
                        encoded = '/'.join(quote(part, safe='') for part in pth.split('/'))
                        try:
                            r1 = requests.delete(
                                f"{url}/storage/v1/object/{bucket}/{encoded}",
                                headers={'Authorization': f'Bearer {key}', 'apikey': key},
                                timeout=20,
                            )
                            if r1.ok:
                                deleted += 1
                        except Exception:
                            pass
            except Exception:
                pass
        if len(items) < 100:
            break
        offset += 100
    return deleted


def delete_test_images(test_id: int) -> int:
    if not test_id:
        return 0
    return delete_folder(f"test_{int(test_id)}")


def extract_storage_path(public_url_value: str) -> str | None:
    """If URL is our supabase public object URL, return object path inside bucket."""
    url, _, bucket = _cfg()
    if not url or not public_url_value:
        return None
    marker = f"/storage/v1/object/public/{bucket}/"
    if marker in public_url_value:
        return public_url_value.split(marker, 1)[1].split('?')[0]
    return None


def move_object(old_path: str, new_path: str) -> bool:
    url, key, bucket = _cfg()
    if not url or not key:
        return False
    endpoint = f"{url}/storage/v1/object/move"
    headers = {
        'Authorization': f'Bearer {key}',
        'apikey': key,
        'Content-Type': 'application/json',
    }
    try:
        resp = requests.post(endpoint, headers=headers, json={
            'bucketId': bucket,
            'sourceKey': (old_path or '').lstrip('/'),
            'destinationKey': (new_path or '').lstrip('/'),
        }, timeout=30)
        return resp.ok
    except Exception:
        return False


def normalize_question_image_for_test(image_value: str, test_id: int) -> str:
    """If image is in our bucket but not under test_{test_id}/, move it there and return new public URL."""
    if not image_value or not test_id:
        return image_value or ''
    path = extract_storage_path(image_value)
    if not path:
        return image_value
    expected_prefix = f"test_{int(test_id)}/"
    if path.startswith(expected_prefix):
        return image_value
    filename = os.path.basename(path) or f"q_{uuid.uuid4().hex[:10]}.webp"
    new_path = f"{expected_prefix}{filename}"
    if move_object(path, new_path):
        return public_url(new_path)
    return image_value
