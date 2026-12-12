"""fanqie_py 包装器：缺失章节必须如实上报，不能把部分文件当成功。"""
import tempfile
import time
import unittest
from pathlib import Path

import backend.fanqie_py as fp
from backend.fanqie_py import FanqiePyDownloader, safe_filename


class _FakeDevice:
    def __init__(self, did):
        self.data = {'device_id': did, 'fails': 0, 'cooldown_until': 0, 'created_at': 0}
        self.retired = False

    @property
    def device_id(self):
        return str(self.data['device_id'])

    def available(self):
        return True

    def cooldown_left(self):
        return 0

    def label(self):
        return self.device_id


class _FakePool:
    devices = []

    def __init__(self, path=None, size=4):
        self.devices = [_FakeDevice(f'd{i}') for i in range(1, size + 1)]

    def ensure(self, minimum=1):
        pass

    def acquire(self, exclude=()):
        return next((d for d in self.devices if d.device_id not in exclude), None)

    def add_one(self, *args, **kwargs):
        return None

    def get_key(self, dev, force=False):
        return 'key', 0

    def mark_ok(self, dev):
        pass

    def mark_fail(self, *args, **kwargs):
        pass

    def replenish(self, *args, **kwargs):
        pass

    def save(self):
        pass

    def stats(self):
        return 'fake'


class FanqiePyWrapperTests(unittest.TestCase):
    def _download(self, done_ids, locked_ids=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        dl = FanqiePyDownloader(root / 'work')
        fq = dl._module()

        ids = ['101', '102', '103', '104']
        titles = {i: f'第{idx}章' for idx, i in enumerate(ids, 1)}
        done = {i: {'item_id': i, 'title': titles[i], 'text': '正文'} for i in done_ids}

        fq.DevicePool = _FakePool
        fq.get_directory = lambda book_id: (ids, titles, set(locked_ids))
        fq.load_progress = lambda book_id: dict(done)
        fq.get_output_dir = lambda: str(root / 'work' / 'output')

        def fake_do(book_id, book_name, start, end, pool, dir_data=None, formats=('txt',)):
            out = root / 'work' / 'output' / f'{safe_filename(book_name)[:40]}_{book_id}.txt'
            out.write_bytes(b'x' * 2000)

        fq.do_download = fake_do
        return dl.download_book('999', '测试书', '作者', 'txt', root / 'out')

    def test_partial_reports_missing_chapters_and_locked(self):
        result = self._download({'101', '102'}, locked_ids=('104',))
        self.assertEqual(result['total'], 3)          # 105 为锁定章节，不计入目标
        self.assertEqual(result['done'], 2)
        self.assertEqual(result['missing'], 1)
        self.assertEqual(result['locked'], 1)
        self.assertEqual(result['missing_chapters'], [{'id': '103', 'title': '第3章'}])
        self.assertTrue(result['path'].exists())

    def test_all_done_has_no_missing(self):
        result = self._download({'101', '102', '103', '104'})
        self.assertEqual((result['done'], result['total'], result['missing']), (4, 4, 0))
        self.assertEqual(result['missing_chapters'], [])

    def test_zero_chapters_is_failure(self):
        with self.assertRaises(RuntimeError):
            self._download(set())


class _FastPace:
    gap = 0

    def ok(self):
        pass

    def hit(self):
        pass

    def sleep(self):
        pass


class FanqiePyParallelTests(unittest.TestCase):
    """待下载章节较多时走 3 线程并行，缺失章节仍要如实上报。"""

    def _setup(self, fail_ids=(), count=12):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        dl = FanqiePyDownloader(root / 'work')
        fq = dl._module()

        ids = [str(1000 + i) for i in range(count)]
        titles = {item: f'第{i}章' for i, item in enumerate(ids, 1)}
        store = {}

        fq.DevicePool = _FakePool
        fq.Pace = _FastPace
        fq.get_directory = lambda book_id: (ids, titles, set())
        fq.load_progress = lambda book_id: dict(store)
        fq.get_output_dir = lambda: str(root / 'work' / 'output')

        def fake_fetch(pool, book_id, item, pace=None):
            dev = pool.acquire()
            time.sleep(0.01)
            if item in fail_ids:
                raise RuntimeError('限流')
            return titles[item], '正文' * 40, dev

        def fake_build_txt(book_id, all_ids, titles_, done, out_path, skip_missing=False):
            Path(out_path).write_text('x' * 2000, encoding='utf-8')

        fq.fetch_one = fake_fetch
        fq.append_progress = lambda book_id, item, title, text: store.__setitem__(
            item, {'item_id': item, 'title': title, 'text': text})
        fq.build_txt = fake_build_txt
        return dl, root

    def test_parallel_fills_all_chapters(self):
        dl, root = self._setup()
        result = dl.download_book('999', '测试书', '作者', 'txt', root / 'out')
        self.assertEqual((result['done'], result['total'], result['missing']), (12, 12, 0))
        self.assertEqual(result['missing_chapters'], [])
        self.assertTrue(result['path'].exists())

    def test_parallel_reports_missing_chapters(self):
        dl, root = self._setup(fail_ids={'1003'})
        old = fp.PARALLEL_ROUNDS
        fp.PARALLEL_ROUNDS = 2
        self.addCleanup(setattr, fp, 'PARALLEL_ROUNDS', old)
        result = dl.download_book('999', '测试书', '作者', 'txt', root / 'out')
        self.assertEqual((result['done'], result['missing']), (11, 1))
        self.assertEqual(result['missing_chapters'], [{'id': '1003', 'title': '第4章'}])
        self.assertTrue(result['path'].exists())


if __name__ == '__main__':
    unittest.main()
