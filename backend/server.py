#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""huanYuan (source-replacement) backend for <user> @ <node>."""
"""v1.9: Windows speedtest (/api/ping, /api/speedtest, /speedtest), live stall
     self-check (/api/health + active stream tracking + MP4 moov layout check),
     anti-HOL-blocking streaming (bounded open-ended 206 ranges, 128KB chunks,
     TCP_NODELAY + 256KB loopback SNDBUF, targeted moov/seek fadvise instead of
     unconditional whole-file disk storm), cached manifests, HEAD support."""
import io, json, os, re, time, uuid, struct, zipfile, socket, socketserver, threading, datetime, mimetypes, logging
from logging.handlers import RotatingFileHandler
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import unquote, parse_qs, quote

ROOT    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG = os.path.join(ROOT, 'backend', 'catalog.json')
PORT    = int(os.environ.get('VOD_PORT', '18080'))
HOST    = '127.0.0.1'
VERSION = '1.9'
STARTED_AT = int(time.time())

COURSE_RE = re.compile(r'^/api/course/(\d+)$')
TRANSCRIPTS_RE = re.compile(r'^/api/transcripts/(\d+)(?:\.zip)?$')
MEDIA_RE  = re.compile(r'^/media/(\d+)/(videos|subtitles|audio|slides)/(.+)$')
SLIDES_RE = re.compile(r'^/api/slides/(\d+)/([A-Za-z0-9_.-]+)$')
WARM_RE   = re.compile(r'^/api/warm/(\d+)/(.+)$')
CTYPE = {'videos': 'video/mp4', 'subtitles': 'application/x-subrip; charset=utf-8', 'audio': 'audio/mp4',
         'slides': 'image/jpeg'}
FRONTEND = os.path.join(ROOT, 'frontend')   # 用户从 Windows 上传的前端静态文件
EXT_CT = {'.html':'text/html; charset=utf-8', '.htm':'text/html; charset=utf-8',
          '.js':'text/javascript; charset=utf-8', '.mjs':'text/javascript; charset=utf-8',
          '.css':'text/css; charset=utf-8', '.json':'application/json; charset=utf-8',
          '.png':'image/png', '.jpg':'image/jpeg', '.jpeg':'image/jpeg', '.gif':'image/gif',
          '.svg':'image/svg+xml', '.ico':'image/x-icon', '.webp':'image/webp',
          '.woff':'font/woff', '.woff2':'font/woff2', '.ttf':'font/ttf', '.eot':'application/octet-stream',
          '.mp4':'video/mp4', '.m4a':'audio/mp4', '.txt':'text/plain; charset=utf-8', '.map':'application/json'}
FADV_SEQ = 2          # POSIX_FADV_SEQUENTIAL
FADV_WILLNEED = 3     # POSIX_FADV_WILLNEED (eager prefetch into page cache)
LOOKAHEAD = 16 * 1024 * 1024   # warm 16MB around a seek point (gentle on BeeGFS)
WRITE_TIMEOUT = 60.0   # a full browser buffer can legitimately stop reading for a while
STREAM_CHUNK = 128 * 1024       # 128KB write chunks: fast abort + smooth SSH multiplexing
OPEN_RANGE_HEAD = 3 * 1024 * 1024  # cap open-ended bytes=0- for moov_first (covers moov + 1st GOP)
OPEN_RANGE_BACK_HEAD = 512 * 1024  # cap open-ended bytes=0- for moov_last (prevents 11MB SSH waste!)
OPEN_RANGE_CAP  = 2 * 1024 * 1024  # cap open-ended bytes=X- to 2MB (faster abort on rapid jumps)
VIDEO_SNDBUF    = 256 * 1024    # limit loopback send buffer to reduce SSH HOL blocking
_SPEEDTEST_BUF  = os.urandom(1024 * 1024)  # 1MiB incompressible payload (defeats ssh -C)
SPEEDTEST_DEFAULT_MB = 8.0
SPEEDTEST_MAX_MB     = 64.0

_diag = logging.getLogger('vod.playback')
_diag.setLevel(logging.INFO)
_handler = RotatingFileHandler(os.path.join(ROOT, 'backend', 'playback.jsonl'), maxBytes=10*1024*1024, backupCount=5, encoding='utf-8', delay=True)
_handler.setFormatter(logging.Formatter('%(message)s'))
_diag.addHandler(_handler)
def _log_event(kind, **values):
    try:
        values.update(record=kind, ts=time.time())
        _diag.info(json.dumps(values, ensure_ascii=False, allow_nan=False))
    except (ValueError, TypeError, OSError):
        pass

# ---------------- traffic / speed accounting ----------------
_lock = threading.Lock()
_total_bytes = 0
_total_reqs  = 0
_active      = 0
_seek_count  = 0      # partial-range (seek) requests served
_aborted     = 0      # requests cut off mid-stream (rapid drag)
_samples     = deque()
_WINDOW      = 5.0
_active_streams = {}  # stream_id -> live transfer metadata for /api/health
_stream_seq     = 0
_mp4_cache      = {}  # path -> ((mtime_ns, size), layout_dict)

# ---------------- watch history ----------------
_watch  = {}
_watch_order = []
_manifest_cache = {}

# ---------------- playback progress (persistent, survives restart) ----------------
PROG_FILE = os.path.join(ROOT, 'backend', 'progress.json')
_prog = {'version': 1, 'last': None, 'sessions': {}, 'updated': 0}
_prog_loaded = False

def _sanitize_ts(ts, now_ms=None):
    """客户端时钟可能超前（实测出现过 +9 天的 ts，会把 last 钉死、后续上报全被当成乱序丢弃）。
    合理窗口是 [0, now+60s]；超出的夹到 now，单位明显是秒的（<1e11）按秒处理。"""
    try: ts = int(ts)
    except (TypeError, ValueError): return 0
    if ts <= 0: return 0
    if ts < 100000000000: ts *= 1000          # 秒级时间戳
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    # 5s 内的轻微超前照收（正常时钟抖动）；明显超前的夹到 now —— 不能夹成 now+N，
    # 否则接下来 N 秒内的正常上报又会被当成「旧上报」丢掉
    return ts if ts <= now_ms + 5000 else now_ms

def _load_prog():
    global _prog, _prog_loaded
    if _prog_loaded: return _prog
    _prog_loaded = True
    try:
        with open(PROG_FILE, encoding='utf-8') as f: d = json.load(f)
        if isinstance(d, dict):
            now_ms = int(time.time() * 1000)
            last = d.get('last')
            if isinstance(last, dict): last['ts'] = _sanitize_ts(last.get('ts'), now_ms)
            _prog['last'] = last
            s = d.get('sessions') or {}
            s = s if isinstance(s, dict) else {}
            for v in s.values():
                if isinstance(v, dict): v['ts'] = _sanitize_ts(v.get('ts'), now_ms)
            _prog['sessions'] = s
            _prog['updated'] = d.get('updated') or 0
    except Exception:
        pass
    return _prog

def _save_prog():
    tmp = PROG_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(_prog, f, ensure_ascii=False, indent=1)
        os.replace(tmp, PROG_FILE)
        return True
    except Exception:
        return False

def _merge_prog(payload):
    """payload 与前端 localStorage 同构：{teclId,sid,t,ts,main,pip,audio,rate,subs}"""
    _load_prog()
    if not isinstance(payload, dict): return False
    try:
        tecl, sid = payload.get('teclId'), payload.get('sid')
        if tecl is None or sid is None: return False
        st = {'teclId': tecl, 'sid': sid,
              't': max(0, int(round(float(payload.get('t') or 0)))),
              'ts': _sanitize_ts(payload.get('ts') or int(time.time() * 1000)),
              'rate': payload.get('rate'), 'subs': payload.get('subs'),
              'main': payload.get('main'), 'pip': payload.get('pip'), 'audio': payload.get('audio')}
        key = '%s:%s' % (tecl, sid)
        with _lock:
            cur = _prog['sessions'].get(key)
            if cur and cur.get('ts', 0) > st['ts']: return False   # 旧上报，丢弃
            _prog['sessions'][key] = {'t': st['t'], 'ts': st['ts']}
            if (_prog['last'] or {}).get('ts', 0) <= st['ts']: _prog['last'] = st
            if len(_prog['sessions']) > 800:   # 只保留最近 800 节
                keep = sorted(_prog['sessions'].items(), key=lambda kv: kv[1].get('ts', 0), reverse=True)[:800]
                _prog['sessions'] = dict(keep)
            _prog['updated'] = int(time.time() * 1000)
            _save_prog()
        return True
    except Exception:
        return False

