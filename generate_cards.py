# -*- coding: utf-8 -*-
"""
卡密批量生成器
================
按面额各生成一批随机长密钥卡密，每个面额输出：
  - 一个 SQLite 数据库文件（card_keys 表，结构与 app.db 一致，可直接用 /api/card/redeem 核销）
  - 一个 txt 清单（每行一个密钥）

用法示例：
  python generate_cards.py                          # 默认：面额 2/10/20，各 999 个
  python generate_cards.py --quota 5 50 100          # 自定义面额
  python generate_cards.py --count 500               # 每个面额 500 个
  python generate_cards.py --len 32                  # 密钥长度 32 位
  python generate_cards.py --out ./cards --force     # 输出到 ./cards，覆盖已存在文件

说明：
  - 密钥字符集：大写字母 A-Z + 数字 0-9（去掉易混淆的 O/0、I/1）
  - 数据库文件命名：card_keys_<面额>.db；txt 命名：card_keys_<面额>.txt
  - 密钥跨文件全局去重，保证唯一
"""
import argparse
import os
import secrets
import sqlite3

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉了 O/0/I/1


def gen_code(length):
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def create_db(path):
    """创建卡密库文件，返回连接。表结构与 app.db 的 card_keys 一致。"""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS card_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            quota INTEGER NOT NULL DEFAULT 1,
            used INTEGER DEFAULT 0,
            used_by INTEGER,
            used_at TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    return conn


def generate(quotas, count, length, out_dir, force):
    os.makedirs(out_dir, exist_ok=True)
    seen = set()  # 全局去重

    for quota in quotas:
        db_path = os.path.join(out_dir, f"card_keys_{quota}.db")
        txt_path = os.path.join(out_dir, f"card_keys_{quota}.txt")

        if (os.path.exists(db_path) or os.path.exists(txt_path)) and not force:
            print(f"[跳过] {os.path.basename(db_path)} / {os.path.basename(txt_path)} 已存在，用 --force 覆盖")
            continue

        conn = create_db(db_path)
        with open(txt_path, "w", encoding="utf-8") as f:
            codes = []
            while len(codes) < count:
                c = gen_code(length)
                if c in seen:
                    continue
                seen.add(c)
                codes.append(c)
                f.write(c + "\n")
            # 批量入库
            conn.executemany(
                "INSERT INTO card_keys (code, quota) VALUES (?, ?)",
                [(c, quota) for c in codes],
            )
        conn.commit()
        conn.close()
        print(f"[完成] 面额 {quota} 次 × {count} 个 -> {os.path.basename(db_path)} + {os.path.basename(txt_path)}")

    print(f"\n全部生成完毕，共 {len(seen)} 个唯一密钥，输出目录：{out_dir}")


def main():
    parser = argparse.ArgumentParser(description="卡密批量生成器")
    parser.add_argument("--quota", type=int, nargs="+", default=[2, 10, 20],
                        help="面额列表，默认 2 10 20")
    parser.add_argument("--count", type=int, default=999, help="每个面额生成的卡密数量，默认 999")
    parser.add_argument("--len", dest="length", type=int, default=24, help="密钥长度，默认 24")
    parser.add_argument("--out", default=".", help="输出目录，默认当前目录")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    args = parser.parse_args()

    generate(args.quota, args.count, args.length, args.out, args.force)


if __name__ == "__main__":
    main()
