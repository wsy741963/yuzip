# YuZip · 雨压缩 for fnOS

<img src="src/icons/ICON_256.PNG" alt="雨压缩图标" width="88" align="right">

飞牛 fnOS 压缩解压工具：文件管理器直开、目录预览、选择性解压、批量任务、分卷、加密、乱码修复与多层嵌套解压。

[安装](#安装) · [目录授权](#目录授权) · [解压](#解压) · [压缩](#压缩) · [密码库与自动解压](#密码库与自动解压) · [清理与嵌套](#清理与嵌套) · [下载联动](#下载联动) · [构建](#构建) · [测试](#测试)

## 安装

fnOS 应用中心手动安装对应架构 FPK（当前 `1.1.7`），内置 Python 3.12、7-Zip 与 ZIP 原生内核。

| 设备 | 安装包 |
|---|---|
| Intel / AMD 64 位 | `com.yu.yuzip-<版本>-x86.fpk` |
| ARM64 | `com.yu.yuzip-<版本>-arm.fpk` |

### 目录授权

「设置 → 授权管理」添加个人或共享目录，也可粘贴绝对路径；撤销共享授权影响所有账号，但不删文件。

- 优先调飞牛「选择并授权接口」；手输路径仅在打开、预览、压缩或解压时校验，输入中不弹框。
- 查看只需读取权限，写入权限在解压时再申请；不自动申请整卷，不把个人授权升为共享授权。
- 「删除原包」要求原文件及所在目录可写可删，提交时与删除前各校验一次；权限不足或选择性解压时保留原包。
- 旧版系统退回普通选择器与内置浏览器；授权失败明确提示已取消，不静默继续。

### 界面与外观

「解压」「压缩」「任务」「设置」四入口（手机端底栏单排），密码库在「设置」页顶部，版本记录见 [CHANGELOG.md](CHANGELOG.md)。中性扁平风格，主题按钮在「设置」页右上角，可切「跟随系统 / 固定深色 / 固定浅色」，偏好仅存当前浏览器；升级后自动刷新旧界面，失败可手动重试，不会按旧设置自动解压或删包。

## 解压

1. 文件管理器「打开方式 → 用雨压缩打开」，或在「解压」页选包点「打开」。
2. 勾选要解出的成员（默认全选，零项不能开始；选文件夹含子项，「全选结果」仅影响搜索匹配项）。
3. 确认输出目录与重名策略后开始，提交成功自动切到「任务」页，实际输出以任务页为准。

「检测完整性」用 7-Zip 测试而不解出文件。大目录用虚拟列表，达 1,000 项后按成员编号提交；选择引用绑定账号与源文件，最长有效 30 分钟。

![桌面端预览自解压包并选择其中一个内层包](docs/screenshots/selective-extract.png)

### 格式与文件关联

- 支持 ZIP、7z、RAR/RAR5、TAR 及常见压缩格式、ISO、CAB、WIM 等，按文件内容识别，错/无后缀与带前缀归档可直接打开。
- 文件管理器注册含 `.exe` 在内 42 种扩展名，见 [文件关联配置](src/ui-config.json)；EXE 自解压包直读归档，**不运行 EXE**。
- 乱码时切换「文件名编码」重开，支持自动识别及 GBK、GB18030、Big5、Shift-JIS、CP949、CP437、CP850 等。

### 输出目录与批量

| 场景 | 处理方式 |
|---|---|
| 输出目录留空 | 解压到包所在目录；仅一个顶层文件夹时沿用其名，否则建包名文件夹。 |
| 目标已存在 | 默认整套自动重命名；也可合并并跳过或覆盖同名文件。 |
| 一次解压多个包 | 单批最多 200 个，提交前分组预检密码；同名按所选策略处理，超出并行数排队；分卷包单独打开。 |
| 分卷包 | 全部分卷放同一目录，打开入口：数字分卷 `.001`，分卷 ZIP `.zip`（保留 `.z01` 等），分卷 RAR `.part1.rar`。 |

超过 3000 项且含文件的目录按完整路径分页（每页 200），支持搜索、排序与按页/全选。合并覆盖时原件先存同盘临时恢复目录；提交出错尽量恢复，外部修改冲突时保留恢复目录与 `restore.jsonl`。服务异常中断后在「任务」页核对并确认恢复清单；恢复依赖同盘硬链接、目录权限与恢复索引，不可用时核对 `.yuzip-restore-*` 映射手动处理。

## 压缩

「压缩」页添加文件或目录，确认预览与加密状态后选格式与预设。支持 `7z`、`zip`、`tar`、`tar.gz`、`tar.bz2`、`tar.xz`、`tar.zst`、`gz`、`bz2`、`xz`；RAR、ISO、CAB 等仅解压。

- **加密**：7z 同时加密文件名；ZIP 用 WinZip AES-256，可指定密码编码，加密 ZIP 不支持分卷，支持 ZIP64。
- **分卷**：10 MB–4 GB 预设或自定义，可用性取决于格式与加密选项。
- **线程**：自动取「CPU 核数减 1、上限 4、至少 1」，也可手动选 1、2、3、4、8、16。
- **同名与内核**：默认自动重命名或覆盖，先写临时文件再替换；WinZip AES ZIP 与 ZIP 写入用内置原生内核，其余交 7-Zip；`tar.zst` 优先 `libzstd`，缺失时尝试 `zstd`。

## 密码库与自动解压

按账号保存，最多 200 条，按「密码 + 编码」去重，支持备注搜索、加密备份、合并导入导出；列表只返回编号、备注和编码，主动查看密码 15 秒后隐藏。清除网站数据或换浏览器不丢失密码库，备份需单独保存。

- 「设置 → 密码库」可增删改查与显示密码，密码弹窗可选用或勾选「同时加入密码库」。
- 选库条目自动应用其编码；手动改编码时若新组合在库中则切换条目，否则转手动输入。
- 写库统一按 UTF-8 保存密码文本，不记录压缩包编码；旧非 UTF-8 条目仍按自身编码选用。
- 当前密码按弹窗编码尝试（默认 UTF-8），最多 240 个候选，库候选按真实字节去重。

「自动解压与密码」「清理与嵌套」主开关默认关闭，下层选项仅在上层开启后生效。自动尝试先试当前密码再试密码库；内层优先复用外层密码，手动输入内层密码成功后同任务后续包优先复用。已验证密码仅在同时开启「记住已验证的密码」与「自动尝试密码」时按文件缓存 1 小时，关闭开关即清空；同批可共享已验证密码，最多留最近 16 个，批次结束清空。旧版 WinZip AES ZIP 可由内置内核直接验证；密码含换行的旧 7z 需在原工具解开后重压。密码不作为命令行参数传递。

![手机设置页](docs/screenshots/mobile-settings.png)

## 清理与嵌套

开启「自动解压内层压缩包」后只检查本次解出的文件，跳过 DOCX、XLSX、PPTX、APK、JAR 等常见容器；部分勾选时只有实际解出的内层包参与递归。

| 选项 | 默认值 | 说明 |
|---|---|---|
| 解压成功后删除中间压缩包 | 开 | 仅在内层及更深层全部成功后删除，分卷核对整组边界。 |
| 最多解压层数 | 3 层 | 1–8 层。 |
| 最多解压内层包数 | 200 个 | 1–10000 个。 |
| 解压总大小上限 | 0 MiB | 0 为不限，超限保留未解完的包。 |
| 跳过程序资源目录 | 关 | 识别 EXE、DLL、SO、dylib 或 macOS 应用标记时保留其中压缩包。 |
| 自动配对并解压分卷 | 关 | 同批外包结束后，把首层产物中的数字分卷或分卷 RAR 另建任务。 |
| 识别并解压隐藏压缩包（较慢） | 关 | 额外检查图片、音视频和无后缀文件，耗时较长。 |
| 保留隐藏压缩包载体 | 关 | 开启隐藏包识别后显示，决定成功后是否保留载体。 |
| 全部解压成功后删除原压缩包 | 关 | 仅完整成功后删除；分卷需确认边界，批量配对任务延迟到收尾统一处理。 |

任务详情「内层解压明细」显示层级、路径、结果与保留原因；仍在原处的失败包或密码跳过包可「单独重试」新建任务，每项限一次。分卷配对在整批外包完成后组合解压，外包默认保留；自动清理只用于可确认边界的 ZIP 与 7z 数字分卷，多余尾卷或边界不明时保留并提示部分完成。

隐藏包识别只读取图片、音视频等载体中可直接读取的归档结构，不解析像素或音频采样。删除中间包时成功解开的隐藏载体默认也删，勾选「保留隐藏压缩包载体」可保留。任何失败、跳过、超限或部分损坏都会保留受影响包、上层包和最外层原包。

## 下载联动

默认关闭。通过飞牛 AI Agent 接口查询下载任务，不监听文件系统或扫描下载目录；支持飞牛下载中心与飞牛版百度网盘，需国内版 fnOS 1.2.0800+（支持 OAuth），且本机 5666 端口可访问飞牛服务。

1. 「任务 → 下载联动」连接飞牛账号，勾选下载中心和百度网盘，复制一次性授权码并在 5 分钟内粘贴。
2. 添加监控选下载器。目录留空处理全部下载，填写则只匹配该目录（可含子目录）；文件读写仍按账号目录授权校验。
3. 输出目录留空原地解压，指定则全部解到该目录；保存规则前检查权限，全盘监控在处理每个文件时检查。
4. 同账号监控共享查询结果，多监控命中同一文件时由列表靠前者处理且只提交一次；新增监控、首次启用全盘监控或恢复暂停监控只登记历史记录，不回扫，需要时点「补查历史」。
5. 「BT 做种任务」按监控设解压并保留原包、等待做种完成，或按删除原包设置处理；删原包前检查写入、删除及目录权限。
6. 只处理接口明确完成、能确定本地路径与大小、且确认为压缩包的文件；支持 ZIP、7z、RAR、TAR、完整数字分卷组 `.001` 首卷和可识别的 EXE 自解压包。文件夹与多文件任务按下载器逐文件结果处理，不扫本地目录。

配置、按下载器共享的账本与去重记录按账号存 `downloads-<uid>.json`，去重与账本各最多 4096 条并清理失效指纹。断开连接清本地会话但留规则；卸载时保留或清除应用数据同时影响联动配置和会话。授权码、会话文件与令牌勿分享。

## 任务与数据

- 「任务」页筛选待处理、运行中、可重试、已结束任务，支持停止、重试、优先执行与删记录；删记录不删磁盘文件。已结束记录保留约 1 小时，每账号最多 200 条。
- 全局并行默认 3（范围 1–16，管理员可改），单任务线程数另设；等待密码释放运行名额，继续前重新排队。
- 关闭页面后台继续；服务重启或停服会中断运行中的任务，下次启动提示中断任务但不自动重放。
- 密码库与解压设置按网关账号隔离，存 `passwords.json`、`passwords.json.key`、`settings-<uid>.json`；卸载时保留或清除应用数据只影响这些配置，不删用户目录文件。

| 环境变量 | 默认值 | 用途 |
|---|---|---|
| `YUZIP_EXTRACT_MAX_BYTES` | 64 GiB | 外层超限请求确认，内层超限跳过并保留。 |
| `YUZIP_EXTRACT_MAX_RATIO` | 2000 | 限制异常压缩比，确认继续不解除。 |
| `YUZIP_EXTRACT_FREE_MARGIN` | 512 MiB | 检查输出目录可用空间的预留量。 |
| `YUZIP_RUN_TIMEOUT` | 3600 秒 | 7-Zip 连续无输出的停滞超时。 |

## 构建

需 Bash、curl、tar、gzip、xz、Python 3、Rust 1.101.0（cargo/rustc，仓库根 `rust-toolchain.toml` 固定该版本，rustup 会按需安装）。飞牛 [fnpack](https://developer.fnnas.com/docs/cli/fnpack) 与 `deps.lock.sh` 其余依赖一样按版本和 SHA256 锁定：默认按**宿主机平台与架构**自动下载校验到 `workdir/deps/fnpack/`，不再默认使用 PATH 或 `workdir/fnpack` 里的任意版本；也可用 `FNPACK` 显式指定路径（仍校验与 `deps.lock.sh` 锁定的 SHA256 一致）、`YUZIP_PY` 指定 Python。`build.sh` 按架构下载校验依赖，编译或按源码 stamp 复用 `libyuzip_aes.so`，在 `stage-<arch>/` 生成打包目录并输出 FPK 到 `dist/`（每个架构在独立临时目录调 `fnpack build`，不依赖根目录同名 `.fpk` 内容变化）。打包前还会校验 manifest/i18n 同步（`tools/check_i18n.py`）、app.js 一致性，以及 SDK 解压出的 `index.js` 与 `src/vendor/trimjs.js` 是否一致。

```bash
# 默认同时构建 x86 和 ARM64
./build.sh

# 只构建 x86 的未签名调试包
YUZIP_ARCHS=x86 YUZIP_NOSIGN=1 ./build.sh

# 强制要求签名（未配置证书时报错退出，不降级 --nosign）
YUZIP_REQUIRE_SIGN=1 ./build.sh

# 只准备依赖，不打包
./build.sh --deps-only
```

常用变量：`YUZIP_ARCHS`（默认 `"x86 arm"`）、`YUZIP_7Z_VER`（默认 `26.06`；覆盖 `YUZIP_7Z_VER` 时须同时通过 `YUZIP_7Z_SHA`（或分架构 `YUZIP_7Z_SHA_X64` / `YUZIP_7Z_SHA_ARM64`）指定对应包 SHA256（不覆盖 SHA 会用 `deps.lock.sh` 默认 SHA 校验失败），下载文件名去掉版本号所有点）、`YUZIP_NOSIGN=1`、`YUZIP_REQUIRE_SIGN=1`。升级 `fnpack` 只改 `deps.lock.sh` 的 `FNPACK_VER` 与 `SHA_FNPACK_*`，CI 与 `build.sh` 同步生效。签名仅在 `fnpack cert status` 输出明确表明未配置证书/证书文件不存在时才降级 `--nosign`，其它异常直接报错。原生库缓存复用要求 ELF 架构匹配且 `.stamp`（target triple、`rustc --version`、`RUSTFLAGS`/`CARGO_PROFILE_*` 编译参数与 Rust 源码/Cargo 清单聚合哈希）一致：源码变更或旧缓存缺少 stamp 时，有 cargo 自动重编，无 cargo 明确报错退出（旧缓存不再无条件复用）。`--clean` 清理 `dist/` 及仓库根目录的 `com.yu.yuzip-*.fpk` 残留。

交叉编译仅在真正执行 `cargo build`（缓存未命中）时预检：若目标 triple（如 `aarch64-unknown-linux-gnu`）与宿主 triple 不同，需先 `rustup target add <triple>`，并安装对应交叉 C linker（如 Debian/Ubuntu `sudo apt-get install gcc-aarch64-linux-gnu`、`gcc-x86-64-linux-gnu`；或设置 `CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER`）。macOS 交叉 Linux 建议用 Linux 容器/虚拟机执行构建。

## 测试

需 Python 3、Node.js、Bash 与可执行 7-Zip CLI。注意二进制名差异：macOS 本机 7-Zip 通常为 `7zz`，Linux 部署包内为静态编译的 `7zzs`；`YUZIP_7Z` 须指向本机实际可执行文件（如 macOS `/opt/homebrew/bin/7zz`、Linux `/path/to/7zzs`）。改 `src/app_modules/` 后先运行 `python3 tools/build_appjs.py` 生成 `src/app.js`。

原生 ZIP 内核测试需先构建并用 `YUZIP_AES_LIB` 指向产物：macOS 为 `libyuzip_aes.dylib`，Linux 为 `libyuzip_aes.so`。

```bash
# 原生库（本机架构）：macOS 产 libyuzip_aes.dylib，Linux 产 libyuzip_aes.so
cargo build --release --locked --manifest-path rust/yuzip-aes/Cargo.toml
# macOS：
export YUZIP_AES_LIB=$PWD/rust/yuzip-aes/target/release/libyuzip_aes.dylib
# Linux：export YUZIP_AES_LIB=$PWD/rust/yuzip-aes/target/release/libyuzip_aes.so

# 原生 AES 写/解端到端冒烟（不依赖 7-Zip，沿用上面的 YUZIP_AES_LIB）
python3 tools/smoke_aes_native.py
node --check src/app.js
node --test tools/test_auto_start.cjs tools/test_tree_virtual.cjs
python3 tools/test_split_integrity.py
python3 tools/check_i18n.py
python3 tools/test_trim_python.py
python3 tools/tests-uninstall.py

# 后端回归（YUZIP_7Z 路径替换为本机 7zz 或 7zzs）
# 不传 YUZIP_TMP / YUZIP_FEATURE_TMP 时脚本自建临时目录并在退出时自动清理
YUZIP_7Z=/path/to/7zz YUZIP_DEV_NO_ACL=1 python3 tools/tests-regress.py
YUZIP_7Z=/path/to/7zz YUZIP_DEV_NO_ACL=1 python3 tools/tests-features.py
python3 tools/test_downloads.py
python3 tools/test_resolve_confirm.py
python3 tools/test_split_merge.py
python3 tools/test_split_bigfile.py
```

若显式指定自定义 `YUZIP_TMP` 或 `YUZIP_FEATURE_TMP`（测试只在其下创建子目录），用完后需自行 `rm -rf` 清理该自定义目录。

回归与功能测试的期望用例数统一维护在 `tools/test-counts.env`（CI 的 x86 与 macOS 步骤共用，外部显式设置 `EXPECTED_REGRESS`/`EXPECTED_FEATURES` 可覆盖）。

浏览器回归用 Playwright：`node tools/test_browser.cjs`、`node tools/test_startup.cjs`，可用 `YUZIP_CHANNEL=chrome` 或 `YUZIP_WEBKIT=1` 切换。若 Playwright 装在独立目录，需先设 `NODE_PATH` 指向其 `node_modules`（例如 `npm install --prefix /tmp/yuzip-ui --no-save playwright@1.62.1` 后 `export NODE_PATH=/tmp/yuzip-ui/node_modules`）。打包后可跑 `python3 tools/smoke_fpk.py <fpk路径>` 验证原生 AES 内核可加载、未签名包启动与接口，`python3 tools/bench-extract.py --runs 5` 测解压性能。完整流程见 [CI 配置](.github/workflows/ci.yml)。

## 项目结构

```
src/                 应用源码（app.js 由 app_modules/ 分片生成，勿直接编辑）
  yuzip_server/      Python 后端职责模块（提交、设置、任务、下载联动等）
  app_modules/       前端源码分片
  index.html style.css
  manifest ui-config.json privilege.json resource.json
  i18n/ icons/       多语言描述与图标
rust/yuzip-aes/      ZIP 数据原生内核（Rust）
template/            fnpack 生命周期脚本与卸载向导
tools/               回归、契约、分卷、卸载、打包与基准脚本
build.sh             准备依赖、构建原生内核、生成 stage 并打包
```

## 致谢与许可证

源码以 MIT 发布，见 [LICENSE](LICENSE)。压缩引擎用 [7-Zip](https://www.7-zip.org/)，界面基于 [@trimjs/web-app](https://www.npmjs.com/package/@trimjs/web-app)，内置 Python 运行时来自 [python-build-standalone](https://github.com/astral-sh/python-build-standalone)。包内 7-Zip 遵循其自身许可证（LGPL + unRAR restriction），不适用 MIT；原生内核依赖的 Rust crate 均为 MIT/Apache-2.0。