def _prog_view():
    _load_prog()
    with _lock:
        return {'version': 1, 'last': _prog['last'],
                'sessions': dict(_prog['sessions']), 'updated': _prog['updated']}

# ---------------- timestamp bookmarks (persistent, survives restart) ----------------
BOOKMARKS_FILE = os.path.join(ROOT, 'backend', 'bookmarks.json')
_bookmarks = {'version': 1, 'items': [], 'updated': 0}
_bookmarks_loaded = False

def _load_bookmarks():
    global _bookmarks, _bookmarks_loaded
    if _bookmarks_loaded:
        return _bookmarks
    _bookmarks_loaded = True
    try:
        with open(BOOKMARKS_FILE, encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get('items'), list):
            _bookmarks['items'] = [x for x in d['items'] if isinstance(x, dict) and x.get('id')]
            _bookmarks['updated'] = d.get('updated') or 0
    except Exception:
        pass
    return _bookmarks

def _save_bookmarks():
    tmp = BOOKMARKS_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(_bookmarks, f, ensure_ascii=False, indent=1)
        os.replace(tmp, BOOKMARKS_FILE)
        return True
    except Exception:
        return False

def _course_name_for(tecl_id):
    for c in load_catalog():
        if str(c.get('teclId')) == str(tecl_id):
            return c.get('name') or ('课程 %s' % tecl_id)
    return '课程 %s' % tecl_id

def _session_meta_for(tecl_id, sid):
    m = _get_manifest(str(tecl_id))
    if not m:
        return None, None, None
    sessions = m.get('sessions') or []
    for idx, s in enumerate(sessions, 1):
        if str(s.get('id')) == str(sid):
            t_str = (s.get('time') or '')[:16] or s.get('label') or ('节次 %s' % sid)
            return s.get('label') or '', t_str, idx
    return None, None, None

def _clean_text(val, limit=300):
    if val is None:
        return ''
    return re.sub(r'\s+', ' ', str(val)).strip()[:limit]

def _bookmarks_view(q=None):
    _load_bookmarks()
    tecl_filter = q.get('teclId', [''])[0] if q else ''
    sid_filter = q.get('sid', [''])[0] if q else ''
    with _lock:
        items = [dict(x) for x in _bookmarks['items']]
        updated = _bookmarks['updated']
    if tecl_filter:
        items = [x for x in items if str(x.get('teclId')) == str(tecl_filter)]
    if sid_filter:
        items = [x for x in items if str(x.get('sid')) == str(sid_filter)]
    items.sort(key=lambda x: (str(x.get('teclId', '')), int(x.get('sessionIndex') or 0), int(x.get('t') or 0), int(x.get('createdAt') or 0)))
    return {'version': 1, 'updated': updated, 'total': len(items), 'items': items}

def _upsert_bookmark(payload):
    _load_bookmarks()
    if not isinstance(payload, dict):
        return None, 'invalid json'
    tecl = payload.get('teclId')
    sid = payload.get('sid')
    if tecl is None or sid is None:
        return None, 'missing teclId or sid'
    try:
        tecl_i = int(tecl)
        sid_i = int(sid) if str(sid).isdigit() else str(sid)
        t_val = max(0, int(round(float(payload.get('t') or 0))))
    except (TypeError, ValueError):
        return None, 'invalid numeric field'

    now_ms = int(time.time() * 1000)
    bid = str(payload.get('id') or '').strip()
    note = _clean_text(payload.get('note'), 500)
    subtitle = _clean_text(payload.get('subtitle'), 400)
    ppt = _clean_text(payload.get('ppt'), 300)
    course_name = _clean_text(payload.get('courseName'), 120) or _course_name_for(tecl_i)
    s_label, s_title, s_idx = _session_meta_for(tecl_i, sid_i)
    session_label = _clean_text(payload.get('sessionLabel'), 120) or (s_label or '')
    session_title = _clean_text(payload.get('sessionTitle'), 120) or (s_title or ('节次 %s' % sid_i))
    try:
        session_idx = int(payload.get('sessionIndex')) if payload.get('sessionIndex') is not None else (s_idx or 0)
    except (TypeError, ValueError):
        session_idx = s_idx or 0

    with _lock:
        target = None
        if bid:
            for item in _bookmarks['items']:
                if item.get('id') == bid:
                    target = item
                    break
        elif not payload.get('allowDuplicate'):
            # Avoid accidental double-click duplicates within +-2s in the same session
            for item in _bookmarks['items']:
                if str(item.get('teclId')) == str(tecl_i) and str(item.get('sid')) == str(sid_i) and abs(int(item.get('t') or 0) - t_val) <= 2:
                    target = item
                    break

        if target is not None:
            if 't' in payload and payload.get('t') is not None:
                target['t'] = t_val
            if 'note' in payload:
                target['note'] = note
            if subtitle:
                target['subtitle'] = subtitle
            if ppt:
                target['ppt'] = ppt
            if course_name:
                target['courseName'] = course_name
            if session_label:
                target['sessionLabel'] = session_label
            if session_title:
                target['sessionTitle'] = session_title
            if session_idx:
                target['sessionIndex'] = session_idx
            target['updatedAt'] = now_ms
            res = dict(target)
            created = False
        else:
            new_item = {
                'id': 'bm_%d_%s' % (now_ms, uuid.uuid4().hex[:6]),
                'teclId': tecl_i,
                'courseName': course_name,
                'sid': sid_i,
                'sessionLabel': session_label,
                'sessionTitle': session_title,
                'sessionIndex': session_idx,
                't': t_val,
                'note': note,
                'subtitle': subtitle,
                'ppt': ppt,
                'createdAt': now_ms,
                'updatedAt': now_ms,
            }
            _bookmarks['items'].append(new_item)
            res = dict(new_item)
            created = True
        _bookmarks['updated'] = now_ms
        _save_bookmarks()
    return {'ok': True, 'created': created, 'item': res, 'updated': now_ms}, None

def _delete_bookmark(bid):
    _load_bookmarks()
    if not bid:
        return False
    with _lock:
        before = len(_bookmarks['items'])
        _bookmarks['items'] = [x for x in _bookmarks['items'] if x.get('id') != bid]
        if len(_bookmarks['items']) == before:
            return False
        _bookmarks['updated'] = int(time.time() * 1000)
        _save_bookmarks()
        return True

# ---------------- per-course crop & dual-window layout prefs (persistent) ----------------
PREFS_FILE = os.path.join(ROOT, 'backend', 'prefs.json')
_prefs = {'version': 1, 'crops': {}, 'layouts': {}, 'updated': 0}
_prefs_loaded = False

def _load_prefs():
    global _prefs, _prefs_loaded
    if _prefs_loaded:
        return _prefs
    _prefs_loaded = True
    try:
        with open(PREFS_FILE, encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict):
            _prefs['crops'] = d.get('crops') if isinstance(d.get('crops'), dict) else {}
            _prefs['layouts'] = d.get('layouts') if isinstance(d.get('layouts'), dict) else {}
            _prefs['updated'] = d.get('updated') or 0
    except Exception:
        pass
    return _prefs

def _save_prefs():
    tmp = PREFS_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(_prefs, f, ensure_ascii=False, indent=1)
        os.replace(tmp, PREFS_FILE)
        return True
    except Exception:
        return False

def _norm_rect(r, min_span=0.05):
    if not isinstance(r, dict):
        return None
    try:
        x = float(r.get('x', 0.0))
        y = float(r.get('y', 0.0))
        w = float(r.get('w', 1.0))
        h = float(r.get('h', 1.0))
    except (TypeError, ValueError):
        return None
    x = max(0.0, min(1.0 - min_span, x))
    y = max(0.0, min(1.0 - min_span, y))
    w = max(min_span, min(1.0 - x, w))
    h = max(min_span, min(1.0 - y, h))
    return {'x': round(x, 5), 'y': round(y, 5), 'w': round(w, 5), 'h': round(h, 5)}

def _prefs_view():
    _load_prefs()
    with _lock:
        return {'version': 1, 'crops': dict(_prefs['crops']),
                'layouts': dict(_prefs['layouts']), 'updated': _prefs['updated']}

