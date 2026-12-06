# 研究控制台

独立的 Codex 和 DSH 插件，在浏览器管理 Research Loop 的本地任务。页面读取运行目录和该宿主保存的原始会话，查看历史无需调用模型。

## Windows 双击打开

双击仓库根目录的 [`Open-Research-Control.cmd`](../Open-Research-Control.cmd)，打开跨工作区的研究总览。总览按项目工作台的工作区登记发现已有 Windows 和 WSL 研究运行，按工作区分组，并可按任务名、工作区或宿主搜索。点击任务后到其原宿主的控制台查看轮次和原始对话。工作区路径和来源显示在列表中。

启动器会复用可用的网页服务。把研究工作区的文件夹拖到启动器上，可以直接进入该工作区。要开始一段研究，先打开所属工作区，再用页面上的「开始研究」。

## 在 Codex 打开

在仓库根目录执行以下命令登记控制台插件，重启 Codex 后在新对话中使用。

```text
codex plugin marketplace add ./research-control
codex plugin add research-control@research-control-local
```

安装「研究控制台」后，在研究项目里选择 `$research-control:research-control`，说「打开研究控制台」。已知任务时可说「打开这次研究的控制台」。入口会返回可点击的本机链接。页面默认显示当前工作区的任务，支持启动、暂停、继续、结束和补充想法。

开始研究时可以填写起始问题，也可以留空，让第一轮研究从共享项目和已有原件出发。

「继续」遇到中断轮时会要求先确认可能已经发生的文件修改或命令。已发送的想法在后续轮次收到时更新状态。历史任务只保存了部分记录时，页面会展示已有内容。

## 在 DSH 打开

在 DSH 的 Desktop 或 Web profile 中注册独立模块 `dsh/research-control.mjs`。插件源码与 Research Loop 同目录布局时会自动找到其 DSH 适配器，独立部署时可在插件配置的 `relay` 项传入 Research Loop 的 `dsh/research-loop.mjs` 的绝对路径。执行应用内的 `/research-control` 得到网页链接。网页使用该 DSH 对话选定的提供商、模型和推理强度。若 DSH 服务重启，从原 DSH 对话再次打开，恢复该对话的控制入口。

Windows 和 WSL 各自在运行所在的宿主启动页面。目录之外的宿主历史需从保存它的环境打开。网页服务使用本机回环地址。
