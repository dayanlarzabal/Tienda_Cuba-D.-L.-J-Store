#!/usr/bin/env python3
"""Escáner de APK de HANDMADE D.L.J STORE (se ejecuta en GitHub Actions).

Para cada APK de vendedor pendiente: lo descarga, calcula su SHA-256, comprueba que
sea un APK de verdad, lo analiza en VirusTotal y guarda el resultado en el servidor.
Solo usa la librería estándar de Python.
"""
import hashlib
import ipaddress
import json
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SUPABASE_URL = os.environ.get('SUPABASE_URL', '').rstrip('/')
ANON_KEY = os.environ.get('SUPABASE_ANON_KEY', '')
SCANNER_TOKEN = os.environ.get('SCANNER_TOKEN', '')
VT_KEY = os.environ.get('VT_API_KEY', '')
VT_BASE = os.environ.get('VT_BASE', 'https://www.virustotal.com/api/v3').rstrip('/')
ALLOW_HTTP = os.environ.get('SCAN_ALLOW_HTTP') == '1'  # solo para pruebas
ALLOW_PRIVATE = os.environ.get('SCAN_ALLOW_PRIVATE') == '1'  # solo para pruebas
MAX_BYTES = int(float(os.environ.get('SCAN_MAX_MB', '300')) * 1024 * 1024)
DEADLINE = time.time() + float(os.environ.get('SCAN_BUDGET_SEC', '1500'))
POLL_SEC = float(os.environ.get('SCAN_POLL_SEC', '20'))
RATE_SLEEP = float(os.environ.get('SCAN_RATE_SLEEP', '65'))

SUMMARY = []


def log(msg):
    print(msg, flush=True)
    SUMMARY.append(msg)


def http(method, url, headers=None, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def rpc(name, args):
    code, body = http(
        'POST', '%s/rest/v1/rpc/%s' % (SUPABASE_URL, name),
        {'apikey': ANON_KEY, 'Content-Type': 'application/json'},
        json.dumps(args).encode())
    if code >= 300:
        raise RuntimeError('%s: HTTP %s %r' % (name, code, body[:200]))
    return json.loads(body) if body else None


def time_left():
    return DEADLINE - time.time()


# ---------- descarga y comprobaciones locales ----------

def check_url(url):
    """Solo https y solo direcciones públicas: el escáner nunca visita redes internas."""
    parts = urllib.parse.urlparse(url)
    if parts.scheme != 'https' and not (ALLOW_HTTP and parts.scheme == 'http'):
        raise ValueError('El enlace debe empezar por https://')
    host = parts.hostname
    if not host:
        raise ValueError('El enlace no es válido')
    if ALLOW_PRIVATE:
        return
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError('No se encontró el sitio del enlace')
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split('%')[0])
        if not ip.is_global:
            raise ValueError('El enlace apunta a una dirección interna, no se permite')


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(SafeRedirect)


