# yuzip · 压缩软件 for fnOS

> 飞牛 fnOS 的第三方压缩应用：与文件管理器**原生关联**，右键压缩包即可打开；全格式解压、分卷、多线程，专门处理「因字符编码而解不开」的乱码包。

![yuzip 图标](docs/icon.png)

## 特性

| | |
|---|---|
| **原生文件关联** | 在 `app/ui/config` 注册两个入口：桌面可见的 `yuzip.Application`，以及 `noDisplay` 的 `yuzip.Open`（`fileTypes` 覆盖 47 种扩展名）专做右键关联。文件管理器右键 →「打开方式」→「雨压缩」，fnOS 自动追加 `?path=/vol1/...`，页面直接列出包内内容 |
| **全格式解压** | 7z、ZIP/GZ/BZ2/XZ/ZST、RAR/RAR5、TAR 全家、ISO、CAB、ARJ、LZH、RPM、DEB、CPIO、WIM、MSI、CHM、NSIS、SquashFS、DMG 等 7-Zip 支持的全部格式 |
| **分卷** | 读取 `.001/.002`、`.z01`、`.part1.rar`；创建时可选 10 MB – 4 GB 分卷，结束时报告分卷数量 |
| **乱码修复** | 7z / RAR / ZIP / TAR 的文件名非 UTF-8 时自动探测并还原（默认 GBK），也可手动指定 GBK / BIG5 / SHIFT-JIS / CP949 / CP437 / CP850；按原始字节匹配成员，勾选解压不会静默失败；解压后自动把磁盘上的乱码文件名改成可读中文。压缩时能反向输出 GBK 文件名，给 Windows 用户打开不乱码 |
| **多线程** | `-mmt` 全流程多线程，可选 1/2/4/8/16 或自动 |
| **后台任务** | 压缩/解压跑在子线程，前端轮询进度与日志，可随时取消（会终止子进程并清理半成品） |
| **三页分离** | 顶部「解压 / 压缩 / 密码库」三个标签页，压缩与解压不再挤在同一屏 |
| **密码库** | 常用解压密码可保存、查看、删除；打开或解压加密包时自动套用，不必每次手输。按网关用户（`X-Trim-Userid`）隔离，落盘 `TRIM_PKGVAR/passwords.json`，权限 `0600` |
| **按需要密码** | 只有 7-Zip 真的报密码错误时才弹框；未加密的包全程不出现密码输入 |
| **安全** | 只接受 `/volN/...`、realpath 双侧校验、成员路径逐段过滤、按网关用户 uid 走 `trim.file.checkUserACL`，且**失败一律拒绝** |

## 更新日志

各版本的详细改动见 [CHANGELOG.md](CHANGELOG.md)；`manifest` 里的 `change_log` 只保留应用中心展示用的精简版。

## 安装

从 [Releases](../../releases) 下载对应架构的包：

- `yuzip-<版本>-x86.fpk` — Intel / AMD NAS
- `yuzip-<版本>-arm.fpk` — ARM64 NAS

在 fnOS 应用中心选择「安装本地包」安装。包内自带静态 7-Zip（`7zzs`），只依赖系统的 `python312`（manifest 里已声明，安装时自动拉取）。

> 发布包目前用 `fnpack build --nosign` 构建，属于本机调试包。分发给他人需要在 `manifest` 里配置飞牛开发者证书后重新签名。

## 构建

