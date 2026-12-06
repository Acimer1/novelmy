import os
import sqlite3
import time
import unittest

from .integration_backend import setup


class CleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = setup()
        cls.old = time.time() - 8 * 86400

    def _add_user(self, username):
        with sqlite3.connect(self.s.DB_PATH) as db:
            cur = db.execute(
                'INSERT INTO users (username, password_hash, salt) VALUES (?, ?, ?)',
                (username, '', ''),
            )
            return cur.lastrowid

    def _add_download(self, user_id, file_name, days_ago):
        with sqlite3.connect(self.s.DB_PATH) as db:
            db.execute(
                'INSERT INTO downloads (user_id, book_name, author, book_id, file_name, '
                'file_size, source, download_time) VALUES (?, ?, ?, ?, ?, ?, ?, '
                "datetime('now', ?))",
                (user_id, file_name.split(' - ')[0], '作者', '90001', file_name, 3,
                 'fanqie', f'-{days_ago} days'),
            )

    def _count_rows(self, file_name):
        with sqlite3.connect(self.s.DB_PATH) as db:
            return db.execute(
                'SELECT COUNT(*) FROM downloads WHERE file_name=?', (file_name,)
            ).fetchone()[0]

    def test_cleanup_worker_starts_once(self):
        self.assertTrue(self.s.start_cleanup_worker())
        self.assertFalse(self.s.start_cleanup_worker())

    def test_expired_files_and_all_users_records_removed(self):
        s = self.s
        uid1 = self._add_user('cleanup-u1')
        uid2 = self._add_user('cleanup-u2')

        old_web = s.WEB_DIR / '过期书 - 甲.txt'
        old_dl = s.DOWNLOAD_DIR / '过期书 - 甲.txt'
        new_web = s.WEB_DIR / '新书 - 乙.txt'
        old_web.write_text('old', encoding='utf-8')
        old_dl.write_text('old', encoding='utf-8')
        new_web.write_text('new', encoding='utf-8')
        os.utime(old_web, (self.old, self.old))
        os.utime(old_dl, (self.old, self.old))

        split_dir = s.WEB_DIR / 'split' / '过期书 - 甲'
        split_dir.mkdir(parents=True, exist_ok=True)
        part = split_dir / '过期书 - 甲_part01.txt'
        part.write_text('part', encoding='utf-8')
        os.utime(part, (self.old, self.old))

        for uid in (uid1, uid2):
            self._add_download(uid, old_web.name, 8)
        self._add_download(uid1, new_web.name, 0)

        stats = s.cleanup_expired_files()
        self.assertGreaterEqual(stats['files'], 3)
        self.assertEqual(stats['rows'], 2)
        self.assertFalse(old_web.exists())
        self.assertFalse(old_dl.exists())
        self.assertTrue(new_web.exists())
        self.assertFalse(split_dir.exists())
        self.assertEqual(self._count_rows(old_web.name), 0)
        self.assertEqual(self._count_rows(new_web.name), 1)

        again = s.cleanup_expired_files()
        self.assertEqual(again['files'], 0)
        self.assertEqual(again['rows'], 0)

    def test_recent_reference_protects_shared_file(self):
        s = self.s
        uid1 = self._add_user('shared-u1')
        uid2 = self._add_user('shared-u2')

        web = s.WEB_DIR / '共享书 - 丙.txt'
        dl = s.DOWNLOAD_DIR / '共享书 - 丙.txt'
        web.write_text('shared', encoding='utf-8')
        dl.write_text('shared', encoding='utf-8')
        os.utime(web, (self.old, self.old))
        os.utime(dl, (self.old, self.old))

        self._add_download(uid1, web.name, 8)
        self._add_download(uid2, web.name, 0)

        stats = s.cleanup_expired_files()
        self.assertEqual(stats['files'], 0)
        self.assertTrue(web.exists())
        self.assertTrue(dl.exists())
        self.assertEqual(self._count_rows(web.name), 2)

        with sqlite3.connect(s.DB_PATH) as db:
            db.execute(
                "UPDATE downloads SET download_time=datetime('now', '-8 days') "
                'WHERE file_name=?', (web.name,)
            )

        stats = s.cleanup_expired_files()
        self.assertEqual(stats['files'], 2)
        self.assertEqual(stats['rows'], 2)
        self.assertFalse(web.exists())
        self.assertFalse(dl.exists())
        self.assertEqual(self._count_rows(web.name), 0)


if __name__ == '__main__':
    unittest.main()
