import argparse
import ast
from pathlib import Path


def check_file(filename: str) -> bool:
    path = Path(filename)

    if not path.is_file():
        print(f"❌ 文件不存在: {filename}")
        return False

    try:
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(path))
        print(f"✅ {filename}: 没有发现 Python 语法错误")
        return True
    except SyntaxError as error:
        print(f"❌ 发现语法错误: {error.msg}")
        print(f"位置: 第 {error.lineno} 行，第 {error.offset} 列")
        return False
    except (OSError, UnicodeError) as error:
        print(f"❌ 无法读取文件: {error}")
        return False


def main():
    parser = argparse.ArgumentParser(description="repomedic 代码检测器")
    parser.add_argument("filename", help="需要检测的 Python 文件")
    args = parser.parse_args()
    raise SystemExit(0 if check_file(args.filename) else 1)


if __name__ == "__main__":
    main()
