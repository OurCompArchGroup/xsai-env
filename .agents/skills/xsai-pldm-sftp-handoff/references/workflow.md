# 远端部署与使用说明

## 1. 启动监听器

在 node011 上，将 `scripts/xsai_upload_watcher.py` 保存为
`~/xsai_upload_watcher.py`。运行环境为 Python 3.6.8、Bash、GNU tar、zstd、
make 和 PLDM 工具。监听目录应与 SFTP 上传目录对应。

```bash
nohup python3.6 -u ~/xsai_upload_watcher.py \
  > ~/xsai_watcher.log 2>&1 &
echo $! > ~/xsai_watcher.pid
```

监听器默认每 10 秒扫描一次 `~`，串行执行解压和编译。常用选项：

| 参数 | 作用 |
| --- | --- |
| `--home PATH` | 设置监听与解压目录，默认 `~` |
| `--env-script PATH` | 设置环境脚本，默认 `/nfs/home/wangkaifan/pldm-env.sh` |
| `--interval SECONDS` | 设置扫描间隔，默认 10 秒 |
| `--max-unpacked-gib SIZE` | 设置解压大小上限，默认 100 GiB |
| `--allow-empty-marker` | 兼容人工 `touch` 创建的空标记；默认使用 JSON 标记 |

## 2. 本地上传

在仓库根目录运行，文件名示例为 `XSAI-1111-abcdef.tar.zst`：

```bash
python3 .agents/skills/xsai-pldm-sftp-handoff/scripts/upload_xsai.py \
  XSAI-1111-abcdef.tar.zst
```

工具使用 SFTP 非交互认证，依次上传：

```text
XSAI-1111-abcdef.tar.zst
XSAI-1111-abcdef.upload.done
```

`.upload.done` 是工具自动生成的一行 JSON，以换行结束，包含 `version`、
`archive`、`size` 和 `sha256`。上传成功后，本地生成
`XSAI-1111-abcdef.tar.zst.upload.receipt.json`。

使用 `--dry-run` 预览；通过 `--destination` 和 `--remote-dir` 可调整服务器与目录，
默认服务器为 `chenxi@172.18.10.199`，默认目录为 `.`。

## 3. 自动解压与编译

监听器领取 `.upload.done` 后，将其改为 `.upload.processing`，校验压缩包，
通过 `zstd -d -c | tar -xf -` 流式解压，再将顶层 `XSAI` 目录重命名为
`XSAI-1111-abcdef`。本地 Verilator 链接 `XSAI/build/emu` 不解出。

随后在同一个 Bash 中加载环境并执行编译：

```bash
source /nfs/home/wangkaifan/pldm-env.sh
cd ~/XSAI-1111-abcdef
export NOOP_HOME="$PWD"
make pldm-build CONFIG=MinimalMatrixConfig LLC=OpenLLC PLDM=1 \
  WITH_CHISELDB=0 WITH_CONSTANTIN=0 FPGA=1 \
  DISABLE_DIFFTEST_RAM_DPIC=1 SYNTHESIS=1
```

校验或解压失败生成 `.unzip.failed`；环境加载或编译失败生成 `.compile.failed`；
编译命令返回 0 则生成 `.compile.done`。结果写入后删除 `.upload.processing`，
继续监听下一份任务。每次任务的输出保存在 `.compile.log`。

## 4. 查看状态与日志

上传完成后，本地对话立即查询一次，之后每隔 10 分钟（600 秒）查询一次。
每次使用本次任务的名称；以下以 `XSAI-1111-abcdef` 为例，`-ls` 允许单个文件
不存在时继续查询。自定义了 `--remote-dir` 时，在各文件名前加上对应目录：

```bash
sftp -oBatchMode=yes -b - chenxi@172.18.10.199 <<'SFTP'
-ls -l "XSAI-1111-abcdef.upload.done"
-ls -l "XSAI-1111-abcdef.upload.processing"
-ls -l "XSAI-1111-abcdef.unzip.failed"
-ls -l "XSAI-1111-abcdef.compile.failed"
-ls -l "XSAI-1111-abcdef.compile.done"
SFTP
```

以实际列出的结果文件判断任务状态；本地上传回执只表示上传完成。
轮询流程：

1. `.compile.done` 出现：通知编译成功并结束。
2. `.unzip.failed` 或 `.compile.failed` 出现：通知解压或编译失败并结束。
3. 其余情况等待 600 秒，再执行同一查询。`.upload.processing` 表示已领取，可能仍在运行或中断待处理。
4. 状态变化时简要通知；状态不变时安静等待。连接查询失败时报告查询异常；多个终态同时出现时报告状态冲突，等待用户处理。

在当前对话中使用等待工具（例如 `clock.sleep` 的 `duration_ms=600000`）
间隔查询，不依赖已结束对话自行唤醒。用户要求停止或指定等待时限到达时，
报告最后一次状态并结束。

远端查看日志：

```bash
tail -f ~/xsai_watcher.log
tail -f ~/XSAI-1111-abcdef.compile.log
```

## 5. 重试任务

同名结果或 `.upload.processing` 已存在时，监听器跳过重复触发。
重试由远端人员先结束该任务的遗留进程，归档旧目录、日志和状态文件，
再由本地重新上传。使用本地上传工具重试时，同时归档旧的上传回执。

## 6. 离线测试

在仓库根目录执行：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 \
  .agents/skills/xsai-pldm-sftp-handoff/scripts/test_handoff.py -v
```

测试使用临时项目及模拟或本机 SFTP，不需要 EDA 环境或网络上传。
