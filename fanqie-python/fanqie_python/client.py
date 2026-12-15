"""Small public API over the project's vendored Python implementation."""

from pathlib import Path
import re
import threading
import time

from . import downloader


class FanqieClient:
    """Search, inspect and download public/free chapters.

    State (device profile, chapter cache and generated files) stays under
    ``work_dir``. The first network operation may register an anonymous device.
    """

    def __init__(self, work_dir=None):
        self.work_dir = Path(work_dir or Path(__file__).resolve().parents[1] / "data")
        for name in ("store", "output"):
            (self.work_dir / name).mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._fq = None
        self._downloader = downloader.FanqiePyDownloader(self.work_dir)

    def _engine(self):
        if self._fq is None:
            self._fq = self._downloader._module()
            self._fq.WORK_DIR = str(self.work_dir)
            self._fq.POOL_PATH = str(self.work_dir / "devices.json")
            self._fq.STORE_DIR = str(self.work_dir / "store")
            self._fq.PROFILE = str(self.work_dir / "profile.json")
            self._fq.OUTPUT_DIR = str(self.work_dir / "output")
        return self._fq

    def _pool(self):
        fq = self._engine()
        pool = fq.DevicePool(path=fq.POOL_PATH)
        if not any(device.available() for device in pool.devices):
            pool.ensure(minimum=1)
        return pool

    def search(self, keyword, limit=10):
        """Return normalized search results. The service may cap results at 10."""
        with self._lock:
            self._pool()  # ensure a profile exists for the signed search request
            return self._engine().search_books(keyword, limit=limit)

    def detail(self, book_id):
        """Return best-effort title metadata from the public book page."""
        fq = self._engine()
        return {"book_id": str(book_id), "book_name": fq.book_name_from_id(str(book_id))}

    def chapters(self, book_id):
        """Return directory entries with item IDs and titles."""
        with self._lock:
            fq = self._engine()
            ids, titles, locked = fq.get_directory(str(book_id))
            return [
                {"item_id": str(item_id), "title": titles.get(str(item_id), ""),
                 "locked": str(item_id) in set(map(str, locked))}
                for item_id in ids
            ]

    def chapter(self, book_id, item_id):
        """Fetch and decrypt one chapter; paid/locked chapters are unavailable."""
        with self._lock:
            fq = self._engine()
            pool = self._pool()
            title, content, device = fq.fetch_one(pool, str(book_id), str(item_id))
            pool.mark_ok(device)
            return {"item_id": str(item_id), "title": title, "content": content}

    def download(self, book_id, book_name=None, author="", fmt="txt", on_progress=None):
        """Download available chapters and return path/count/missing metadata."""
        if fmt not in ("txt", "epub"):
            raise ValueError("fmt must be 'txt' or 'epub'")
        with self._lock:
            name = book_name or self.detail(book_id)["book_name"]
            return self._downloader.download_book(
                str(book_id), name, author, fmt, self.work_dir / "output", on_progress
            )

    def download_parallel(self, book_id, book_name=None, author="", fmt="txt",
                          processes=12, threads=3, gap=0.2, min_gap=0.2,
                          on_progress=None):
        """多进程 + 多线程整本下载，默认 12 进程 × 3 线程。

        设备池持久化在 ``work_dir/mp_workers/p{i}/devices.json`` 可跨任务复用；
        章节缓存合并回主 store，缺失章节可再次调用补全。
        """
        if fmt not in ("txt", "epub"):
            raise ValueError("fmt must be 'txt' or 'epub'")
        from . import mp_downloader

        with self._lock:
            name = book_name or self.detail(book_id)["book_name"]
            return mp_downloader.download_book_parallel(
                self.work_dir, str(book_id), name, author, fmt,
                out_dir=self.work_dir / "output",
                processes=processes, threads=threads, gap=gap, min_gap=min_gap,
                on_progress=on_progress,
            )

    def download_sample(self, book_id, limit=100, book_name=None, on_progress=None):
        """Download at most 100 free chapters serially with one device identity.

        This bounded path is intended for integration/performance checks. It
        honors the engine's adaptive pacing and never registers replacement
        devices after a rate-limit response. Completed chapters remain cached,
        so a later call can resume safely.
        """
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("sample limit must be between 1 and 100")

        with self._lock:
            fq = self._engine()
            pool = self._pool()
            previous_spawn_limit = fq.MAX_SPAWN_PER_CHAPTER
            fq.MAX_SPAWN_PER_CHAPTER = 0
            try:
                book_id = str(book_id)
                ids, titles, locked = fq.get_directory(book_id)
                locked = set(map(str, locked))
                selected = [str(item) for item in ids if str(item) not in locked][:limit]
                if not selected:
                    raise RuntimeError("no free chapters available in the book directory")

                name = book_name or fq.book_name_from_id(book_id)
                done = fq.load_progress(book_id)
                pending = [item for item in selected if item not in done]
                pace = fq.Pace()
                failed = []
                for index, item_id in enumerate(pending, start=1):
                    try:
                        title, content, device = fq.fetch_one(
                            pool, book_id, item_id, pace=pace
                        )
                        pool.mark_ok(device)
                        title = title or titles.get(item_id, "")
                        record = {"item_id": item_id, "title": title, "text": content}
                        fq.append_progress(book_id, item_id, title, content)
                        done[item_id] = record
                        pace.sleep()
                    except fq.FatalError:
                        failed.append(item_id)
                    except Exception as exc:
                        failed.extend(pending[index - 1:])
                        if on_progress:
                            on_progress(len(selected) - len(failed), len(selected), str(exc))
                        break
                    if on_progress:
                        on_progress(
                            sum(item in done for item in selected), len(selected), title
                        )

                done = fq.load_progress(book_id)
                missing = [item for item in selected if item not in done]
                safe_name = re.sub(r'[\\/:*?"<>|]', "_", name or "novel")[:40]
                out_path = self.work_dir / "output" / (
                    f"{safe_name}_{book_id}_first{len(selected)}.txt"
                )
                fq.build_txt(book_id, selected, titles, done, str(out_path), skip_missing=True)
                return {
                    "path": out_path,
                    "done": len(selected) - len(missing),
                    "total": len(selected),
                    "missing": len(missing),
                    "missing_chapters": [
                        {"id": item, "title": titles.get(item, "")} for item in missing
                    ],
                    "locked": sum(str(item) in locked for item in ids[:limit]),
                }
            finally:
                fq.MAX_SPAWN_PER_CHAPTER = previous_spawn_limit
