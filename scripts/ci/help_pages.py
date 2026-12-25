"""把使用手册复制进后端，岗位助手据此回答“怎么操作”；安装包只带后端目录，不带 docs。

python scripts/ci/help_pages.py            # 改过手册后重新复制
python scripts/ci/help_pages.py --check    # 核对已提交的副本是否最新（checks 阶段）
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / 'backend' / 'apps' / 'business' / 'help'
PAGES = (
    'LEAN_USER_GUIDE.md',
    'ROLE_RESPONSIBILITIES.md',
    'IMPORT_TEMPLATES.md',
    'BANK_IMPORT.md',
    'BOM_PRODUCT_CODING.md',
)


def main(check=False):
    stale = []
    TARGET.mkdir(exist_ok=True)
    for name in PAGES:
        source, copy = (ROOT / 'docs' / name).read_bytes(), TARGET / name
        if copy.exists() and copy.read_bytes() == source:
            continue
        stale.append(name)
        if not check:
            copy.write_bytes(source)
    if check and stale:
        print(f'手册改过但没有同步到助手：{"、".join(stale)}。请运行 python scripts/ci/help_pages.py')
        return 1
    print(f'使用手册 {len(PAGES)} 份，{"已是最新" if check else f"更新了 {len(stale)} 份"}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main('--check' in sys.argv[1:]))
