# research_loop

research_loop 让研究在多个独立会话之间继续。每一轮读取原件、检验判断，把证据位置、开放问题和后续工作交给下一轮。你可以在发起对话里查看进展、暂停，或调整下一轮的模型与研究产物。Project Shared State 用于保存交接记录。

## 下载与安装

- **Codex · Windows x64**。先安装 Codex，再双击安装包。重启 Codex，在新对话选择 `research_loop` 或输入 `$research-loop`。[下载 Windows 安装包](https://github.com/abcdef-user/research_loop/releases/download/v0.5.0/research-loop-Setup-v0.5.0-windows-x64.exe)
- **Codex · Linux / WSL**。解压便携包，在解压目录执行 `python3 install.py`，再重启 Codex。需要 Python 3.10+ 和 Node.js 24.2+。[下载便携包](https://github.com/abcdef-user/research_loop/releases/download/v0.5.0/research-loop-v0.5.0-portable.zip)
- **DeepSeek Harness**。解压同一便携包，执行 `python3 install.py --dsh-only`，再按下文配置适配器。[下载便携包](https://github.com/abcdef-user/research_loop/releases/download/v0.5.0/research-loop-v0.5.0-portable.zip)

Windows 安装包内置 Python、Node.js 和共享状态服务，支持按当前用户安装。Windows 安装包未做代码签名。[发布说明与 SHA-256](https://github.com/abcdef-user/research_loop/releases/tag/v0.5.0)

## 在 Codex 对话中使用

在 Windows 或 WSL 的 Codex CLI 里输入 `/skills`，选中 `research-loop`，然后直接输入任务。也可以键入 `$`，从联想列表选择它。工作区明确时，可以直接说“研究一下有限窗里净相消由哪些项贡献，先读已有报告”。

- **看进展。** 在发起任务的对话里看当前在查什么、证据如何改变判断、哪一步卡住了。也可以发“现在查到哪里了？”
- **暂停与继续。** 对话里说“先暂停接力”或“从刚才的发现继续”。若先中断了 Codex 的回复，接着发“暂停接力”，让 Codex 确认工作会话和交接的状态。
- **选工作模型与推理强度。** 启动时先选择完整模型 ID，再从该平台条目支持的档位中选强度。中途说“重选研究模型”或“调整本任务推理强度”，选择从同一任务的下一轮生效。取消时保留当前选择。`/model` 用于选择发起任务的 Codex 对话模型。
- **指定研究产物。** 可以说“每轮给我两个竞争解释、区分它们的证据和原件位置。完整复算写到工作区。”这些要求会随任务传给下一位研究者，也可以在对话中修改。

## 在 DSH 中使用

打开目标工作区，在 DSH 的 `/model` 或输入框的模型选择器里选提供商、型号和推理强度，然后输入 `/research-loop <研究任务>`。每个研究轮由 DSH 创建独立会话，使用发起对话的确切设置。也可以在对话里指定每轮应留下的研究产物。

执行时可以在 DSH 查看子会话活动，也可以在原对话说“先暂停接力”或“继续”。通过同一个模型选择器换模型后，下一次派发使用新的选择。已提交的交接仍在同一个任务里。

## 共享状态与宿主配置

如果当前宿主已有兼容的 Project Shared State，研究接力优先使用它的服务和数据库。否则，安装器使用随包提供的服务和本机用户目录。也可用 `--state-server`、`--state-root` 和 `--node` 显式指定运行配置。

从源码接入 Codex 时，先安装 Project Shared State 0.5.x、Python 3.10+ 和 Node.js 24.2+。然后在源码目录注册本地 marketplace。

```text
codex plugin marketplace add .
codex plugin add research-loop@research-loop-local
```

DSH 的 `--dsh-only` 安装会输出 `plugin` 和 `python` 的绝对路径。把该插件目录下的 `dsh/research-loop.mjs` 加到 Web 或 Desktop 的 profile 配置中，并填入相应文件 URL 和 Python 可执行文件。可选配置 `project` 用于选择项目标识，默认是 `review`。

```yaml
- insert:
    - id: research-loop
      name: 'file:///path/to/plugin/dsh/research-loop.mjs'
      config:
        python: '/path/to/python3'
        project: review
```

## 运行器入口

下面的命令可以用于维护和诊断。预览会读取共享状态并保存本地检查点，模型调用数为零。`--source` 可以重复给出，适合保留较旧的原件入口。

```text
python -B scripts/research_loop.py start --workspace "<已有的研究目录>" --goal "比较两种解释并登记可核对的证据" --dry-run
```

预览返回的 `run` 是运行目录，默认在工作区 `.research-loop/<运行 ID>`。用返回的绝对路径替换下列示例里的占位文本。需要直接启动时，从上面的命令省略 `--dry-run`。运行器接受终端中断，随后可从已保存的检查点恢复。

```bash
python -B scripts/research_loop.py view --run '<运行目录>'
python -B scripts/research_loop.py status --run '<运行目录>'
python -B scripts/research_loop.py resume --run '<运行目录>'
```

- **并发**每次 `start` 创建一次独立指派。任务内逐轮接力，同时最多运行一个 Codex 研究或评审会话。每个任务持有自己的锁，同一共享项目里的其他任务可以同时运行。
- **模型与强度**在 `start` 或 `resume` 加 `--model '<模型 ID>'` 与 `--reasoning-effort '<档位>'`。选择保存在同一个任务里，用于之后的研究和评审派发。`--reasoning-effort default` 使用当前宿主的推理配置。
- **产物要求**`start` 或 `resume` 的 `--deliverable '<要求>'` 会将要求写进各轮工作上下文。
- **运行限制**新任务默认没有轮数、运行时长、单轮时长、工具调用数和 token 门槛。命令行显式传入 `--rounds`、`--seconds`、`--round-seconds`、`--tool-limit` 或 `--max-tokens` 时，才启用对应限制。恢复读取检查点中保存的设置。
- **接入对话**`start --one-round` 或 `resume --one-round` 在至多发布一轮交接后返回。`status` 提供本轮问题、工具活动和最后一个发现。`pause --run` 请求结束该任务的活动工作会话，已得到的完整交接仍可发布。
- **排错**优先看状态里的 `reason`，再按需查看本轮 `attempt-*/stderr.log` 和 `events.jsonl`。限流、额度和认证错误暂停。若前一轮可能已读写或启动计算，检查现场后可用 `resume --retry-round` 授权后续派发，原尝试保留用于溯源。
- **收束**输出区分研究者主动结束、研究阻塞、预算停止和可恢复暂停。需要改研究目标或补充原件的长期接力，可以在同一共享项目启动新一段运行。

## 验证与维护

在 Windows 和 WSL 可运行 `python -B -m unittest discover -s tests -v`。集成测试使用临时共享库和模拟工作会话。DSH 入口另用 `node --test tests/test_dsh.mjs` 验证。另一共享状态服务的位置可用 `RESEARCH_LOOP_TEST_SERVER` 指定。

[设计说明](DESIGN.md)记录接力的研究目的、工作方式。[构建安装包](installer/README.md)。
