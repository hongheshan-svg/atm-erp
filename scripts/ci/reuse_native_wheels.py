"""Reuse the verified macOS wheelhouse of the previous release when nothing that decides its content has changed.

GitHub 的 macOS 运行器经常排不上队，曾连续拖慢发版。依赖清单、下载与验证脚本都和上一正式版一致时，上一版随包发布、
已在 macOS 上离线安装验证过的 wheel 可以原样沿用；任何一项不同或上一版没有该安装包，仍在 macOS 运行器上重新构建。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from scripts.ci.build_native_wheels import TARGETS

# 决定 wheel 内容及其离线安装方式的全部文件。
INPUTS = (
    'backend/requirements.txt',
    'backend/constraints.txt',
    'scripts/ci/build_native_wheels.py',
    'scripts/ci/verify_native_wheels.py',
    'scripts/release_install.py',
)
PLATFORM = 'macos'


def asset_name(tag):
    return f'atm-erp-{tag}-{PLATFORM}-native.zip'


def reusable_asset(releases, tag):
    """上一正式版已公开、附件上传完整且带校验值时返回该附件，否则返回 None（改为重新构建）。"""
    release = next((r for r in releases if r['tag_name'] == tag and not r['draft']), None)
    for asset in (release or {}).get('assets', []):
        if asset['name'] == asset_name(tag) and asset['state'] == 'uploaded':
            if re.fullmatch(r'sha256:[0-9a-f]{64}', asset.get('digest') or ''):
                return asset
    return None


def extract(package, tag, commit, digest, output):
    """核对安装包来源与校验值，只取出 wheelhouse；任何不一致都直接失败，不带着可疑依赖继续打包。"""
    with package.open('rb') as stream:
        if 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
            raise ValueError('上一版安装包的校验值不一致')
    root = asset_name(tag).removesuffix('.zip') + '/'
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read(root + 'INSTALL-MANIFEST.json'))
        expected = {'version': tag, 'source_commit': commit, 'platform': PLATFORM, 'mode': 'native'}
        if any(manifest.get(key) != value for key, value in expected.items()) or not manifest.get('native_prebuilt'):
            raise ValueError('上一版安装包的来源与 tag 不一致')
        prefix = root + 'wheelhouse/'
        files = {}
        for name in archive.namelist():
            if not name.startswith(prefix) or name.endswith('/'):
                continue
            arch, _, file = name.removeprefix(prefix).partition('/')
            if not re.fullmatch(r'[\w.+-]+', file) or file in ('.', '..') or file in files.get(arch, {}):
                raise ValueError('上一版安装包的依赖目录含有异常文件')
            files.setdefault(arch, {})[file] = archive.read(name)
    if set(files) != set(TARGETS[PLATFORM]):
        raise ValueError('上一版安装包的处理器架构不完整')
    for arch, contents in files.items():
        hashes = json.loads(contents.get('SHA256.json', b'{}'))
        actual = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items() if name != 'SHA256.json'}
        if 'requirements.lock' not in actual or hashes != actual:
            raise ValueError('上一版安装包的依赖校验值不一致')
    target = output / PLATFORM
    if target.exists():
        shutil.rmtree(target)
    for arch, contents in files.items():
        (target / arch).mkdir(parents=True)
        for name, data in contents.items():
            (target / arch / name).write_bytes(data)
    return {arch: len(contents) - 2 for arch, contents in files.items()}


def main():
    # release_gate 导入本模块判断能否沿用；这里延迟导入，避免循环引用。
    from scripts.ci.release_gate import api

    parser = argparse.ArgumentParser()
    parser.add_argument('--tag', required=True, help='沿用哪个正式版的依赖')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    repository = os.environ['GITHUB_REPOSITORY']
    asset = reusable_asset(api(f'repos/{repository}/releases?per_page=100'), args.tag)
    if asset is None:
        raise ValueError('上一版没有可沿用的 macOS 原生安装包')
    commit = api(f'repos/{repository}/commits/{args.tag}')['sha']
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(
            ['gh', 'release', 'download', args.tag, '-R', repository, '-p', asset['name'], '-D', folder], check=True
        )
        counts = extract(Path(folder) / asset['name'], args.tag, commit, asset['digest'], args.output)
    message = f'macOS 依赖沿用 {args.tag} 已验证的安装包：' + '，'.join(
        f'{a} {n} 个' for a, n in sorted(counts.items())
    )
    print(message)
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(summary).open('a') as stream:
            stream.write(message + '\n')


if __name__ == '__main__':
    main()
