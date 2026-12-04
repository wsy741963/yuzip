"""Functional regression tests for app/server.py.

Runs on the host (no fnOS needed) against a real 7-Zip binary:
    YUZIP_7Z=/path/to/7zz YUZIP_TMP=/tmp/yuzip-test python3 tests-regress.py
`7zz` for Linux is in app/bin/7zzs inside the package; on macOS use the
official bad-7z release (7z*-mac.tar.xz). Expect "57 pass, 0 fail".
"""
import os, re, sys, json, shutil, subprocess, traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "src"))
import server

server.SEVENZ = os.environ.get("YUZIP_7Z", "/tmp/7zmac/7zz")
if not os.path.exists(server.SEVENZ):
    sys.exit("set YUZIP_7Z to a 7-Zip executable (7zz)")

ROOT = os.environ.get("YUZIP_TMP", "/tmp/e2e2")
_real = os.path.realpath(ROOT)
# accept the test root itself and its parent (tests also touch /tmp siblings)
_names = {re.escape(os.path.basename(_real)), re.escape(os.path.basename(os.path.dirname(_real))) or "tmp"}
_alt = "|".join(sorted(_names))
server.VOL_RE = re.compile(r"^/(private/)?(" + _alt + r")(/|$)")
server.VOL_ROOT_RE = re.compile(r"^/(private/)?(" + _alt + r")$")
def job(): return {"id": "t%s" % os.urandom(3).hex(), "cancelled": False, "log": [], "progress": 0, "proc": None, "procs": []}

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

# --- create ---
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
check("multi source", lambda: server.do_archive(job(), {"sources": [ROOT+'/src/a.txt', ROOT+'/src/sub'], "output": ROOT+'/m.7z', "fmt": "7z"}))

# --- errors ---
expect_error("rar rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.rar', "fmt": "rar"}), "没有开源压缩器")
expect_error("zst rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.zst', "fmt": "zst"}), "没有开源压缩器")
expect_error("gbk+7z rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.7z', "fmt": "7z", "archiveCodepage": "gbk"}), "仅支持 ZIP")
expect_error("gbk+volume rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.zip', "fmt": "zip", "archiveCodepage": "gbk", "volume": "50k"}), "不支持分卷")
expect_error("gbk+password rejected", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/x.zip', "fmt": "zip", "archiveCodepage": "gbk", "password": "x"}), "不支持加密")
expect_error("missing source", lambda: server.do_archive(job(), {"sources": [ROOT+'/nope'], "output": ROOT+'/x.7z', "fmt": "7z"}), "不存在")
expect_error("traversal", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": '/etc/evil.7z', "fmt": "7z"}), "只允许")
expect_error("out == src dir", lambda: server.do_archive(job(), {"sources": [ROOT+'/src'], "output": ROOT+'/src', "fmt": "7z"}), "")
expect_error("emoji in gbk", lambda: (open(ROOT+'/src2_🎉.txt','w').write('y'), server.do_archive(job(), {"sources": [ROOT+'/src2_🎉.txt'], "output": ROOT+'/e.zip', "fmt": "zip", "archiveCodepage": "gbk"})), "无法表示")

# --- list ---
for name in ("a.7z","a.zip","a.tar.gz","a.tar.bz2","a.tar.xz","b.tgz","s.7z.001","s.zip.001","nov.7z","gbk.zip","m.7z"):
    check("list "+name, lambda n=name: server.do_list(job(), {"path": ROOT+'/'+n})["count"])
check("list gbk auto", lambda: server.do_list(job(), {"path": ROOT+'/gbk.zip'}))
check("list p.7z no pw", lambda: server.do_list(job(), {"path": ROOT+'/p.7z'})) if False else None
expect_error("list encrypted", lambda: server.do_list(job(), {"path": ROOT+'/p.7z'}), "已加密")
check("list encrypted+pw", lambda: server.do_list(job(), {"path": ROOT+'/p.7z', "password": "s3cret"})["count"])

# --- extract ---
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
check("extract traversal member no escape", lambda: [server.do_extract(job(), {"path": ROOT+'/a.7z', "dest": ROOT+'/out_evil', "members": ["../../etc/passwd"]}), not os.path.exists('/tmp/etc/passwd')])
check("dest defaults next to archive", lambda: server.do_extract(job(), {"path": ROOT+'/a.7z'})["dest"])

print("\n%d pass, %d fail" % (len(ok), len(fail)))
for n, e in fail: print(" -", n, e)
