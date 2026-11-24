---
name: xsai-pldm-sftp-handoff
description: 从本地生成 XSAI Palladium RTL，通过 SFTP 上传到远端，自动解压并启动 PLDM 编译时使用。
---

# XSAI PLDM SFTP 交接流程

流程：本地生成 RTL → 打包整个 XSAI → 上传压缩包及完成标记 → 远端自动解压和编译 → 本地对话每 10 分钟查询结果。

## 1. 生成 RTL 并打包

在仓库根目录使用 Bash 执行。日期采用上海时区，提交 ID 为 XSAI 当前提交的六位缩写。
`-B` 使 RTL 按本次配置重新生成。

```bash
set -euo pipefail
source env.sh
flags=(CONFIG=MinimalMatrixConfig LLC=OpenLLC PLDM=1 \
  WITH_CHISELDB=0 WITH_CONSTANTIN=0 FPGA=1 \
  DISABLE_DIFFTEST_RAM_DPIC=1 SYNTHESIS=1)
make -C XSAI -B sim-verilog "${flags[@]}"
test -s XSAI/build/rtl/SimTop.sv
day=$(TZ=Asia/Shanghai date +%m%d)
commit=$(git -C XSAI rev-parse --short=6 HEAD)
archive="XSAI-${day}-${commit}.tar.zst"
test ! -e "$archive"
tar -I 'zstd -T8 -1' -cvf "$archive" XSAI
zstd -t "$archive"
```

已有对应配置的压缩包时，直接进入上传步骤。

## 2. 上传并触发编译

远端先按 [部署与使用说明](references/workflow.md) 在 node011 启动监听器。
本地执行：

```bash
python3 .agents/skills/xsai-pldm-sftp-handoff/scripts/upload_xsai.py \
  "$archive"
```

上传工具先传 `.tar.zst`，再传同名前缀的 `.upload.done`，后者触发远端处理。
工具自动生成包含文件名、大小和 SHA-256 的 JSON 标记，以及本地上传回执
`<archive>.upload.receipt.json`。

- `--destination` 默认 `chenxi@172.18.10.199`。
- `--remote-dir` 默认 `.`，对应远端监听目录。
- `--dry-run` 预览上传命令，不实际传送。

## 3. 每 10 分钟查询结果

上传完成后，在当前本地对话中立即通过 SFTP `ls` 查询一次本次任务的状态，
随后每隔 10 分钟（600 秒）查询一次，直到出现成功或失败结果。
使用本次上传的任务前缀、服务器和远端目录，查询命令见
[references/workflow.md](references/workflow.md)。

| 后缀 | 状态 |
| --- | --- |
| `.upload.done` | 等待处理 |
| `.upload.processing` | 已领取任务；中断后也会保留 |
| `.unzip.failed` | 校验或解压失败 |
| `.compile.failed` | 环境加载或编译失败 |
| `.compile.done` | 编译命令成功返回 |

- 出现 `.compile.done`：通知用户“远端编译成功”，结束轮询。
- 出现 `.unzip.failed` 或 `.compile.failed`：通知用户对应失败阶段，结束轮询。
- 只有等待或处理中标记，或暂时没有状态文件：等待 600 秒后继续查询；状态未变化时保持安静。
- 状态变化时简要告知用户；查询连接失败或结果冲突时报告具体情况，不作为编译失败结果。

轮询在当前对话执行期间持续等待和查询，不在上传后直接结束对话并声称会后台检查。
用户要求停止或达到用户指定的等待时限时，报告最后一次状态并结束轮询。

远端部署、日志查看与任务重试步骤见 [references/workflow.md](references/workflow.md)。
