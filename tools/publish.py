#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Publish the latest A-share brief HTML to GitHub Pages (cloud-task edition).

Self-contained: Python 3 standard library only. No git, no local clone,
no machine-specific paths or token files. All repository work is done
through the GitHub REST API.

Usage:
    GITHUB_TOKEN=<token> python3 publish.py [path/to/brief.html]

What it does:
    1. locate the newest brief HTML (explicit path, or auto-discovery in the
       current working directory / Desktop / Downloads)
    2. clean local-preview links, inject the calendar widget script
    3. build  archive/YYYY-MM-DD.html  (permanent archive)
              index.html               (always the latest issue)
              dates.json               (dates list for the calendar)
    4. compare with the remote tree; if nothing changed -> NO_CHANGE
    5. create blobs/tree/commit and fast-forward main via the REST API
    6. poll the live site until the new issue is actually online

Environment:
    GITHUB_TOKEN / GH_TOKEN   required: token with contents:write on the repo
    BRIEF_HTML                optional: explicit path to the brief html
    REPO_SLUG                 optional: default ChuboHuang/a-share-brief
    SITE_URL                  optional: default https://chubohuang.github.io/a-share-brief/
    BRANCH                    optional: default main (debug/testing)
    VERIFY_TRIES              optional: default 12  (debug/testing)
    VERIFY_INTERVAL           optional: default 15  seconds (debug/testing)

Output: the last line is always  RESULT: <STATUS> ...
    PUBLISHED / NO_CHANGE / PUSHED_BUT_UNVERIFIED / FAIL
