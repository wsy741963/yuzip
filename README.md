# YuZip · 雨压缩 for fnOS

> 与文件管理器**原生关联**，选择压缩包即可打开。全格式解压/压缩、分卷、多线程、加密；
> 擅长处理「因编码而解不开」的乱码包和被伪装成视频的 ZIP，能按文件头识别真实格式，
> 无后缀裸文件也能解开。支持 x86 与 arm 架构，包内自带运行时，安装无需额外依赖。

![YuZip 图标](docs/icon.png)

## 特性

| 特性 | 说明 |
|---|---|
| **原生文件关联** | `app/ui/config` 注册两个入口：桌面可见的 `com.yu.yuzip.Application`，以及 `noDisplay` 的 `com.yu.yuzip.Open`（`fileTypes` 覆盖 47 种扩展名）专做右键关联。文件管理器右键 →「打开方式」→「雨压缩」，fnOS 自动追加 `?path=/vol1/...`，页面直接列出包内内容 |
| **全格式解压** | 7z、ZIP/GZ/BZ2/XZ/ZST、RAR/RAR5、TAR 全家、ISO、CAB、ARJ、LZH、RPM、DEB、CPIO、WIM、MSI、CHM、NSIS、SquashFS、DMG 等 7-Zip 支持的全部格式 |
| **分卷** | 读取 `.001/.002`、`.z01`、`.part1.rar`；创建时可选 10 MB – 4 GB 分卷，结束时报告分卷数量 |
| **非 UTF-8 编码** | 自动探测并还原 7z / RAR / ZIP / TAR 中的非 UTF-8 文件名（GBK / BIG5 / SHIFT-JIS / CP949 / CP437 / CP850 等），按原始字节匹配成员，勾选解压不静默失败，并把磁盘乱码名改成可读中文；压缩时也可从下拉菜单选择输出编码，两端选项完全一致 |
| **伪装包** | 能解开「前面拼了一段视频数据、后面才是真 ZIP」的压缩包（大前缀 7-Zip 直接打开会报「不是压缩包」）：自动扫描定位真正的 ZIP 起点再解压，任务结束清理临时文件 |
| **真实格式检测** | 读取文件头特征字节识别 7z / ZIP / RAR / TAR / tar.gz 等，不依赖扩展名。**没有后缀的裸文件、后缀写错的文件也能正确列出与解压**，列表页显示识别出的真实格式 |
| **多线程** | `-mmt` 全流程多线程，可选 1/2/4/8/16 或自动 |
| **后台任务** | 压缩/解压跑在子线程，前端轮询进度与日志，可随时取消（终止子进程并清理半成品） |
| **并行任务** | 任务页可设置同时运行的任务数（1–16，默认 3），超出的排队，设置自动保存 |
| **四页分离** | 顶部「解压 / 压缩 / 任务 / 密码库」四个标签页；任务页可同时监测多个任务的实时进度与输出，随时停止 |
| **树状预览** | 包内文件按树状目录展示，可展开/折叠，勾选文件夹自动包含其下所有文件，半选状态直观；每项显示大小 |
| **密码库** | 常用解压密码可保存、查看、删除；打开或解压加密包时自动套用。按网关用户（`X-Trim-Userid`）隔离，落盘 `TRIM_PKGVAR/passwords.json`，权限 `0600` |
| **按需要密码** | 只有 7-Zip 真的报密码错误时才弹框，未加密的包全程不出现密码输入 |
| **卸载可选** | 卸载时可选择「保留配置和数据」（重装后继续用）或「删除所有配置和数据」 |
| **安全** | 只接受 `/volN/...`，realpath 双侧校验，成员路径逐段过滤，按网关用户 uid 走 `trim.file.checkUserACL`，且失败一律拒绝 |

各版本的详细改动见 [CHANGELOG.md](CHANGELOG.md)；`manifest` 的 `change_log` 只保留应用中心展示用的精简版。

## 安装

从 [Releases](../../releases) 下载对应架构的包：

- `com.yu.yuzip-<版本>-x86.fpk` — Intel / AMD NAS
- `com.yu.yuzip-<版本>-arm.fpk` — ARM64 NAS

在 fnOS 应用中心选择「安装本地包」安装。包内自带静态 7-Zip（`7zzs`）和裁剪后的 Python 运行时，
不依赖系统 Python，也无需在应用中心确认额外依赖。两个架构的二进制不能混用，请务必下载与设备匹配的架构包。

> 发布包已用飞牛开发者证书签名（`build.sh` 检测到证书会自动签名）。若本机未导入证书，
> 会回退到 `--nosign` 生成调试包；可用 `YUZIP_NOSIGN=1` 强制生成未签名包。

## 构建

