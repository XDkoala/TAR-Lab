# 本机离线时继续开发实验

对主 Agent 说“我要关本机，请交接剩余开发实验，云机保持开机”。本机须在线到平台取得远端进程回执。主 Agent 负责选择计划、检查已完成任务并派发。工单执行过程不需要上传模型账号或 SSH 私钥。

## 何时可以关闭本机

请等聊天框出现“云端离线交接成功”。内核核对作业、进度文件和分片进程后，直接在主 Agent 对话中写入确认消息，并通过已配置的邮箱发送同一条通知。这个过程无需调用模型。仅提交调度单或取得授权时，请保持本机在线。

每张调度单只发一次交接确认。切换分片、重连或重启不会重发。升级前漏发的确认仅在重新核实作业仍在运行时补发。邮件发送失败时聊天记录仍然有效，平台会显示失败原因。为避免重复投递，平台不会自动重发这封邮件。

## 使用条件

- 项目处于全自主模式，实验阶段已获准，没有待处理审批或未完成工单。当前仅有一张已打开的开发租约，机器配置为 `always_on`，无自动关机看门狗。
- 云端工作目录已经部署开发脚本、数据和运行环境。云端有 Python 3.11 或更高版本，且只有一张空闲 GPU。
- 主 Agent 独立发出一个 `kind=offline`、`role=engineer`、`compute=remote`、`stage=experiment` 的调度决定。`task_dir` 指向工作区下的派发表。`inputs` 按顺序列出要接续的分片 ID。控制器只会执行已登记的开发分片协议。每片独立限时，最多 90 分钟。
- 平台把当前租约剩余费用计入预算预留，按现有租约记账，不叠加一笔相同的费用。遇到时间不足、启动失败或结果校验失败时，队列停止派发，实例保持开机。需要继续试跑时，先核对已完成分片和未完成的现场。

## 派发表约定

派发表为工作区 `results/` 内的 JSON，字段有 `schema_version=1`、`scope=development`（也兼容 `development_full_entry_rehearsal`）、`host`、`remote_workspace`、`fixed_inputs`、`queue`。

`fixed_inputs` 给出 `schedule_path`、`schedule_sha256` 和 `workspace_sha256`（相对路径到 SHA-256 的映射，必须包含同目录的 batch.sh，以及运行所需的代码和固定输入）。调度表和派发表 scope 相同，给出 `window_seconds` 和 `shards[分片 ID].minimum_remaining_seconds`。

每个 queue 元素给出 `shard`、`first_run_id`、`first_run_path`、`receipt_path`、`minimum_remaining_seconds` 和固定的 `run_argv_template`。最后一项为 `["results/计划目录/batch.sh","run","分片 ID","{run_id}","--deadline-epoch","{deadline_epoch}"]`。脚本须自行清理子任务、验收并生成收据。每片的输出目录以运行 ID 命名，内含 `entry/sha256sums.txt`。收据文件名为分片 ID 加 .json，包含 `status=accepted`、`shard`、`run_id`、`schedule_sha256` 和 `sha256sums_sha256`。

## 回收

如果派发表声明 `archive.accept_argv_template` 为 `["results/计划目录/batch.sh","accept","{shard}","{run_id}"]`，平台将云端收据单独归档到 `results/offline-ledger/作业号/receipts/`。队列结束后主 Agent 安排本地工程师工单复算并比对收据。云端成功和本机验收分开记录，复算前不能用云端收据替代本地验收。

本机项目服务启动后先检查账本的 offline.authorized。只要委托未核销，就不会并行派发另一张实验工单。云端在 results/offline-ledger/作业号 下原子更新 progress.json，保存每片的起止、进程、退出状态、文件摘要和日志。本机完成逐片核对后写入 offline.received，全部对账后写入 offline.finished。连接失败或文件冲突时保留现场，重试对账。在线时请求暂停会阻止下一片启动，当前分片自然收尾。离线期间无法即时传达新指令。
