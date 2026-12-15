import argparse
import json

from fanqie_python import FanqieClient


def main():
    parser = argparse.ArgumentParser(description="Fanqie novel Python client")
    parser.add_argument("--work-dir", help="directory for device state, cache and output")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("search")
    p.add_argument("keyword")
    p = sub.add_parser("detail")
    p.add_argument("book_id")
    p = sub.add_parser("chapters")
    p.add_argument("book_id")
    p = sub.add_parser("chapter")
    p.add_argument("book_id")
    p.add_argument("item_id")
    p = sub.add_parser("download")
    p.add_argument("book_id")
    p.add_argument("--name")
    p.add_argument("--author", default="")
    p.add_argument("--format", choices=("txt", "epub"), default="txt")
    p = sub.add_parser("sample", help="download at most 100 free chapters with conservative pacing")
    p.add_argument("book_id")
    p.add_argument("--limit", type=int, choices=range(1, 101), default=100)
    p.add_argument("--name")
    p = sub.add_parser("mp-download", help="download with multiple processes and threads")
    p.add_argument("book_id")
    p.add_argument("--name")
    p.add_argument("--author", default="")
    p.add_argument("--format", choices=("txt", "epub"), default="txt")
    p.add_argument("--processes", type=int, default=12)
    p.add_argument("--threads", type=int, default=3)
    p.add_argument("--gap", type=float, default=0.2)
    p.add_argument("--min-gap", type=float, default=0.2)
    args = parser.parse_args()

    client = FanqieClient(args.work_dir)
    if args.command == "search":
        result = client.search(args.keyword)
    elif args.command == "detail":
        result = client.detail(args.book_id)
    elif args.command == "chapters":
        result = client.chapters(args.book_id)
    elif args.command == "chapter":
        result = client.chapter(args.book_id, args.item_id)
    elif args.command == "sample":
        result = client.download_sample(args.book_id, args.limit, args.name)
        result = {**result, "path": str(result["path"])}
    elif args.command == "mp-download":
        result = client.download_parallel(
            args.book_id, args.name, args.author, args.format,
            processes=args.processes, threads=args.threads,
            gap=args.gap, min_gap=args.min_gap,
        )
        result = {**result, "path": str(result["path"])}
    else:
        result = client.download(args.book_id, args.name, args.author, args.format)
        result = {**result, "path": str(result["path"])}
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))


if __name__ == "__main__":
    main()
