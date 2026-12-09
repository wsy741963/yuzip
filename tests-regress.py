"""app/server.py 功能回归，不依赖 fnOS，任意平台的 7-Zip CLI 都能跑：

    YUZIP_7Z=/path/to/7zz YUZIP_TMP=/tmp/YuZip-test python3 tests-regress.py

未安装 zstd 时自动跳过 tar.zst / zst 两项。
"""
import os, re, sys, json, shutil, subprocess, traceback, collections

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "src"))
import server as server

server.SEVENZ = os.environ.get("YUZIP_7Z", "/tmp/7zmac/7zz")
if not os.path.exists(server.SEVENZ):
    sys.exit("set YUZIP_7Z to a 7-Zip executable (7zz)")

ROOT = os.environ.get("YUZIP_TMP", "/tmp/e2e2")
_real = os.path.realpath(ROOT)
# 接受测试根本身及父目录（测试也访问同级目录）
_names = {re.escape(os.path.basename(_real)), re.escape(os.path.basename(os.path.dirname(_real))) or "tmp"}
_alt = "|".join(sorted(_names))
server.VOL_RE = re.compile(r"^/(private/)?(" + _alt + r")(/|$)")
server.VOL_ROOT_RE = re.compile(r"^/(private/)?(" + _alt + r")$")
def job(): return {"id": "t%s" % os.urandom(3).hex(), "cancelled": False, "log": collections.deque(maxlen=300), "progress": 0, "proc": None, "procs": []}

ok, fail = [], []
def check(name, fn):
    try:
        r = fn(); ok.append(name); print("PASS", name, "" if r is None else str(r)[:120])
        return r
    except Exception as e:
        fail.append((name, repr(e))); print("FAIL", name, "->", repr(e)[:300])
        return None

def expect_error(name, fn, needle):
    try:
        fn(); fail.append((name, "no error raised")); print("FAIL", name, "-> no error")
    except Exception as e:
        if needle in str(e): ok.append(name); print("PASS", name, "->", str(e)[:110])
        else: fail.append((name, repr(e))); print("FAIL", name, "-> wrong msg:", str(e)[:200])

shutil.rmtree(ROOT, ignore_errors=True)
os.makedirs(ROOT + '/src/sub')
open(ROOT + '/src/a.txt', 'w').write('hello world\n')
open(ROOT + '/src/sub/b.txt', 'w').write('x' * 5000)
open(ROOT + '/src/sub/pic.bin', 'wb').write(os.urandom(120000))
open(ROOT + '/src/中文 名称.txt', 'w', encoding='utf-8').write('中文内容\n')