def download(url):
    """Descarga a un archivo temporal. Devuelve (ruta, sha256, tamaño)."""
    check_url(url)
    req = urllib.request.Request(url, headers={'User-Agent': 'DLJ-Store-Scanner/1.0'})
    h = hashlib.sha256()
    size = 0
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.apk')
    try:
        with OPENER.open(req, timeout=60) as r:
            ctype = (r.headers.get('Content-Type') or '').lower()
            if 'text/html' in ctype:
                raise ValueError('El enlace abre una página web, no descarga el APK directo. '
                                 'Usa un enlace directo al archivo.')
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError('El APK supera los %d MB del escaneo automático. '
                                     'El administrador debe revisarlo a mano.' % (MAX_BYTES // 1048576))
                if time_left() < 30:
                    raise TimeoutError('se agotó el tiempo de esta ejecución; se reintentará')
                h.update(chunk)
                tmp.write(chunk)
        tmp.close()
        return tmp.name, h.hexdigest(), size
    except BaseException:
        tmp.close()
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise


def apk_problem(path):
    """Devuelve un texto si el archivo no parece un APK de Android; None si está bien."""
    size = os.path.getsize(path)
    with open(path, 'rb') as f:
        if f.read(4) != b'PK\x03\x04':
            return 'El archivo no es un APK (no es un ZIP válido).'
        f.seek(max(0, size - 8 * 1024 * 1024))
        tail = f.read()
    if b'AndroidManifest.xml' not in tail:
        return 'El archivo no contiene AndroidManifest.xml: no parece un APK de Android.'
    return None


# ---------- VirusTotal ----------

def vt(method, path, data=None, headers=None, url=None, timeout=120):
    h = {'x-apikey': VT_KEY, 'accept': 'application/json'}
    h.update(headers or {})
    for _ in range(6):
        code, body = http(method, url or (VT_BASE + path), h, data, timeout)
        if code == 429:  # límite de la cuenta gratuita (4 peticiones por minuto)
            if time_left() < RATE_SLEEP + 30:
                raise TimeoutError('límite de VirusTotal; se reintentará en la próxima ejecución')
            time.sleep(RATE_SLEEP)
            continue
        return code, body
    raise RuntimeError('VirusTotal: demasiadas peticiones')


def vt_stats_by_hash(sha):
    code, body = vt('GET', '/files/%s' % sha)
    if code == 404:
        return None
    if code != 200:
        raise RuntimeError('VirusTotal respondió %s' % code)
    attrs = json.loads(body)['data']['attributes']
    return attrs.get('last_analysis_stats') or None


def vt_upload_and_wait(path):
    size = os.path.getsize(path)
    boundary = uuid.uuid4().hex
    with open(path, 'rb') as f:
        content = f.read()
    body = (('--%s\r\nContent-Disposition: form-data; name="file"; filename="app.apk"\r\n'
             'Content-Type: application/octet-stream\r\n\r\n') % boundary).encode() \
        + content + ('\r\n--%s--\r\n' % boundary).encode()
    headers = {'Content-Type': 'multipart/form-data; boundary=%s' % boundary}
    if size > 32 * 1024 * 1024:
        code, resp = vt('GET', '/files/upload_url')
        if code != 200:
            raise RuntimeError('VirusTotal no dio la dirección de subida (%s)' % code)
        code, resp = vt('POST', None, body, headers, url=json.loads(resp)['data'], timeout=900)
    else:
        code, resp = vt('POST', '/files', body, headers, timeout=900)
    if code != 200:
        raise RuntimeError('VirusTotal rechazó la subida (%s)' % code)
    analysis_id = json.loads(resp)['data']['id']
    while time_left() > 30:
        code, resp = vt('GET', '/analyses/%s' % analysis_id)
        if code == 200:
            attrs = json.loads(resp)['data']['attributes']
            if attrs.get('status') == 'completed':
                return attrs.get('stats') or {}
        time.sleep(POLL_SEC)
    raise TimeoutError('VirusTotal tarda en analizar el archivo; se reintentará')


def decide(stats):
    mal = int(stats.get('malicious', 0))
    sus = int(stats.get('suspicious', 0))
    clean = int(stats.get('harmless', 0)) + int(stats.get('undetected', 0))
    summary = 'VirusTotal: %d malicioso(s), %d sospechoso(s), %d sin detección' % (mal, sus, clean)
    if mal >= 3:
        return 'flagged', summary
    if mal >= 1 or sus >= 3:
        return 'pending', summary + '. Pocas detecciones: el administrador debe revisarlo.'
    return 'clean', summary


# ---------- proceso de cada APK ----------

def report(item, sha, status, notes):
    rpc('dlj_scanner_report', {
        'p_token': SCANNER_TOKEN, 'p_id': item['id'], 'p_url': item['url'],
        'p_sha256': sha or '', 'p_status': status, 'p_notes': notes,
    })


def process(item):
    name = item.get('name', item['id'])
    path = None
    try:
        path, sha, size = download(item['url'])
        problem = apk_problem(path)
        if problem:
            report(item, '', 'pending', problem)
            log('⚠️ %s: %s' % (name, problem))
            return
        if item.get('mode') == 'recheck' and sha == item.get('sha256'):
            report(item, sha, 'clean', 'Revisión periódica: el archivo no cambió.')
            log('✅ %s: sin cambios (%s…)' % (name, sha[:12]))
            return
        if not VT_KEY:
            note = ('El archivo es un APK válido, pero no hay antivirus configurado. '
                    'Revísalo a mano en virustotal.com. SHA-256: %s' % sha)
            report(item, sha, 'pending', note)
            log('⚠️ %s: %s' % (name, note))
            return
        stats = vt_stats_by_hash(sha)
        if stats is None:
            stats = vt_upload_and_wait(path)
        status, notes = decide(stats)
        report(item, sha, status, notes)
        icon = {'clean': '✅', 'flagged': '🚨', 'pending': '⚠️'}[status]
        log('%s %s: %s [%s…]' % (icon, name, notes, sha[:12]))
    except TimeoutError as e:
        log('⏳ %s: %s' % (name, e))
    except Exception as e:  # el fallo de un APK no detiene a los demás
        msg = str(e)[:300]
        log('⚠️ %s: %s' % (name, msg))
        try:
            report(item, '', 'pending', 'No se pudo analizar: %s' % msg)
        except Exception as e2:
            log('   (no se pudo guardar el aviso: %s)' % str(e2)[:150])
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def main():
    missing = [n for n, v in (('SUPABASE_URL', SUPABASE_URL), ('SUPABASE_ANON_KEY', ANON_KEY),
                              ('SCANNER_TOKEN', SCANNER_TOKEN)) if not v]
    if missing:
        log('Faltan ajustes: %s' % ', '.join(missing))
        return 1
    if not VT_KEY:
        log('Aviso: no hay VT_API_KEY; solo se comprobará que sea un APK válido y su SHA-256.')
    queue = rpc('dlj_scanner_queue', {'p_token': SCANNER_TOKEN}) or []
    log('APK por revisar: %d' % len(queue))
    for item in queue:
        if time_left() < 60:
            log('Se acabó el tiempo de esta ejecución; el resto queda para la próxima.')
            break
        process(item)
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        with open(path, 'a', encoding='utf-8') as f:
            f.write('### Escáner de APK\n\n' + '\n\n'.join(SUMMARY) + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
