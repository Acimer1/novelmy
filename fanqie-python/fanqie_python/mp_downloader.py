"""多进程 + 多线程番茄下载器。

单进程里的签名计算受 Python GIL 限制，吞吐约 5.7 章/秒；这里把章节任务放进
共享队列，由 P 个进程（每进程 T 个线程、T 台独立设备）并发消费，吞吐可达
约 30 章/秒（实测配置见 docs/multiprocess-download.md）。

要点：
  · 每个进程拥有独立的设备池 mp_workers/p{i}/devices.json，可跨任务复用；
  · 每个进程用独立的 scratch store 写章节缓存，结束后合并进主 store；
  · 主进程负责目录、合并缓存、生成 TXT/EPUB；
  · 默认 12 进程 × 3 线程、Pace 间隔 0.2s；不要把并发拉到 60 以上，会被限速。
"""
import json
import multiprocessing as mp
import os
import queue
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import downloader

MP_PROCESSES = 12
MP_THREADS = 3
MP_GAP = 0.2
MP_MIN_GAP = 0.2
MP_RETRY_ROUNDS = 3
MP_MIN_CHAPTERS = 8  # 待下载章节少于此数走单进程实现


def _apply_pace(fq, gap=None, min_gap=None):
    """在子进程内调整 Pace 节奏，不修改 vendor 源码。"""
    if min_gap is not None:
        fq.Pace.MIN_GAP = float(min_gap)
    if gap is not None:
        initial = float(gap)

        class _MpPace(fq.Pace):
            def __init__(self):
                super().__init__()
                self.gap = initial

        fq.Pace = _MpPace


def _worker_main(index, book_id, task_q, fail_q, fatal_q, worker_root,
                 scratch_store, threads, gap, min_gap):
    """子进程入口：启动 threads 个线程从共享队列取章节并下载。"""
    from .downloader import FanqiePyDownloader, _LockedPool

    dl = FanqiePyDownloader(worker_root)
    fq = dl._module()
    fq.STORE_DIR = str(scratch_store)
    Path(scratch_store).mkdir(parents=True, exist_ok=True)
    _apply_pace(fq, gap, min_gap)
    # 限流/失败时 vendor 的 replenish 会一次补到 FRESH_COUNT(8) 台并逐章补注册；
    # 多进程下 12 个进程同时补注册会放大限流，这里收敛到每进程必要的数量。
    fq.FRESH_COUNT = threads
    fq.MAX_SPAWN_PER_CHAPTER = 1
    fq.MAX_SPAWN_TOTAL = max(threads * 3, 10)

    pool = fq.DevicePool(path=fq.POOL_PATH)
    pool.ensure(minimum=threads)
    locked = _LockedPool(pool)
    append_lock = threading.Lock()

    def run():
        pace = fq.Pace()
        while True:
            item = task_q.get()
            if item is None:
                return
            try:
                title, text, dev = fq.fetch_one(locked, book_id, item, pace=pace)
            except fq.FatalError as exc:
                locked.release_thread()
                fatal_q.put((item, str(exc)[:160]))
                continue
            except Exception as exc:
                locked.release_thread()
                fail_q.put((item, str(exc)[:160]))
                continue
            try:
                locked.mark_ok(dev)
                with append_lock:
                    fq.append_progress(book_id, item, title, text)
            finally:
                locked.release_thread()
            try:
                pace.sleep()
            except Exception:
                pass

    workers = [threading.Thread(target=run, name=f"mp-{index}-{i}", daemon=True)
               for i in range(threads)]
    for t in workers:
        t.start()
    for t in workers:
        t.join()

    for q in (fail_q, fatal_q):
        try:
            q.close()
            q.join_thread()
        except Exception:
            pass


def _read_store_ids(path, wanted):
    found = set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                item = str(rec.get("item_id", ""))
                if item in wanted:
                    found.add(item)
    except OSError:
        pass
    return found


def _read_store_records(path):
    records = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    records[str(rec["item_id"])] = rec
                except Exception:
                    continue
    except OSError:
        pass
    return records


