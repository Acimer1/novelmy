"""纯 Python 番茄正文下载封装。

桌面程序（fanqie-desktop.exe）的内容接口在 2026-12-11 起全部返回 code=110，
签名已更新而 exe 尚未跟上。这里接入第三方 fanqie_all.py（Apache-2.0），
让后端直接取正文；搜索、详情仍走 CDP/exe。

同一时刻只允许一个 Python 下载任务运行：设备池和章节缓存是进程内共享文件，
并发写会互相破坏。任务排队由 Flask 线程承担。

单个任务内部对正文章节做 3 路并行：每线程独立节奏（Pace），设备由
_LockedPool 按线程租用，避免两个线程同时用一台设备。缺失少于
PARALLEL_MIN_CHAPTERS 章时仍走上游的串行 do_download（补全下载的典型场景）。
"""
import re
import shutil
import threading
import time
from collections import deque
from pathlib import Path

PARALLEL_WORKERS = 3        # 同时取正文的线程数；压测（465 章）3 路 0 缺失
PARALLEL_MIN_CHAPTERS = 8   # 待下载章节少于此数不值得起线程
PARALLEL_ROUNDS = 8         # 限流时最多补几轮；轮间按设备冷却等待
PARALLEL_MAX_WAIT = 45      # 轮间最长等待（秒）


def safe_filename(name):
    return re.sub(r'[\\/:*?"<>|]', '_', name or '')


def file_name_for(book_name, author, fmt):
    stem = f'{book_name} - {author}' if author else str(book_name or '未命名')
    return safe_filename(f'{stem}.{fmt}')


class _LockedPool:
    """DevicePool 的线程安全代理。

    vendor 的设备池没有锁：两个线程同时 acquire 会拿到同一台设备，
    并发 save() 也会互相覆盖 devices.json。这里用一把可重入锁串行化
    所有写操作，并记录 device_id -> 线程，让 acquire 看不到别的线程
    正在使用的设备（同一线程内可复用，便于续传时优先用回老设备）。
    """

    def __init__(self, inner):
        self._inner = inner
        self._lock = threading.RLock()
        self._owners = {}

    @property
    def devices(self):
        return self._inner.devices

    def acquire(self, exclude=()):
        me = threading.get_ident()
        with self._lock:
            busy = {did for did, owner in self._owners.items() if owner != me}
            dev = self._inner.acquire(exclude=set(exclude) | busy)
            if dev is not None:
                self._owners[dev.device_id] = me
            return dev

    def add_one(self, *args, **kwargs):
        me = threading.get_ident()
        with self._lock:
            dev = self._inner.add_one(*args, **kwargs)
            if dev is not None:
                self._owners[dev.device_id] = me
            return dev

    def get_key(self, *args, **kwargs):
        with self._lock:
            return self._inner.get_key(*args, **kwargs)

    def mark_ok(self, dev):
        with self._lock:
            return self._inner.mark_ok(dev)

    def mark_fail(self, *args, **kwargs):
        with self._lock:
            return self._inner.mark_fail(*args, **kwargs)

    def save(self):
        with self._lock:
            return self._inner.save()

    def release_thread(self):
        """每个线程每取完一章调用一次，释放它租用的全部设备。"""
        me = threading.get_ident()
        with self._lock:
            for did in [did for did, owner in self._owners.items() if owner == me]:
                self._owners.pop(did, None)

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            with self._lock:
                return attr(*args, **kwargs)

        return call


