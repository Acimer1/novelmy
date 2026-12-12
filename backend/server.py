#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
番茄小说下载器 - Web版（多用户版）
通过CDP调用exe的Tauri命令实现下载，支持账号登录与用户隔离
"""

import os
import io
import sys
import json
import time
import shutil
import subprocess
import sqlite3
import hashlib
import secrets
import re
import threading
import traceback
import requests
import websocket
from pathlib import Path
from functools import wraps
from flask import Flask, request, jsonify, send_file, session, g
from flask_cors import CORS
from .qimao_api import QimaoApiClient
from .qimao_downloader import QimaoBookDownloader
from .fanqie_py import FanqiePyDownloader, file_name_for as fanqie_file_name

# Windows 下 stdout 重定向到文件时默认用 GBK；vendor 下载器的进度输出包含
# ░、✓ 等 GBK 无法编码的字符，写入时会抛 UnicodeEncodeError 并让整个任务
# 失败（文件其实已生成）。只放宽错误处理，不改变原编码。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors='backslashreplace')
    except (AttributeError, ValueError):
        pass

PROJECT_ROOT = Path(__file__).resolve().parents[1]
app = Flask(__name__, root_path=str(PROJECT_ROOT), static_folder='web_static')
app.secret_key = secrets.token_hex(32)
CORS(app, supports_credentials=True)

# 配置
# 下载目录跟随当前用户（Path.home() 动态解析，避免写死旧机器用户名）
DOWNLOAD_DIR = Path.home() / 'Downloads' / 'FanqieNovels'
WEB_DIR = PROJECT_ROOT / 'data' / 'novel_cache'
CONFIG_FILE = Path(os.environ.get('APPDATA', '')) / 'com.pofl.fanqienoveldownloader' / 'rust_state.json'
EXE_PATH = PROJECT_ROOT / 'fanqie-desktop.exe'
DB_PATH = PROJECT_ROOT / 'data' / 'app.db'
CDP_PORT = 9222

# 联调目录由本地测试入口创建，不读取桌面程序的历史下载记录。
TEST_ROOT = os.environ.get('NOVELMY_TEST_ROOT')
if TEST_ROOT:
    _root = Path(TEST_ROOT).resolve(strict=True)
    DB_PATH = _root / 'app.db'
    WEB_DIR = _root / 'web'
    DOWNLOAD_DIR = _root / 'downloads'
    CONFIG_FILE = _root / 'rust_state.json'

elif not DB_PATH.exists() and (PROJECT_ROOT / 'app.db').is_file():
    raise RuntimeError('检测到根目录旧数据库，请先停服备份，再将 app.db 迁移到 data/app.db。')

DB_PATH.parent.mkdir(exist_ok=True)
WEB_DIR.mkdir(exist_ok=True)
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Qimao (灵猫/七猫) 配置
qimao_api = QimaoApiClient()
qimao_downloader = QimaoBookDownloader(qimao_api)

# 番茄正文改用纯 Python 下载器（桌面程序内容接口 2026-12 起被上游签名变更打断）
FANQIE_PY_DIR = (_root / 'fanqie_py') if TEST_ROOT else (PROJECT_ROOT / 'data' / 'fanqie_py')
fanqie_py = FanqiePyDownloader(FANQIE_PY_DIR)


# ==================== 数据库 ====================

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(str(DB_PATH))
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    """初始化数据库，建表并创建admin账号"""
    conn = sqlite3.connect(str(DB_PATH))
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            is_admin INTEGER DEFAULT 0,
            is_disabled INTEGER DEFAULT 0,
            download_quota INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            book_name TEXT NOT NULL,
            author TEXT DEFAULT '',
            book_id TEXT,
            file_name TEXT NOT NULL,
            file_size INTEGER DEFAULT 0,
            download_time TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS card_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            quota INTEGER NOT NULL DEFAULT 1,
            used INTEGER DEFAULT 0,
            used_by INTEGER,
            used_at TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    ''')

    # 创建admin账号（如不存在）
    cur = conn.execute('SELECT id FROM users WHERE username = ?', ('admin',))
    if not cur.fetchone():
        salt = secrets.token_hex(16)
        pw_hash = hashlib.sha256((salt + 'rem123456').encode()).hexdigest()
        conn.execute(
            'INSERT INTO users (username, password_hash, salt, is_admin, download_quota) VALUES (?, ?, ?, 1, 999999)',
            ('admin', pw_hash, salt)
        )
        print('已创建管理员账号: admin / rem123456')

    # 迁移：添加 source 字段（区分番茄/灵猫下载）
    try:
        conn.execute('ALTER TABLE downloads ADD COLUMN source TEXT DEFAULT "fanqie"')
    except sqlite3.OperationalError:
        pass

    # 迁移：记录缺失章节（partial），支持从「我的文件」重试补全
    for ddl in (
        'ALTER TABLE downloads ADD COLUMN status TEXT DEFAULT "done"',
        'ALTER TABLE downloads ADD COLUMN missing_count INTEGER DEFAULT 0',
        'ALTER TABLE downloads ADD COLUMN missing_chapters TEXT DEFAULT ""',
    ):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass

    conn.commit()
    conn.close()


# ==================== 密码与认证 ====================

def hash_password(password, salt=None):
    if salt is None:
        salt = secrets.token_hex(16)
    pw_hash = hashlib.sha256((salt + password).encode()).hexdigest()
    return pw_hash, salt


def verify_password(password, pw_hash, salt):
    return hashlib.sha256((salt + password).encode()).hexdigest() == pw_hash


def current_user():
    """从session获取当前用户，返回dict或None"""
    sid = session.get('sid')
    if not sid:
        return None
    db = get_db()
    row = db.execute(
        '''SELECT u.* FROM users u JOIN sessions s ON u.id = s.user_id
           WHERE s.session_id = ?''', (sid,)
    ).fetchone()
    if not row:
        session.pop('sid', None)
        return None
    return dict(row)


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            return jsonify({'error': '请先登录'}), 401
        if user['is_disabled']:
            return jsonify({'error': '账号已被禁用'}), 403
        g.user = user
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            return jsonify({'error': '请先登录'}), 401
        if not user['is_admin']:
            return jsonify({'error': '无权限'}), 403
        g.user = user
        return f(*args, **kwargs)
    return wrapper


# ==================== exe与CDP（原有逻辑，不改动） ====================

BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
              'AppleWebKit/537.36 (KHTML, like Gecko) '
              'Chrome/126.0.0.0 Safari/537.36')


def get_book_id(url):
    """从URL提取book_id：支持 book_id=、/page/、?id= 等番茄分享格式"""
    for p in (r'book_id=(\d+)',
              r'/page/(\d+)',
              r'[?&]id=(\d+)'):
        m = re.search(p, url)
        if m:
            return m.group(1)
    return None


def extract_book_title(text):
    """从原始输入提取书名：优先《书名》，其次去URL后取剩余文本（启发式）"""
    if not text:
        return None
    m = re.search(r'《([^《》\n]{1,50})》', text)
    if m and m.group(1).strip():
        return m.group(1).strip()
    t = re.sub(r'https?://\S+', '', text)
    t = re.sub(r'\s+', ' ', t).strip()
    for p in ('推荐一部好书', '推荐一本好书', '推荐好书', '一本好书',
              '一部好书', '好书推荐', '推荐', '分享', '好书', '小说'):
        if t.startswith(p):
            t = t[len(p):].lstrip(' ：:，,。.、')
    t = re.sub(r'^[^一-鿿A-Za-z0-9]+', '', t)[:50].strip()
    return t or None


def resolve_short_url(url):
    """短链接解析：HEAD → GET → 302 Location 链 三重兜底"""
    from urllib.parse import urljoin
    final_url, last_err = url, None
    # 1) HEAD 跟随重定向
    try:
        r = requests.head(url, allow_redirects=True, timeout=8,
                          headers={'User-Agent': BROWSER_UA})
        final_url = r.url or url
        bid = get_book_id(final_url)
        if bid:
            return {'url': final_url, 'book_id': bid}
    except Exception as e:
        last_err = str(e)
    # 2) HEAD 失败/未命中 → GET 跟随（stream=True 只取头不下载body）
    try:
        r = requests.get(url, allow_redirects=True, timeout=10,
                         headers={'User-Agent': BROWSER_UA}, stream=True)
        r.close()
        final_url = r.url or url
        bid = get_book_id(final_url)
        if bid:
            return {'url': final_url, 'book_id': bid}
    except Exception as e:
        last_err = str(e)
    # 3) 302 Location 头逐跳兜底（HEAD 被拒时仍可从响应头拿重定向）
    try:
        cur = url
        for _ in range(10):
            r = requests.head(cur, allow_redirects=False, timeout=8,
                              headers={'User-Agent': BROWSER_UA})
            loc = r.headers.get('Location')
            if not loc:
                break
            cur = urljoin(cur, loc)
            bid = get_book_id(cur)
            if bid:
                return {'url': cur, 'book_id': bid}
    except Exception as e:
        last_err = str(e)
    return {'url': final_url, 'book_id': None, 'error': last_err or '短链解析失败'}


def check_exe():
    """检查exe是否运行"""
    try:
        import psutil
        for p in psutil.process_iter(['name']):
            if 'fanqie-desktop.exe' in p.info.get('name', ''):
                return True
    except:
        pass
    return False


def start_exe():
    """启动exe（带DevTools），如果已有进程但CDP不通则先杀掉重启"""
    # 检查CDP是否已经可用
    try:
        r = requests.get(f'http://127.0.0.1:{CDP_PORT}/json/list', timeout=2)
        if r.status_code == 200 and r.json():
            return True
    except:
        pass

    # CDP不可用，杀掉旧进程
    if check_exe():
        try:
            import psutil
            for p in psutil.process_iter(['name']):
                if 'fanqie-desktop.exe' in p.info.get('name', ''):
                    p.kill()
        except:
            pass
        time.sleep(2)

    # 带CDP参数启动
    if EXE_PATH.exists():
        env = os.environ.copy()

        # 使用系统独立 WebView2 Runtime（本机已安装），不要借道 EdgeCore——
        # Edge 自带的 msedgewebview2.exe 不响应 WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS，
        # 会导致 --remote-debugging-port 参数失效、CDP 连不上。
        # 去掉 BROWSER_EXECUTABLE_FOLDER 后，WebView2 会自动使用系统独立运行时。
        env['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'] = f'--remote-debugging-port={CDP_PORT} --remote-allow-origins=*'
        subprocess.Popen(str(EXE_PATH), env=env)
        time.sleep(5)
        try:
            r = requests.get(f'http://127.0.0.1:{CDP_PORT}/json/list', timeout=3)
            return r.status_code == 200 and bool(r.json())
        except:
            pass
    return False


def get_cdp_ws_url():
    """获取CDP WebSocket URL"""
    try:
        r = requests.get(f'http://127.0.0.1:{CDP_PORT}/json/list', timeout=3)
        targets = r.json()
        if targets:
            return targets[0]['webSocketDebuggerUrl']
    except:
        pass
    return None


def invoke_tauri(action, payload=None):
    """调用Tauri命令（__TAURI__ 未就绪类错误自动重试）"""
    def _call():
        ws_url = get_cdp_ws_url()
        if not ws_url:
            return {'error': '无法连接到exe'}
        ws = websocket.create_connection(ws_url, timeout=30)
        try:
            cmd = {
                'id': 1,
                'method': 'Runtime.evaluate',
                'params': {
                    'expression': f'''
                    (async () => {{
                        try {{
                            const result = await window.__TAURI__.core.invoke('dispatch', {{
                                action: '{action}',
                                payload: {json.dumps(payload or {}, ensure_ascii=False)}
                            }});
                            return JSON.stringify(result);
                        }} catch(e) {{
                            return JSON.stringify({{error: e.toString()}});
                        }}
                    }})()
                    ''',
                    'awaitPromise': True,
                    'returnByValue': True
                }
            }
            ws.send(json.dumps(cmd))
            result = json.loads(ws.recv())
            value = result.get('result', {}).get('result', {}).get('value', '{}')
            if isinstance(value, str):
                return json.loads(value)
            return value
        finally:
            ws.close()

    result = {'error': 'unknown'}
    for attempt in range(3):
        try:
            result = _call()
        except Exception as e:
            result = {'error': str(e)}
        # 仅对 __TAURI__ 未就绪类错误重试（此时调用根本没执行，重复调用无害）
        if (isinstance(result, dict) and result.get('error')
                and ('__TAURI__' in result['error']
                     or 'Cannot read' in result['error']
                     or 'is not a function' in result['error'])):
            time.sleep(2)
            continue
        return result
    return result


# ==================== 文件同步与用户隔离 ====================

def sync_files_to_web():
    """把exe下载的文件同步到web目录（物理层，不分用户）"""
    count = 0
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text('utf-8'))
            for item in data.get('history', []):
                if item.get('file_exists'):
                    src = Path(item['save_path'])
                    if src.exists():
                        dst = WEB_DIR / src.name
                        if not dst.exists():
                            shutil.copy2(src, dst)
                            count += 1
        except:
            pass
    if DOWNLOAD_DIR.exists():
        # 同时同步 txt 和 epub（epub 是前端可选的下载格式）
        for f in list(DOWNLOAD_DIR.glob('*.txt')) + list(DOWNLOAD_DIR.glob('*.epub')):
            if f.stat().st_size > 1000:
                dst = WEB_DIR / f.name
                if not dst.exists():
                    shutil.copy2(f, dst)
                    count += 1
    return count


# ==================== 下载文件保留 7 天自动清理 ====================
# 以物理文件的修改时间（mtime）为准：超过保留期的文件不论属于哪个用户都会删除，
# 同时删除所有用户引用该文件的下载记录。新下载的文件 mtime 是新的，不受影响。

RETENTION_DAYS = int(os.environ.get('NOVELMY_RETENTION_DAYS', '7'))
CLEANUP_INTERVAL = 3600
_cleanup_lock = threading.Lock()
_cleanup_started = False


def _has_recent_reference(conn, file_name, retention_days):
    """是否仍有未过期记录引用该文件（保护共享文件，避免误删别人刚下载的书）"""
    row = conn.execute(
        "SELECT 1 FROM downloads WHERE file_name=? AND download_time > datetime('now', ?) LIMIT 1",
        (file_name, f'-{int(retention_days)} days'),
    ).fetchone()
    return row is not None


def _file_in_running_split(file_name):
    """该文件是否正被进行中的分卷任务读取"""
    with _split_lock:
        for t in _split_tasks.values():
            if t.get('status') == 'running' and Path(t.get('source', '')).name == file_name:
                return True
    return False


def _split_dir_in_use(book_name):
    """该书的目录是否正被进行中的分卷任务写入"""
    with _split_lock:
        return any(t.get('status') == 'running' and t.get('book_name') == book_name
                   for t in _split_tasks.values())


def cleanup_expired_files(retention_days=None):
    """删除修改时间超过保留期的文件，并清理所有用户的对应下载记录。

    扫描 web 小说目录、web 分卷目录和桌面程序下载目录；只删除文件 mtime 过期的条目。
    返回 {'files': 删除文件数, 'rows': 删除记录数, 'skipped': 跳过数, 'dirs': 删除空目录数}。
    """
    days = RETENTION_DAYS if retention_days is None else int(retention_days)
    cutoff = time.time() - days * 86400
    stats = {'files': 0, 'rows': 0, 'skipped': 0, 'dirs': 0}

    candidates = []  # (path, kind, owner)
    for d in (WEB_DIR, DOWNLOAD_DIR):
        try:
            for pattern in ('*.txt', '*.epub'):
                for p in d.glob(pattern):
                    if p.is_file():
                        candidates.append((p, 'novel', None))
        except OSError:
            pass

    split_root = WEB_DIR / 'split'
    split_dirs = []
    if split_root.is_dir():
        try:
            for book_dir in split_root.iterdir():
                if not book_dir.is_dir():
                    continue
                split_dirs.append(book_dir)
                for p in book_dir.iterdir():
                    if p.is_file():
                        candidates.append((p, 'split', book_dir.name))
        except OSError:
            pass

    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        for path, kind, owner in candidates:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff:
                continue
            if kind == 'split':
                if _split_dir_in_use(owner):
                    stats['skipped'] += 1
                    continue
            elif _file_in_running_split(path.name):
                stats['skipped'] += 1
                continue
            if kind != 'split' and _has_recent_reference(conn, path.name, days):
                stats['skipped'] += 1
                continue
            try:
                path.unlink()
            except OSError:
                stats['skipped'] += 1
                continue
            stats['files'] += 1
            if kind != 'split':
                cur = conn.execute('DELETE FROM downloads WHERE file_name=?', (path.name,))
                if cur.rowcount and cur.rowcount > 0:
                    stats['rows'] += cur.rowcount
        conn.commit()
    finally:
        conn.close()

    for book_dir in split_dirs:
        try:
            if book_dir.is_dir() and not any(book_dir.iterdir()):
                book_dir.rmdir()
                stats['dirs'] += 1
        except OSError:
            pass

    if stats['files'] or stats['rows']:
        print(f"[cleanup] 清理完成: 文件 {stats['files']} 个, 记录 {stats['rows']} 条, "
              f"跳过 {stats['skipped']} 个, 空目录 {stats['dirs']} 个")
    return stats


def _cleanup_loop():
    while True:
        try:
            cleanup_expired_files()
        except Exception:
            traceback.print_exc()
        time.sleep(CLEANUP_INTERVAL)


def start_cleanup_worker():
    """启动唯一的后台清理线程（守护线程，随进程退出）"""
    global _cleanup_started
    with _cleanup_lock:
        if _cleanup_started:
            return False
        _cleanup_started = True
    threading.Thread(target=_cleanup_loop, name='retention-cleanup', daemon=True).start()
    return True


def record_download_for_user(user_id, book_name, author, book_id, file_name, file_size, source='fanqie'):
    """为用户记录一次下载（去重：同一用户同一本书只记一次）"""
    db = get_db()
    existing = db.execute(
        'SELECT id FROM downloads WHERE user_id=? AND file_name=?',
        (user_id, file_name)
    ).fetchone()
    if existing:
        # 已有记录，更新信息
        db.execute(
            'UPDATE downloads SET book_name=?, author=?, book_id=?, file_size=?, source=?, download_time=CURRENT_TIMESTAMP WHERE id=?',
            (book_name, author, book_id, file_size, source, existing['id'])
        )
    else:
        db.execute(
            'INSERT INTO downloads (user_id, book_name, author, book_id, file_name, file_size, source) VALUES (?, ?, ?, ?, ?, ?, ?)',
            (user_id, book_name, author, book_id, file_name, file_size, source)
        )
    db.commit()


def _file_row_dict(r):
    status = r['status'] or 'done'
    try:
        missing_chapters = json.loads(r['missing_chapters'] or '[]')
    except (ValueError, TypeError):
        missing_chapters = []
    return {
        'book_id': r['book_id'],
        'book_name': r['book_name'],
        'author': r['author'],
        'file_name': r['file_name'],
        'size': r['file_size'],
        'source': r['source'] or 'fanqie',
        'status': status,
        'missing': r['missing_count'] or 0,
        'missing_chapters': missing_chapters if status == 'partial' else [],
        'mtime': r['download_time']
    }


def get_file_list_for_user(user_id, page=None, per_page=20):
    """获取指定用户的文件列表；page=None 返回全量（兼容旧调用），page 给定返回 (files, total, page)"""
    db = get_db()
    base_sql = ('SELECT book_id, book_name, author, file_name, file_size, source, '
                'status, missing_count, missing_chapters, download_time '
                'FROM downloads WHERE user_id=? ORDER BY download_time DESC')
    if page is None:
        rows = db.execute(base_sql, (user_id,)).fetchall()
        return [_file_row_dict(r) for r in rows]
    total = db.execute('SELECT COUNT(*) FROM downloads WHERE user_id=?', (user_id,)).fetchone()[0]
    page = _clamp_page(page, total, per_page)
    rows = db.execute(base_sql + ' LIMIT ? OFFSET ?',
                      (user_id, per_page, (page - 1) * per_page)).fetchall()
    return [_file_row_dict(r) for r in rows], total, page


def find_physical_file(file_name):
    """在web目录查找物理文件（容忍异体字差异）"""
    # 1. 精确匹配
    p = WEB_DIR / file_name
    if p.exists():
        return p
    # 2. 用书名部分模糊匹配（文件名格式：书名 - 作者.txt）
    # 提取书名（去掉后缀和作者）
    stem = file_name.rsplit('.', 1)[0]
    book_part = stem.rsplit(' - ', 1)[0] if ' - ' in stem else stem
    # 取书名前几个字作为匹配关键词（异体字常出现在生僻字上）
    key = book_part[:4] if len(book_part) >= 4 else book_part
    for f in list(WEB_DIR.glob('*.txt')) + list(WEB_DIR.glob('*.epub')):
        if key and key in f.name:
            return f
    # 3. 退一步：用整个文件名做子串匹配
    for f in list(WEB_DIR.glob('*.txt')) + list(WEB_DIR.glob('*.epub')):
        if file_name in f.name or f.stem == stem:
            return f
    return None


# ==================== 下载结果校验与自动重试 ====================
# 有的下载任务 CDP 已创建但 exe 没真正产出文件，也不会有完成回调。
# 这里在任务创建 60 秒后检查物理文件 / 数据库 / 任务状态：
#   - 文件已生成：补写用户下载记录，结束；
#   - 任务仍在进行：不打扰，再等 60 秒；
#   - 任务失败 / 消失 / 已结束但没有文件：重新触发下载（最多 MAX_DOWNLOAD_RETRIES 次）。
VERIFY_DELAY = 60              # 每次校验间隔（秒）
MAX_DOWNLOAD_RETRIES = 2       # 文件始终未生成时的最大自动重试次数
VERIFY_STALL_ROUNDS = 3        # 进度连续 N 次（约 N 分钟）不变则判定卡住并重试
_verify_timers = {}            # (user_id, book_id) -> threading.Timer
_verify_watch = {}             # (user_id, book_id) -> (progress, 连续未变化次数)
_verify_lock = threading.Lock()


def _list_jobs():
    """统一解析 exe 任务列表（兼容 list / {items:[...]} / {jobs:[...]}）"""
    r = invoke_tauri('list_jobs', {})
    if isinstance(r, list):
        return r
    if isinstance(r, dict):
        for key in ('items', 'jobs'):
            v = r.get(key)
            if isinstance(v, list):
                return v
    return []


def _find_download_file(book_name, author, fmt):
    """在下载目录 / web 目录查找成品文件（容忍异体字，返回 Path 或 None）"""
    if not book_name:
        return None
    names = [f"{book_name} - {author}.{fmt}"] if author else []
    names.append(f"{book_name}.{fmt}")
    for name in names:
        for d in (DOWNLOAD_DIR, WEB_DIR):
            p = d / name
            try:
                if p.exists() and p.stat().st_size > 1000:
                    return p
            except OSError:
                pass
    # 模糊匹配：取书名前几个字
    key = book_name[:4] if len(book_name) >= 4 else book_name
    for d in (DOWNLOAD_DIR, WEB_DIR):
        if not d.exists():
            continue
        try:
            for f in d.glob(f'*.{fmt}'):
                if f.stat().st_size > 1000 and key and key in f.name:
                    return f
        except OSError:
            pass
    return None


def _record_verified_file(user_id, book_id, book_name, author, path,
                          status='done', missing=0, missing_chapters=None):
    """校验成功：把物理文件补写/更新到用户下载记录（后台线程专用连接）。

    status='partial' 表示文件已生成但仍有章节缺失；缺失明细存 JSON，供文件页提示与补全。
    """
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        row = conn.execute(
            'SELECT id FROM downloads WHERE user_id=? AND book_id=? ORDER BY id LIMIT 1',
            (user_id, str(book_id))
        ).fetchone()
        size = path.stat().st_size
        detail = json.dumps((missing_chapters or [])[:300], ensure_ascii=False)
        if row:
            conn.execute(
                'UPDATE downloads SET book_name=?, author=?, file_name=?, file_size=?, '
                'status=?, missing_count=?, missing_chapters=?, download_time=CURRENT_TIMESTAMP '
                'WHERE id=?',
                (book_name, author, path.name, size, status, int(missing or 0), detail, row[0])
            )
        else:
            conn.execute(
                'INSERT INTO downloads (user_id, book_name, author, book_id, file_name, file_size, '
                'source, status, missing_count, missing_chapters) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (user_id, book_name, author, str(book_id), path.name, size, 'fanqie',
                 status, int(missing or 0), detail)
            )
        conn.commit()
    finally:
        conn.close()


def _cancel_download_verify(user_id, book_id):
    """取消该用户该书的待校验任务（下载已确认完成时调用）"""
    key = (int(user_id), str(book_id))
    with _verify_lock:
        timer = _verify_timers.pop(key, None)
        _verify_watch.pop(key, None)
    if timer:
        timer.cancel()


def _schedule_download_verify(user_id, book_id, book_name, author, fmt, attempt=0):
    """安排一次延时校验（同一用户同一本书只保留最新定时器）"""
    key = (int(user_id), str(book_id))
    timer = threading.Timer(
        VERIFY_DELAY,
        _verify_download_job,
        args=(key, book_name, author, fmt, attempt),
    )
    timer.daemon = True
    with _verify_lock:
        old = _verify_timers.pop(key, None)
        if old:
            old.cancel()
        _verify_timers[key] = timer
        if attempt == 0:
            _verify_watch.pop(key, None)   # 新的下载请求：重置卡住计数
    timer.start()
    print(f'[verify] 已排定 {VERIFY_DELAY}s 后校验: user={user_id} book={book_id} attempt={attempt}')


def _verify_download_job(key, book_name, author, fmt, attempt):
    """延时校验任务：确认文件真的下载好了，否则重新触发下载"""
    user_id, book_id = key
    try:
        # 1) 物理文件是否已生成
        try:
            sync_files_to_web()
        except Exception:
            pass
        path = _find_download_file(book_name, author, fmt)
        if path:
            _record_verified_file(user_id, book_id, book_name, author, path)
            _verify_watch.pop(key, None)
            print(f'[verify] 文件已确认: {path.name} ({path.stat().st_size} bytes)')
            return

        # 2) 数据库里是否已有完成记录
        conn = sqlite3.connect(str(DB_PATH), timeout=10)
        try:
            done = conn.execute(
                'SELECT 1 FROM downloads WHERE user_id=? AND book_id=? AND file_size>0 LIMIT 1',
                (user_id, str(book_id))
            ).fetchone()
        finally:
            conn.close()
        if done:
            _verify_watch.pop(key, None)
            print(f'[verify] 数据库已有完成记录: user={user_id} book={book_id}')
            return

        # 3) exe 任务状态：仍在进行则继续等待，不重复触发
        jobs = _list_jobs()
        job = next((j for j in jobs if isinstance(j, dict)
                    and str(j.get('book_id', '')) == str(book_id)), None)
        if job is None:
            job = next((j for j in jobs if isinstance(j, dict)
                        and book_name and j.get('book_name') == book_name), None)
        if job:
            st = (job.get('status') or '').lower()
            if st not in ('failed', 'error', 'canceled', 'cancelled', 'done', 'completed'):
                # 进度卡住判定：状态一直是进行中，但进度连续几轮没变化
                try:
                    prog = float(job.get('progress') or 0)
                except (TypeError, ValueError):
                    prog = 0.0
                prev = _verify_watch.get(key)
                stalled = (prev[1] + 1) if (prev and prev[0] == prog) else 0
                _verify_watch[key] = (prog, stalled)
                if stalled < VERIFY_STALL_ROUNDS:
                    _schedule_download_verify(user_id, book_id, book_name, author, fmt, attempt)
                    print(f'[verify] 任务进行中({st}, {prog}%)，{VERIFY_DELAY}s 后再校验: {book_name}')
                    return
                print(f'[verify] 进度连续 {VERIFY_STALL_ROUNDS} 次未变化({prog}%)，判定卡住: {book_name}')
                _verify_watch.pop(key, None)

        # 4) 任务失败 / 结束 / 消失但没有成品文件 → 重新触发下载
        if attempt >= MAX_DOWNLOAD_RETRIES:
            print(f'[verify] 已达最大重试次数 {MAX_DOWNLOAD_RETRIES}，放弃: {book_name}')
            return
        print(f'[verify] 未检测到成品文件，重新触发下载（第 {attempt + 1} 次）: {book_name}')
        result = invoke_tauri('create_download', {
            'book_id': str(book_id),
            'book_name': book_name,
            'author': author,
            'book_input': str(book_id),
            'save_dir': str(DOWNLOAD_DIR).replace('\\', '/'),
            'file_format': fmt,
            'overwrite_existing': True,
            'chapter_start': None,
            'chapter_end': None,
        })
        if isinstance(result, dict) and result.get('error'):
            print(f'[verify] 重新触发失败: {result["error"]}')
        _verify_watch.pop(key, None)
        _schedule_download_verify(user_id, book_id, book_name, author, fmt, attempt + 1)
    except Exception as e:
        print(f'[verify] 校验异常: {e}')
        if attempt < MAX_DOWNLOAD_RETRIES:
            _schedule_download_verify(user_id, book_id, book_name, author, fmt, attempt + 1)


# ==================== 认证 API ====================

@app.route('/api/auth/register', methods=['POST'])
def auth_register():
    data = request.get_json() or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''

    if not username or not password:
        return jsonify({'error': '用户名和密码不能为空'}), 400
    if len(username) < 2 or len(username) > 20:
        return jsonify({'error': '用户名长度2-20字符'}), 400
    if len(password) < 6:
        return jsonify({'error': '密码至少6位'}), 400
    if username == 'admin':
        return jsonify({'error': '该用户名已存在'}), 400

    db = get_db()
    if db.execute('SELECT id FROM users WHERE username=?', (username,)).fetchone():
        return jsonify({'error': '用户名已存在'}), 400

    pw_hash, salt = hash_password(password)
    db.execute(
        'INSERT INTO users (username, password_hash, salt, download_quota) VALUES (?, ?, ?, 0)',
        (username, pw_hash, salt)
    )
    db.commit()
    return jsonify({'success': True, 'message': '注册成功，请登录'})


@app.route('/api/auth/login', methods=['POST'])
def auth_login():
    data = request.get_json() or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''

    db = get_db()
    row = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
    if not row or not verify_password(password, row['password_hash'], row['salt']):
        return jsonify({'error': '用户名或密码错误'}), 401
    if row['is_disabled']:
        return jsonify({'error': '账号已被禁用，请联系管理员'}), 403

    sid = secrets.token_hex(32)
    db.execute('INSERT INTO sessions (session_id, user_id) VALUES (?, ?)', (sid, row['id']))
    # 清理该用户旧session（只保留最新）
    db.execute('DELETE FROM sessions WHERE user_id=? AND session_id!=?', (row['id'], sid))
    db.commit()

    session['sid'] = sid
    return jsonify({
        'success': True,
        'user': {
            'id': row['id'],
            'username': row['username'],
            'is_admin': bool(row['is_admin']),
            'download_quota': row['download_quota']
        }
    })


@app.route('/api/auth/logout', methods=['POST'])
def auth_logout():
    sid = session.get('sid')
    if sid:
        db = get_db()
        db.execute('DELETE FROM sessions WHERE session_id=?', (sid,))
        db.commit()
    session.pop('sid', None)
    return jsonify({'success': True})


@app.route('/api/auth/me')
def auth_me():
    user = current_user()
    if not user:
        return jsonify({'logged_in': False})
    return jsonify({
        'logged_in': True,
        'user': {
            'id': user['id'],
            'username': user['username'],
            'is_admin': bool(user['is_admin']),
            'is_disabled': bool(user['is_disabled']),
            'download_quota': user['download_quota']
        }
    })


# ==================== 通用分页 ====================

PER_PAGE_DEFAULT = 20
PER_PAGE_MAX = 100


def _pag_args():
    """从 query string 读取并规范化 page/per_page（越界自动收拢）"""
    try:
        page = int(request.args.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int(request.args.get('per_page', PER_PAGE_DEFAULT))
    except (TypeError, ValueError):
        per_page = PER_PAGE_DEFAULT
    return max(1, page), max(1, min(per_page, PER_PAGE_MAX))


def _clamp_page(page, total, per_page):
    """页码限制在 [1, max(1, ceil(total/per_page))]；total=0 → 1"""
    total_pages = max(1, -(-total // per_page)) if total else 1
    return max(1, min(page, total_pages))


# ==================== 管理员 API ====================

@app.route('/api/admin/users')
@admin_required
def admin_list_users():
    q = (request.args.get('q') or '').strip()
    page, per_page = _pag_args()
    db = get_db()
    where, params = '', []
    if q:
        where = ' WHERE u.username LIKE ?'
        params.append(f'%{q}%')
    total = db.execute('SELECT COUNT(*) FROM users u' + where, params).fetchone()[0]
    page = _clamp_page(page, total, per_page)
    sql = '''SELECT u.id, u.username, u.is_admin, u.is_disabled, u.download_quota, u.created_at,
           (SELECT COUNT(*) FROM downloads d WHERE d.user_id = u.id) as download_count
           FROM users u''' + where + ' ORDER BY u.is_admin DESC, u.id ASC LIMIT ? OFFSET ?'
    rows = db.execute(sql, params + [per_page, (page - 1) * per_page]).fetchall()
    users = [dict(r) for r in rows]
    return jsonify({'users': users, 'total': total, 'page': page, 'per_page': per_page})


@app.route('/api/admin/users', methods=['POST'])
@admin_required
def admin_create_user():
    data = request.get_json() or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    quota = data.get('quota', 0)

    if not username or not password:
        return jsonify({'error': '用户名和密码不能为空'}), 400
    if len(password) < 6:
        return jsonify({'error': '密码至少6位'}), 400

    db = get_db()
    if db.execute('SELECT id FROM users WHERE username=?', (username,)).fetchone():
        return jsonify({'error': '用户名已存在'}), 400

    pw_hash, salt = hash_password(password)
    db.execute(
        'INSERT INTO users (username, password_hash, salt, download_quota) VALUES (?, ?, ?, ?)',
        (username, pw_hash, salt, int(quota))
    )
    db.commit()
    return jsonify({'success': True})


@app.route('/api/admin/users/<int:uid>', methods=['DELETE'])
@admin_required
def admin_delete_user(uid):
    if uid == g.user['id']:
        return jsonify({'error': '不能删除自己'}), 400
    db = get_db()
    row = db.execute('SELECT is_admin FROM users WHERE id=?', (uid,)).fetchone()
    if not row:
        return jsonify({'error': '用户不存在'}), 404
    if row['is_admin']:
        return jsonify({'error': '不能删除管理员'}), 400
    db.execute('DELETE FROM downloads WHERE user_id=?', (uid,))
    db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
    db.execute('DELETE FROM users WHERE id=?', (uid,))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/admin/users/<int:uid>/disable', methods=['POST'])
@admin_required
def admin_disable_user(uid):
    if uid == g.user['id']:
        return jsonify({'error': '不能禁用自己'}), 400
    db = get_db()
    row = db.execute('SELECT is_admin FROM users WHERE id=?', (uid,)).fetchone()
    if not row:
        return jsonify({'error': '用户不存在'}), 404
    if row['is_admin']:
        return jsonify({'error': '不能禁用管理员'}), 400
    db.execute('UPDATE users SET is_disabled=1 WHERE id=?', (uid,))
    db.execute('DELETE FROM sessions WHERE user_id=?', (uid,))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/admin/users/<int:uid>/enable', methods=['POST'])
@admin_required
def admin_enable_user(uid):
    db = get_db()
    if not db.execute('SELECT id FROM users WHERE id=?', (uid,)).fetchone():
        return jsonify({'error': '用户不存在'}), 404
    db.execute('UPDATE users SET is_disabled=0 WHERE id=?', (uid,))
    db.commit()
    return jsonify({'success': True})


@app.route('/api/admin/users/<int:uid>/quota', methods=['POST'])
@admin_required
def admin_add_quota(uid):
    data = request.get_json() or {}
    delta = int(data.get('delta', 0))
    if delta == 0:
        return jsonify({'error': '次数不能为0'}), 400
    db = get_db()
    row = db.execute('SELECT download_quota FROM users WHERE id=?', (uid,)).fetchone()
    if not row:
        return jsonify({'error': '用户不存在'}), 404
    new_quota = max(0, row['download_quota'] + delta)
    db.execute('UPDATE users SET download_quota=? WHERE id=?', (new_quota, uid))
    db.commit()
    return jsonify({'success': True, 'quota': new_quota})


@app.route('/api/card/redeem', methods=['POST'])
@login_required
def card_redeem():
    """用户兑换卡密，一次性核销并累加下载次数"""
    data = request.get_json(silent=True) or {}
    code = (data.get('code') or '').strip()
    if not code:
        return jsonify({'error': '请输入卡密'}), 400
    db = get_db()
    row = db.execute('SELECT * FROM card_keys WHERE code=?', (code,)).fetchone()
    if not row:
        return jsonify({'error': '卡密不存在'}), 404
    if row['used']:
        return jsonify({'error': '该卡密已被使用'}), 400
    # 原子核销：仅当 used=0 时更新成功，防止并发重复使用
    cur = db.execute(
        'UPDATE card_keys SET used=1, used_by=?, used_at=CURRENT_TIMESTAMP WHERE id=? AND used=0',
        (g.user['id'], row['id']))
    if cur.rowcount == 0:
        return jsonify({'error': '该卡密已被使用'}), 400
    new_quota = g.user['download_quota'] + row['quota']
    db.execute('UPDATE users SET download_quota=? WHERE id=?', (new_quota, g.user['id']))
    db.commit()
    return jsonify({'success': True, 'added': row['quota'], 'quota': new_quota})


# ==================== 业务 API（需登录） ====================

@app.route('/')
def index():
    return send_file('web_static/index.html')


@app.route('/api/info')
@login_required
def api_info():
    ws_url = get_cdp_ws_url()
    return jsonify({
        'exe_running': check_exe(),
        'cdp_connected': ws_url is not None,
        'files': len(get_file_list_for_user(g.user['id'])),
        'download_dir': str(WEB_DIR),
        'quota': g.user['download_quota']
    })


@app.route('/api/search')
@login_required
def api_search():
    keyword = request.args.get('q', '')
    if not keyword:
        return jsonify({'error': '请输入关键词'}), 400
    page, per_page = _pag_args()
    result = invoke_tauri('search', {'query': keyword})
    if 'error' in result:
        return jsonify(result), 500
    items = result.get('items') or []
    total = len(items)
    page = _clamp_page(page, total, per_page)
    start = (page - 1) * per_page
    return jsonify({'items': items[start:start + per_page],
                    'total': total, 'page': page, 'per_page': per_page})


@app.route('/api/book_detail')
@login_required
def api_book_detail():
    """获取番茄书籍详情（通过CDP）"""
    book_id = request.args.get('book_id', '')
    if not book_id:
        return jsonify({'error': '缺少book_id'}), 400
    detail = invoke_tauri('book_detail', {'book_id': book_id})
    if 'error' in detail:
        return jsonify({'error': detail['error']}), 500
    return jsonify(detail)


# ==================== 番茄 Python 下载任务（进程内队列） ====================
# 桌面程序内容接口失效期间，正文由 backend/fanqie_py.py 下载。
# 任务状态与 exe 的 /api/jobs 返回合并，前端无需区分来源。
_py_jobs = {}
_py_jobs_lock = threading.Lock()
_PY_JOB_KEEP = 100


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _py_job_update(job, **kwargs):
    with _py_jobs_lock:
        job.update(kwargs)


def _prune_py_jobs():
    with _py_jobs_lock:
        if len(_py_jobs) <= _PY_JOB_KEEP:
            return
        finished = sorted(
            (j.get('finished_at') or '', jid)
            for jid, j in _py_jobs.items()
            if j.get('status') in ('done', 'partial', 'failed', 'canceled')
        )
        for _, jid in finished[:len(_py_jobs) - _PY_JOB_KEEP]:
            _py_jobs.pop(jid, None)


def _run_py_job(job, user_id, book_id, book_name, author, fmt):
    _py_job_update(job, status='running')
    try:
        result = fanqie_py.download_book(
            book_id, book_name, author, fmt, WEB_DIR,
            on_progress=lambda pct, done, total: _py_job_update(
                job, progress=pct, progress_done=done, progress_total=total),
        )
        path = result['path']
        missing = int(result.get('missing', 0) or 0)
        missing_chapters = result.get('missing_chapters') or []
        locked = int(result.get('locked', 0) or 0)
        status = 'partial' if missing else 'done'
        _record_verified_file(user_id, book_id, book_name, author, path,
                              status=status, missing=missing,
                              missing_chapters=missing_chapters)
        _cancel_download_verify(user_id, book_id)
        _py_job_update(job, status=status, progress=100,
                       file_name=path.name, file_size=path.stat().st_size,
                       missing=missing, missing_chapters=missing_chapters[:300],
                       locked=locked,
                       message='' if not missing else
                       f'本章下载失败：缺失 {missing} 章，可在「我的文件」重试补全。',
                       finished_at=_now_iso())
        print(f'[py-download] {"部分完成" if missing else "完成"}: {path.name} '
              f'({path.stat().st_size} bytes, 缺失 {missing} 章, 锁定 {locked} 章)')
        if missing:
            print(f'[py-download] 缺失章节: ' +
                  '、'.join((c.get("title") or c.get("id"))[:20] for c in missing_chapters[:10]))
    except Exception as exc:
        _py_job_update(job, status='failed', error=str(exc), message=str(exc),
                       finished_at=_now_iso())
        print(f'[py-download] 失败: user={user_id} book={book_id} {exc}')


def _start_py_job(user_id, book_id, book_name, author, fmt, state, is_admin, retry=False):
    """扣次/占位后启动后台下载，返回 (job_id, quota)。retry=True 不扣次、不新建记录。"""
    job_id = 'py-' + secrets.token_hex(8)
    filename = fanqie_file_name(book_name, author, fmt)
    db = get_db()
    if retry:
        # 补全：沿用原记录，不扣次数、不动文件大小（旧文件在补全期间仍可下载）
        new_quota = g.user['download_quota']
    elif state['state'] == 'placeholder':
        new_quota = g.user['download_quota']
        db.execute(
            'UPDATE downloads SET book_name=?, author=?, file_name=?, source=?, download_time=CURRENT_TIMESTAMP '
            'WHERE id=?',
            (book_name, author, filename, 'fanqie', state['id'])
        )
    elif is_admin:
        new_quota = g.user['download_quota']
        record_download_for_user(g.user['id'], book_name, author, book_id,
                                 filename, file_size=0)
    else:
        new_quota = g.user['download_quota'] - 1
        db.execute('UPDATE users SET download_quota=? WHERE id=?', (new_quota, g.user['id']))
        record_download_for_user(g.user['id'], book_name, author, book_id,
                                 filename, file_size=0)
    db.commit()

    job = {
        'id': job_id,
        'user_id': user_id,
        'book_id': str(book_id),
        'book_name': book_name,
        'author': author,
        'kind': 'single',
        'file_format': fmt,
        'status': 'queued',
        'progress': 0,
        'progress_done': 0,
        'progress_total': 0,
        'missing': 0,
        'missing_chapters': [],
        'locked': 0,
        'retry': bool(retry),
        'output_filename': filename,
        'created_at': _now_iso(),
    }
    with _py_jobs_lock:
        _py_jobs[job_id] = job
    _prune_py_jobs()
    threading.Thread(target=_run_py_job,
                     args=(job, user_id, book_id, book_name, author, fmt),
                     name='fanqie-py-download', daemon=True).start()
    return job_id, new_quota


def _check_user_download_state(user_id, book_id):
    """
    检查用户对某本书的下载状态，防止重复下载。
    返回 dict:
      - {'state': 'completed', 'file_name': ..., 'book_name': ...}  已下载完成
      - {'state': 'partial', 'missing': N, ...}                    有缺失章节，可补全
      - {'state': 'in_progress'}                                  正在下载中
      - {'state': 'placeholder', 'id': ...}                       上次占位(未完成)
      - {'state': 'free'}                                          可下载
    """
    db = get_db()
    # 0) 是否有本用户正在运行的 Python 下载任务（内存任务）
    with _py_jobs_lock:
        for job in _py_jobs.values():
            if (job.get('user_id') == user_id
                    and str(job.get('book_id')) == str(book_id)
                    and job.get('status') in ('queued', 'running')):
                return {'state': 'in_progress'}

    # 1) 数据库里是否有已完成的下载记录（file_size>0）
    row = db.execute(
        "SELECT id, file_name, book_name, status, missing_count FROM downloads "
        "WHERE user_id=? AND book_id=? AND file_size>0 LIMIT 1",
        (user_id, book_id)
    ).fetchone()
    if row:
        if (row['status'] or 'done') == 'partial':
            return {'state': 'partial',
                    'file_name': row['file_name'],
                    'book_name': row['book_name'],
                    'missing': row['missing_count'] or 0}
        return {'state': 'completed',
                'file_name': row['file_name'],
                'book_name': row['book_name']}

    # 2) 数据库里是否有占位记录（上次任务留下的 file_size=0）
    ph = db.execute(
        "SELECT id FROM downloads WHERE user_id=? AND book_id=? AND file_size<=0 LIMIT 1",
        (user_id, book_id)
    ).fetchone()

    # 3) 是否有 exe 正在跑的同名任务
    try:
        for j in _list_jobs():
            if not isinstance(j, dict):
                continue
            if str(j.get('book_id', '')) == str(book_id):
                st = (j.get('status') or '').lower()
                if st not in ('failed', 'error', 'completed', 'canceled', 'cancelled', 'done'):
                    return {'state': 'in_progress'}
    except Exception:
        pass  # exe 连不上就跳过这层检查

    if ph:
        return {'state': 'placeholder', 'id': ph['id']}
    return {'state': 'free'}


@app.route('/api/download', methods=['POST'])
@login_required
def api_download():
    """下载小说"""
    # 管理员不扣 quota，但仍可下载
    if not g.user['is_admin'] and g.user['download_quota'] <= 0:
        return jsonify({'error': '下载次数不足，请联系管理员'}), 403

    data = request.get_json() or {}
    url = data.get('url', '')
    book_id = data.get('book_id', '')
    fmt = data.get('format', 'txt')
    if fmt not in ('txt', 'epub'):
        fmt = 'txt'

    # 从输入中提取纯URL
    if url and not book_id:
        m = re.search(r'(https?://[^\s\u4e00-\u9fff]+)', url)
        if m:
            url = m.group(1).rstrip('/')
    # 纯数字直接当 book_id
    if url and not book_id and re.fullmatch(r'\d+', url.strip()):
        book_id = url.strip()
    if url and not book_id:
        book_id = get_book_id(url)

    if not book_id and url and url.startswith(('http://', 'https://')):
        resolved = resolve_short_url(url)
        if resolved.get('book_id'):
            book_id = resolved['book_id']

    # 书名搜索兜底（粘贴带中文描述的分享链接，如「推荐一部好书《云端告白》https://...」）
    if not book_id:
        title = extract_book_title(data.get('url', ''))
        if title:
            sr = invoke_tauri('search', {'query': title})
            items = sr.get('items') or []
            if items:
                bid = items[0].get('book_id') or items[0].get('id')
                if bid:
                    book_id = str(bid)

    if not book_id:
        return jsonify({'error': '无法识别书籍ID，请检查链接或短链接解析失败'}), 400

    # ===== 重复下载防护：检查用户是否已下载 / 正在下载这本书 =====
    state = _check_user_download_state(g.user['id'], book_id)
    if state['state'] == 'completed':
        return jsonify({
            'error': f"《{state.get('book_name') or '该书'}》你已经下载过了，无需重复下载",
            'already_downloaded': True,
            'book_id': book_id,
            'file_name': state.get('file_name'),
        }), 409
    if state['state'] == 'in_progress':
        return jsonify({
            'error': '这本书正在下载中，请稍候再试',
            'in_progress': True,
            'book_id': book_id,
        }), 409
    if state['state'] == 'partial':
        return jsonify({
            'error': f"《{state.get('book_name') or '该书'}》还有 {state.get('missing') or '若干'} 章未下载完成，"
                     "请到「我的文件」点击「补全下载」。",
            'partial': True,
            'missing': state.get('missing', 0),
            'book_id': book_id,
            'file_name': state.get('file_name'),
        }), 409

    # 获取书籍信息
    detail = invoke_tauri('book_detail', {'book_id': book_id})
    if 'error' in detail:
        return jsonify({'error': f'获取书籍信息失败: {detail["error"]}'}), 500

    book_name = detail.get('book_name', '')
    author = detail.get('author', '')

    # 桌面程序内容接口已失效：正文改由后端 Python 下载器生成，任务状态并入 /api/jobs。
    reuse_placeholder = (state['state'] == 'placeholder')
    job_id, new_quota = _start_py_job(
        g.user['id'], book_id, book_name, author, fmt, state, g.user['is_admin'])

    return jsonify({
        'success': True,
        'job_id': job_id,
        'book_name': book_name,
        'author': author,
        'book_id': book_id,
        'status': 'queued',
        'quota': new_quota,
        'reused_placeholder': reuse_placeholder
    })


@app.route('/api/download/retry', methods=['POST'])
@login_required
def api_download_retry():
    """补全下载：只重跑缺失章节（章节缓存自动续传），不扣次数、不新建记录。"""
    data = request.get_json() or {}
    book_id = str(data.get('book_id') or '').strip()
    if not book_id:
        return jsonify({'error': '缺少book_id'}), 400

    db = get_db()
    rec = db.execute(
        'SELECT id, book_id, book_name, author, file_name, file_size, status '
        'FROM downloads WHERE user_id=? AND book_id=? ORDER BY id DESC LIMIT 1',
        (g.user['id'], book_id)
    ).fetchone()
    if not rec:
        return jsonify({'error': '没有找到这本书的下载记录'}), 404
    if (rec['file_size'] or 0) <= 0:
        return jsonify({'error': '这本书还没有生成文件，请重新下载'}), 409
    if (rec['status'] or 'done') != 'partial':
        return jsonify({'error': '这本书没有待补全的章节'}), 409

    with _py_jobs_lock:
        for job in _py_jobs.values():
            if (job.get('user_id') == g.user['id']
                    and str(job.get('book_id')) == book_id
                    and job.get('status') in ('queued', 'running')):
                return jsonify({'error': '这本书正在下载中，请稍候再试',
                                'in_progress': True, 'book_id': book_id}), 409

    fmt = 'epub' if str(rec['file_name'] or '').lower().endswith('.epub') else 'txt'
    book_name = rec['book_name'] or ''
    author = rec['author'] or ''
    if not book_name:
        return jsonify({'error': '下载记录缺少书名，无法补全'}), 400

    job_id, new_quota = _start_py_job(
        g.user['id'], book_id, book_name, author, fmt,
        {'state': 'retry'}, g.user['is_admin'], retry=True)
    return jsonify({'success': True, 'job_id': job_id, 'book_id': book_id,
                    'book_name': book_name, 'status': 'queued', 'quota': new_quota})


@app.route('/api/jobs')
@login_required
def api_jobs():
    result = invoke_tauri('list_jobs', {})
    if isinstance(result, list):
        payload = {'items': result}
    elif isinstance(result, dict):
        payload = dict(result)
        if not isinstance(payload.get('items'), list):
            payload['items'] = payload.get('jobs') if isinstance(payload.get('jobs'), list) else []
    else:
        payload = {'items': []}

    with _py_jobs_lock:
        mine = [{k: v for k, v in job.items() if k != 'user_id'}
                for job in _py_jobs.values() if job.get('user_id') == g.user['id']]
    payload['items'] = mine + payload['items']
    return jsonify(payload)


def _repair_placeholder_records(user_id):
    """补全下载占位记录：file_size<=0 的记录按物理文件修正，无物理文件则删除（失败任务）。
    5 分钟内的占位记录先不动（下载可能仍在进行，避免刚扣费就被删掉）。"""
    db = get_db()
    rows = db.execute(
        "SELECT id, file_name FROM downloads WHERE user_id=? AND file_size<=0 "
        "AND download_time <= datetime('now', '-5 minutes')",
        (user_id,)
    ).fetchall()
    for r in rows:
        physical = find_physical_file(r['file_name'])
        if physical:
            db.execute('UPDATE downloads SET file_name=?, file_size=? WHERE id=?',
                       (physical.name, physical.stat().st_size, r['id']))
        else:
            db.execute('DELETE FROM downloads WHERE id=?', (r['id'],))
    db.commit()


@app.route('/api/files')
@login_required
def api_files():
    """获取当前用户的文件列表（分页；并对占位记录补全实际文件信息）"""
    sync_files_to_web()
    _repair_placeholder_records(g.user['id'])
    page, per_page = _pag_args()
    if 'per_page' not in request.args:
        per_page = 10  # 用户下载列表默认每页 10 个
    files, total, page = get_file_list_for_user(g.user['id'], page=page, per_page=per_page)
    return jsonify({'files': files, 'total': total, 'page': page, 'per_page': per_page})


@app.route('/api/sync', methods=['POST'])
@login_required
def api_sync():
    """同步文件并记录到当前用户"""
    sync_files_to_web()
    return jsonify({
        'success': True,
        'files': get_file_list_for_user(g.user['id'])
    })


@app.route('/api/finish_download', methods=['POST'])
@login_required
def api_finish_download():
    """下载完成后，把文件记录到当前用户名下"""
    data = request.get_json() or {}
    book_name = data.get('book_name', '')
    author = data.get('author', '')
    book_id = data.get('book_id', '')
    file_name = data.get('file_name', '')

    if not file_name and book_name:
        file_name = f"{book_name} - {author}.txt" if author else f"{book_name}.txt"

    if not file_name:
        return jsonify({'error': '缺少文件名'}), 400

    # 同步物理文件
    sync_files_to_web()

    # 查找物理文件，用物理文件的真实名存库（避免异体字导致不匹配）
    physical = find_physical_file(file_name)
    if physical:
        actual_name = physical.name
        file_size = physical.stat().st_size
    else:
        actual_name = file_name
        file_size = 0

    record_download_for_user(g.user['id'], book_name, author, book_id, actual_name, file_size)
    # 只有确实找到物理文件才取消后台校验；否则保留，由 60 秒校验继续重试
    if file_size > 0 and book_id:
        _cancel_download_verify(g.user['id'], book_id)
    return jsonify({
        'success': True,
        'file_found': file_size > 0,
        'file_size': file_size,
        'files': get_file_list_for_user(g.user['id'])
    })


@app.route('/api/file/<book_name>')
@login_required
def api_file(book_name):
    """下载文件（校验属于当前用户）"""
    from urllib.parse import unquote
    book_name = unquote(book_name)

    db = get_db()
    # 查当前用户名下是否有这本书
    rows = db.execute(
        'SELECT file_name, book_name FROM downloads WHERE user_id=?',
        (g.user['id'],)
    ).fetchall()

    matched_file = None
    for r in rows:
        fn = r['file_name']
        bn = r['book_name']
        # 多种匹配方式：file_name包含、book_name包含、去空格匹配
        if (book_name in fn or book_name in bn or
            book_name in fn.replace(' - ', ' ') or
            bn in book_name):
            matched_file = fn
            break

    if not matched_file:
        return jsonify({'error': '无权下载此文件或文件不存在'}), 403

    physical = find_physical_file(matched_file)
    if not physical:
        # 兜底：用book_name直接在目录里找
        physical = find_physical_file(book_name + '.txt')
    if not physical:
        return jsonify({'error': '物理文件不存在'}), 404

    return send_file(physical, as_attachment=True, download_name=physical.name)


# ==================== 灵猫/七猫 API ====================

def get_qimao_book_id(url):
    """从七猫URL提取book_id，支持 qimao/wtzw 各类链接格式"""
    for p in (r'book_id=(\d+)',
              r'id=(\d+)',
              r'/shuku/(\d+)',
              r'/onebook/(\d+)',
              r'/book/(\d+)',
              r'/article-detail/(\d+)',
              r'/page/(\d+)'):
        m = re.search(p, url)
        if m:
            return m.group(1)
    return None


@app.route('/api/qimao/search')
@login_required
def qimao_search():
    """搜索七猫小说（分页）"""
    keyword = request.args.get('q', '')
    if not keyword:
        return jsonify({'error': '请输入关键词'}), 400
    page, per_page = _pag_args()
    try:
        results = qimao_api.search_books(keyword)
    except Exception as e:
        return jsonify({'error': f'搜索失败: {str(e)}'}), 500
    total = len(results)
    page = _clamp_page(page, total, per_page)
    start = (page - 1) * per_page
    return jsonify({'items': results[start:start + per_page],
                    'total': total, 'page': page, 'per_page': per_page})


@app.route('/api/qimao/book_detail')
@login_required
def qimao_book_detail():
    """获取七猫书籍详情"""
    book_id = request.args.get('book_id', '')
    if not book_id:
        return jsonify({'error': '缺少book_id'}), 400
    try:
        info = qimao_api.fetch_book_info(book_id)
        return jsonify(info)
    except Exception as e:
        return jsonify({'error': f'获取详情失败: {str(e)}'}), 500


@app.route('/api/qimao/chapters')
@login_required
def qimao_chapters():
    """获取七猫章节目录"""
    book_id = request.args.get('book_id', '')
    if not book_id:
        return jsonify({'error': '缺少book_id'}), 400
    try:
        chapters = qimao_api.fetch_chapter_list(book_id)
        return jsonify({'chapters': chapters})
    except Exception as e:
        return jsonify({'error': f'获取章节失败: {str(e)}'}), 500


@app.route('/api/qimao/download', methods=['POST'])
@login_required
def qimao_download_start():
    """下载七猫小说"""
    if not g.user['is_admin'] and g.user['download_quota'] <= 0:
        return jsonify({'error': '下载次数不足，请联系管理员'}), 403

    data = request.get_json() or {}
    book_id = str(data.get('book_id', '')).strip()
    url = data.get('url', '')
    fmt = data.get('format', 'txt')
    if fmt not in ('txt', 'epub'):
        fmt = 'txt'

    # 支持链接下载：URL → book_id，短链接自动转长链接（策略同番茄）
    if url and not book_id:
        m = re.search(r'(https?://[^\s\u4e00-\u9fff]+)', url)
        if m:
            url = m.group(1).rstrip('/')
    # 纯数字 → 直接视为书籍 ID
    if url and not book_id and re.fullmatch(r'\d+', url.strip()):
        book_id = url.strip()
    if url and not book_id:
        book_id = get_qimao_book_id(url)
    if not book_id and url:
        resolved = resolve_short_url(url)
        final = resolved.get('url', url)
        book_id = get_qimao_book_id(final) or resolved.get('book_id')

    if not book_id:
        return jsonify({'error': '无法识别书籍ID，请检查链接或短链接解析失败'}), 400

    # ===== 重复下载防护：七猫同样检查 =====
    state = _check_user_download_state(g.user['id'], book_id)
    if state['state'] == 'completed':
        return jsonify({
            'error': f"《{state.get('book_name') or '该书'}》你已经下载过了，无需重复下载",
            'already_downloaded': True,
            'book_id': book_id,
        }), 409
    # 七猫是同步阻塞下载，并发检测较弱，主要靠"已下载"判断

    try:
        # 获取书籍信息和章节
        info = qimao_api.fetch_book_info(book_id)
        b = info.get('book', info)
        book_name = data.get('book_name') or b.get('title', '未知书名')
        author = data.get('author') or b.get('author', '未知作者')
        # 清理搜索高亮HTML标签
        book_name = re.sub(r'<[^>]*>', '', book_name)
        author = re.sub(r'<[^>]*>', '', author)
        chapters = qimao_api.fetch_chapter_list(book_id)

        if not chapters:
            return jsonify({'error': '未获取到章节列表'}), 500

        # 执行下载（阻塞，大书可能耗时较长）
        file_data = qimao_downloader.download_book(info, chapters, fmt=fmt)

        safe_name = qimao_downloader.sanitize_filename(f'{book_name} - {author}.{fmt}')
        file_path = WEB_DIR / safe_name
        file_path.write_bytes(file_data)

        # 扣减次数（占位状态复用上次记录，不重复扣）
        db = get_db()
        is_admin = g.user['is_admin']
        if state['state'] == 'placeholder':
            new_quota = g.user['download_quota']
            db.execute(
                'UPDATE downloads SET book_name=?, author=?, file_name=?, file_size=?, source=?, download_time=CURRENT_TIMESTAMP '
                'WHERE id=?',
                (book_name, author, safe_name, len(file_data), 'qimao', state['id'])
            )
        elif is_admin:
            # 管理员不扣 quota
            new_quota = g.user['download_quota']
            record_download_for_user(
                g.user['id'], book_name, author, book_id,
                safe_name, len(file_data), source='qimao'
            )
        else:
            new_quota = g.user['download_quota'] - 1
            db.execute('UPDATE users SET download_quota=? WHERE id=?', (new_quota, g.user['id']))
            record_download_for_user(
                g.user['id'], book_name, author, book_id,
                safe_name, len(file_data), source='qimao'
            )
        db.commit()

        return jsonify({
            'success': True,
            'book_name': book_name,
            'author': author,
            'book_id': book_id,
            'file_name': safe_name,
            'file_size': len(file_data),
            'format': fmt,
            'quota': new_quota
        })
    except Exception as e:
        return jsonify({'error': f'下载失败: {str(e)}'}), 500


@app.route('/api/qimao/file/<book_name>')
@login_required
def qimao_get_file(book_name):
    """下载七猫小说文件（校验属于当前用户）"""
    from urllib.parse import unquote
    book_name = unquote(book_name)

    db = get_db()
    rows = db.execute(
        'SELECT file_name, book_name FROM downloads WHERE user_id=? AND source=?',
        (g.user['id'], 'qimao')
    ).fetchall()

    matched_file = None
    for r in rows:
        fn = r['file_name']
        bn = r['book_name']
        if (book_name in fn or book_name in bn or
            book_name in fn.replace(' - ', ' ') or
            bn in book_name):
            matched_file = fn
            break

    if not matched_file:
        return jsonify({'error': '无权下载此文件或文件不存在'}), 403

    physical = WEB_DIR / matched_file
    if not physical.exists():
        return jsonify({'error': '物理文件不存在'}), 404

    return send_file(physical, as_attachment=True, download_name=physical.name)


# ==================== 小说分割服务 ====================
# 仅支持 TXT 分割，最多 SPLIT_MAX_FILES 个文件，每次分割消耗 1 次下载次数

SPLIT_MAX_FILES = 10
_split_tasks = {}          # task_id -> 任务状态
_split_lock = threading.Lock()


def _split_bytes(path):
    """按 UTF-8 字节数统计文件大小"""
    n = 0
    with open(path, 'rb') as f:
        for line in f:
            n += len(line)
    return n


def _do_split(task_id):
    """后台分割线程：按行累积切块，保证 UTF-8 完整"""
    t = _split_tasks.get(task_id)
    if not t:
        return
    try:
        src = Path(t['source'])
        chunk_bytes = t['chunk_bytes']
        out_dir = WEB_DIR / 'split' / t['book_name']
        # 重新分割：先清空旧分片，避免残留上一次的产物
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        buf = io.StringIO()
        buf_size = 0
        index = 1
        with src.open('r', encoding='utf-8', errors='replace') as f:
            for line in f:
                line_bytes = len(line.encode('utf-8'))
                if buf_size > 0 and buf_size + line_bytes > chunk_bytes:
                    name = f'{t["book_name"]}_part{index:02d}.txt'
                    (out_dir / name).write_text(buf.getvalue(), encoding='utf-8')
                    t['output_files'].append({'name': name, 'sizeText': f'{buf_size/1024/1024:.2f} MB'})
                    index += 1
                    buf = io.StringIO()
                    buf_size = 0
                buf.write(line)
                buf_size += line_bytes
                t['progress'] = min(99, int(index / t['total'] * 100))
        if buf_size > 0:
            name = f'{t["book_name"]}_part{index:02d}.txt'
            (out_dir / name).write_text(buf.getvalue(), encoding='utf-8')
            t['output_files'].append({'name': name, 'sizeText': f'{buf_size/1024/1024:.2f} MB'})

        t['chunk_count'] = len(t['output_files'])
        t['status'] = 'done'
        t['progress'] = 100
    except Exception as e:
        t['status'] = 'error'
        t['error'] = str(e)


@app.route('/api/novels/split', methods=['POST'])
@login_required
def novels_split_start():
    """启动分割任务：仅支持 TXT，最多10个文件，不消耗下载次数"""
    data = request.get_json() or {}
    filename = (data.get('filename') or '').strip()
    chunkMB = float(data.get('chunkSizeMB') or 5)

    if not filename.lower().endswith('.txt'):
        return jsonify({'error': '仅支持分割 TXT 格式小说'}), 400
    if not (0.5 <= chunkMB <= 50):
        return jsonify({'error': '分割大小需在 0.5 ~ 50 MB 之间'}), 400

    # 定位文件（精确 + 模糊）
    src = WEB_DIR / filename
    if not src.exists():
        src = find_physical_file(filename)
    if not src or not src.exists():
        return jsonify({'error': '文件不存在，请先下载小说'}), 404
    if Path(src).suffix.lower() != '.txt':
        return jsonify({'error': '仅支持分割 TXT 格式小说'}), 400

    total_bytes = _split_bytes(src)
    chunk_bytes = max(1, int(chunkMB * 1024 * 1024))
    count = max(1, -(-total_bytes // chunk_bytes))

    if count > SPLIT_MAX_FILES:
        return jsonify({'error': f'按当前大小将生成 {count} 个文件，超过上限 {SPLIT_MAX_FILES} 个，请调大分割大小'}), 400

    task_id = secrets.token_hex(8)
    with _split_lock:
        _split_tasks[task_id] = {
            'status': 'running', 'progress': 0, 'chunk_count': 0,
            'output_files': [], 'error': None,
            'user_id': g.user['id'],
            'source': str(src), 'chunk_bytes': chunk_bytes,
            'total': count, 'book_name': Path(src).stem,
        }
    threading.Thread(target=_do_split, args=(task_id,), daemon=True).start()

    return jsonify({'taskId': task_id, 'status': 'running'})


@app.route('/api/novels/split/<task_id>')
@login_required
def novels_split_status(task_id):
    """查询分割进度"""
    t = _split_tasks.get(task_id)
    if not t:
        return jsonify({'error': '任务不存在'}), 404
    if t['user_id'] != g.user['id']:
        return jsonify({'error': '无权限'}), 403
    return jsonify({
        'status': t['status'],
        'progress': t['progress'],
        'chunkCount': t['chunk_count'],
        'outputFiles': t['output_files'],
        'error': t['error'],
    })


@app.route('/api/novels/download/<book_name>/<file_name>')
@login_required
def novels_download_file(book_name, file_name):
    """下载分割产物文件"""
    from urllib.parse import unquote
    book_name = unquote(book_name)
    file_name = unquote(file_name)
    # 防路径穿越
    if '/' in file_name or '\\' in file_name or '..' in file_name:
        return jsonify({'error': '非法文件名'}), 400
    split_root = WEB_DIR / 'split'
    p = split_root / book_name / file_name
    if not p.exists():
        # 前端传来的 book_name 是「书名」，而产物目录是「书名 - 作者」。
        # 用书名/文件名在 split 目录下模糊匹配子目录。
        matched = None
        if split_root.exists():
            for d in split_root.iterdir():
                if d.is_dir() and (book_name in d.name or file_name in d.name):
                    cand = d / file_name
                    if cand.exists():
                        matched = cand
                        break
        if matched is None:
            return jsonify({'error': '文件不存在'}), 404
        p = matched
    return send_file(p, as_attachment=True, download_name=p.name)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=5000)
    parser.add_argument('--cleanup-once', action='store_true',
                        help='只执行一次过期文件清理后退出')
    args = parser.parse_args()

    print("初始化数据库...")
    init_db()

    if args.cleanup_once:
        print(f"执行一次过期文件清理（保留 {RETENTION_DAYS} 天）...")
        stats = cleanup_expired_files()
        print(f"清理结果: {stats}")
        return

    print("同步已下载文件...")
    sync_files_to_web()

    print(f"启动过期文件清理任务（保留 {RETENTION_DAYS} 天，每小时检查）...")
    start_cleanup_worker()

    print("启动exe...")
    start_exe()

    print("=" * 50)
    print(f"  番茄小说下载器（多用户版） http://localhost:{args.port}")
    print("=" * 50)

    app.run(host='0.0.0.0', port=args.port, threaded=True)


if __name__ == '__main__':
    main()