def _write_store(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for rec in records.values():
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def download_book_parallel(work_dir, book_id, book_name, author="", fmt="txt",
                           out_dir=None, processes=MP_PROCESSES, threads=MP_THREADS,
                           gap=MP_GAP, min_gap=MP_MIN_GAP, on_progress=None):
    """多进程下载整本书，接口和返回值与 FanqiePyDownloader.download_book 对齐。

    返回值: {path, done, total, missing, missing_chapters, locked}
    没有拿到任何正文时抛 RuntimeError，调用方不得扣次数。
    """
    fmt = fmt if fmt in ("txt", "epub") else "txt"
    work_dir = Path(work_dir)
    out_dir = Path(out_dir) if out_dir else work_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    processes = max(1, int(processes))
    threads = max(1, int(threads))

    dl_parent = downloader.FanqiePyDownloader(work_dir)
    fq = dl_parent._module()
    book_id = str(book_id)

    try:
        ids, titles, locked = fq.get_directory(book_id)
    except Exception as exc:
        raise RuntimeError(f"获取章节目录失败：{exc}") from exc
    if not ids:
        raise RuntimeError("拿不到章节目录，书籍可能已下架")
    if not book_name:
        book_name = fq.book_name_from_id(book_id)

    locked_set = {str(x) for x in locked}
    targets = [str(i) for i in ids if str(i) not in locked_set]
    total = len(targets)
    if not total:
        raise RuntimeError("目录中的章节均为付费/锁定章节，无法下载")

    done = fq.load_progress(book_id)
    before = sum(1 for t in targets if t in done)
    pending = [t for t in targets if t not in done]
    if on_progress:
        on_progress(int(before * 100 / total) if before else 0, before, total)

    if len(pending) < MP_MIN_CHAPTERS:
        # 章节很少时进程启动开销大于收益，复用已有单进程实现
        return dl_parent.download_book(book_id, book_name, author, fmt, out_dir,
                                       on_progress)

    wanted = set(targets)
    pool_root = work_dir / "mp_workers"
    scratch_base = work_dir / "mp_scratch" / f"{book_id}_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    p_dirs = [scratch_base / f"p{i}" / "store" for i in range(processes)]
    for d in p_dirs:
        d.mkdir(parents=True, exist_ok=True)
    (pool_root).mkdir(parents=True, exist_ok=True)

    ctx = mp.get_context("spawn")
    fatal_ids = set()
    rounds_left = MP_RETRY_ROUNDS
    pending_wave = list(pending)

    try:
        while pending_wave and rounds_left > 0:
            rounds_left -= 1
            task_q = ctx.Queue()
            fail_q = ctx.Queue()
            fatal_q = ctx.Queue()
            for item in pending_wave:
                task_q.put(item)
            for _ in range(processes * threads):
                task_q.put(None)

            procs = []
            for i in range(processes):
                p = ctx.Process(
                    target=_worker_main,
                    args=(i, book_id, task_q, fail_q, fatal_q,
                          str(pool_root / f"p{i}"), str(p_dirs[i]),
                          threads, gap, min_gap),
                    name=f"fanqie-mp-{i}",
                )
                p.start()
                procs.append(p)

            stop = threading.Event()

            def watch():
                last = -1
                while not stop.wait(0.5):
                    now = set(done)
                    for d in p_dirs:
                        store = d / f"{book_id}.jsonl"
                        if store.exists():
                            now |= _read_store_ids(store, wanted)
                    n = sum(1 for t in targets if t in now)
                    if n != last:
                        last = n
                        if on_progress:
                            on_progress(min(99, int(n * 100 / total)), n, total)

            watcher = threading.Thread(target=watch, name="mp-progress", daemon=True)
            watcher.start()
            for p in procs:
                p.join()
            stop.set()
            watcher.join(timeout=2)

            fail_ids = set()
            while True:
                try:
                    item, _msg = fail_q.get(timeout=0.3)
                    fail_ids.add(str(item))
                except queue.Empty:
                    break
            while True:
                try:
                    item, _msg = fatal_q.get(timeout=0.3)
                    fatal_ids.add(str(item))
                except queue.Empty:
                    break
            for q in (task_q, fail_q, fatal_q):
                try:
                    q.close()
                    q.cancel_join_thread()
                except Exception:
                    pass

            # 合并本轮新章节到内存，判断下一轮要补哪些章
            for d in p_dirs:
                done.update(_read_store_records(d / f"{book_id}.jsonl"))
            pending_wave = [t for t in targets
                            if t not in done and t not in fatal_ids]
            if pending_wave and rounds_left > 0:
                time.sleep(1)

        # 把 scratch 章节合并回主 store（去重后原子重写）
        new_records = {}
        for d in p_dirs:
            new_records.update(_read_store_records(d / f"{book_id}.jsonl"))
        if new_records:
            main_records = fq.load_progress(book_id)
            main_records.update(new_records)
            _write_store(work_dir / "store" / f"{book_id}.jsonl", main_records)

        done = fq.load_progress(book_id)
        n_done = sum(1 for t in targets if t in done)
        missing_ids = [t for t in targets if t not in done]
        missing_chapters = [
            {"id": t, "title": titles.get(t) or f"第 {i + 1} 章"}
            for i, t in enumerate(missing_ids)
        ]
        locked_count = len(set(map(str, ids)) & locked_set)

        produced = Path(fq.get_output_dir()) / (
            f"{downloader.safe_filename(book_name)[:40]}_{book_id}.{fmt}"
        )
        all_ids = [str(x) for x in ids]
        if fmt == "epub":
            written = fq.build_epub(book_id, book_name, all_ids, titles, done,
                                    str(produced), skip_missing=True)
            if not written:
                raise RuntimeError("没有可写入 EPUB 的章节，本次未生成文件，请稍后重试")
        else:
            fq.build_txt(book_id, all_ids, titles, done, str(produced),
                         skip_missing=True)
        if n_done == 0 or not produced.exists() or produced.stat().st_size < 1000:
            raise RuntimeError("正文接口暂时不可用（签名或限流），本次未生成文件，请稍后重试")

        dest = out_dir / downloader.file_name_for(book_name, author, fmt)
        if dest.exists():
            dest.unlink()
        shutil.move(str(produced), str(dest))
        if on_progress:
            on_progress(100, n_done, total)
        return {"path": dest, "done": n_done, "total": total,
                "missing": len(missing_ids), "missing_chapters": missing_chapters,
                "locked": locked_count}
    finally:
        shutil.rmtree(scratch_base, ignore_errors=True)