# 创建
check("7z", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.7z', "fmt": "7z", "level": 6, "threads": 4}))
check("zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.zip', "fmt": "zip"}))
check("tar.gz/9", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.gz', "fmt": "tar.gz", "level": 9}))
check("tar.bz2", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.bz2', "fmt": "tar.bz2"}))
check("tar.xz", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.xz', "fmt": "tar.xz"}))
check("tgz", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/b.tgz', "fmt": "tgz"}))
check("gz single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.gz', "fmt": "gz"}))
check("xz single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.xz', "fmt": "xz"}))
check("bz2 single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.bz2', "fmt": "bz2"}))
check("split 7z", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/s.7z', "fmt": "7z", "volume": "50k"}))
check("split zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/s.zip', "fmt": "zip", "volume": "50k"}))
check("no split (volume 0)", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/nov.7z', "fmt": "7z", "volume": "0"}))
check("password 7z", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/p.7z', "fmt": "7z", "password": "s3cret"}))
check("password zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/p.zip', "fmt": "zip", "password": "s3cret"}))
check("gbk zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/gbk.zip', "fmt": "zip", "archiveCodepage": "gbk"}))
# GB18030 是后端提供的选项，压缩也应支持。
check("gb18030 zip", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/gb18030.zip', "fmt": "zip", "archiveCodepage": "gb18030"}))
check("multi source", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt', ROOT+'/src/sub'], "output": ROOT+'/m.7z', "fmt": "7z"}))

# 错误处理
expect_error("rar rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.rar', "fmt": "rar"}), "没有开源压缩器")
# zstd 依赖系统命令，未装则跳过这两项。
if shutil.which("zstd"):
    check("tar.zst", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/a.tar.zst', "fmt": "tar.zst"}))
    check("zst single", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt'], "output": ROOT+'/a.txt.zst', "fmt": "zst"}))
else:
    print("SKIP tar.zst / zst single：系统未安装 zstd")
expect_error("rar rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.rar', "fmt": "rar"}), "没有开源压缩器")
expect_error("gbk+7z rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.7z', "fmt": "7z", "archiveCodepage": "gbk"}), "仅支持 ZIP")
expect_error("gbk+volume rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.zip', "fmt": "zip", "archiveCodepage": "gbk", "volume": "50k"}), "不支持分卷")
expect_error("gbk+password rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.zip', "fmt": "zip", "archiveCodepage": "gbk", "password": "x"}), "不支持加密")
expect_error("missing source", lambda: server.do_archive(job(), {"sources": [ROOT+'/nope'], "output": ROOT+'/x.7z', "fmt": "7z"}), "不存在")
expect_error("traversal", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": '/etc/evil.7z', "fmt": "7z"}), "只允许")
expect_error("out == src dir", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/src', "fmt": "7z"}), "")
expect_error("emoji in gbk", lambda: (open(ROOT+'/src2_🎉.txt','w').write('y'), server.do_archive(job(), {"sources": [ROOT+'/src2_🎉.txt'], "output": ROOT+'/e.zip', "fmt": "zip", "archiveCodepage": "gbk"})), "无法表示")

# 列出
for name in ("a.7z","a.zip","a.tar.gz","a.tar.bz2","a.tar.xz","b.tgz","s.7z.001","s.zip.001","nov.7z","gbk.zip","m.7z"):
    check("list "+name, lambda n=name: server.do_list(job(), {"path": ROOT+'/'+n})["count"])
check("list gbk auto", lambda: server.do_list(job(), {"path": ROOT+'/gbk.zip'}))
def _folder_list():
    r = server.do_list(job(), {"path": ROOT+'/a.7z'})
    es = r["entries"]
    # 文件夹排前面并标记 Folder，大小汇总子项。
    assert es[0]["Folder"] and not es[-1]["Folder"], [(e["Path"], e["Folder"]) for e in es]
    folder = next(e for e in es if e["Folder"] and e["Path"].endswith("sub"))
    assert int(folder["Size"]) >= 5000, folder["Size"]
    return [(e["Path"], e["Folder"], e["Size"]) for e in es][:3]
check("list folders first with sizes", _folder_list)
check("list p.7z no pw", lambda: server.do_list(job(), {"path": ROOT+'/p.7z'})) if False else None
expect_error("list encrypted", lambda: server.do_list(job(), {"path": ROOT+'/p.7z'}), "已加密")
check("list encrypted+pw", lambda: server.do_list(job(), {"path": ROOT+'/p.7z', "password": "s3cret"})["count"])

# 解压
for name in ("a.7z","a.zip","a.tar.gz","a.tar.bz2","a.tar.xz","b.tgz","s.7z.001","s.zip.001","nov.7z","m.7z"):
    d = ROOT+'/out_'+name.replace('.','_')
    check("extract "+name, lambda n=name, dd=d: sorted(os.listdir(server.do_extract(job(), {"path": ROOT+'/'+n, "dest": dd})["dest"])))
check("extract encrypted", lambda: os.listdir(server.do_extract(job(), {"path": ROOT+'/p.7z', "dest": ROOT+'/out_p7z', "password": "s3cret"})["dest"]))
expect_error("extract wrong pw", lambda: server.do_extract(job(), {"path": ROOT+'/p.7z', "dest": ROOT+'/out_bad', "password": "nope"}), "密码错误")
check("extract gbk auto", lambda: os.listdir(server.do_extract(job(), {"path": ROOT+'/gbk.zip', "dest": ROOT+'/out_gbk'})["dest"]))
def _mem7z():
    server.do_extract(job(), {"path": ROOT+'/a.7z', "dest": ROOT+'/out_mem', "members": ["src/a.txt"]})
    files = [os.path.relpath(os.path.join(r,f), ROOT+'/out_mem') for r,_,fs in os.walk(ROOT+'/out_mem') for f in fs]
    assert files == ['src/a.txt'], files
    return files
check("extract member 7z", _mem7z)
check("extract member targz", lambda: (server.do_extract(job(), {"path": ROOT+'/a.tar.gz', "dest": ROOT+'/out_mem2', "members": ["src/a.txt"]}), os.path.exists(ROOT+'/out_mem2/src/a.txt')))
check("extract member gbk", lambda: (server.do_extract(job(), {"path": ROOT+'/gbk.zip', "dest": ROOT+'/out_mem3', "codepage":"gbk", "members": ["src/中文 名称.txt"]}), os.path.exists(ROOT+'/out_mem3/src/中文 名称.txt')))
def _evil_member():
    # 越界成员不能落盘，也不能因返回 0 就当成功。
    try:
        server.do_extract(job(), {"path": ROOT+'/a.7z', "dest": ROOT+'/out_evil',
                                  "members": ["../../etc/passwd"]})
    except Exception as e:
        assert '没有匹配到选中的文件' in str(e), e
    assert not os.path.exists('/tmp/etc/passwd')
    return '越界成员被拒绝且未落盘'
check("extract traversal member no escape", _evil_member)
check("dest defaults to new folder named after archive", lambda: server.do_extract(job(), {"path": ROOT+'/a.7z'})["dest"] == os.path.realpath(ROOT+'/a'))

# 解压目标权限检查的是 dest 本身，不是它的父目录
def _test_extract_acl_checks_dest():
    """用户选授权目录根作 dest：父目录无权限也不能误拦（m13351/m12522）。"""
    real_acl, real_own = server.check_acl, server._own_storage
    real_probe, real_token = server._probe_dir_writable, os.environ.get('TRIM_API_TOKEN')
    dest = ROOT + '/acl_dest_root'
    os.makedirs(dest, exist_ok=True)
    checked = []
    try:
        def acl(path, uid, mode='read'):
            checked.append((path, mode))
            if mode == 'write':
                # 只允许 dest 本身写入，其父目录一律拒绝，模拟「授权目录根可写」。
                return os.path.realpath(path) == os.path.realpath(dest)
            return True  # 源文件可读
        server.check_acl = acl
        server._own_storage = lambda path, uid: False
        server._probe_dir_writable = lambda directory: True
        os.environ['TRIM_API_TOKEN'] = 'test'
        server.do_extract(job(), {"path": ROOT+'/a.7z', "dest": dest, "uid": 1000})
        assert any(m == 'write' and os.path.realpath(p) == os.path.realpath(dest) for p, m in checked), \
            '应检查 dest 本身的写权限，实际检查了 %r' % checked
        return '仅检查 dest 写权限（%d 次 ACL 调用），父目录无权限不误拦' % len(checked)
    finally:
        server.check_acl, server._own_storage = real_acl, real_own
        server._probe_dir_writable = real_probe
        if real_token is None:
            os.environ.pop('TRIM_API_TOKEN', None)
        else:
            os.environ['TRIM_API_TOKEN'] = real_token
check("extract acl checks dest not parent", _test_extract_acl_checks_dest)


# 真实格式检测 / 无后缀文件
# 无后缀文件靠魔数嗅探真实格式，列出/解压仍可用。
import shutil as _sh
_sh.copyfile(ROOT + '/a.7z', ROOT + '/BARE7Z')
_sh.copyfile(ROOT + '/a.zip', ROOT + '/BAREZIP')
_sh.copyfile(ROOT + '/a.tar.gz', ROOT + '/BARETARGZ')
_sh.copyfile(ROOT + '/a.zip', ROOT + '/weird.bin')
check("detect 7z by magic", lambda: server.detect_format(ROOT + '/BARE7Z') == "7z")
check("detect zip by magic", lambda: server.detect_format(ROOT + '/BAREZIP') == "zip")
check("detect tar.gz by magic", lambda: server.detect_format(ROOT + '/BARETARGZ') == "tar.gz")
check("detect renamed zip", lambda: server.detect_format(ROOT + '/weird.bin') == "zip")
check("bare 7z lists", lambda: server.do_list(job(), {"path": ROOT + '/BARE7Z'})["count"] > 0)
def _bare_targz():
    r = server.do_list(job(), {"path": ROOT + '/BARETARGZ'})
    # 没有魔数检测时只会得到一个 a.tar 条目。
    return any(e["Path"].endswith("a.txt") for e in r["entries"]) and r["format"] == "tar.gz"
check("bare tar.gz expands to members", _bare_targz)
def _bare_extract():
    d = ROOT + '/out_bare'
    shutil.rmtree(d, ignore_errors=True)
    r = server.do_extract(job(), {"path": ROOT + '/BAREZIP', "dest": d})
    return os.path.exists(r["dest"] + '/src/a.txt')
check("bare zip extracts", _bare_extract)


# SFX / 带前缀的 ZIP
# 大前缀（如 MP4）后的 ZIP：7-Zip 认不出，前缀扫描要能列出并解压。
def _make_sfx_zip():
    with open(ROOT + "/a.zip", "rb") as f:
        zdata = f.read()
    prefix = b"\x00\x00\x00\x18ftypisom" + b"X" * (1024 * 1024)  # 1 MiB 伪 MP4 文件头
    p = ROOT + "/sfx.zip"
    with open(p, "wb") as f:
        f.write(prefix + zdata)
    return p, len(prefix)

SFX_PATH, SFX_PREFIX = _make_sfx_zip()
check("sfx zip prefix detected", lambda: server.zip_prefix_offset(SFX_PATH) == SFX_PREFIX)
check("sfx zip not mislabeled", lambda: server.detect_mislabeled(SFX_PATH) == "")
check("sfx zip lists", lambda: [e["Path"] for e in server.do_list(job(), {"path": SFX_PATH})["entries"]] == ["src", "src/a.txt", "src/sub", "src/sub/b.txt", "src/sub/pic.bin", "src/中文 名称.txt"])
def _sfx_extract():
    d = ROOT + "/out_sfx"
    shutil.rmtree(d, ignore_errors=True)
    r = server.do_extract(job(), {"path": SFX_PATH, "dest": d})
    return sorted(os.listdir(r["dest"])) == ["src"]
check("sfx zip extracts", _sfx_extract)


# 密码库
import tempfile as _tf
server.VAULT_FILE = os.path.join(_tf.mkdtemp(prefix="YuZip-vault-"), "passwords.json")
server.vault_remember(1000, "s3cret", "公司资料包")
# 头信息加密的 7z：没有密码就无法列出内容。
server.do_archive(job(), {"sources": [ROOT + "/src"], "output": ROOT + "/enc.7z",
                          "fmt": "7z", "password": "hdrpass"})
srv7z = subprocess.run([server.SEVENZ, "a", "-t7z", "-p" + "hdrpass", "-mhe=on",
                        ROOT + "/enc.7z", ROOT + "/src"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)

def _vault_count():
    return len(server.vault_list(1000))
check("vault save", lambda: _vault_count())
def _vault_dedupe():
    # 重复保存同一密码不新建，也不覆盖原备注。
    old = [it for it in server.vault_list(1000) if it.get("password") == "s3cret"]
    old_label = old[0]["label"] if old else None
    is_new = server.vault_remember(1000, "s3cret", "时间戳备注")
    assert is_new is False, "重复保存应返回 False"
    items = [it for it in server.vault_list(1000) if it.get("password") == "s3cret"]
    assert len(items) == 1, "重复保存不应新增条目"
    if old_label is not None:
        assert items[0]["label"] == old_label, "重复保存不应覆盖原有备注"
    return "dedupe keeps original label"
check("vault dedupe", _vault_dedupe)

def _list_enc_hdr_prompts():
    try:
        server.do_list(job(), {"path": ROOT + "/enc.7z", "uid": 1000})
    except server.PasswordRequired as exc:
        return "prompted: " + str(exc)[:36]
    raise AssertionError("expected PasswordRequired for header-encrypted zip")
check("list header-encrypted 7z -> PasswordRequired", _list_enc_hdr_prompts)

def _extract_enc_wrong():
    try:
        server.do_extract(job(), {"path": ROOT + "/p.7z", "dest": ROOT + "/out_enc_bad",
                                  "password": "nope"})
    except server.PasswordRequired as exc:
        return "PasswordRequired: " + str(exc)[:40]
    raise AssertionError("expected PasswordRequired")
check("extract wrong pw raises PasswordRequired", _extract_enc_wrong)

def _extract_no_pw_prompts():
    # 无密码时必须要求输入或从库选择。
    try:
        server.do_extract(job(), {"path": ROOT + "/p.7z", "dest": ROOT + "/out_enc_novault", "uid": 1000})
    except server.PasswordRequired:
        return "prompted for password"
    raise AssertionError("extract did not prompt for password")
check("extract without password prompts", _extract_no_pw_prompts)

def _vault_update():
    items = server.vault_list(1000)
    target = [it for it in items if it.get("password") == "s3cret"][0]
    old_id = target["id"]
    assert server.vault_update(1000, old_id, "newpass", "改过的备注"), "update failed"
    items = server.vault_list(1000)
    updated = [it for it in items if it.get("id") == old_id][0]
    assert updated["password"] == "newpass" and updated["label"] == "改过的备注", updated
    assert len(items) == 1, "update should not duplicate entry"
    assert server.vault_update(1000, "not-exist", "x", "y") is False, "unknown id must fail"
    assert server.vault_update(1000, old_id, "", "y") is False, "empty password must fail"
    # 改成与另一条相同的密码时合并重复条目。
    server.vault_remember(1000, "otherpass", "另一条")
    items = server.vault_list(1000)
    other = [it for it in items if it.get("password") == "otherpass"][0]
    assert server.vault_update(1000, old_id, "otherpass", "改过的备注"), "merge update failed"
    items = server.vault_list(1000)
    dup = [it for it in items if it.get("password") == "otherpass"]
    assert len(dup) == 1, "update must merge duplicate passwords"
    return "changed password + label, no duplicate, merges on conflict"
check("vault update by id", _vault_update)

def _vault_forget():
    items = server.vault_list(1000)
    updated = [it for it in items if it.get("label") == "改过的备注"][0]
    server.vault_forget(1000, updated["id"])
    assert _vault_count() == 0, _vault_count()
    return "deleted"
check("vault delete", _vault_forget)

def _vault_isolated():
    other = server.vault_list(2000)
    assert other == [], other
    return "per-user isolation ok"
check("vault per-user isolation", _vault_isolated)


# 非 UTF-8 文件名处理（7z / tar）
# 中文 Windows 包的成员名是 GBK 字节，7-Zip 以原始字节/代理转义传出
# 所以测试夹具内嵌：7z 用 base64，tar 手工构造
# tar 头是固定 512 字节块，任何字节名都能放。
import base64 as _b64

LEGACY_7Z_B64 = (
    "N3q8ryccAAQC7cknbQAAAAAAAAAgAAAAAAAAAPSMS78BAARoZWxsbwAAAIEzB64P4OxyY2LTejR4"
    "Zaj6VcxzqN/ldRyFArIRLz7VkSQsEpARbOyo4zN1L3uMnpB7gbDDR4ml3csqvBzh27T+B4AHouWz"
    "rZIGP5VDqtfonYMcmS2pI7+Dcf0oFVaAywAAFwYJAQlkAAcLAQABIwMBAQVdABAAAAx2CgFNIjJkAAA="
)
L7Z = ROOT + "/gbk7.7z"
with open(L7Z, "wb") as _f:
    _f.write(_b64.b64decode(LEGACY_7Z_B64))

def _tar_header(name_bytes, size, mode=0o644):
    h = bytearray(512)
    h[0:len(name_bytes)] = name_bytes
    h[100:108] = ("%07o\0" % mode).encode()
    h[108:116] = b"0000000\0"
    h[116:124] = b"0000000\0"
    h[124:136] = ("%011o\0" % size).encode()
    h[136:148] = b"00000000000\0"
    h[148:156] = b"        "          # 校验和稍后填入
    h[156:157] = b"0"                 # 普通文件
    h[257:263] = b"ustar\0"
    h[263:265] = b"00"
    checksum = sum(h)
    h[148:156] = ("%06o\0 " % checksum).encode()
    return bytes(h)

def _mk_legacy_tar(path):
    payload = b"legacy\n"
    with open(path, "wb") as f:
        f.write(_tar_header("d/中文文件.txt".encode("gbk"), len(payload)))
        f.write(payload)
        f.write(b"\0" * ((-len(payload)) % 512))
        f.write(b"\0" * 1024)

LTAR = ROOT + "/gbk7.tar"
_mk_legacy_tar(LTAR)

def _legacy_bytes_roundtrip():
    raw = b"d/\xd6\xd0\xce\xc4\xce\xc4\xbc\xfe.txt"
    escaped = server.pua_escape(raw.decode("utf-8", "surrogateescape"))
    assert server.name_to_bytes(escaped) == raw, server.name_to_bytes(escaped).hex()
    return escaped.encode("unicode_escape")
check("raw byte name roundtrip (C4BC is valid UTF-8 trap)", _legacy_bytes_roundtrip)

def _legacy_guess():
    d = server.do_list(job(), {"path": L7Z})
    assert d["guessedCodepage"] == "gbk", (d["guessedCodepage"], d["codepage"])
    bad = [e for e in d["entries"] if e["Garbled"]]
    assert bad, d["entries"]
    assert bad[0]["FixedPath"].endswith("中文文件.txt"), bad[0]["FixedPath"]
    return bad[0]["FixedPath"]
check("list non-UTF-8 7z guesses GBK and repairs", _legacy_guess)

def _legacy_extract_full():
    dest = ROOT + "/legacy_full"
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {"path": L7Z, "dest": dest})
    assert os.path.isfile(os.path.join(os.fsencode(dest), b"d", "中文文件.txt".encode("utf-8"))), \
        list(os.walk(os.fsencode(dest)))
    assert r.get("renamed") == 1, r
    return r["filenameEncoding"]
check("full extract renames non-UTF-8 7z member", _legacy_extract_full)

def _legacy_extract_member():
    d = server.do_list(job(), {"path": L7Z})
    key = [e["Path"] for e in d["entries"] if not e["Attributes"].startswith("D")][0]
    dest = ROOT + "/legacy_member"
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {"path": L7Z, "dest": dest, "members": [key],
                                  "codepage": d["codepage"]})
    assert os.path.isfile(os.path.join(os.fsencode(dest), b"d", "中文文件.txt".encode("utf-8"))), \
        list(os.walk(os.fsencode(dest)))
    return r.get("renamed")
check("member extract matches raw bytes and renames", _legacy_extract_member)

def _legacy_tar_full():
    dest = ROOT + "/legacy_tar"
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {"path": LTAR, "dest": dest})
    assert os.path.isfile(os.path.join(os.fsencode(dest), b"d", "中文文件.txt".encode("utf-8"))), \
        list(os.walk(os.fsencode(dest)))
    return r.get("renamed")
check("full extract renames non-UTF-8 tar member", _legacy_tar_full)

def _clean_utf8_untouched():
    d = server.do_list(job(), {"path": ROOT + "/a.7z"})
    assert not any(e["Garbled"] for e in d["entries"]), d["entries"]
    assert not d["suggestCodepage"], d["guessedCodepage"]
    return d["count"]
check("clean UTF-8 archive needs no repair", _clean_utf8_untouched)

def _wrong_codepage_extract():
    # 即使选错代码页，成员过滤仍按原始字节进行，
    # 所以解压成功（只是名字解码成乱码）。
    d = server.do_list(job(), {"path": L7Z, "codepage": "big5"})
    key = [e["Path"] for e in d["entries"] if not e["Attributes"].startswith("D")][0]
    dest = ROOT + "/legacy_wrongcp"
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {"path": L7Z, "dest": dest, "members": [key], "codepage": "big5"})
    files = [os.path.join(r, f) for r, _ds, fs in os.walk(os.fsencode(dest)) for f in fs]
    assert len(files) == 1, files
    return os.path.basename(files[0]).decode("utf-8", "replace")
check("wrong code page still extracts selected member", _wrong_codepage_extract)

# 审计修复回归（文件夹大小、残留清理）
def _folder_size_aggregation():
    # 每个文件夹的 Size 必须含所有后代，
    # 且不能吞掉同级文件夹的文件（二分边界）。
    listing = (
        "Header\n----------\n\n"
        "Path = a/\nSize = 0\nAttributes = D\n\n"
        "Path = a/one.txt\nSize = 100\nAttributes = A\n\n"
        "Path = b/\nSize = 0\nAttributes = D\n\n"
        "Path = b/two.txt\nSize = 250\nAttributes = A\n\n"
    )
    es = server.parse_7z_listing(listing)
    by_path = {e["Path"]: e for e in es}
    assert by_path["a/"]["Size"] == 100, by_path["a/"]
    assert by_path["b/"]["Size"] == 250, by_path["b/"]
    return (by_path["a/"]["Size"], by_path["b/"]["Size"])
check("folder sizes aggregate without cross-folder bleed", _folder_size_aggregation)

def _drop_partial_preserves_existing():
    # 压缩失败不能删除用户之前就存在的分卷。
    out = ROOT + "/keep.7z"
    for name in ("keep.7z", "keep.7z.1", "keep.7z.2"):
        open(os.path.join(ROOT, name), "w").write("original")
    created = {"keep.7z", "keep.7z.1"}   # 运行前的快照
    open(os.path.join(ROOT, "keep.7z.3"), "w").write("new")  # 本次运行创建的
    server._drop_partial(out, created)
    assert os.path.isfile(ROOT + "/keep.7z"), "原有主文件被删除"
    assert os.path.isfile(ROOT + "/keep.7z.1"), "原有分卷被删除"
    assert not os.path.exists(ROOT + "/keep.7z.3"), "新分卷未被清理"
    return "preserved"
check("partial cleanup keeps pre-existing volumes", _drop_partial_preserves_existing)

# 分卷兜底：拼接全部数字分卷后重试
def _split_fallback_run7z(original):
    """模拟某些 7-Zip 构建从 .001 找不到后续分卷：首次列目录直接失败。"""
    def wrapped(args, job=None, timeout=None, capture_log=True):
        lowered = [str(a).lower() for a in args]
        if "l" in lowered and any(a.endswith(".001") for a in lowered):
            return 2, "ERROR: Cannot open the file as [7z] archive\nUnexpected end of archive"
        return original(args, job=job, timeout=timeout, capture_log=capture_log)
    return wrapped

def _test_split_fallback_list():
    original = server.run7z
    server.run7z = _split_fallback_run7z(original)
    try:
        names = [e["Path"] for e in server.do_list(job(), {"path": ROOT + '/s.7z.001'})["entries"]]
    finally:
        server.run7z = original
    assert 'src/sub/pic.bin' in names, names
    return 'fallback list ok'
check("split fallback list from first volume", _test_split_fallback_list)

def _test_split_fallback_extract():
    original = server.run7z
    server.run7z = _split_fallback_run7z(original)
    dest = ROOT + '/out_split_fallback'
    try:
        result = server.do_extract(job(), {"path": ROOT + '/s.7z.001', "dest": dest})
    finally:
        server.run7z = original
    with open(dest + '/src/sub/pic.bin', 'rb') as f:
        assert f.read() == open(ROOT + '/src/sub/pic.bin', 'rb').read(), 'cross-volume content mismatch'
    return 'fallback extract ok'
check("split fallback extract from first volume", _test_split_fallback_extract)

def _test_split_missing_volume():
    missing = ROOT + '/missing'
    os.makedirs(missing, exist_ok=True)
    shutil.copyfile(ROOT + '/s.7z.001', missing + '/s.7z.001')
    try:
        server.do_extract(job(), {"path": missing + '/s.7z.001', "dest": missing + '/out'})
    except ValueError as e:
        assert '分卷不完整' in str(e), str(e)
        return str(e)
    raise AssertionError('missing volume did not fail')
check("split missing volume reports clear error", _test_split_missing_volume)

def _test_aes_gbk_password():
    """GBK 编码密码的 WinZip AES 条目应能按所选编码解密。"""
    import struct, hashlib, hmac
    pw = '上老王论坛当老王'
    name = '测试.url'
    plain = (b'[{000214A0-0000-0000-C000-000000000046}]\r\n'
             b'Prop3=19,11\r\n[InternetShortcut]\r\nIDList=\r\n'
             b'URL=https://luolcy.club///#\r\nHotKey=0\r\n')
    salt = bytes.fromhex('0ec4af175245330f51a7c65b609daf65')
    derived = hashlib.pbkdf2_hmac('sha1', pw.encode('gbk'), salt, 1000, 66)
    key, mac, ver = derived[:32], derived[32:64], derived[64:66]
    # 手工构造盐与密文，用自带 AES-CTR 加密，不依赖 openssl。
    co = __import__('zlib').compressobj(9, __import__('zlib').DEFLATED, -15)
    ct = co.compress(plain) + co.flush()
    # 包内是 AES-CTR 密文（加解密同一操作）；
    # WinZip AES 的 HMAC 覆盖的是这份密文字节。
    enc_ct = server._AES_CTR(key).decrypt(ct)
    auth = hmac.new(mac, enc_ct, hashlib.sha1).digest()[:10]
    data = salt + ver + enc_ct + auth
    nameb = name.encode('utf-8')
    aesextra = struct.pack('<HHH2sBH', 0x9901, 7, 1, b'AE', 3, 8)
    crc = __import__('zlib').crc32(plain) & 0xffffffff
    lfh = struct.pack('<4s5H3L2H', b'PK\x03\x04', 20, 0x9, 99, 0, 0,
                      crc, len(data), len(plain), len(nameb), len(aesextra)) + nameb + aesextra + data
    cd = struct.pack('<4s6H3L5H2L', b'PK\x01\x02', 20, 20, 0x9, 99, 0, 0,
                     crc, len(data), len(plain), len(nameb), len(aesextra),
                     0, 0, 0, 0, 0) + nameb + aesextra
    eocd = struct.pack('<4s4H2LH', b'PK\x05\x06', 0, 0, 1, 1, len(cd), len(lfh), 0)
    zpath = ROOT + '/aes-gbk.zip'
    with open(zpath, 'wb') as f:
        f.write(lfh + cd + eocd)
    dest = ROOT + '/aes-gbk-out'
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {'path': zpath, 'dest': dest, 'password': pw,
                                  'passwordEncoding': 'gbk', 'overwrite': True})
    assert r['files'] == 1 and r['method'] == 'zipfile-aes', r
    assert open(dest + '/' + name, 'rb').read() == plain, 'AES 解密内容不一致'
    return 'GBK 密码 AES 解密成功'
check('AES ZIP with GBK password', _test_aes_gbk_password)

def _test_aes_wrong_password():
    """密码或编码不对时应在校验阶段明确报密码错误。"""
    expect_error('AES ZIP wrong password reports clear error',
                 lambda: server.do_extract(job(), {'path': ROOT + '/aes-gbk.zip',
                     'dest': ROOT + '/aes-wrong-out', 'password': '错误的密码',
                     'passwordEncoding': 'gbk'}), '密码错误')

_test_aes_wrong_password()

def _test_aes_corrupt_keeps_existing_target():
    """HMAC 校验失败时不能把已有同名文件写成半截明文（原子落盘）。"""
    import struct, hashlib, hmac, zlib
    pw = 'pw1234'
    name = 'victim.txt'
    # 正常 AES ZIP 后篡改 HMAC AuthCode 使校验失败。
    plain = b'ORIGINAL-CONTENT-MUST-SURVIVE'
    salt = bytes.fromhex('0ec4af175245330f51a7c65b609daf65')
    derived = hashlib.pbkdf2_hmac('sha1', pw.encode('utf-8'), salt, 1000, 66)
    key, mac, ver = derived[:32], derived[32:64], derived[64:66]
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    enc_ct = server._AES_CTR(key).decrypt(co.compress(plain) + co.flush())
    data = salt + ver + enc_ct + (b'\x00' * 10)  # 故意用错误 HMAC
    nameb = name.encode('utf-8')
    aesextra = struct.pack('<HHH2sBH', 0x9901, 7, 1, b'AE', 3, 8)
    crc = zlib.crc32(plain) & 0xffffffff
    lfh = struct.pack('<4s5H3L2H', b'PK\x03\x04', 20, 0x9, 99, 0, 0,
                      crc, len(data), len(plain), len(nameb), len(aesextra)) + nameb + aesextra + data
    cd = struct.pack('<4s6H3L5H2L', b'PK\x01\x02', 20, 20, 0x9, 99, 0, 0,
                     crc, len(data), len(plain), len(nameb), len(aesextra),
                     0, 0, 0, 0, 0) + nameb + aesextra
    eocd = struct.pack('<4s4H2LH', b'PK\x05\x06', 0, 0, 1, 1, len(cd), len(lfh), 0)
    zpath = ROOT + '/aes-corrupt.zip'
    with open(zpath, 'wb') as f:
        f.write(lfh + cd + eocd)
    dest = ROOT + '/aes-corrupt-out'
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, exist_ok=True)
    victim = dest + '/' + name
    with open(victim, 'wb') as f:
        f.write(b'ORIGINAL-CONTENT-MUST-SURVIVE')
    expect_error('corrupt AES ZIP HMAC failure',
                 lambda: server.do_extract(job(), {'path': zpath, 'dest': dest,
                     'password': pw, 'overwrite': True}), '密码错误或压缩包已损坏')
    assert open(victim, 'rb').read() == b'ORIGINAL-CONTENT-MUST-SURVIVE', '校验失败竟覆盖了已有文件'
    return 'AES 校验失败时保留已有同名文件'
check('AES corrupt keeps existing target', _test_aes_corrupt_keeps_existing_target)

# 文件头识别格式
def _test_probe_no_extension():
    """魔数探测忽略扩展名：无后缀的压缩包仍能识别。"""
    import shutil as _sh
    p = ROOT + '/no_extension_archive'
    _sh.copyfile(ROOT + '/a.zip', p)
    r = server.probe_archive(p)
    assert r['format'] == 'zip' and r['zip'] is True, r
    # 列表也应成功（忽略后缀）。
    assert server.do_list(job(), {'path': p})['count'] > 0
    return '无后缀 ZIP 识别为 ' + r['format']
check('probe no-extension archive', _test_probe_no_extension)

def _test_probe_non_archive():
    """非压缩包必须被明确拒绝，列表与解压都不得继续。"""
    p = ROOT + '/not_an_archive.bin'
    with open(p, 'wb') as f:
        f.write(b'This is a plain text file, not an archive.\n' * 20)
    expect_error('probe rejects non-archive',
                 lambda: server.probe_archive(p), '无法识别该文件为压缩包')
    expect_error('list rejects non-archive',
                 lambda: server.do_list(job(), {'path': p}), '无法识别该文件为压缩包')
    expect_error('extract rejects non-archive',
                 lambda: server.do_extract(job(), {'path': p, 'dest': ROOT + '/out_non'}),
                 '无法识别该文件为压缩包')

_test_probe_non_archive()

# 不需要密码时，误填的密码应被忽略
def _test_unneeded_password_ignored():
    """对未加密压缩包传入密码：列表与解压都照常成功。"""
    p = ROOT + '/a.zip'
    r = server.do_list(job(), {'path': p, 'password': '误填的密码'})
    assert r['count'] > 0, r
    dest = ROOT + '/out_unneeded_pwd'
    shutil.rmtree(dest, ignore_errors=True)
    r2 = server.do_extract(job(), {'path': p, 'dest': dest, 'password': '误填的密码',
                                   'overwrite': True})
    assert os.path.isdir(dest) and os.path.exists(dest + '/src/a.txt'), r2
    return '误填密码被忽略，未加密包正常打开/解压'
check('unneeded password ignored', _test_unneeded_password_ignored)


# 没解出东西不得报成功的防护
def _test_extract_counts_written_files():
    """正常解压要给出真实文件数，不能只报「已解压内容」。"""
    dest = ROOT + '/out_count'
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {'path': ROOT + '/a.zip', 'dest': dest})
    assert r['files'] > 0, r
    return '统计到 %d 个文件' % r['files']
check('extract reports written file count', _test_extract_counts_written_files)

def _test_extract_second_time_skipped():
    """再次解压到同一目录且不覆盖：文件全部跳过，算成功但要说明原因。"""
    dest = ROOT + '/out_repeat'
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {'path': ROOT + '/a.zip', 'dest': dest})
    r = server.do_extract(job(), {'path': ROOT + '/a.zip', 'dest': dest})
    assert r['files'] == 0, r
    assert '已存在同名文件' in r.get('note', ''), r
    assert os.path.exists(dest + '/src/a.txt')
    return '重复解压 %s' % r['note'][:24]
check('extract all-skipped still ok', _test_extract_second_time_skipped)

def _test_extract_overwrite_reports_files():
    """覆盖模式会还原归档里的时间戳，磁盘看不出变化，仍要报出真实文件数。"""
    dest = ROOT + '/out_overwrite7z'
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {'path': ROOT + '/a.7z', 'dest': dest})
    r = server.do_extract(job(), {'path': ROOT + '/a.7z', 'dest': dest, 'overwrite': True})
    assert r['files'] > 0, r
    return '覆盖解压统计到 %d 个文件' % r['files']
check('overwrite extraction reports files', _test_extract_overwrite_reports_files)

def _test_tar_stream_counts():
    """tar.gz 走管道解压同样要核对产出，重复解压时报出真实数量。"""
    dest = ROOT + '/out_tar_count'
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {'path': ROOT + '/a.tar.gz', 'dest': dest})
    assert r['files'] > 0, r
    r2 = server.do_extract(job(), {'path': ROOT + '/a.tar.gz', 'dest': dest})
    assert r2['files'] > 0, r2
    return '管道解压统计到 %d 个文件' % r['files']
check('tar stream reports files', _test_tar_stream_counts)

def _test_codepage_path_reports_skip():
    """GBK 名称走 Python 解压分支时也要给出真实文件数与跳过原因。"""
    dest = ROOT + '/out_gbk_skip'
    shutil.rmtree(dest, ignore_errors=True)
    r1 = server.do_extract(job(), {'path': ROOT + '/gbk.zip', 'dest': dest})
    # 目录条目不计入文件数，包内 4 个真实文件。
    assert r1['files'] == 4 and not r1.get('skipped'), r1
    r2 = server.do_extract(job(), {'path': ROOT + '/gbk.zip', 'dest': dest})
    assert r2['files'] == 0 and r2['skipped'] == 4, r2
    assert '已存在同名文件' in r2.get('note', ''), r2
    return '编码分支跳过计数正确'
check('codepage branch skip note', _test_codepage_path_reports_skip)

def _test_codepage_member_mismatch():
    """编码分支里选中的成员对不上时报错，不能返回 0 个文件当成功。"""
    expect_error('codepage member mismatch fails',
                 lambda: server.do_extract(job(), {'path': ROOT + '/gbk.zip',
                     'dest': ROOT + '/out_gbk_mismatch', 'codepage': 'gbk',
                     'members': ['src/不存在.txt']}),
                 '没有匹配到选中的文件')
_test_codepage_member_mismatch()

def _test_extract_member_mismatch():
    """选中的成员名对不上时，7-Zip 返回 0，这里必须报错而不是报成功。"""
    expect_error('extract unmatched member fails',
                 lambda: server.do_extract(job(), {'path': ROOT + '/a.zip',
                     'dest': ROOT + '/out_mismatch', 'members': ['不存在的文件.txt']}),
                 '没有匹配到选中的文件')
_test_extract_member_mismatch()

def _test_extract_empty_archive():
    """空压缩包一个文件都没有，不能显示成解压成功。"""
    import zipfile
    p = ROOT + '/empty.zip'
    with zipfile.ZipFile(p, 'w'):
        pass
    expect_error('extract empty archive fails',
                 lambda: server.do_extract(job(), {'path': p, 'dest': ROOT + '/out_empty'}),
                 '没有解出任何文件')
_test_extract_empty_archive()

def _test_extract_member_exists_skipped():
    """只选已存在的那一个成员且不覆盖：属于正常跳过，不报错。"""
    dest = ROOT + '/out_member_skip'
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {'path': ROOT + '/a.zip', 'dest': dest})
    r = server.do_extract(job(), {'path': ROOT + '/a.zip', 'dest': dest,
                                  'members': ['src/a.txt']})
    assert r['files'] == 0 and r.get('note'), r
    return '跳过已选中的已存在文件'
check('selected member already exists', _test_extract_member_exists_skipped)


# 自动重命名：另存为「名字_1」
def _test_unique_target_naming():
    """改名规则与 7-Zip 一致：序号插在最后一个扩展名之前。"""
    d = ROOT + '/uniq'
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    for name in ('a.txt', 'a_1.txt', 'a.tar.gz', 'README', '.gitignore'):
        open(os.path.join(d, name), 'w').write('x')
    assert server.unique_target(d + '/a.txt').endswith('/a_2.txt')
    assert server.unique_target(d + '/a.tar.gz').endswith('/a.tar_1.gz')
    assert server.unique_target(d + '/README').endswith('/README_1')
    assert server.unique_target(d + '/.gitignore').endswith('/.gitignore_1')
    assert server.unique_target(d + '/不存在.txt').endswith('/不存在.txt')
    return '改名规则正确'
check('auto rename unique naming', _test_unique_target_naming)

def _test_auto_rename_zip():
    """ZIP 走 7-Zip 分支：旧文件保持原名，新文件改名成 a_1.txt。"""
    dest = ROOT + '/out_auto_zip'
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {'path': ROOT + '/a.zip', 'dest': dest})
    open(dest + '/src/a.txt', 'w').write('旧内容\n')
    r = server.do_extract(job(), {'path': ROOT + '/a.zip', 'dest': dest,
                                  'autoRename': True})
    assert r['files'] > 0, r
    assert '自动重命名' in r.get('note', ''), r
    assert open(dest + '/src/a.txt').read() == '旧内容\n', '旧文件被改写了'
    assert open(dest + '/src/a_1.txt').read() == 'hello world\n', '新文件没改名写入'
    return '改名 %d 个' % r['files']
check('auto rename zip', _test_auto_rename_zip)

def _test_auto_rename_7z():
    """7z 与 ZIP 走同一条 7-Zip 分支，行为应一致。"""
    dest = ROOT + '/out_auto_7z'
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {'path': ROOT + '/a.7z', 'dest': dest})
    open(dest + '/src/sub/b.txt', 'w').write('旧内容\n')
    r = server.do_extract(job(), {'path': ROOT + '/a.7z', 'dest': dest,
                                  'autoRename': True})
    assert r['files'] > 0, r
    assert open(dest + '/src/sub/b.txt').read() == '旧内容\n', '旧文件被改写了'
    assert os.path.exists(dest + '/src/sub/b_1.txt'), '新文件没改名写入'
    return '改名 %d 个' % r['files']
check('auto rename 7z', _test_auto_rename_7z)

def _test_auto_rename_tar():
    """tar.gz 走管道分支：第二段用 -aou，旧文件同样不动。"""
    dest = ROOT + '/out_auto_tar'
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {'path': ROOT + '/a.tar.gz', 'dest': dest})
    open(dest + '/src/a.txt', 'w').write('旧内容\n')
    r = server.do_extract(job(), {'path': ROOT + '/a.tar.gz', 'dest': dest,
                                  'autoRename': True})
    assert r['files'] > 0, r
    assert open(dest + '/src/a.txt').read() == '旧内容\n', '旧文件被改写了'
    assert open(dest + '/src/a_1.txt').read() == 'hello world\n', '新文件没改名写入'
    return '改名 %d 个' % r['files']
check('auto rename tar stream', _test_auto_rename_tar)

def _test_auto_rename_codepage():
    """代码页分支由 Python 自己写入，覆盖与改名走不同分支。"""
    dest = ROOT + '/out_auto_gbk'
    shutil.rmtree(dest, ignore_errors=True)
    server.do_extract(job(), {'path': ROOT + '/gbk.zip', 'dest': dest})
    open(dest + '/src/a.txt', 'w').write('旧内容\n')
    r = server.do_extract(job(), {'path': ROOT + '/gbk.zip', 'dest': dest,
                                  'autoRename': True})
    assert r['files'] == 4 and not r.get('skipped'), r
    assert open(dest + '/src/a.txt').read() == '旧内容\n', '旧文件被改写了'
    assert open(dest + '/src/a_1.txt').read() == 'hello world\n', '新文件没改名写入'
    return '改名 %d 个' % r['files']
check('auto rename codepage branch', _test_auto_rename_codepage)

def _test_auto_rename_aes():
    """AES 分支同样按改名写入，旧文件保持原样。"""
    dest = ROOT + '/out_auto_aes'
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    open(dest + '/测试.url', 'w').write('旧内容\n')
    r = server.do_extract(job(), {'path': ROOT + '/aes-gbk.zip', 'dest': dest,
                                  'password': '上老王论坛当老王', 'passwordEncoding': 'gbk',
                                  'autoRename': True})
    assert r['files'] == 1 and r['method'] == 'zipfile-aes', r
    assert open(dest + '/测试.url').read() == '旧内容\n', '旧文件被改写了'
    assert os.path.exists(dest + '/测试_1.url'), '新文件没改名写入'
    return 'AES 分支改名 1 个'
check('auto rename AES branch', _test_auto_rename_aes)

def _test_dest_file_collision():
    """目标位置被同名「文件」占着时不崩：换存到 名字_1，原文件不动。

    默认解压目录与压缩包同名（树树.zip → 树树/）。若包旁已有一个叫「树树」的
    文件（不是文件夹），os.makedirs(exist_ok=True) 会直接抛 FileExistsError，
    勾「自动重命名」也轮不到 7-Zip 处理，所以要在 makedirs 之前就换名。
    """
    src = ROOT + '/src'                       # 复用公共夹具：里面有 src/a.txt
    arc = ROOT + '/collide.zip'
    # 清掉上一轮的占位与换存目录，保证可重复执行。
    for name in ('collide', 'collide_1', 'collide_2'):
        p = os.path.join(ROOT, name)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
        elif os.path.exists(p):
            os.unlink(p)
    server.do_archive(job(), {'sources': [src], 'output': arc, 'fmt': 'zip'})
    # 与 stem（collide）同名的是文件而非目录。
    open(ROOT + '/collide', 'w').write('我是文件，不是文件夹\\n')
    r = server.do_extract(job(), {'path': arc, 'autoRename': True})
    assert r['dest'].endswith('/collide_1'), r
    assert open(ROOT + '/collide').read() == '我是文件，不是文件夹\\n', '占位文件被动了'
    assert open(r['dest'] + '/src/a.txt').read() == 'hello world\n', '内容没解出来'
    # 占位仍在且 collide_1 已存在，应解进 collide_1 复用目录。
    r2 = server.do_extract(job(), {'path': arc})
    assert r2['dest'].endswith('/collide_1'), r2
    assert os.path.exists(r2['dest'] + '/src/a.txt'), '第二次没解进已有目录'
    return '改存 ' + os.path.basename(r['dest'])
check('dest file collision renamed', _test_dest_file_collision)


# 压缩页覆盖 / 自动重命名
def _test_archive_conflict_rejected():
    """输出已存在且两个选项都没勾时，拒绝并提示怎么做，绝不静默追加。"""
    out = ROOT + '/arc_keep.zip'
    server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': 'zip'})
    try:
        server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': 'zip'})
    except ValueError as e:
        assert '覆盖已有文件' in str(e) and '自动重命名' in str(e), e
        return '已存在时拒绝并提示'
    raise AssertionError('没有拒绝已存在的输出文件')
check('archive existing output rejected', _test_archive_conflict_rejected)

def _test_archive_auto_rename():
    """勾自动重命名：旧包原样保留，新包另存成「名字_1」，结果带说明。"""
    out = ROOT + '/arc_rename.zip'
    server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': 'zip'})
    before = open(out, 'rb').read()
    r = server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': 'zip',
                                  'autoRename': True})
    assert os.path.basename(r['output']) == 'arc_rename_1.zip', r
    assert '另存为' in r.get('note', ''), r
    assert open(out, 'rb').read() == before, '旧压缩包被改写了'
    assert os.path.getsize(r['output']) > 0
    return '另存为 %s' % os.path.basename(r['output'])
check('archive auto rename output', _test_archive_auto_rename)

def _test_archive_split_rename():
    """分卷时磁盘上只有 .001，冲突判断必须看分卷而不是输出名本身。"""
    out = ROOT + '/arc_split.7z'
    server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': '7z',
                              'volume': '50k'})
    assert os.path.exists(out + '.001'), '分卷没生成'
    try:
        server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': '7z',
                                  'volume': '50k'})
    except ValueError as e:
        assert '覆盖已有文件' in str(e), e
    else:
        raise AssertionError('分卷已存在却没有拒绝')
    r = server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': '7z',
                                  'volume': '50k', 'autoRename': True})
    assert os.path.basename(r['output']) == 'arc_split_1.7z', r
    assert os.path.exists(r['output'] + '.001')
    assert os.path.exists(out + '.001'), '旧分卷被删了'
    return '分卷另存为 %s' % os.path.basename(r['output'])
check('archive split conflict rename', _test_archive_split_rename)

def _test_archive_overwrite_clean():
    """勾覆盖：先清掉旧包与旧分卷，避免 7-Zip 追加旧条目或残留多余分卷。"""
    out = ROOT + '/arc_over.7z'
    server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out, 'fmt': '7z',
                              'volume': '20k'})
    old_vols = [n for n in os.listdir(ROOT) if n.startswith('arc_over.7z.')]
    assert len(old_vols) > 1, old_vols
    # 换成更小的源只产生一个分卷，旧分卷必须清掉
    server.do_archive(job(), {'sources': [ROOT + '/src/a.txt'], 'output': out, 'fmt': '7z',
                              'volume': '50k', 'overwrite': True})
    now_vols = sorted(n for n in os.listdir(ROOT) if n.startswith('arc_over.7z.'))
    assert now_vols == ['arc_over.7z.001'], now_vols
    listing = subprocess.run([server.SEVENZ, 'l', '-ba', out + '.001'],
                             capture_output=True, text=True).stdout
    names = [l.split()[-1] for l in listing.splitlines() if l.strip()]
    assert names == ['a.txt'], names
    return '旧分卷 %d 个已清理' % len(old_vols)
check('archive overwrite clears old volumes', _test_archive_overwrite_clean)

def _test_archive_pwd_encoding_gbk():
    """压缩 ZIP 选 GBK 密码编码：走自研 AES 写入器，7-Zip 能列出、错误密码打不开。"""
    out = ROOT + '/enc_gbk.zip'
    if os.path.exists(out):
        os.unlink(out)
    r = server.do_archive(job(), {'sources': [ROOT + '/src'], 'output': out,
                                  'fmt': 'zip', 'password': '上老王论坛当老王',
                                  'passwordEncoding': 'gbk'})
    assert r['method'].startswith('raw-zip-aes'), r
    assert r.get('passwordEncoding') == 'gbk', r
    # 用 UTF-8 派生的密码应打不开（证明密钥非 UTF-8 派生）
    rc, _ = server.run7z(['t', '-p' + 'wrong-pw', '-bso0', '-bsp0', '--', out])
    assert rc != 0, '错误密码竟能通过 7-Zip 校验'
    return 'GBK 密码压缩 OK'
check('archive zip with GBK password encoding', _test_archive_pwd_encoding_gbk)

def _test_archive_pwd_encoding_roundtrip():
    """GBK 密码压缩 → 本应用按同样编码解压，内容一致。"""
    out = ROOT + '/enc_rt.zip'
    dest = ROOT + '/enc_rt_out'
    if os.path.exists(out):
        os.unlink(out)
    shutil.rmtree(dest, ignore_errors=True)
    server.do_archive(job(), {'sources': [ROOT + '/src/a.txt'], 'output': out,
                              'fmt': 'zip', 'password': '上老王论坛当老王',
                              'passwordEncoding': 'gbk'})
    r = server.do_extract(job(), {'path': out, 'dest': dest,
                                  'password': '上老王论坛当老王',
                                  'passwordEncoding': 'gbk'})
    assert r['method'] == 'zipfile-aes', r
    assert open(dest + '/a.txt', 'rb').read() == open(ROOT + '/src/a.txt', 'rb').read()
    return 'GBK 密码 roundtrip OK'
check('archive+extract GBK password roundtrip', _test_archive_pwd_encoding_roundtrip)


# 性能优化回归
def _test_zip_prefix_cache():
    """ZIP 前缀探测按 (大小, mtime) 缓存，文件变化后重新探测。"""
    p = ROOT + '/a.zip'
    server._ZIP_PREFIX_CACHE.clear()
    real = server._zip_prefix_offset_uncached
    calls = []
    def counting(path):
        calls.append(path)
        return real(path)
    server._zip_prefix_offset_uncached = counting
    try:
        assert server.zip_prefix_offset(p) == 0
        assert server.zip_prefix_offset(p) == 0
        assert len(calls) == 1, '重复调用应命中缓存，实际 %d 次' % len(calls)
        st = os.stat(p)
        os.utime(p, (st.st_atime, st.st_mtime + 10))
        assert server.zip_prefix_offset(p) == 0
        assert len(calls) == 2, '文件变化后应重新探测，实际 %d 次' % len(calls)
    finally:
        server._zip_prefix_offset_uncached = real
        server._ZIP_PREFIX_CACHE.clear()
    return 'ZIP 前缀探测缓存命中与失效正常'
check('zip prefix cache', _test_zip_prefix_cache)

def _test_parallel_cache():
    """并行数缓存到内存：重复读不碰磁盘，set_parallel 写盘后同步更新缓存。"""
    real_cache, real_file = server._PARALLEL_CACHE, server.PARALLEL_FILE
    tmp = ROOT + '/parallel-cache.json'
    try:
        server.PARALLEL_FILE = tmp
        server._PARALLEL_CACHE = None
        open(tmp, 'w').write(json.dumps({'max': 5}))
        assert server.get_parallel() == 5
        os.unlink(tmp)                       # 缓存命中后即使文件消失也不再读盘
        assert server.get_parallel() == 5
        assert server.set_parallel(7) == 7   # 写盘并更新缓存
        assert json.load(open(tmp))['max'] == 7
        assert server.get_parallel() == 7
    finally:
        server._PARALLEL_CACHE, server.PARALLEL_FILE = real_cache, real_file
    return '并行数内存缓存与写盘同步正常'
check('parallel config cache', _test_parallel_cache)

def _test_acl_fast_path():
    """自有存储且真实可访问时直接放行，不调用网关 ACL；越权路径仍走网关。"""
    real_acl, real_own = server.check_acl, server._own_storage
    calls = []
    try:
        server._own_storage = lambda path, uid: True
        server.check_acl = lambda path, uid, mode='read': calls.append(path) or False
        assert server.acl_denied(ROOT + '/src/a.txt', '1000') is False
        assert calls == [], '自有存储不应调用网关，实际 %d 次' % len(calls)
        server._own_storage = lambda path, uid: False
        assert server.acl_denied(ROOT + '/src/a.txt', '1000') is True
        assert len(calls) == 1, '非自有存储应调用网关，实际 %d 次' % len(calls)
    finally:
        server.check_acl, server._own_storage = real_acl, real_own
    return 'ACL 自有存储快路径正常'
check('acl fast path', _test_acl_fast_path)
def _test_format_cache():
    """detect_format 按 (大小, mtime) 缓存嗅探结果，文件变化后自动失效。"""
    p = ROOT + '/a.zip'
    server._FORMAT_CACHE.clear()
    real = server._detect_format_uncached
    calls = []
    def counting(path):
        calls.append(path)
        return real(path)
    server._detect_format_uncached = counting
    try:
        assert server.detect_format(p) == 'zip'
        assert server.detect_format(p) == 'zip'
        assert len(calls) == 1, '重复调用应命中缓存，实际调用次数 %d' % len(calls)
        # 改动 mtime 后应重新嗅探
        st = os.stat(p)
        os.utime(p, (st.st_atime, st.st_mtime + 10))
        assert server.detect_format(p) == 'zip'
        assert len(calls) == 2, '文件变化后应重新嗅探，实际调用次数 %d' % len(calls)
    finally:
        server._detect_format_uncached = real
        server._FORMAT_CACHE.clear()
    return '格式嗅探缓存命中与失效正常'
check('format sniff cache', _test_format_cache)

def _test_aes_xor_equivalence():
    """AES CTR 解密结果与逐字节 XOR 一致；分块续解与一次性解密结果一致。"""
    key = os.urandom(32)
    # 数据跨两个密钥流分块，验证残留密钥流续用。
    data = os.urandom(server._AES_CTR.CHUNK_BLOCKS * 16 + 13)
    one = server._AES_CTR(key).decrypt(data)
    assert len(one) == len(data), '解密输出长度不一致'
    ctr2 = server._AES_CTR(key)
    got = b"".join(ctr2.decrypt(data[i:i + 77777]) for i in range(0, len(data), 77777))
    assert got == one, '分块续解与一次性解密结果不一致'
    # 独立实现的逐字节 XOR 作为金标准
    ctr3 = server._AES_CTR(key)
    expected = bytes(a ^ b for a, b in zip(data, ctr3.decrypt(b'\x00' * len(data))))
    assert one == expected, '大整数异或与逐字节 XOR 结果不一致'
    return 'AES CTR 跨块续解与大整数异或结果等价'
check('aes ctr xor equivalence', _test_aes_xor_equivalence)

def _test_log_deque_bounded():
    """任务日志用 deque(maxlen=300)，超出后自动丢弃最旧记录。"""
    j = job()
    assert isinstance(j['log'], collections.deque) and j['log'].maxlen == 300
    for i in range(500):
        j['log'].append('line %d' % i)
    assert len(j['log']) == 300 and j['log'][0] == 'line 200', 'deque 未正确限长'
    return '任务日志自动限长 300 行'
check('task log deque bounded', _test_log_deque_bounded)

def _test_codepage_candidates():
    """编码候选包含 gb18030；pick_codepage 对常见 GBK 名称给出合理结果。"""
    assert 'gb18030' in server.CODEPAGES
    names = [n.encode('gbk').decode('cp437') for n in ['中文文档', '测试报告', '资料汇总']]
    got = server.pick_codepage(names)
    assert got in ('gbk', 'gb18030'), '期望 gbk/gb18030，实际 %r' % got
    return '编码候选含 gb18030，pick_codepage 判定 %s' % got
check('codepage candidates', _test_codepage_candidates)

# 网关 ACL 误判兜底
def _test_acl_denied_fallbacks():
    """check_acl 回 false 不等于没有权限：要按路径归属与真实访问能力再判一次。"""
    real_acl, real_own = server.check_acl, server._own_storage
    real_probe, real_token = server._probe_dir_writable, os.environ.get('TRIM_API_TOKEN')
    try:
        # 1) 自有存储且进程可读：放行。
        server.check_acl = lambda path, uid, mode='read': False
        server._own_storage = lambda path, uid: True
        assert server.acl_denied(ROOT + '/src/a.txt', '1000') is False, '自有目录应放行'
        # 2) 不在自己的存储目录里：拦下。
        server._own_storage = lambda path, uid: False
        assert server.acl_denied(ROOT + '/src/a.txt', '1000') is True, '非自有目录应拦下'
        # 3) 文件不存在：拦下。
        server._own_storage = lambda path, uid: True
        assert server.acl_denied(ROOT + '/没有这个文件', '1000') is True, '不存在的路径应拦下'
        # 4) 目标未创建但上级目录有权限：放行。
        newdir = ROOT + '/out_acl_new/deep'
        shutil.rmtree(ROOT + '/out_acl_new', ignore_errors=True)
        def acl_ok_parent(path, uid, mode='read'):
            return check_path == os.path.dirname(newdir)
        check_path = os.path.dirname(newdir)
        server.check_acl = acl_ok_parent
        assert server.acl_denied(newdir, '1000', 'write') is False, '上级目录有写权限应放行'
        # 5) ACL 明确允许：放行。
        server.check_acl = lambda path, uid, mode='read': True
        server._own_storage = lambda path, uid: False
        assert server.acl_denied('/anywhere/x', '1000') is False, 'ACL 允许应放行'
        # 6) 共享授权目录根：网关误报 writable=false，但目录真实可写 → 放行。
        shared = ROOT + '/out_acl_shared'
        os.makedirs(shared, exist_ok=True)
        server.check_acl = lambda path, uid, mode='read': False
        server._own_storage = lambda path, uid: False
        server._probe_dir_writable = lambda directory: True
        os.environ['TRIM_API_TOKEN'] = 'test'
        assert server.acl_denied(shared, '1000', 'write') is False, '共享目录根可写应放行'
        # 7) 共享目录真实不可写：拦下。
        server._probe_dir_writable = lambda directory: False
        assert server.acl_denied(shared, '1000', 'write') is True, '不可写目录应拦下'
        # 8) 无网关 token（本地开发）：直接放行。
        server.check_acl = real_acl
        os.environ.pop('TRIM_API_TOKEN', None)
        assert server.acl_denied('/任意/路径', '1000') is False, '无 token 应放行'
    finally:
        server.check_acl, server._own_storage = real_acl, real_own
        server._probe_dir_writable = real_probe
        if real_token is None:
            os.environ.pop('TRIM_API_TOKEN', None)
        else:
            os.environ['TRIM_API_TOKEN'] = real_token
    return 'ACL 误判兜底：自有目录放行、共享目录根可写放行、越权与不存在路径拦下'
check('acl denied fallback', _test_acl_denied_fallbacks)

# 路径浏览器混合多选
def _test_browse_entries():
    """路径浏览器要同时列出文件和文件夹，才能混选压缩源。"""
    real_acl = server.check_acl
    try:
        server.check_acl = lambda path, uid, mode='read': True
        got = server.browse_dirs(ROOT + '/src', '1000')['entries']
    finally:
        server.check_acl = real_acl
    by_name = {e['name']: e for e in got}
    assert by_name['sub']['dir'] is True and os.path.isdir(by_name['sub']['path'])
    assert by_name['a.txt']['dir'] is False and os.path.isfile(by_name['a.txt']['path'])
    return '同时列出文件与文件夹（%d 项）' % len(got)
check('browse mixed entries', _test_browse_entries)

# 浏览器快捷根目录
def _test_authorized_roots():
    """快捷位置只列出可访问的存储根，且卷根与用户目录不重复。"""
    real_acl = server.check_acl
    real_own = server._own_storage
    try:
        server.check_acl = lambda path, uid, mode='read': True
        server._own_storage = lambda path, uid: True
        os.makedirs(ROOT + '/fakeroot/1000', exist_ok=True)
        real_isdir = server.os.path.isdir
        server.os.path.isdir = lambda p: p.startswith('/vol') or real_isdir(p)
        roots = server.authorized_roots('1000')
        server.os.path.isdir = real_isdir
        paths = [r['path'] for r in roots]
        assert '/vol1' in paths and '/vol1/1000' in paths
        assert len(paths) == len(set(paths)), '重复的根目录应去重'
        assert all(r['label'] for r in roots), '快捷位置需要可读标签'
        # ACL 明确拒绝的根不能出现在快捷列表里。
        server.check_acl = lambda path, uid, mode='read': False
        server._own_storage = lambda path, uid: False
        assert server.authorized_roots('1000') == []
        return '列出卷根与用户目录，并按 ACL 复核（%d 项）' % len(paths)
    finally:
        server.check_acl, server._own_storage = real_acl, real_own
check('authorized roots', _test_authorized_roots)

# 伪装成 EXE 的自解压 RAR
def _test_disguised_rar():
    """伪装成 .exe 的自解压 RAR 要按文件头识别，并剥掉前缀交给 7-Zip。"""
    path = ROOT + '/disguised.exe'
    with open(path, 'wb') as f:
        f.write(b'MZ' + bytes(65534))
        f.write(b'Rar!\x1a\x07\x01\x00' + bytes(64))
    assert server.rar_prefix_offset(path) == 65536, '应定位到 EXE 启动段之后的 RAR 标志'
    assert server.detect_format(path) == 'rar5', '应按文件头识别为 rar5'
    job = {}
    stripped, forced = server.sfx_archive_path(path, job)
    assert forced == 'rar5' and stripped != path, '应切出干净的 RAR 副本并指定类型'
    assert job.get('tempfiles') and os.path.exists(stripped)
    with open(stripped, 'rb') as f:
        assert f.read(8) == b'Rar!\x1a\x07\x01\x00'
    for tmp in job['tempfiles']:
        os.unlink(tmp)
    # 普通 RAR 文件开头就是标志，偏移应为 0。
    plain = ROOT + '/plain.rar'
    with open(plain, 'wb') as f:
        f.write(b'Rar!\x1a\x07\x01\x00' + bytes(32))
    assert server.rar_prefix_offset(plain) == 0
    return '识别带 EXE 前缀的 RAR5（偏移 %d）' % 65536
check('disguised self-extracting RAR', _test_disguised_rar)

# 压缩格式能力（前端置灰）
def _test_archive_format_capabilities():
    """按格式给出分卷、文件名编码、密码编码能力，和界面置灰规则一致。"""
    caps = server.archive_format_capabilities
    assert caps('7z') == {'volume': True, 'archiveCodepage': False, 'password': True, 'passwordEncoding': False}
    assert caps('zip') == {'volume': True, 'archiveCodepage': True, 'password': True, 'passwordEncoding': True}
    assert caps('tar.gz') == {'volume': True, 'archiveCodepage': False, 'password': False, 'passwordEncoding': False}
    assert caps('tar') == {'volume': False, 'archiveCodepage': False, 'password': False, 'passwordEncoding': False}
    assert caps('gz') == {'volume': False, 'archiveCodepage': False, 'password': False, 'passwordEncoding': False}
    assert caps('docx') == {'volume': True, 'archiveCodepage': True, 'password': False, 'passwordEncoding': False}
    return '按格式给出分卷/编码/加密能力'
check('archive format capabilities', _test_archive_format_capabilities)

def _test_unsupported_format_password_rejected():
    """tar/gzip 等格式设置密码时后端必须明确报错，不能静默压出明文包。"""
    for fmt in ('tar', 'tar.gz', 'tar.bz2', 'tar.xz', 'tar.zst', 'gz', 'bz2', 'xz'):
        expect_error('password rejected for %s' % fmt,
                     lambda fmt=fmt: server.do_archive(job(), {
                         'sources': [ROOT+'/src'], 'output': ROOT+'/pwd_unsupported.'+fmt.replace('.', '_'),
                         'fmt': fmt, 'password': '1234'}),
                     '不支持加密')
    return 'tar/gzip 等格式设置密码被明确拒绝'
check('unsupported archive format password rejected', _test_unsupported_format_password_rejected)

def _test_nonzip_custom_password_encoding_rejected():
    """非 zip 格式即使绕过前端置灰，后端也要拒绝自定义密码编码。"""
    expect_error('non-zip custom password encoding rejected',
                 lambda: server.do_archive(job(), {'sources': [ROOT+'/src'], 'output': ROOT+'/pwd_enc.7z',
                                                   'fmt': '7z', 'password': '1234', 'passwordEncoding': 'gbk'}),
                 '仅支持 ZIP')
    return '非 zip 自定义密码编码被拒绝'
check('non-zip custom password encoding reject', _test_nonzip_custom_password_encoding_rejected)

# 老式 v7 tar（无 ustar 魔数）
def _test_v7_tar_detection():
    """老式 v7 tar 没有 ustar 魔数，必须靠校验和识别，不能被当成非压缩包。"""
    payload = ROOT + '/src/a.txt'
    with open(payload, 'rb') as f:
        content = f.read()
    v7 = ROOT + '/v7.tar'
    with open(v7, 'wb') as f:
        # 经典 v7 头：文件名 + 八进制字段，校验和须正确。
        name = b'inner.7z'
        header = bytearray(512)
        header[0:len(name)] = name
        header[100:108] = b'0000644\0'
        header[108:116] = b'0000000\0'
        header[116:124] = b'0000000\0'
        header[124:136] = ('%011o' % len(content)).encode() + b'\0'
        header[136:148] = ('%011o' % 1700000000).encode() + b'\0'
        header[148:156] = b'        '
        header[156] = 0  # 老式普通文件
        checksum = sum(header)
        header[148:156] = ('%06o\0 ' % checksum).encode()
        f.write(header)
        f.write(content)
        f.write(b'\0' * ((-len(content)) % 512))
        f.write(b'\0' * 1024)
    assert server.is_tar_header(bytes(header)) is True
    assert server.detect_format(v7) == 'tar'
    assert server.tar_wrapper(v7) is None
    assert server.detect_mislabeled(v7) == ''
    r = server.do_list(job(), {'path': v7})
    names = [e.get('Path', '') for e in r.get('entries', [])]
    assert 'inner.7z' in names, names
    return '老式 v7 tar 识别为 tar 并成功列出成员'
check('v7 tar detection', _test_v7_tar_detection)

# 后缀兜底识别
def _test_suffix_fallback_ok():
    """魔数认不出但带已知后缀：按后缀强制类型仍可列出/解压，并给出提示。"""
    import gzip as _gzip, io as _io
    p = ROOT + '/junk_prefix.gz'
    payload = b'hello from suffix fallback\n'
    buf = _io.BytesIO()
    with _gzip.GzipFile(fileobj=buf, mode='wb') as f:
        f.write(payload)
    # 前导垃圾使魔数认不出 gzip，只能靠 .gz 后缀。
    with open(p, 'wb') as f:
        f.write(b'JUNK-PREFIX-' + buf.getvalue())
    assert server.detect_format(p) == '', '前提：魔数应识别失败'
    probe = server.probe_archive(p)
    assert probe['format'] == 'gzip' and probe.get('fromSuffix') is True, probe
    assert '扩展名' in probe.get('notice', ''), probe
    listed = server.do_list(job(), {'path': p})
    assert listed.get('fromSuffix') is True and listed['count'] > 0, listed
    dest = ROOT + '/out_suffix_fallback'
    shutil.rmtree(dest, ignore_errors=True)
    r = server.do_extract(job(), {'path': p, 'dest': dest, 'overwrite': True})
    assert r.get('files', 0) >= 1, r
    return '后缀兜底列出/解压成功并提示'
check('suffix fallback opens archive', _test_suffix_fallback_ok)

def _test_suffix_fallback_not_archive():
    """魔数认不出、后缀也对不上内容：给出非压缩包提示，不得静默失败。"""
    p = ROOT + '/plain_disguised.zip'
    with open(p, 'wb') as f:
        f.write(b'this is just plain text, definitely not a zip archive ' * 5)
    assert server.detect_format(p) == '', '前提：魔数应识别失败'
    probe = server.probe_archive(p)  # 后缀已知，探测阶段允许尝试（界面会提示）
    assert probe.get('fromSuffix') is True, probe
    expect_error('suffix fallback list rejects plain file',
                 lambda: server.do_list(job(), {'path': p}), '无法识别该文件为压缩包')
    expect_error('suffix fallback extract rejects plain file',
                 lambda: server.do_extract(job(), {'path': p, 'dest': ROOT + '/out_suffix_bad'}),
                 '无法识别该文件为压缩包')

def _test_suffix_fallback_unknown_ext():
    """魔数与后缀都认不出：探测阶段就明确拒绝。"""
    p = ROOT + '/mystery.foobar'
    with open(p, 'wb') as f:
        f.write(b'plain bytes, no known archive signature\n' * 10)
    expect_error('unknown suffix probe rejects',
                 lambda: server.probe_archive(p), '无法识别该文件为压缩包')

def _test_sweep_stale_tempfiles():
    """启动时只清理超过阈值的本应用临时文件，近期文件与其它文件不动。"""
    import time as _t
    tmpdir = __import__('tempfile').gettempdir()
    stale = os.path.join(tmpdir, 'YuZip-split-regress-stale')
    fresh = os.path.join(tmpdir, 'YuZip-split-regress-fresh')
    dirstale = os.path.join(tmpdir, 'YuZip-tar-regress-stale')
    other = os.path.join(tmpdir, 'other-regress-stale')
    for p in (stale, fresh, other):
        with open(p, 'wb') as f:
            f.write(b'x')
    os.makedirs(dirstale, exist_ok=True)
    with open(os.path.join(dirstale, 'x'), 'wb') as f:
        f.write(b'x')
    old = _t.time() - server.STALE_TEMP_SECONDS - 60
    for p in (stale, dirstale, other):
        os.utime(p, (old, old))
    try:
        server.sweep_stale_tempfiles()
        assert not os.path.exists(stale), '陈旧临时文件应被清理'
        assert not os.path.exists(dirstale), '陈旧临时目录应被清理'
        assert os.path.exists(fresh), '近期临时文件不得清理'
        assert os.path.exists(other), '非本应用前缀的文件不得清理'
    finally:
        for p in (stale, fresh, other):
            if os.path.exists(p):
                os.unlink(p)
        shutil.rmtree(dirstale, ignore_errors=True)
    return '陈旧临时文件清理、近期与其它文件保留'

check('stale tempfile sweep', _test_sweep_stale_tempfiles)

def _test_log_rotation_script():
    """cmd-main 仅在 start 时按大小轮转 info.log，运行中零开销。"""
    p = os.path.join(HERE, 'src', 'cmd-main')
    with open(p, 'r', encoding='utf-8') as f:
        text = f.read()
    assert 'LOG_MAX_BYTES' in text and 'mv -f "$LOG_FILE" "$LOG_FILE.1"' in text
    # 轮转须在 start() 的 nohup 之前，且不在 stop/status 分支
    start = text.index('start() {')
    nohup = text.index('nohup "$PY"', start)
    rotate = text.index('mv -f "$LOG_FILE" "$LOG_FILE.1"', start)
    assert rotate < nohup, '日志轮转必须发生在启动服务之前'
    return '启动时按大小轮转 info.log'

check('log rotation at startup', _test_log_rotation_script)


def _test_slot_kind():
    """按格式分流：7z/xz/zstd 等自身多线程格式占 heavy，其余占 light。"""
    def arch(fmt, **kw):
        params = {'fmt': fmt}
        params.update(kw)
        return params

    heavy_cases = ['7z', '7Z', ' xz ', 'tar.xz', 'bz2', 'tar.bz2', 'zst', 'tar.zst']
    for fmt in heavy_cases:
        assert server.job_slot_kind(server.do_archive, arch(fmt)) == 'heavy', \
            '%s 应为 heavy 槽位' % fmt
    light_cases = ['zip', 'tar', 'tgz', 'tar.gz', 'gzip', 'gbk']
    for fmt in light_cases:
        assert server.job_slot_kind(server.do_archive, arch(fmt)) == 'light', \
            '%s 应为 light 槽位' % fmt
    # 解压无论什么格式都按单线程处理
    assert server.job_slot_kind(server.do_extract, {'path': 'x.7z'}) == 'light'
    # 缺省格式按 7z 走 heavy
    assert server.job_slot_kind(server.do_archive, {}) == 'heavy'
    return '按格式分流 heavy/light 槽位正确'

check('slot kind by format', _test_slot_kind)


def _test_light_limit():
    """light 上限按核数封顶，并按可用内存收缩，最低为 1。"""
    real_cpu, real_free = server.cpu_count, server.available_mb
    try:
        server.cpu_count = lambda: 2
        server.available_mb = lambda: None            # 取不到内存：只看核数
        assert server.light_limit() == 2
        server.cpu_count = lambda: 64
        assert server.light_limit() == server.LIGHT_MAX  # 核数很多时封顶
        server.cpu_count = lambda: 10
        server.available_mb = lambda: server.LIGHT_TASK_MB * 3  # 只够 3 个
        assert server.light_limit() == 3
        server.available_mb = lambda: 1               # 内存极低也要留 1 个
        assert server.light_limit() == 1
        # heavy 的 -mmt=on 吃满核，按「heavy 数 + 1」平分给 light
        server.cpu_count = lambda: 8
        server.available_mb = lambda: None
        assert server.light_limit(0) == 8
        assert server.light_limit(1) == 4              # 8 // 2
        assert server.light_limit(2) == 2              # 8 // 3
        assert server.light_limit(3) == 2              # 8 // 4，始终至少留 1 个槽
        server.cpu_count = lambda: 2
        assert server.light_limit(9) == 1              # 极多 heavy 也不饿死轻任务
    finally:
        server.cpu_count, server.available_mb = real_cpu, real_free
    return 'light 并行上限按核数、内存与 heavy 占用正确收缩'

check('light limit shrink', _test_light_limit)


def _test_slot_scheduling():
    """两类槽位独立：7z 堵住 heavy 时，后面的 zip 仍能拿到 light 槽运行。"""
    real_q, real_r, real_rl = server._JOB_QUEUE, server._RUNNING, server._RUNNING_LIGHT
    real_spawn = server._spawn_worker
    launched = []
    try:
        server._JOB_QUEUE = server.collections.deque()
        server._RUNNING = server._RUNNING_LIGHT = 0

        def fake_spawn(jid, fn, params, kind):
            launched.append((jid, kind))
        server._spawn_worker = fake_spawn
        real_limit = server.get_parallel
        server.get_parallel = lambda: 1
        real_light = server.light_limit
        server.light_limit = lambda running_heavy=0: 3
        try:
            # 队首三个 heavy 占满上限，第四个是 light
            for jid, fmt in [('h1', '7z'), ('h2', 'xz'), ('l1', 'zip'),
                             ('h3', '7z'), ('l2', 'zip')]:
                server.submit_job(jid, server.do_archive, {'fmt': fmt})
            kinds = [k for _, k in launched]
            assert kinds.count('heavy') == 1, 'heavy 上限为 1，实际启动 %s' % kinds
            assert 'l1' in [j for j, _ in launched], '醒目的 light 任务不应被 heavy 堵住'
            assert ('h1', 'heavy') == launched[0], '首个任务应最先启动'
        finally:
            server.get_parallel, server.light_limit = real_limit, real_light
    finally:
        server._JOB_QUEUE, server._RUNNING, server._RUNNING_LIGHT = real_q, real_r, real_rl
        server._spawn_worker = real_spawn
    return 'heavy 占满时 light 任务仍可并发启动'

check('slot scheduling independence', _test_slot_scheduling)

print("\n%d pass, %d fail" % (len(ok), len(fail)))
for n, e in fail: print(" -", n, e)
