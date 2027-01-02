#!/usr/bin/env python3
"""校验 manifest 与 i18n 同步，CI 与 build.sh 共用。"""
import configparser
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def manifest_kv(path):
    out = {}
    for line in open(path, encoding='utf-8'):
        line = line.strip()
        if '=' in line and not line.startswith('#'):
            k, v = line.split('=', 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def section(path):
    cp = configparser.ConfigParser()
    cp.optionxform = str
    cp.read(path, encoding='utf-8')
    return {k: v.strip('"') for k, v in cp['common'].items()}


def main():
    m = manifest_kv(os.path.join(ROOT, 'src/manifest'))
    zh = section(os.path.join(ROOT, 'src/i18n/zh-CN'))
    en = section(os.path.join(ROOT, 'src/i18n/en-US'))
    errors = []
    if m.get('desc') != zh.get('desc'):
        errors.append('manifest.desc != zh-CN.desc')
    if m.get('change_log') != zh.get('changelog'):
        errors.append('manifest.change_log != zh-CN.changelog')
    if set(zh) != set(en):
        errors.append('zh-CN 与 en-US 的键不一致')
    # 版本号前缀须与 manifest 一致，防升级时漏同步英文 changelog。
    ver = m.get('version', '')
    if not ver:
        errors.append('manifest 缺少 version')
    else:
        for label, text in (('zh-CN', zh.get('changelog', '')), ('en-US', en.get('changelog', ''))):
            head = re.match(r'v(\d+\.\d+\.\d+)', text.strip())
            if not head:
                errors.append('%s.changelog 缺少版本号前缀' % label)
            elif head.group(1) != ver:
                errors.append('%s.changelog 版本 %s != manifest %s' % (label, head.group(1), ver))
    if errors:
        print('\n'.join(errors), file=sys.stderr)
        return 1
    print('manifest/i18n 同步校验通过（含 en-US 版本号）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
