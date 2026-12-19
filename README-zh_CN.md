# dirindex

`dirindex` 用于对指定目录建立 **SQLite** 索引，结合 **FTS5 trigram** 实现极速文件名查找（参考 `plocate`），并预先统计每个目录的**磁盘占用（size）**、**表观大小（apparent-size）**、**文件与子目录数量**以及 **deep mtime**（当前目录及其所有后代中最大的 `mtime`）。

索引更新利用 `mtime` 进行增量更新；常用的磁盘统计工具（`du`、`ncdu`、`gdu`、`baobab`）可直接基于索引数据库瞬间展示结果，无需重新遍历文件系统。

## 功能特性

- **SQLite + FTS5 trigram 文件查找**（`dirindex locate`）：支持子串、通配符（glob）与正则表达式查找，参数风格兼容 `plocate`（`-b`、`-w`、`-i`、`-c`、`-l`、`-0`、`-r/--regex`、`-e`、`-t`、`-L`、`-P`）。
- **目录级预计算统计**：
  - `size`（实际磁盘占用，`st_blocks * 512`）
  - `apparent_size`（表观字节数，`st_size`）
  - `file_count` 与 `dir_count`（递归文件数与子目录数）
  - `deep_mtime`（目录自身及全部后代的 `max(mtime)`）
- **基于 `mtime` 的增量更新**（`dirindex update` / `dirindex-update`）：
  - 对未变化的文件与目录跳过 SQLite 与 FTS5 写入。
  - `--fast`（`-m`）对 `mtime`/`ctime` 未变化的目录直接跳过 `scandir()`。
  - 对已索引根目录下某个子目录执行更新时，自动向上汇总父目录统计。
- **支持 setuid root 的 `dirindex-update`**：独立编译的 C 启动器，清理危险环境变量并以 `python3 -I` 隔离模式执行固定安装路径的索引脚本；若指定自定义 `-d/--db` 路径则立即永久降权为真实用户，仅在更新系统数据库 `/var/lib/dirindex/dirindex.db` 时保留 root 权限。
- **基于索引的 `du`、`ncdu`、`gdu`、`baobab` 替代工具**：
  - `dirindex du` — 模仿 GNU `du` 输出（支持 `--time` 显示 `deep_mtime`、`--apparent-size`、`-h`/`--si`、`-d`、`-s`、`-S`、`-t`、`--files` 等）。
  - `dirindex ncdu` — 模仿 `ncdu` 的交互式 curses 终端界面，并支持导出 ncdu JSON（`-o`）。
  - `dirindex gdu` — 模仿 `gdu` 的交互式界面与 `-n` 非交互模式。
  - `dirindex baobab` — 基于 `tkinter` 的图形化空间分析器，支持环形旭日图（Rings）与矩形树图（Treemap）以及可排序目录树。
  - `dirindex info` — 查看数据库元信息与各索引根目录统计（支持 `--json`）。

## 用法示例

```bash
# 对指定目录建立或增量更新索引
dirindex update /path/to/dir
dirindex -d ~/my.db update /path/to/dir1 /path/to/dir2

# 启用 --fast 跳过 mtime 未变化目录的 scandir
dirindex update --fast /path/to/dir

# 在标准错误上实时显示进度（当前目录、计数、耗时）
dirindex update --progress /path/to/dir

# 使用 SQLite FTS5 trigram 查找文件（参考 plocate）
dirindex locate pattern
dirindex locate -ib '*.py'
dirindex locate -r 'src/.*\.c$'

# 基于索引瞬时查看磁盘空间占用
dirindex du -sh /path/to/dir
dirindex du -d 1 -h --time --files /path/to/dir
dirindex ncdu /path/to/dir
dirindex gdu /path/to/dir
dirindex gdu -n /path/to/dir
dirindex baobab /path/to/dir

# 查看数据库信息与版本
dirindex info
dirindex info --json
dirindex version
```

### 配置文件与定时增量更新（参考 `plocate` / `updatedb.conf`）

- **系统配置**：`/etc/dirindex.conf`（风格对齐 `/etc/updatedb.conf`），可配置
  `DATADIR`（默认 `/var/lib/dirindex`）、`ROOTS`、`PRUNE_BIND_MOUNTS`、
  `PRUNEPATHS`、`PRUNENAMES`、`PRUNEFS`、`ONE_FILE_SYSTEM`、`EXCLUDE_CACHES`、
  `WORLD_READABLE`。
- **用户 / 构建目录配置**：直接从 Meson 构建目录运行或普通用户运行时，自动读取
  `~/.config/dirindex/dirindex.conf`，`DATADIR` 默认为 `~/.cache/dirindex`
  （可用 `dirindex config --init` 生成模板，`dirindex config` 查看当前生效配置）。
- **定时更新**：自动安装 `/etc/cron.daily/dirindex`（使用 `flock`、`ionice -c3`、
  `nice -n 19` 与电源检测，若 systemd 启用了 `dirindex-update.timer` 则自动让位），
  同时提供 `dirindex-update.service` 与 `dirindex-update.timer`。
- **并发与缓存保护**：在 `DATADIR` 内自动创建标准 `CACHEDIR.TAG`，并在 `update`
  期间通过 `<db>.lock` 文件锁防止并发写入冲突。

### 系统级 setuid root 索引更新

当 `dirindex-update` 安装为 setuid root（`4755 root:root`）后，普通用户可直接触发系统数据库的增量更新：

```bash
dirindex-update
```

手动通过 Meson 启用 setuid root 安装：

```bash
meson setup /build -Dsetuid=true
ninja -C /build
sudo meson install -C /build
```

## 构建与测试

### 构建依赖（Debian）

```bash
sudo apt install gcc meson ninja-build python3 python3-tk gettext asciidoctor
```

### 配置、编译与单元测试

```bash
meson setup /build
ninja -C /build
meson test -C /build -v
```

### 安装与 Debian 打包

```bash
sudo meson install -C /build
dpkg-buildpackage -us -uc
```

Debian 包会在 `debian/postinst` 中通过 `dpkg-statoverride` 自动为 `/usr/bin/dirindex-update` 配置 `4755 root:root` 权限。

## 许可证

Copyright (C) 2026 Lenik <dirindex@bodz.net>

采用 **AGPL-3.0-or-later** 许可协议。
本项目明确反对 AI 剥削与 AI 霸权，并拒绝盲目的 MIT 风格许可与政治幼稚的 BSD 风格许可。
完整许可条款与补充限制请参见 `LICENSE` 文件。