需要：`bash`、`curl`、`tar`+`xz`、带 Pillow 的 `python3`、以及飞牛的 [`fnpack`](https://developer.fnnas.com/docs/cli/fnpack) 打包工具。

```bash
git clone <本仓库> && cd yuzip-fpk

# 把 fnpack 放到 PATH，或者用 FNPACK 指路径
export FNPACK=/path/to/fnpack
export YUZIP_PY=/path/to/python3   # 需要能 import PIL

./build.sh --deps-only    # 只下载 7-Zip 与 @trimjs/web-app（缓存到 workdir/deps）
./build.sh                # 生成 stage-x86 / stage-arm 并打包到 dist/
./build.sh --clean        # 先清 dist/ 再打
```

`build.sh` 会：下载并解压两个架构的 7-Zip 静态二进制与 fnOS Web SDK → 按 `src/` 生成 `stage-<arch>/`（`manifest` 里的 `platform` 按架构替换）→ 用 `src/gen_icon.py` 生成三处图标 → 调 `fnpack build --nosign`。`stage-*`、`dist/`、`workdir/deps/` 都是生成物，不进版本库。

### 签名

一次性导入飞牛签发的开发者证书（私钥 + 证书）：

```bash
fnpack cert import -key ../fn_dev/developer.key -crt ../fn_dev/developer.crt
fnpack cert status                 # 确认 Key/Cert 都在
```

之后直接 `./build.sh` 即可：`build.sh` 会检测 fnpack 是否已配置证书，
配了就签名、没配才回退到 `--nosign`（调试包）。想强制出未签名包用
`YUZIP_NOSIGN=1 ./build.sh`。

## 测试

`tests-regress.py` 有 75 项功能回归（各格式压缩/解压、分卷、密码、GBK、非 UTF-8 文件名还原、按成员解压、路径穿越与越界拒绝、密码库与按需弹框）。它不依赖 fnOS，任何平台的 7-Zip CLI 都能跑：

```bash
YUZIP_7Z=/path/to/7zz python3 tests-regress.py
# 默认 /tmp/7zmac/7zz；可用 YUZIP_TMP 换测试目录
# 期望输出：75 pass, 0 fail
```

## 项目结构

```
src/                 唯一源码（改动只改这里）
  server.py          后端：Unix Socket HTTP + 任务队列 + 7-Zip 调用 + 编码修复
  app.js index.html style.css
  cmd-main           生命周期脚本模板（start/stop/status）
  manifest ui-config.json privilege.json resource.json
  gen_icon.py        用 Pillow 生成三种尺寸图标
  vendor/trimjs.js   fnOS Web SDK（@trimjs/web-app 浏览器构建）
template/            fnpack 项目骨架里不生成的部分（cmd/* 空回调、wizard/）
build.sh             下载依赖 → 生成 stage → 打包
tests-regress.py     功能回归
docs/                README 用图
```

生成的 `stage-<arch>/` 就是 fnpack 认识的项目目录：

```
manifest              INI，x86/arm 各一份
cmd/main              启停脚本（0 运行中 / 3 未运行）
config/privilege      run-as: package，用户名 yuzip
config/resource       api-scope: trim.file.userAccess, trim.file.userAcl
app/ui/config         网关入口 + 文件关联 + 控制项权限
app/server.py         HTTP 后端（纯标准库）
app/www/              前端页面与 vendor/trimjs.js
app/bin/7zzs          静态 7-Zip 26.06
```

## 已知限制

- **只能解压不能创建**：RAR、RAR5、ZST、ARJ、LZH、ISO、CAB、WIM、RPM、DEB、MSI、CHM 等是 7-Zip 只读格式（没有开源编码器）。界面上标注为「仅解压」，选错会给出明确报错，不会静默降级。
- **编码修复只针对 ZIP 文件名**：7z / RAR 的文件名编码由 7-Zip 自己的逻辑处理，Linux 版 `7zz` 不支持 `-mcp`。
- **GBK 写入器**是自写的 ZIP 头，不支持加密与分卷（会明确报错让你改用 UTF-8）；上限 4 GB / 65535 项。文件名里有 emoji 等 GBK 无法表示的字符时同样报错。
- 加密 RAR5、极老 ARJ 依赖 7-Zip 自身兼容性；分卷包需要所有分卷在同一目录。
- 取消任务会删除写了一半的压缩包（含已生成分卷），**已解压出的文件不回滚**。

## 致谢

- [7-Zip](https://www.7-zip.org/)（Igor Pavlov）— 压缩引擎，包内 `app/bin/7z-License.txt` 为其许可证全文。
- [@trimjs/web-app](https://www.npmjs.com/package/@trimjs/web-app) — fnOS Web SDK。
- [IP7z/7zip](https://github.com/ip7z/7zip) 与 [busybox](https://busybox.net/) 提供可复现的静态二进制来源。

## 许可证

本项目源码（`src/`、`build.sh`、`tests-regress.py`）以 MIT 发布，见 [LICENSE](LICENSE)。包内捆绑的 7-Zip 二进制遵循其自身许可证（LGPL + unRAR restriction），不适用 MIT。