class FanqiePyDownloader:
    def __init__(self, work_dir):
        self.work_dir = Path(work_dir)
        for sub in ('', 'store', 'output'):
            (self.work_dir / sub).mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fq = None

    def _module(self):
        if self._fq is None:
            from .vendor import fanqie_all as fq
            # 不修改第三方源码：导入后把可变路径指到 data/ 下。
            fq.WORK_DIR = str(self.work_dir)
            fq.POOL_PATH = str(self.work_dir / 'devices.json')
            fq.STORE_DIR = str(self.work_dir / 'store')
            fq.PROFILE = str(self.work_dir / 'profile.json')
            fq.OUTPUT_DIR = str(self.work_dir / 'output')
            fq.QUIET = True
            self._fq = fq
        return self._fq

    @staticmethod
    def _parallel_fetch(fq, pool, book_id, titles, pending):
        """3 线程共享设备池并发取正文，成功章节追加到章节缓存。

        每线程独立 Pace；FatalError（付费/无正文）的章节永久跳过，
        其它异常（限流/冷却）留到下一轮，轮间按设备剩余冷却时间等待。
        """
        locked = _LockedPool(pool)
        queue_lock = threading.Lock()

        def worker(items, fails):
            pace = fq.Pace()
            while True:
                with queue_lock:
                    if not items:
                        return
                    item = items.popleft()
                hint = titles.get(item, '')
                try:
                    title, text, dev = fq.fetch_one(locked, book_id, item, pace=pace)
                except fq.FatalError:
                    locked.release_thread()
                    continue
                except Exception:
                    with queue_lock:
                        fails.append(item)
                    locked.release_thread()
                    continue
                try:
                    locked.mark_ok(dev)
                    with queue_lock:
                        # 多个线程共用同一个 jsonl，写入必须串行。
                        fq.append_progress(book_id, item, title or hint, text)
                finally:
                    locked.release_thread()
                pace.sleep()

        todo = list(pending)
        for rnd in range(PARALLEL_ROUNDS):
            if not todo:
                break
            if rnd:
                # 只有确实有设备在冷却才等；否则直接重试（fetch_one 内部
                # 已带退避与补注册，没必要再空耗时间）。
                waits = [d.cooldown_left() for d in pool.devices
                         if not d.retired and d.cooldown_left() > 0]
                if waits:
                    time.sleep(min(max(min(waits), 3), PARALLEL_MAX_WAIT))
            items = deque(todo)
            fails = []
            threads = [
                threading.Thread(target=worker, args=(items, fails),
                                 name=f'fanqie-worker-{i}', daemon=True)
                for i in range(min(PARALLEL_WORKERS, len(items)))
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            todo = fails

    def download_book(self, book_id, book_name, author, fmt, out_dir, on_progress=None):
        """下载整本书并移动到 out_dir。返回 {path, done, total, missing}。

        失败（没有拿到任何正文）抛 RuntimeError，调用方不得扣次数。
        部分章节被限流时仍生成文件，missing 表示缺失章数。
        """
        fmt = fmt if fmt in ('txt', 'epub') else 'txt'
        fq = self._module()
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        with self._lock:
            pool = fq.DevicePool(path=fq.POOL_PATH)
            if not any(d.available() for d in pool.devices):
                pool.ensure(minimum=1)

            book_id = str(book_id)
            try:
                ids, titles, locked = fq.get_directory(book_id)
            except Exception as exc:
                raise RuntimeError(f'获取章节目录失败：{exc}') from exc
            if not ids:
                raise RuntimeError('拿不到章节目录，书籍可能已下架')
            if not book_name:
                book_name = fq.book_name_from_id(book_id)

            locked = {str(x) for x in locked}
            targets = [str(i) for i in ids if str(i) not in locked]
            total = len(targets)
            if not total:
                raise RuntimeError('目录中的章节均为付费/锁定章节，无法下载')

            done0 = fq.load_progress(book_id)
            before = sum(1 for t in targets if t in done0)
            pending = [t for t in targets if t not in done0]
            use_parallel = len(pending) >= PARALLEL_MIN_CHAPTERS
            if use_parallel:
                pool.ensure(minimum=PARALLEL_WORKERS)
            if on_progress:
                on_progress(int(before * 100 / total) if before else 0, before, total)

            stop = threading.Event()

            def watch():
                last = before
                while not stop.wait(2):
                    try:
                        done_now = fq.load_progress(book_id)
                        n = sum(1 for t in targets if t in done_now)
                    except Exception:
                        continue
                    if n != last:
                        last = n
                        if on_progress:
                            on_progress(min(99, int(n * 100 / total)), n, total)

            watcher = threading.Thread(target=watch, name='fanqie-progress', daemon=True)
            watcher.start()
            try:
                if use_parallel:
                    self._parallel_fetch(fq, pool, book_id, titles, pending)
                else:
                    fq.do_download(book_id, book_name, 1, len(ids), pool,
                                   dir_data=(ids, titles, locked), formats=(fmt,))
            finally:
                stop.set()
                watcher.join(timeout=3)

            done = fq.load_progress(book_id)
            n_done = sum(1 for t in targets if t in done)
            missing_ids = [t for t in targets if t not in done]
            missing_chapters = [
                {'id': t, 'title': titles.get(t) or f'第 {i + 1} 章'}
                for i, t in enumerate(missing_ids)
            ]
            locked_count = len(set(map(str, ids)) & locked)
            produced = Path(fq.get_output_dir()) / f"{safe_filename(book_name)[:40]}_{book_id}.{fmt}"
            if use_parallel:
                # 并行只负责取正文，落盘沿用 vendor 的导出函数（与串行一致）。
                all_ids = [str(x) for x in ids]
                if fmt == 'epub':
                    written = fq.build_epub(book_id, book_name, all_ids, titles, done,
                                            str(produced), skip_missing=True)
                    if not written:
                        raise RuntimeError('没有可写入 EPUB 的章节，本次未生成文件，请稍后重试')
                else:
                    fq.build_txt(book_id, all_ids, titles, done, str(produced), skip_missing=True)
            if n_done == 0 or not produced.exists() or produced.stat().st_size < 1000:
                raise RuntimeError('正文接口暂时不可用（签名或限流），本次未生成文件，请稍后重试')

            dest = out_dir / file_name_for(book_name, author, fmt)
            if dest.exists():
                dest.unlink()
            shutil.move(str(produced), str(dest))
            if on_progress:
                on_progress(100, n_done, total)
            return {'path': dest, 'done': n_done, 'total': total,
                    'missing': len(missing_ids), 'missing_chapters': missing_chapters,
                    'locked': locked_count}