def _merge_prefs(payload):
    _load_prefs()
    if not isinstance(payload, dict):
        return False
    now_ms = int(time.time() * 1000)
    changed = False
    with _lock:
        crops = payload.get('crops')
        if isinstance(crops, dict):
            for k, v in crops.items():
                ks = str(k)[:80]
                if not ks:
                    continue
                cur = _prefs['crops'].get(ks)
                cur_ts = int(cur.get('ts', 0)) if isinstance(cur, dict) else 0
                if v is None or (isinstance(v, dict) and v.get('reset')):
                    ts = _sanitize_ts((v or {}).get('ts') if isinstance(v, dict) else now_ms, now_ms) or now_ms
                    if ts >= cur_ts and ks in _prefs['crops']:
                        _prefs['crops'].pop(ks, None)
                        changed = True
                    continue
                rect = _norm_rect(v, 0.06)
                if not rect:
                    continue
                ts = _sanitize_ts(v.get('ts') or now_ms, now_ms) or now_ms
                if ts < cur_ts:
                    continue
                rect['ts'] = ts
                _prefs['crops'][ks] = rect
                changed = True

        layouts = payload.get('layouts')
        if isinstance(layouts, dict):
            for k, v in layouts.items():
                ks = str(k)[:40]
                if not ks:
                    continue
                cur = _prefs['layouts'].get(ks)
                cur_ts = int(cur.get('ts', 0)) if isinstance(cur, dict) else 0
                if v is None or (isinstance(v, dict) and v.get('reset')):
                    ts = _sanitize_ts((v or {}).get('ts') if isinstance(v, dict) else now_ms, now_ms) or now_ms
                    if ts >= cur_ts and ks in _prefs['layouts']:
                        _prefs['layouts'].pop(ks, None)
                        changed = True
                    continue
                if not isinstance(v, dict):
                    continue
                ts = _sanitize_ts(v.get('ts') or now_ms, now_ms) or now_ms
                if ts < cur_ts:
                    continue
                m_rect = _norm_rect(v.get('main'), 0.12)
                p_rect = _norm_rect(v.get('pip'), 0.12)
                if not m_rect and not p_rect:
                    continue
                entry = {'ts': ts}
                if m_rect:
                    entry['main'] = m_rect
                if p_rect:
                    entry['pip'] = p_rect
                if isinstance(v.get('z'), list) and len(v['z']) == 2:
                    entry['z'] = [int(v['z'][0]), int(v['z'][1])]
                if 'custom' in v:
                    entry['custom'] = bool(v['custom'])
                _prefs['layouts'][ks] = entry
                changed = True

        if changed:
            _prefs['updated'] = now_ms
            _save_prefs()
    return True

# ---------------- stutter awareness ----------------
_stutter = {}
REBUF_GAP = 5 * 1024 * 1024
_warmed = set()      # absolute paths with a warm in progress or done
_WARM_CHUNK = 8 * 1024 * 1024

def _warm(path):
    try:
        with open(path, 'rb') as f:
            while f.read(_WARM_CHUNK): pass   # read whole file into page cache
    except Exception: pass

def ensure_warm(path):
    with _lock:
        if path in _warmed: return False
        _warmed.add(path)
    threading.Thread(target=_warm, args=(path,), daemon=True).start()
    return True


def _human(n):
    for u in ('B','KB','MB','GB','TB'):
        if n < 1024 or u == 'TB': return '%.1f %s' % (n, u)
        n /= 1024.0

def _record_served(n):
    global _total_bytes
    now = time.monotonic()
    with _lock:
        _total_bytes += n
        _samples.append((now, _total_bytes))
        while _samples and now - _samples[0][0] > _WINDOW: _samples.popleft()

def _record_req():
    global _total_reqs
    with _lock: _total_reqs += 1

def _bump_active(d):
    global _active
    with _lock: _active = max(0, _active + d)

def _bump_seek():
    global _seek_count
    with _lock: _seek_count += 1

def _bump_aborted():
    global _aborted
    with _lock: _aborted += 1

def _speed():
    now = time.monotonic()
    with _lock:
        while _samples and now - _samples[0][0] > _WINDOW: _samples.popleft()
        if len(_samples) < 2: return 0.0
        t0, b0 = _samples[0]; t1, b1 = _samples[-1]
        dt = t1 - t0
        return (b1 - b0) / dt if dt > 0 else 0.0

def _stats():
    with _lock: tb, tr, ac, sk, ab, wf = _total_bytes, _total_reqs, _active, _seek_count, _aborted, len(_warmed)
    sp = _speed()
    return {'now': int(time.time()), 'active_connections': ac,
            'total_bytes_served': tb, 'total_bytes_human': _human(tb),
            'total_requests': tr, 'seek_requests': sk, 'aborted_requests': ab, 'warmed_files': wf,
            'speed_bps': int(sp), 'speed_human': _human(sp) + '/s', 'window_s': _WINDOW}

def _get_manifest(tecl_id):
    """manifest 缓存按 (mtime, size) 失效：增量下载改写 manifest 后不必重启进程。"""
    key = str(tecl_id)
    d = course_dir(key)
    mfp = os.path.join(d, 'manifest.json') if d else None
    stamp = None
    if mfp and os.path.isfile(mfp):
        try:
            s = os.stat(mfp); stamp = (s.st_mtime_ns, s.st_size)
        except OSError:
            stamp = None
    cached = _manifest_cache.get(key)
    if not cached or cached[0] != stamp:
        m = None
        if stamp:
            try:
                with open(mfp, encoding='utf-8') as f: m = json.load(f)
            except Exception:
                m = None
        cached = (stamp, m)
        _manifest_cache[key] = cached
    return cached[1]

def _duration_for(tecl_id, fname):
    m = _get_manifest(tecl_id)
    if not m: return None
    for s in m.get('sessions', []):
        for c in s.get('channels', []):
            if os.path.basename(c.get('file', '')) == fname: return c.get('duration_s')
    return None

def _mp4_layout(path):
    """Inspect top-level MP4 boxes to see if moov is at front or back (cached by mtime/size)."""
    if not path or not os.path.isfile(path):
        return None
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    cached = _mp4_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    sz = stamp[1]
    pos = 0
    atoms = []
    moov_off = moov_sz = None
    try:
        with open(path, 'rb') as fp:
            while pos < sz and len(atoms) < 16:
                fp.seek(pos)
                hdr = fp.read(8)
                if len(hdr) < 8:
                    break
                asize, atype = struct.unpack('>I4s', hdr)
                if asize == 1:
                    ext = fp.read(8)
                    if len(ext) < 8:
                        break
                    asize = struct.unpack('>Q', ext)[0]
                elif asize == 0:
                    asize = sz - pos
                name = atype.decode('latin1', 'replace')
                atoms.append(name)
                if name == 'moov' and moov_off is None:
                    moov_off, moov_sz = pos, asize
                if asize < 8:
                    break
                pos += asize
    except OSError:
        return None
    moov_pos = 'unknown'
    if 'moov' in atoms and 'mdat' in atoms:
        moov_pos = 'front' if atoms.index('moov') < atoms.index('mdat') else 'back'
    elif 'moov' in atoms:
        moov_pos = 'front'
    info = {'moov_pos': moov_pos, 'moov_offset': moov_off, 'moov_size': moov_sz, 'size': sz}
    _mp4_cache[path] = (stamp, info)
    return info

def _stream_open(tecl_id, fname, start, end):
    global _stream_seq
    now = time.monotonic()
    with _lock:
        _stream_seq += 1
        sid = _stream_seq
        _active_streams[sid] = {
            'id': sid, 'teclId': str(tecl_id) if tecl_id is not None else '',
            'file': fname or '', 'range_start': start, 'range_end': end,
            'sent': 0, 'started': now, 'last_write': now,
            'sample_t': now, 'sample_bytes': 0, 'recent_bps': 0.0,
        }
    return sid

def _stream_progress(sid, sent, now):
    with _lock:
        rec = _active_streams.get(sid)
        if not rec: return
        rec['sent'] = sent
        rec['last_write'] = now
        dt = now - rec['sample_t']
        if dt >= 0.35:
            rec['recent_bps'] = (sent - rec['sample_bytes']) / dt
            rec['sample_t'] = now
            rec['sample_bytes'] = sent

def _stream_close(sid):
    with _lock:
        _active_streams.pop(sid, None)