Exit codes: 0 ok or no change, 1 fail, 2 pushed but live check timed out.
"""

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date as _date
from datetime import datetime

API = 'https://api.github.com'
REPO_SLUG = os.environ.get('REPO_SLUG', 'ChuboHuang/a-share-brief').strip()
SITE_URL = os.environ.get('SITE_URL', 'https://chubohuang.github.io/a-share-brief/').strip()
if not SITE_URL.endswith('/'):
    SITE_URL += '/'
BRANCH = os.environ.get('BRANCH', 'main').strip() or 'main'
VERIFY_TRIES = int(os.environ.get('VERIFY_TRIES', '12'))
VERIFY_INTERVAL = float(os.environ.get('VERIFY_INTERVAL', '15'))
UA = 'a-share-brief-publisher'


# --------------------------------------------------------------------------- io

def say(msg):
    print(msg, flush=True)


def finish(status, code=0, **kv):
    parts = ['RESULT: ' + status]
    for k, v in kv.items():
        if v is not None:
            parts.append('%s=%s' % (k, v))
    say(' '.join(parts))
    sys.exit(code)


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__('HTTP %s: %s' % (status, message))
        self.status = status
        self.message = message


def _open(url, method='GET', headers=None, body=None, timeout=40):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def api(method, path, token, body=None, ok=(200, 201)):
    """Call the GitHub REST API with retries on transient failures."""
    url = API + path
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    headers = {
        'Authorization': 'Bearer ' + token,
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': UA,
    }
    if data is not None:
        headers['Content-Type'] = 'application/json; charset=utf-8'

    last = None
    for attempt in range(4):
        try:
            status, raw = _open(url, method, headers, data)
            if status in ok:
                return json.loads(raw.decode('utf-8')) if raw else {}
            last = ApiError(status, raw.decode('utf-8', 'replace')[:300])
        except urllib.error.HTTPError as e:
            detail = ''
            try:
                detail = e.read().decode('utf-8', 'replace')
            except Exception:
                pass
            try:
                detail = str(json.loads(detail).get('message', detail))
            except Exception:
                pass
            detail = ' '.join(detail.split())[:300]
            err = ApiError(e.code, detail)
            low = detail.lower()
            transient = (
                e.code >= 500
                or e.code == 429
                or (e.code == 403 and ('rate limit' in low or 'abuse' in low))
            )
            if not transient:
                raise err
            last = err
            wait = 2 * (attempt + 1)
            ra = e.headers.get('Retry-After') if e.headers else None
            if ra and str(ra).isdigit():
                wait = min(int(ra), 10)
            time.sleep(wait)
            continue
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = ApiError(0, 'network error: %s' % e)
            time.sleep(2 * (attempt + 1))
            continue
        time.sleep(2 * (attempt + 1))
    raise last if last else ApiError(0, 'unknown api error')


def fetch_live(url, timeout=25):
    headers = {'User-Agent': UA, 'Cache-Control': 'no-cache', 'Pragma': 'no-cache'}
    status, raw = _open(url, 'GET', headers, None, timeout)
    return status, raw.decode('utf-8', 'replace')


def blob_sha(data):
    h = hashlib.sha1()
    h.update(b'blob %d\0' % len(data))
    h.update(data)
    return h.hexdigest()


# ------------------------------------------------------------------ html utils

def clean_html(text):
    # local preview links -> pure anchors
    text = re.sub(r'https?://127\.0\.0\.1:\d+/[^"\'\s>]*\.html#', '#', text)
    # drop the "saved from url" comment (may span lines)
    text = re.sub(r'<!--\s*saved from url=.*?-->\s*', '', text, flags=re.S)
    # drop any previously injected calendar tag so re-publishing stays clean
    text = re.sub(r'<script[^>]*assets/calendar\.js[^>]*>\s*</script>\s*', '', text, flags=re.I)
    return text


def inject_calendar(text, prefix):
    tag = '<script src="' + prefix + 'assets/calendar.js" defer></script>'
    i = text.lower().rfind('</body>')
    if i >= 0:
        return text[:i] + tag + '\n' + text[i:]
    return text + '\n' + tag + '\n'


def resolve_date(name, mtime):
    patterns = (
        r'(20\d{2})\s*[.\-_/年]\s*(\d{1,2})\s*[.\-_/月]\s*(\d{1,2})',
        r'(20\d{2})(\d{2})(\d{2})',
    )
    for pat in patterns:
        m = re.search(pat, name)
        if m:
            try:
                return _date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
            except ValueError:
                pass
    return datetime.fromtimestamp(mtime).date().isoformat()


# ------------------------------------------------------------------ discovery

SKIP_DIRS = {'.git', 'node_modules', 'archive', 'assets', '.venv', 'venv',
             '__pycache__', '.workbuddy', 'site-packages'}


def iter_html_files(root, max_depth=4):
    root = os.path.abspath(root)
    base_depth = root.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.')]
        if depth >= max_depth:
            dirnames[:] = []
        for fn in filenames:
            low = fn.lower()
            if not low.endswith('.html'):
                continue
            if low == 'index.html' or re.fullmatch(r'\d{4}-\d{2}-\d{2}\.html', fn):
                continue
            yield os.path.join(dirpath, fn)


def find_source():
    """Return (path, scanned_count) or (None, scanned_count)."""
    roots = []
    seen = set()
    home = os.path.expanduser('~')
    for cand in (os.getcwd(), os.path.join(home, 'Desktop'),
                 os.path.join(home, 'Downloads'), '/mnt/data'):
        if os.path.isdir(cand):
            real = os.path.realpath(cand)
            if real not in seen:
                seen.add(real)
                roots.append(cand)

    name_hits = []
    title_hits = []
    scanned = 0
    for root in roots:
        for p in iter_html_files(root):
            scanned += 1
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            bn = os.path.basename(p)
            if '简报' in bn or 'A股' in bn:
                name_hits.append((mt, p))
                continue
            try:
                with open(p, 'rb') as f:
                    head = f.read(16384).decode('utf-8', 'replace')
            except OSError:
                continue
            m = re.search(r'<title[^>]*>(.*?)</title>', head, re.I | re.S)
            if m and ('简报' in m.group(1) or 'A股' in m.group(1)):
                title_hits.append((mt, p))

    for hits in (name_hits, title_hits):
        if hits:
            hits.sort(key=lambda x: (x[0], x[1]))
            return hits[-1][1], scanned
    return None, scanned


# ----------------------------------------------------------------------- main

def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

    src_arg = None
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN') or ''
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ('-h', '--help'):
            say('usage: GITHUB_TOKEN=... python3 publish.py [path/to/brief.html]')
            return 0
        if a == '--src' and i + 1 < len(argv):
            src_arg = argv[i + 1]
            i += 2
            continue
        if a.startswith('--src='):
            src_arg = a[6:]
            i += 1
            continue
        if a == '--token' and i + 1 < len(argv):
            token = argv[i + 1]
            i += 2
            continue
        if not a.startswith('-') and src_arg is None:
            src_arg = a
        i += 1
    token = token.strip()
    if not token:
        finish('FAIL', 1, reason='GITHUB_TOKEN environment variable is not set')

    # 1. locate source html
    if src_arg:
        src = src_arg
        if os.path.isdir(src):
            finish('FAIL', 1, reason='source path is a directory, expected an html file')
        if not os.path.isfile(src):
            finish('FAIL', 1, reason='source file not found: %s' % src)
    else:
        env_src = (os.environ.get('BRIEF_HTML') or '').strip()
        if env_src:
            if not os.path.isfile(env_src):
                finish('FAIL', 1, reason='BRIEF_HTML file not found: %s' % env_src)
            src = env_src
        else:
            src, scanned = find_source()
            if not src:
                finish('FAIL', 1, reason='no brief html found (searched %d html files under cwd/Desktop/Downloads)' % scanned)
    name = os.path.basename(src)
    say('source: %s' % src)

    # 2. resolve issue date + clean html
    issue_date = resolve_date(name, os.path.getmtime(src))
    try:
        with open(src, 'rb') as f:
            raw = f.read()
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        finish('FAIL', 1, reason='source html is not valid UTF-8: %s' % name)
    text = clean_html(text)
    if '127.0.0.1' in text:
        say('WARN: 127.0.0.1 still present in cleaned html')
    tm = re.search(r'<title[^>]*>(.*?)</title>', text, re.I | re.S)
    title = ' '.join(tm.group(1).split()) if tm else ''

    # 3. build target documents
    archive_bytes = inject_calendar(text, '../').encode('utf-8')
    index_bytes = inject_calendar(text, '').encode('utf-8')

    # 4. read remote state (with a few retries for concurrent-update conflicts)
    slug = REPO_SLUG
    new_commit = None
    for attempt in range(3):
        ref = api('GET', '/repos/%s/git/ref/heads/%s' % (slug, BRANCH), token)
        base_sha = ref['object']['sha']
        base_commit = api('GET', '/repos/%s/git/commits/%s' % (slug, base_sha), token)
        base_tree = base_commit['tree']['sha']
        tree = api('GET', '/repos/%s/git/trees/%s?recursive=1' % (slug, base_tree), token)
        remote = {t['path']: t['sha'] for t in tree.get('tree', []) if t.get('type') == 'blob'}

        if 'assets/calendar.js' not in remote:
            finish('FAIL', 1, reason='assets/calendar.js missing in remote repo; calendar widget would break')

        dates = {p[len('archive/'):-5] for p in remote
                 if re.fullmatch(r'archive/\d{4}-\d{2}-\d{2}\.html', p)}
        dates.add(issue_date)
        dates_bytes = json.dumps(sorted(dates), separators=(',', ':')).encode('utf-8')

        desired = {
            'index.html': index_bytes,
            'archive/%s.html' % issue_date: archive_bytes,
            'dates.json': dates_bytes,
        }
        if '.nojekyll' not in remote:
            desired['.nojekyll'] = b''

        changed = {p: b for p, b in desired.items() if remote.get(p) != blob_sha(b)}
        if not changed:
            finish('NO_CHANGE', 0, date=issue_date, note='remote-already-up-to-date')

        entries = []
        for p in sorted(changed):
            blob = api('POST', '/repos/%s/git/blobs' % slug, token, {
                'content': base64.b64encode(changed[p]).decode('ascii'),
                'encoding': 'base64',
            })
            entries.append({'path': p, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})

        new_tree = api('POST', '/repos/%s/git/trees' % slug, token, {
            'base_tree': base_tree,
            'tree': entries,
        })['sha']
        if new_tree == base_tree:
            finish('NO_CHANGE', 0, date=issue_date, note='remote-already-up-to-date')

        new_commit = api('POST', '/repos/%s/git/commits' % slug, token, {
            'message': 'Publish brief %s' % issue_date,
            'tree': new_tree,
            'parents': [base_sha],
        })['sha']
        try:
            api('PATCH', '/repos/%s/git/refs/heads/%s' % (slug, BRANCH), token, {
                'sha': new_commit, 'force': False,
            })
        except ApiError as e:
            if e.status in (409, 422) and attempt < 2:
                say('WARN: branch moved concurrently (%s), retrying' % e)
                time.sleep(2)
                continue
            raise
        break
    if not new_commit:
        finish('FAIL', 1, reason='could not advance %s after retries' % BRANCH)

    commit_short = new_commit[:7]
    say('pushed commit %s, waiting for GitHub Pages build...' % commit_short)

    # 5. verify the live site
    ok = False
    detail = 'timeout'
    for _ in range(max(1, VERIFY_TRIES)):
        time.sleep(max(0.0, VERIFY_INTERVAL))
        ts = int(time.time() * 1000)
        try:
            s1, b1 = fetch_live('%s?v=%d' % (SITE_URL, ts))
            s2, b2 = fetch_live('%sarchive/%s.html?v=%d' % (SITE_URL, issue_date, ts))
            s3, b3 = fetch_live('%sdates.json?v=%d' % (SITE_URL, ts))
            c1 = s1 == 200 and 'assets/calendar.js' in b1 and (not title or title in b1)
            c2 = s2 == 200 and 'calendar.js' in b2
            c3 = s3 == 200 and ('"%s"' % issue_date) in b3
            if c1 and c2 and c3:
                ok = True
                break
            detail = 'index=%s archive=%s dates=%s' % (c1, c2, c3)
        except Exception as e:
            detail = '%s: %s' % (type(e).__name__, e)

    if not ok:
        finish('PUSHED_BUT_UNVERIFIED', 2, date=issue_date, commit=commit_short,
               via='api', url=SITE_URL, detail=' '.join(str(detail).split()))

    finish('PUBLISHED', 0, date=issue_date, commit=commit_short, via='api',
           title=title, url=SITE_URL, archive='%sarchive/%s.html' % (SITE_URL, issue_date))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main() or 0)
    except SystemExit:
        raise
    except ApiError as e:
        finish('FAIL', 1, reason='github api error: %s' % ' '.join(str(e).split()))
    except Exception as e:  # noqa: BLE001
        finish('FAIL', 1, reason='%s: %s' % (type(e).__name__, ' '.join(str(e).split())))
