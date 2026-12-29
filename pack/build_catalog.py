"""从已验证的多语目录制作发行快照，不访问用户共享数据。"""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from terrastory.catalog_updates import make_snapshot, SNAPSHOT


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--library-dir", required=True, type=Path,
                        help="包含 catalog.json、_meta.json、_reading_paths.json 的独立目录")
    parser.add_argument("--review", type=Path,
                        help="国服 story_review_table.json，仅取匹配活动和故事集的首发时间")
    args = parser.parse_args()
    raw = make_snapshot(args.library_dir, review=args.review)
    tmp = SNAPSHOT.with_suffix(".gz.tmp")
    with tmp.open("xb") as f:
        f.write(raw)
    tmp.replace(SNAPSHOT)
    print(f"已生成 {SNAPSHOT.name}，共 {len(raw)} 字节")


if __name__ == "__main__":
    main()