def _health(q):
    now_m = time.monotonic()
    now_w = time.time()
    with _lock:
        ac = _active
        streams_snap = [dict(v) for v in _active_streams.values()]
    sp = _speed()
    streams_out = []
    for s in streams_snap:
        el = max(0.001, now_m - s['started'])
        idle = max(0.0, now_m - s['last_write'])
        bps = s['recent_bps'] if s['recent_bps'] > 0 else (s['sent'] / el)
        streams_out.append({
            'id': s['id'], 'teclId': s['teclId'], 'file': s['file'],
            'range_start': s['range_start'], 'range_end': s['range_end'],
            'sent': s['sent'], 'elapsed_s': round(el, 2), 'idle_s': round(idle, 2),
            'bps': int(bps), 'speed_human': _human(bps) + '/s',
        })
    res = {
        'ok': True, 'ts': round(now_w, 3), 'version': VERSION,
        'uptime_s': max(0, int(now_w) - STARTED_AT),
        'active_connections': ac, 'active_video_streams': len(streams_out),
        'server_speed_bps': int(sp), 'server_speed_human': _human(sp) + '/s',
        'active_streams': streams_out[:20],
    }
    tecl = q.get('teclId', [''])[0]
    fname = q.get('file', [''])[0]
    if tecl and fname:
        d = course_dir(tecl)
        p = os.path.join(d, 'videos', fname) if d else None
        exists = bool(p and os.path.isfile(p))
        layout = _mp4_layout(p) if exists else None
        dur = _duration_for(tecl, fname) if exists else None
        sz = layout['size'] if layout else (os.path.getsize(p) if exists else 0)
        avg_bps = int(sz / dur) if (sz and dur and dur > 0) else None
        f_streams = [s for s in streams_out if s['teclId'] == str(tecl) and s['file'] == fname]
        with _lock:
            st = dict(_stutter.get((str(tecl), fname), {}))
        if st:
            st.pop('episodes', None)
        res['file'] = {
            'teclId': str(tecl), 'file': fname, 'exists': exists,
            'size': sz, 'duration_s': dur, 'avg_bitrate_bps': avg_bps,
            'avg_bitrate_human': (_human(avg_bps) + '/s') if avg_bps else None,
            'moov_pos': layout['moov_pos'] if layout else None,
            'moov_offset': layout['moov_offset'] if layout else None,
            'moov_size': layout['moov_size'] if layout else None,
            'active_streams': f_streams,
            'stutter': st or None,
        }
    return res

_SRT_BLOCK_RE = re.compile(r'(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}[^\n]*\n([\s\S]*?)(?=\n{2,}|\Z)')

def _srt_to_txt(srt_text, header=''):
    lines = []
    if header:
        lines.append(header)
        lines.append('=' * 40)
    norm = srt_text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    for m in _SRT_BLOCK_RE.finditer(norm):
        hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
        body = re.sub(r'<[^>]*>', '', m.group(4))
        body = re.sub(r'\s+', ' ', body).strip()
        if not body:
            continue
        ts = ('%02d:%02d:%02d' % (hh, mm, ss)) if hh else ('%02d:%02d' % (mm, ss))
        lines.append('[%s] %s' % (ts, body))
    return '\n'.join(lines) + '\n'

def _build_transcripts_zip(tecl_id, q):
    d = course_dir(tecl_id)
    if not d:
        return None, None, 'unknown teclId'
    sub_dir = os.path.join(d, 'subtitles')
    if not os.path.isdir(sub_dir):
        return None, None, 'no subtitles directory'

    want_txt = q.get('txt', ['1'])[0] != '0'
    want_srt = q.get('srt', ['1'])[0] != '0'
    want_nodes = q.get('nodes', ['0'])[0] == '1'
    if not (want_txt or want_srt or want_nodes):
        want_txt = True

    cname = _course_name_for(tecl_id)
    m = _get_manifest(tecl_id) or {}
    sessions = m.get('sessions') or []

    seen_srt = set()
    seen_nodes = set()
    entries = []
    for idx, s in enumerate(sessions, 1):
        label = s.get('label') or ''
        if not label:
            continue
        t_str = (s.get('time') or '')[:16]
        date_tag = t_str[:10] if len(t_str) >= 10 else ''
        safe_stem = '%02d_%s_%s' % (idx, date_tag, label) if date_tag else ('%02d_%s' % (idx, label))
        safe_stem = re.sub(r'[^A-Za-z0-9_.-]+', '_', safe_stem)
        srt_fp = os.path.join(sub_dir, label + '.srt')
        nodes_fp = os.path.join(sub_dir, label + '.nodes.json')
        has_srt = os.path.isfile(srt_fp) and os.path.getsize(srt_fp) > 0
        has_nodes = os.path.isfile(nodes_fp) and os.path.getsize(nodes_fp) > 0
        if has_srt:
            seen_srt.add(label + '.srt')
        if has_nodes:
            seen_nodes.add(label + '.nodes.json')
        entries.append((idx, t_str or label, label, safe_stem, srt_fp if has_srt else None, nodes_fp if has_nodes else None))

    # Include any extra .srt files in subtitles/ not listed in manifest
    extra_idx = 0
    for fn in sorted(os.listdir(sub_dir)):
        if fn.endswith('.srt') and fn not in seen_srt:
            fp = os.path.join(sub_dir, fn)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                extra_idx += 1
                stem = fn[:-4]
                nfp = os.path.join(sub_dir, stem + '.nodes.json')
                has_n = os.path.isfile(nfp) and os.path.getsize(nfp) > 0
                entries.append((len(entries) + 1, stem, stem, 'extra_%02d_%s' % (extra_idx, stem), fp, nfp if has_n else None))

    if q.get('info', ['0'])[0] == '1':
        srt_cnt = sum(1 for e in entries if e[4])
        nodes_cnt = sum(1 for e in entries if e[5])
        return {'teclId': str(tecl_id), 'course': cname, 'sessions': len(sessions),
                'srt_count': srt_cnt, 'nodes_count': nodes_cnt}, None, None

    buf = io.BytesIO()
    idx_lines = [
        '%s (%s) 课程转录压缩包' % (cname, tecl_id),
        '导出时间: %s' % datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        '节次总数: %d | 含转录节数: %d' % (len(entries), sum(1 for e in entries if e[4])),
        '',
    ]
    merged_chunks = []
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, t_str, label, safe_stem, srt_fp, nodes_fp in entries:
            if srt_fp:
                try:
                    with open(srt_fp, 'r', encoding='utf-8-sig', errors='replace') as f:
                        srt_text = f.read()
                except OSError:
                    srt_text = ''
                if srt_text:
                    if want_srt:
                        zf.writestr('srt/%s.srt' % safe_stem, srt_text.encode('utf-8'))
                    if want_txt:
                        hdr = '%s | 第 %02d 节 | %s | %s' % (cname, idx, t_str, label)
                        txt_body = _srt_to_txt(srt_text, hdr)
                        zf.writestr('txt/%s.txt' % safe_stem, txt_body.encode('utf-8'))
                        merged_chunks.append(txt_body)
                idx_lines.append('%02d. %s  (%s)  [OK]' % (idx, t_str, label))
            else:
                idx_lines.append('%02d. %s  (%s)  [无字幕]' % (idx, t_str, label))
            if want_nodes and nodes_fp:
                try:
                    with open(nodes_fp, 'rb') as nf:
                        zf.writestr('nodes/%s.nodes.json' % safe_stem, nf.read())
                except OSError:
                    pass
        if want_txt and merged_chunks:
            zf.writestr('all_transcripts.txt', ('\n'.join(merged_chunks)).encode('utf-8'))
        zf.writestr('INDEX.txt', ('\n'.join(idx_lines) + '\n').encode('utf-8'))

    data = buf.getvalue()
    fname = '%s-transcripts.zip' % cname
    return data, fname, None

def _record_watch(tecl_id, fname, end, size):
    key = (str(tecl_id), fname)
    dur = _duration_for(tecl_id, fname)
    pos = int(end * dur / size) if (size and dur) else 0
    with _lock:
        if key not in _watch: _watch_order.append(key)
        prev = _watch.get(key)
        if prev and prev['end'] > end: end = prev['end']
        _watch[key] = {'teclId': int(tecl_id), 'file': fname, 'end': end, 'size': size,
                       'duration_s': dur, 'position_s': pos, 'ts': int(time.time())}

def _history(limit=20):
    with _lock:
        keys = list(_watch_order); recs = [dict(_watch[k]) for k in keys if k in _watch]
    recs.sort(key=lambda r: r['ts'], reverse=True)
    # deprecated: position 是按 Range 的 end 反推的，浏览器一开口就是「到文件尾」，所以数值偏大，
    # 不能当续播依据。续播请看 /api/progress。
    return {'deprecated': True,
            'note': 'byte-range inference, not a real playhead; use /api/progress instead',
            'last': (recs[0] if recs else None), 'recent': recs[:limit], 'total_unique': len(recs)}