需要：`bash`、`curl`、`tar`+`xz`、带 Pillow 的 `python3`，以及飞牛的 [`fnpack`](https://developer.fnnas.com/docs/cli/fnpack) 打包工具。

```bash
git clone https://github.com/wsy741963/yuzip && cd yuzip

export FNPACK=/path/to/fnpack        # 或把 fnpack 放进 PATH
export YUZIP_PY=/path/to/python3     # 需要能 import PIL

./build.sh --deps-only   # 只下载/裁剪依赖：7-Zip、Web SDK、内置 Python（缓存到 workdir/deps）
./build.sh               # 生成 stage-x86 / stage-arm 并打包到 dist/
./build.sh --clean       # 先清 dist/ 再打
```

`build.sh` 会：下载并解压两个架构的 7-Zip 静态二进制、fnOS Web SDK 与 Python 运行时（由
`tools/trim_python.py` 裁剪）→ 按 `src/` 生成 `stage-<arch>/`（`manifest` 的 `platform` 按架构替换，
内置对应架构的 Python 到 `app/runtime/`）→ 用 `src/gen_icon.py` 生成各处动态图标 → 调 `fnpack build`
（有证书则签名，否则 `--nosign`）。`stage-*`、`dist/`、`workdir/deps/` 都是生成物，不进版本库。

### 签名

一次性导入飞牛签发的开发者证书（私钥 + 证书）：

```bash
fnpack cert import -key <开发者私钥路径> -crt <开发者证书路径>
fnpack cert status                  # 确认 Key/Cert 都在
```

之后直接 `./build.sh` 即可：检测到已配置证书就签名，没配才回退到 `--nosign`（调试包）。
想强制出未签名包用 `YUZIP_NOSIGN=1 ./build.sh`。

## 测试

`tests-regress.py` 有 91 项功能回归（各格式压缩/解压、分卷、密码、GBK 与非 UTF-8 文件名还原、
伪装 ZIP、真实格式检测、文件夹排序与大小、按成员解压、路径穿越与越界拒绝、密码库与按需弹框、
SFX ZIP、分卷清理）。它不依赖 fnOS，任何平台的 7-Zip CLI 都能跑：

```bash
YUZIP_7Z=/path/to/7zz python3 tests-regress.py
# 可用 YUZIP_TMP 换测试目录；期望输出：91 pass, 0 fail
```

## 项目结构

```
src/                 唯一源码（改动只改这里）
  server.py          后端：Unix Socket HTTP + 任务队列 + 7-Zip 调用 + 编码修复
  app.js index.html style.css   前端界面
  cmd-main           生命周期脚本模板（start/stop/status）
  manifest ui-config.json privilege.json resource.json
  gen_icon.py        用 Pillow 生成各处动态图标（动画 WebP）
template/cmd/        fnpack 项目骨架的各生命周期脚本（含卸载保留/删除数据）
template/wizard/     卸载向导（选择保留/删除配置与数据）
tools/trim_python.py 裁剪内置 Python 运行时
build.sh             下载依赖 → 裁剪 Python → 生成 stage → 打包
tests-regress.py     功能回归
docs/                README 用图
```

生成的 `stage-<arch>/` 就是 fnpack 认识的项目目录：

```
manifest              INI，x86/arm 各一份
cmd/main              启停脚本（0 运行中 / 3 未运行）
config/privilege      run-as: package，用户名 com.yu.yuzip
config/resource       api-scope: trim.file.userAccess, trim.file.userAcl
app/ui/config         网关入口 /app/com-yu-yuzip + 文件关联 + 控制项权限
app/server.py         HTTP 后端（纯标准库）
app/www/              前端页面与 vendor/trimjs.js
app/bin/7zzs          静态 7-Zip 26.06
app/runtime/          内置 Python 3.12（对应架构）
wizard/uninstall      卸载数据处理选择
```

## 已知限制

- **部分格式只能解压不能创建**：RAR、RAR5、ARJ、LZH、ISO、CAB、WIM、RPM、DEB、MSI、CHM 等是
  7-Zip 只读格式（无开源编码器）；界面标注「仅解压」，选错会明确报错，不会静默降级。
  ZST / tar.zst 例外：7-Zip 本身不支持创建，但会调用系统 `zstd` 命令完成压缩（设备上没有该命令时明确提示）。
- **压缩端编码仅 ZIP 实际生效**：7z / RAR 等由 7-Zip 自身逻辑处理（Linux 版 `7zz` 不支持 `-mcp`）；
  下拉选非 UTF-8 编码时会自动改用自写的 ZIP 头写入器，该写入器不支持加密与分卷，超过 4 GB /
  65535 项或文件名含 GBK 无法表示的字符时会明确报错。默认 UTF-8 走 7-Zip，支持加密与分卷。
- 加密 RAR5、极老 ARJ 依赖 7-Zip 自身兼容性；分卷包需要所有分卷在同一目录。
- 取消任务会删除写了一半的压缩包（含已生成分卷），**已解压出的文件不回滚**。

## 致谢

- [7-Zip](https://www.7-zip.org/)（Igor Pavlov）— 压缩引擎，包内 `app/bin/7z-License.txt` 为其许可证全文。
- [@trimjs/web-app](https://www.npmjs.com/package/@trimjs/web-app) — fnOS Web SDK。
- [python-build-standalone](https://github.com/astral-sh/python-build-standalone) — 内置 Python 运行时。
- [IP7z/7zip](https://github.com/ip7z/7zip) 与 [busybox](https://busybox.net/) 提供可复现的静态二进制来源。

## 许可证

本项目源码（`src/`、`build.sh`、`tools/`、`tests-regress.py`）以 MIT 发布，见 [LICENSE](LICENSE)。
包内捆绑的 7-Zip 二进制遵循其自身许可证（LGPL + unRAR restriction），不适用 MIT。