def _infer_rebuffer(tecl_id, fname, start, end):
    key = (str(tecl_id), fname)
    with _lock:
        rec = _stutter.get(key)
        if rec is None:
            rec = {'teclId': int(tecl_id), 'file': fname, 'max_end': 0,
                  'rebuffer_count': 0, 'client_wait_count': 0, 'client_stall_count': 0,
                  'last_buffered_depth_s': None, 'last_readystate': None,
                  'last_event': None, 'ts': 0, 'episodes': []}
            _stutter[key] = rec
        # start>0：从头重看（用户点回片头）不是 rebuffer，否则每次重头看都会虚增计数
        if rec['max_end'] > 0 and start > 0 and (rec['max_end'] - start) > REBUF_GAP and end >= start:
            rec['rebuffer_count'] += 1
            rec['episodes'].append({'ts': int(time.time()), 'type': 'rebuffer', 'from': start, 'was': rec['max_end']})
            rec['episodes'] = rec['episodes'][-50:]
        if end > rec['max_end']: rec['max_end'] = end
        rec['ts'] = int(time.time())

def _telemetry(tecl_id, fname, payload):
    key = (str(tecl_id), fname)
    ev = str(payload.get('event', ''))
    with _lock:
        rec = _stutter.get(key)
        if rec is None:
            rec = {'teclId': int(tecl_id), 'file': fname, 'max_end': 0,
                  'rebuffer_count': 0, 'client_wait_count': 0, 'client_stall_count': 0,
                  'last_buffered_depth_s': None, 'last_readystate': None,
                  'last_event': None, 'ts': 0, 'episodes': []}
            _stutter[key] = rec
        if payload.get('buffered_depth_s') is not None: rec['last_buffered_depth_s'] = float(payload['buffered_depth_s'])
        if payload.get('readystate') is not None: rec['last_readystate'] = int(payload['readystate'])
        if ev: rec['last_event'] = ev
        if ev == 'waiting': rec['client_wait_count'] += 1
        elif ev == 'stalled': rec['client_stall_count'] += 1
        if ev in ('waiting', 'stalled'):
            rec['episodes'].append({'ts': int(time.time()), 'type': ev, 'buffered_depth_s': rec['last_buffered_depth_s']})
            rec['episodes'] = rec['episodes'][-50:]
        rec['ts'] = int(time.time())
        return rec

def _stutter_view(limit=30):
    with _lock: recs = [dict(r) for r in _stutter.values()]
    recs.sort(key=lambda r: r['ts'], reverse=True)
    for r in recs: r['episodes'] = r.get('episodes', [])[-limit:]
    tot_rebuf = sum(r['rebuffer_count'] for r in recs)
    tot_wait  = sum(r['client_wait_count'] for r in recs)
    tot_stall = sum(r['client_stall_count'] for r in recs)
    return {'aware_of_stutter': (tot_rebuf + tot_wait + tot_stall > 0),
            'total_rebuffer_inferred': tot_rebuf,
            'total_client_waiting': tot_wait,
            'total_client_stalled': tot_stall,
            'streams': recs[:limit]}

# ---------------- 科达原版 SPA 适配 (rigorous replication of original-vod-prototype/server.py) ----------------
UI_PREFIX  = '/jy-application-resourcemanage-ui/'
UI_DIR     = os.path.join(ROOT, 'frontend', 'original-vod-prototype')
API_PREFIX = '/jy-application-resourcemanage'   # SPA config BASE_URL
BACKEND    = 'http://127.0.0.1:%d' % PORT
def keda_wrap(data): return {'code':None,'data':data,'dataOk':True,'message':None,'ok':True,'status':200}

def _courses_info():
    out = []
    for c in load_catalog():
        info = {'teclId': c['teclId'], 'name': c['name'], 'canvasId': c.get('canvasId'), 'dir': c['dir']}
        m = _get_manifest(c['teclId'])
        if m:
            info['course'] = m.get('course'); info['status'] = 'ready'
            info['sessions'] = len(m.get('sessions', []))
            info['videos'] = sum(len(s.get('channels', [])) for s in m.get('sessions', []))
        else:
            info['status'] = 'downloading'; info['sessions'] = 0; info['videos'] = 0
        out.append(info)
    return out

def keda_courses(): return _courses_info()
def keda_course(cid):
    for c in keda_courses():
        if str(c['teclId']) == str(cid): return c
    return None
def keda_manifest(cid):
    return _get_manifest(str(cid)) or {'sessions': []}
def keda_session_for(sid):
    for c in keda_courses():
        if c.get('status') != 'ready': continue
        try:
            for s in keda_manifest(c['teclId']).get('sessions', []):
                if str(s['id']) == str(sid): return c, s
        except Exception: pass
    return None, None
def keda_nodes(c, s):
    d = course_dir(str(c['teclId']))
    nj = os.path.join(d, 'subtitles', s['label'] + '.nodes.json') if d else None
    try: return json.load(open(nj, encoding='utf-8'))
    except Exception: return {}
def keda_timestamp(s):
    try: return int(datetime.datetime.strptime(s, '%Y-%m-%d %H:%M:%S').timestamp()*1000)
    except Exception: return 0
def keda_subtitle_entries(c, s):
    d = course_dir(str(c['teclId']))
    srt = os.path.join(d, 'subtitles', s['label'] + '.srt') if d else None
    if not (srt and os.path.isfile(srt)): return []
    try: text = open(srt, encoding='utf-8-sig').read()
    except Exception: return []
    pattern = re.compile(r'(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})[^\n]*\n([^\n]+)')
    result = []
    for n, m in enumerate(pattern.finditer(text.replace('\r\n', '\n'))):
        v = [int(x) for x in m.groups()[:8]]
        bg = ((v[0]*60+v[1])*60+v[2])*1000+v[3]; ed = ((v[4]*60+v[5])*60+v[6])*1000+v[7]
        result.append({'id': str(n), 'bg': bg, 'ed': ed, 'courId': s['id'], 'courseId': s['id'], 'res': m.group(9), 'zh': m.group(9), 'tenantOrgCode': 'RBAC', 'transferType': 1})
    return result

def load_catalog():
    with open(CATALOG, encoding='utf-8') as f: return json.load(f)

def course_dir(tecl_id):
    for c in load_catalog():
        if str(c['teclId']) == str(tecl_id): return os.path.join(ROOT, c['dir'])
    return None

class H(BaseHTTPRequestHandler):
    server_version = 'HuanYuanBackend/' + VERSION
    protocol_version = 'HTTP/1.1'
    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Range, Content-Type')
        self.send_header('Access-Control-Allow-Methods', 'GET, HEAD, POST, DELETE, OPTIONS')
        self.send_header('Access-Control-Expose-Headers', 'Content-Range, Accept-Ranges, Content-Disposition, X-Speedtest-Bytes, X-Speedtest-Server-Ts')
    def _json(self, obj, code=200, nocache=False, head_only=False):
        b = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        if nocache:
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self._cors(); self.end_headers()
        if not head_only:
            self.wfile.write(b)
    def _speedtest(self, q, head_only=False):
        try:
            if 'bytes' in q:
                total = int(q['bytes'][0])
            else:
                mb = float(q.get('mb', [str(SPEEDTEST_DEFAULT_MB)])[0])
                total = int(mb * 1024 * 1024)
        except (ValueError, TypeError):
            total = int(SPEEDTEST_DEFAULT_MB * 1024 * 1024)
        total = max(64 * 1024, min(int(SPEEDTEST_MAX_MB * 1024 * 1024), total))
        try:
            chunk_kb = int(q.get('chunk_kb', ['64'])[0])
        except (ValueError, TypeError):
            chunk_kb = 64
        chunk_sz = max(16 * 1024, min(256 * 1024, chunk_kb * 1024))
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(total))
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self.send_header('X-Speedtest-Bytes', str(total))
        self.send_header('X-Speedtest-Server-Ts', '%.3f' % time.time())
        self._cors(); self.end_headers()
        if head_only:
            return
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.settimeout(WRITE_TIMEOUT)
        except Exception:
            pass
        buf = _SPEEDTEST_BUF
        buf_len = len(buf)
        remaining = total
        off = 0
        try:
            while remaining > 0:
                n = min(chunk_sz, remaining, buf_len - off)
                self.wfile.write(buf[off:off + n])
                remaining -= n
                off = (off + n) % buf_len
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        finally:
            try: self.connection.settimeout(None)
            except Exception: pass
    def _file(self, path, kind, tecl_id=None, fname=None, head_only=False):
        if not path or not os.path.isfile(path):
            self._json({'error': 'not found', 'path': str(path)}, 404, head_only=head_only); return
        size = os.path.getsize(path)
        rng = self.headers.get('Range')
        partial = bool(rng) and kind == 'videos'
        layout = _mp4_layout(path) if kind == 'videos' else None
        start, end = 0, size - 1
        if partial:
            m = re.match(r'bytes=(\d*)-(\d*)', rng.strip())
            if m:
                s1, s2 = m.group(1), m.group(2)
                if s1 == '' and s2 != '':
                    n = int(s2)
                    start = max(0, size - n)
                    end = size - 1
                else:
                    if s1: start = int(s1)
                    if s2:
                        end = min(int(s2), size - 1)
                    else:
                        if start == 0:
                            if layout and layout.get('moov_pos') == 'back':
                                cap = OPEN_RANGE_BACK_HEAD
                            elif layout and layout.get('moov_pos') == 'front' and layout.get('moov_size'):
                                need = (layout.get('moov_offset') or 0) + layout['moov_size'] + 512 * 1024
                                cap = max(OPEN_RANGE_HEAD, min(6 * 1024 * 1024, need))
                            else:
                                cap = OPEN_RANGE_HEAD
                        else:
                            cap = OPEN_RANGE_CAP
                        end = min(size - 1, start + cap - 1)
                if start >= size or end < start:
                    self.send_response(416)
                    self.send_header('Content-Range', 'bytes */%d' % size)
                    self.send_header('Content-Length', '0')
                    self._cors(); self.end_headers()
                    return
        length = end - start + 1 if partial else size
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', CTYPE[kind])
        self.send_header('Accept-Ranges', 'bytes')
        if partial: self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.send_header('Content-Length', str(length))
        self._cors(); self.end_headers()
        if head_only:
            return
        if kind == 'videos' and tecl_id:
            _record_watch(tecl_id, fname, end, size)
            _infer_rebuffer(tecl_id, fname, start, end)
        sid = _stream_open(tecl_id, fname, start, end) if kind == 'videos' else None
        try:
            with open(path, 'rb') as f:
                if partial:
                    f.seek(start)
                    _bump_seek()
                    try: os.posix_fadvise(f.fileno(), start, min(LOOKAHEAD, size - start), FADV_WILLNEED)
                    except Exception: pass
                    # If moov is at EOF and browser just probed offset 0, pre-warm tail moov!
                    if start == 0 and layout and layout.get('moov_pos') == 'back' and layout.get('moov_offset') and layout.get('moov_size'):
                        try:
                            os.posix_fadvise(f.fileno(), layout['moov_offset'], min(layout['moov_size'], 16 * 1024 * 1024), FADV_WILLNEED)
                        except Exception:
                            pass
                else:
                    try: os.posix_fadvise(f.fileno(), 0, min(LOOKAHEAD, length), FADV_SEQ)
                    except Exception: pass
                try:
                    if kind == 'videos':
                        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, VIDEO_SNDBUF)
                    self.connection.settimeout(WRITE_TIMEOUT)
                except Exception: pass
                remaining = length
                sent = 0
                report_bytes = 0
                started = report_at = time.monotonic()
                outcome = 'complete'
                try:
                    while remaining > 0:
                        chunk = f.read(min(STREAM_CHUNK, remaining))
                        if not chunk:
                            outcome = 'short_read'
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        _record_served(len(chunk))
                        sent += len(chunk)
                        remaining -= len(chunk)
                        now = time.monotonic()
                        if sid is not None:
                            _stream_progress(sid, sent, now)
                        if kind == 'videos' and now - report_at >= 15:
                            _log_event('transfer_window', teclId=tecl_id, file=fname, seconds=round(now-report_at, 3), bytes=sent-report_bytes, bytes_per_second=round((sent-report_bytes)/(now-report_at)))
                            report_at, report_bytes = now, sent
                except (BrokenPipeError, ConnectionResetError, socket.timeout):
                    _bump_aborted()   # client cut us off (seeked again) - clean shutdown
                    outcome = 'interrupted'
                    self.close_connection = True
                finally:
                    if kind == 'videos':
                        elapsed = time.monotonic()-started
                        _log_event('transfer_end', teclId=tecl_id, file=fname, range_start=start, range_end=end, bytes=sent, seconds=round(elapsed, 3), bytes_per_second=round(sent/elapsed) if elapsed else 0, outcome=outcome if remaining else 'complete')
                    try: self.connection.settimeout(None)
                    except Exception: pass
        finally:
            if sid is not None:
                _stream_close(sid)
    def _static(self, path, head_only=False):
        rel = path.lstrip('/')
        if rel == '': rel = 'index.html'
        base = os.path.normpath(FRONTEND)
        full = os.path.normpath(os.path.join(FRONTEND, rel))
        if not (full == base or full.startswith(base + os.sep)):
            self._json({'error': 'forbidden'}, 403, head_only=head_only); return
        if os.path.isdir(full): full = os.path.join(full, 'index.html')
        if os.path.isfile(full):
            ext = os.path.splitext(full)[1].lower()
            self._send_static(full, EXT_CT.get(ext, 'application/octet-stream'), head_only=head_only); return
        if '.' not in os.path.basename(rel):
            idx = os.path.join(FRONTEND, 'index.html')
            if os.path.isfile(idx):
                self._send_static(idx, 'text/html; charset=utf-8', head_only=head_only); return
        self._json({'error': 'not found', 'path': path}, 404, head_only=head_only)
    def _send_static(self, full, ct, head_only=False):
        size = os.path.getsize(full)
        self.send_response(200)
        self.send_header('Content-Type', ct)
        self.send_header('Content-Length', str(size))
        self.send_header('Cache-Control', 'no-cache')
        self._cors(); self.end_headers()
        if not head_only:
            with open(full, 'rb') as f:
                self.wfile.write(f.read())
    def _keda_static(self, rel):
        if rel in ('', '/'): rel = 'index.html'
        f = os.path.normpath(os.path.join(UI_DIR, rel))
        base = os.path.normpath(UI_DIR)
        if not (f == base or f.startswith(base + os.sep)):
            self._json({'error': 'forbidden'}, 403); return
        if os.path.isdir(f): f = os.path.join(f, 'index.html')
        if os.path.isfile(f):
            ext = os.path.splitext(f)[1].lower()
            ct = EXT_CT.get(ext) or mimetypes.guess_type(f)[0] or 'application/octet-stream'
            self._send_static(f, ct); return
        idx = os.path.join(UI_DIR, 'index.html')
        if os.path.isfile(idx): self._send_static(idx, 'text/html; charset=utf-8'); return
        self._json({'error': 'not found', 'path': rel}, 404)
    def _keda_api(self, path, q, method='GET'):
        print(method, path, flush=True)
        try:
            progress = {}
            try:
                import http.cookies
                jar = http.cookies.SimpleCookie(); jar.load(self.headers.get('Cookie', ''))
                progress = json.loads(unquote(jar['vod_progress'].value)) if 'vod_progress' in jar else {}
            except Exception: pass
            cid = q.get('teclId', q.get('teclIds', ['10730']))[0]; sid = q.get('courseId', [''])[0]
            out = {}
            if path.endswith('/v1/config/vodNmediaConfigInfo'):
                out = {'enable': True, 'hostname': '127.0.0.1', 'path': '/', 'port': str(PORT), 'scheme': 'http', 'uri': BACKEND, 'serverName': '本地视频'}
            elif path.endswith('/v1/api/dicts/typeCode/subject_source'): out = []
            elif path.endswith('/v1/app/info'): out = {}
            elif '/course-role-permission/teaching-class/resources' in path:
                out = {'courseRoleCodeList': ['student'], 'effectiveRoleCodeList': ['student'], 'identityType': 'COURSE_ROLE', 'resourceList': [{'sign': s} for s in ['p2-video-page', 'p2-video-playback-view', 'p2-video-playback-sidebar']], 'systemRoleCodeList': []}
            elif re.search(r'/v1/teachingClass/\d+/t-1$', path):
                cid2 = path.split('/')[-2]; c = keda_course(cid2) or {}
                out = {'id': int(cid2), 'teclId': int(cid2), 'subjName': c.get('name', '本地课程'), 'teclName': c.get('name', '本地课程'), 'teclCode': str(cid2), 'subjId': int(cid2), 'vodEnable': 1, 'liveEnable': 0, 'teacherList': [], 'studentList': [], 'courVodOpen': 1}
            elif '/source/vod/lastPlayInfoByTeclId' in path:
                s = keda_manifest(cid).get('sessions', [])
                saved = next((x for x in s if str(x['id']) == str(progress.get('courseId'))), None) if str(progress.get('teclId')) == str(cid) else None
                out = {'courId': (saved or s[0])['id']} if s else None
            elif '/subject_vod_list_new' in path:
                c = keda_course(cid) or {}; ss = sorted(keda_manifest(cid).get('sessions', []), key=lambda x: x.get('time') or '', reverse=True); records = []
                for i, s in enumerate(ss):
                    records.append({'id': s['id'], 'courBeginTime': s.get('time'), 'teclId': int(cid), 'subjId': int(cid), 'teclCode': str(cid), 'subjName': c.get('name'), 'teclName': c.get('name'), 'week': datetime.datetime.fromtimestamp(keda_timestamp(s.get('time', ''))/1000).isoweekday() if keda_timestamp(s.get('time', '')) else None, 'letiNumber': None, 'vodEnable': 1, 'vodStatus': 5, 'vodClickEnable': 1, 'vodDisplayStatus': 5, 'courVodOpen': 1, 'vodTransferStatus': 1, 'courTransferFlag': True, 'coursePptSliceStatus': 5})
                out = {'records': records, 'rowCount': len(records), 'pageIndex': 1, 'pageSize': 1000, 'pageCount': 1}
            elif path.endswith('/v1/course_vod_urls_new'):
                c, s = keda_session_for(sid); c = c or {}; s = s or {}; cid3 = c.get('teclId', 0); channels = s.get('channels', []); views = []
                for ch in channels:
                    name = quote(ch['file'].replace('\\', '/').rsplit('/', 1)[-1], safe='')
                    views.append({'courId': int(sid), 'message': '', 'url': f'{BACKEND}/media/{cid3}/videos/{name}', 'viewNum': ch.get('viewNum', 1), 'vodTime': ch.get('duration_s', 0), 'vodId': None})
                name2 = c.get('name', '本地课程')
                out = {'id': int(sid or 0), 'teclId': cid3, 'subjId': cid3, 'courName': name2, 'subjName': name2, 'teachClassName': name2, 'teclName': name2, 'courBeginTime': keda_timestamp(s.get('time', '')), 'courEndTime': keda_timestamp(s.get('time', '')) + (channels[0].get('duration_s', 0)*1000 if channels else 0), 'courseVodViewList': views, 'vodStatus': 5, 'courVodOpen': 1, 'lastPlayTime': (int(progress.get('position_s', 0)) if str(progress.get('teclId')) == str(cid3) and str(progress.get('courseId')) == str(sid) else 0), 'tecName': '', 'tecList': [{'id': 0}], 'labelList': [], 'noteFlag': False}
            elif path.endswith('/v1/course/ai/ppt'):
                c, s = keda_session_for(sid)
                d = keda_nodes(c, s) if c else {}
                out = {'docList': d.get('slides', []), 'dupKeywordList': []}
            elif '/course/ai/textSummary/' in path:
                sid2 = path.rsplit('/', 1)[-1]; c, s = keda_session_for(sid2)
                d = keda_nodes(c, s) if c else {}
                out = {'summary': d.get('summary'), 'mindmap': d.get('mindmap')}
            elif path.endswith('/v1/data/getHeatmap'): out = []
            elif path.endswith('/v1/config/styles'): out = []
            elif path.endswith('/v1/config/style'): out = [{'sypaValue': '{"type":0}'}]
            elif path.endswith('/v1/config/keyValues'): out = {}
            elif path.endswith('/v1/api/dicts/typeCodes'): out = {'vod_display_status': []}
            elif path.endswith('/v1/message/stat/unRead'): out = 0
            elif path.endswith('/v1/web/login/acknowledge'): out = True
            elif path.endswith('/v1/campus/get/hasDomainName'): out = False
            elif '/v1/tecl-ai-show-config/' in path: out = {'configList': [{'functionCode': code, 'showFlag': True} for code in ['ppt', 'offline_voice_transfer', 'summary', 'knowledge_point_mind_map']]}
            elif path.endswith('/v1/course/ai/getAiFunctionShow'): out = {'courseSummaryShow': 1, 'pptShow': 1, 'transferShow': 1, 'translateShow': 0}
            elif path.endswith('/v1/course_vod_subtitle_with_keyword'):
                c, s = keda_session_for(sid); out = {'courseTransferEsDtoList': keda_subtitle_entries(c, s) if c else [], 'keywordDto': None}
            elif '/course/ai/translate/' in path:
                sid3 = path.split('/translate/')[-1]; c, s = keda_session_for(sid3); subs = keda_subtitle_entries(c, s) if c else []; out = {'beforeAssemblyList': subs, 'afterAssemblyList': subs}
            elif '/course/ai/transcript/optimize/tasks' in path: out = []
            elif '/getCollection' in path: out = False
            elif path.endswith('/v1/course/question') or path.endswith('/v1/course/note/getList'): out = {'list': [], 'records': [], 'total': 0}
            else: out = {}
            self._json(keda_wrap(out))
        except Exception as e:
            print('ADAPTER ERROR', path, type(e).__name__, str(e)[:150], flush=True)
            self._json(keda_wrap(None))
    def do_OPTIONS(self):
        self.send_response(204); self._cors()
        self.send_header('Content-Length', '0'); self.end_headers()
    def do_HEAD(self):
        _bump_active(1); _record_req()
        try: self._do_get(head_only=True)
        except (BrokenPipeError, ConnectionResetError): pass
        finally: _bump_active(-1)
    def do_GET(self):
        _bump_active(1); _record_req()
        try: self._do_get(head_only=False)
        except (BrokenPipeError, ConnectionResetError): pass
        finally: _bump_active(-1)
    def _do_get(self, head_only=False):
        path = unquote(self.path.split('?')[0])
        qs = self.path.split('?')[1] if '?' in self.path else ''
        q = parse_qs(qs)
        if path in ('/', ''):
            self._static('/index.html', head_only=head_only); return
        if path in ('/speedtest', '/speedtest/'):
            self._static('/speedtest.html', head_only=head_only); return
        if path in ('/bookmarks', '/bookmarks/'):
            self._static('/bookmarks.html', head_only=head_only); return
        if path == '/api/ping':
            with _lock:
                ac, avs = _active, len(_active_streams)
            self._json({'ok': True, 'ts': round(time.time(), 3), 'version': VERSION,
                        'active_connections': ac, 'active_video_streams': avs},
                       nocache=True, head_only=head_only); return
        if path == '/api/speedtest':
            self._speedtest(q, head_only=head_only); return
        if path == '/api/health':
            self._json(_health(q), nocache=True, head_only=head_only); return
        if path == '/api/version':
            self._json({'version': VERSION, 'pid': os.getpid(), 'started': STARTED_AT,
                        'write_timeout': WRITE_TIMEOUT, 'lookahead_mb': LOOKAHEAD // (1024*1024),
                        'stream_chunk_kb': STREAM_CHUNK // 1024,
                        'open_range_cap_mb': OPEN_RANGE_CAP // (1024*1024),
                        'root': ROOT}, nocache=True, head_only=head_only); return
        if path.startswith(UI_PREFIX):
            self._keda_static(path[len(UI_PREFIX):]); return
        if path.startswith(API_PREFIX):
            self._keda_api(path, q, 'GET'); return
        if path in ('/index.json', '/api/courses'):
            self._json({'source': 'local huanYuan backend', 'host': HOST, 'port': PORT, 'courses': _courses_info()}, head_only=head_only); return
        if path == '/api/stats': self._json(_stats(), nocache=True, head_only=head_only); return
        if path == '/api/history': self._json(_history(), head_only=head_only); return
        if path == '/api/progress': self._json(_prog_view(), nocache=True, head_only=head_only); return
        if path == '/api/prefs': self._json(_prefs_view(), nocache=True, head_only=head_only); return
        if path == '/api/bookmarks': self._json(_bookmarks_view(q), nocache=True, head_only=head_only); return
        if path == '/api/stutter': self._json(_stutter_view(), nocache=True, head_only=head_only); return
        m = WARM_RE.match(path)
        if m:
            tecl, fname = m.group(1), m.group(2)
            d = course_dir(tecl)
            p = os.path.join(d, 'videos', fname) if d else None
            if p and os.path.isfile(p):
                started = ensure_warm(p)
                self._json({'warming': True, 'started': started, 'file': fname, 'warmed_files': len(_warmed)}, head_only=head_only); return
            self._json({'error': 'not found', 'file': fname}, 404, head_only=head_only); return

        m = COURSE_RE.match(path)
        if m:
            man = _get_manifest(m.group(1))
            if man is not None:
                self._json(man, head_only=head_only); return
            self._json({'error': 'no manifest yet (still downloading?)'}, 404, head_only=head_only); return
        m = TRANSCRIPTS_RE.match(path)
        if m:
            tecl = m.group(1)
            payload, fname, err = _build_transcripts_zip(tecl, q)
            if err:
                self._json({'error': err}, 404, head_only=head_only); return
            if isinstance(payload, dict):
                self._json(payload, nocache=True, head_only=head_only); return
            self.send_response(200)
            self.send_header('Content-Type', 'application/zip')
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Disposition', 'attachment; filename="course-%s-transcripts.zip"; filename*=UTF-8\'\'%s' % (tecl, quote(fname)))
            self._cors(); self.end_headers()
            if not head_only:
                self.wfile.write(payload)
            return
        m = SLIDES_RE.match(path)
        if m:
            tecl, label = m.group(1), m.group(2)
            d = course_dir(tecl)
            if not d: self._json({'error': 'unknown teclId'}, 404, head_only=head_only); return
            idx = os.path.join(d, 'slides', label, 'index.json')
            if not os.path.isfile(idx):
                self._json({'error': 'no slides', 'label': label}, 404, head_only=head_only); return
            try:
                with open(idx, 'rb') as f: body = f.read()
            except OSError as e:
                self._json({'error': str(e)}, 500, head_only=head_only); return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-cache')
            self._cors(); self.end_headers()
            if not head_only: self.wfile.write(body)
            return

        m = MEDIA_RE.match(path)
        if m:
            tecl, kind, fname = m.group(1), m.group(2), m.group(3)
            d = course_dir(tecl)
            if not d: self._json({'error': 'unknown teclId'}, 404, head_only=head_only); return
            self._file(os.path.join(d, kind, fname), kind, tecl, fname, head_only=head_only); return
        self._static(path, head_only=head_only)
    def do_POST(self):
        path = unquote(self.path.split('?')[0])
        if path == '/api/progress':
            n = int(self.headers.get('Content-Length', 0) or 0)
            body = self.rfile.read(n) if n else b''
            try: payload = json.loads(body.decode('utf-8'))
            except Exception: payload = None
            ok = _merge_prog(payload)
            self._json({'ok': ok, 'saved': ok}); return
        if path == '/api/prefs':
            n = int(self.headers.get('Content-Length', 0) or 0)
            body = self.rfile.read(n) if n else b''
            try: payload = json.loads(body.decode('utf-8'))
            except Exception: payload = None
            ok = _merge_prefs(payload)
            self._json({'ok': ok, 'prefs': _prefs_view()}); return
        if path == '/api/bookmarks':
            n = int(self.headers.get('Content-Length', 0) or 0)
            body = self.rfile.read(n) if n else b''
            try: payload = json.loads(body.decode('utf-8'))
            except Exception: payload = None
            if isinstance(payload, dict) and payload.get('action') == 'delete':
                ok = _delete_bookmark(str(payload.get('id') or ''))
                self._json({'ok': ok, 'deleted': ok}, 200 if ok else 404); return
            res, err = _upsert_bookmark(payload)
            if err:
                self._json({'ok': False, 'error': err}, 400); return
            self._json(res); return
        if path == '/api/bookmarks/delete':
            n = int(self.headers.get('Content-Length', 0) or 0)
            body = self.rfile.read(n) if n else b''
            try: payload = json.loads(body.decode('utf-8'))
            except Exception: payload = {}
            q = parse_qs(self.path.split('?')[1] if '?' in self.path else '')
            bid = (payload.get('id') if isinstance(payload, dict) else None) or q.get('id', [''])[0]
            ok = _delete_bookmark(str(bid or ''))
            self._json({'ok': ok, 'deleted': ok}, 200 if ok else 404); return
        if path == '/api/telemetry':
            n = int(self.headers.get('Content-Length', 0) or 0)
            body = self.rfile.read(n) if n else b''
            try: payload = json.loads(body.decode('utf-8'))
            except Exception: payload = {}
            if not isinstance(payload, dict) or not str(payload.get('teclId', '')).isdigit() or not isinstance(payload.get('file'), str):
                self._json({'error': 'invalid telemetry'}, 400); return
            tecl = str(payload.get('teclId', '?')); fname = payload.get('file', '?')
            allowed = ('teclId','file','event','position_s','rate','buffered_depth_s','readystate','paused','seeking','visible','total_frames','dropped_frames','interval_s','media_advanced_s','observed_rate','frame_delta','dropped_delta','width','height','error_code',
                       # 首帧耗时埋点（frontend/index.html 的 timing 事件）
                       'select_ms','meta_ms','canplay_ms','defer_ms','warmed','main_ch','pip_ch')
            if str(payload.get('event', '')) == 'timing':
                # 首帧耗时只入日志，不进 _stutter（否则每条 session 都会在 /api/stutter 里伪装成一条流）
                _log_event('player', **{k: payload[k] for k in allowed if k in payload})
                self._json({'ok': True, 'recorded': True}); return
            try: rec = _telemetry(tecl, fname, payload)
            except (ValueError, TypeError):
                self._json({'error': 'invalid telemetry'}, 400); return
            _log_event('player', **{k: payload[k] for k in allowed if k in payload})
            self._json({'ok': True, 'recorded': True,
                       'buffered_depth_s': rec['last_buffered_depth_s'],
                       'rebuffer_count': rec['rebuffer_count'],
                       'client_wait_count': rec['client_wait_count'],
                       'client_stall_count': rec['client_stall_count']}); return
        if path.startswith(API_PREFIX):
            self._keda_api(path, parse_qs(self.path.split('?')[1] if '?' in self.path else ''), 'POST'); return
        self._json({'error': 'not found'}, 404)
    def do_DELETE(self):
        path = unquote(self.path.split('?')[0])
        if path == '/api/bookmarks':
            q = parse_qs(self.path.split('?')[1] if '?' in self.path else '')
            bid = q.get('id', [''])[0]
            if not bid:
                n = int(self.headers.get('Content-Length', 0) or 0)
                if n:
                    try: bid = (json.loads(self.rfile.read(n).decode('utf-8')) or {}).get('id', '')
                    except Exception: bid = ''
            ok = _delete_bookmark(str(bid or ''))
            self._json({'ok': ok, 'deleted': ok}, 200 if ok else 404); return
        self._json({'error': 'not found'}, 404)
    def log_message(self, fmt, *args): pass

class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

if __name__ == '__main__':
    print('huanYuan backend v%s on http://%s:%d  (root=%s)' % (VERSION, HOST, PORT, ROOT), flush=True)
    print('  /            player page (frontend/index.html)', flush=True)
    print('  /bookmarks   course timestamp bookmarks overview page', flush=True)
    print('  /speedtest   standalone Windows tunnel speedtest page', flush=True)
    print('  /api/bookmarks (GET/POST/DELETE) persistent timestamp bookmarks', flush=True)
    print('  /api/ping    low-latency tunnel/backend liveness & RTT', flush=True)
    print('  /api/speedtest incompressible streaming speedtest payload', flush=True)
    print('  /api/health  live active-stream & MP4 moov diagnostics', flush=True)
    print('  /api/version build/pid/timeout introspection', flush=True)
    print('  /api/stats   speed + traffic + seek/abort counters', flush=True)
    print('  /api/history DEPRECATED byte-range guess (use /api/progress)', flush=True)
    print('  /api/stutter stutter awareness (A client + B server)', flush=True)
    print('  /api/telemetry (POST) player buffer state + frontend timing', flush=True)
    print('  /api/warm      pre-warm a whole file into page cache (manual)', flush=True)
    print('  anti-HOL: %dKB chunks + %dKB SNDBUF + open-range cap (%dKB back / %dMB head / %dMB body)' % (
        STREAM_CHUNK // 1024, VIDEO_SNDBUF // 1024, OPEN_RANGE_BACK_HEAD // 1024,
        OPEN_RANGE_HEAD // (1024*1024), OPEN_RANGE_CAP // (1024*1024)), flush=True)
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
