# Research Loop

在 Codex 或 DeepSeek Harness 中接续研究，保留每轮的判断、证据和原始工作记录。

## 下载与安装

**[下载 Windows x64 安装包](https://github.com/abcdef-user/research_loop/releases/download/v0.6.4/research-loop-Setup-v0.6.4-windows-x64.exe)** · **[下载便携 ZIP](https://github.com/abcdef-user/research_loop/releases/download/v0.6.4/research-loop-v0.6.4-portable.zip)** · [最新发布与 SHA-256](https://github.com/abcdef-user/research_loop/releases/latest)

| 环境 | 安装步骤 |
| --- | --- |
| **Codex · Windows x64** | 先安装 Codex。下载并双击 `.exe`，按提示安装，重启 Codex。以当前用户安装，包内含 Python、Node.js 和共享状态服务。安装程序未签名。 |
| **Codex · Linux / WSL** | 解压便携包，在解压目录运行 `python3 install.py`，然后重启 Codex。需要 Python 3.10+ 和 Node.js 24.2+。 |
| **DeepSeek Harness** | 解压便携包，在解压目录运行 `python3 install.py --dsh-only`（Windows 用 `python`），然后配置下文的 DSH 适配器和共享状态。需要 Python 3.10+ 和 Node.js 24.2+。 |

## 每轮怎样派发

- **从项目出发。** 起始问题可留空。新一轮会重新读取共享项目，整理项目入口、近期判断和相关证据。上一轮建议是本轮可采用、修订或搁置的线索。
- **按需查阅交接。** 派发提示附上上一轮发现的首句、证据位置和建议追问的理由。完整解释和证据可从本轮输入记录查阅。按上一轮建议检索到的材料另有文件入口，近期判断正文可按 ID 到共享状态查阅。
- **接着做或换一个会话。** 研究和评审各有工作会话。同一角色和模型设置下，一个工作会话最多派发三轮，检测到上下文压缩时提前轮换。新会话用项目资料和已发布的交接接续。
- **把变化带进下一轮。** 复用会话时，派发携带新的用户想法和变更过的材料或交付要求。可在本机历史里查看每轮实际收到的提示。

## Codex · Windows / WSL

在 Codex 新对话选择 `research_loop`，或输入 `$research-loop:research-loop`。确认研究工作区和操作范围后，可以给一个起始问题，也可以直接从项目开始。选择器先选完整模型 ID，再选推理强度。独立控制器在后台推进，启动时返回运行目录。换模型设置或调整产物要求时，在同一目录恢复。

安装仓库中的独立插件 [研究控制台](https://github.com/abcdef-user/research_loop/blob/v0.6.4/research-control/README.md) 后，可以在 Codex 或 DSH 内打开本地网页，从网页启动和控制研究，并按轮查看原始对话、工具活动及逐请求用量。

在 Research Loop 源码目录运行历史浏览器，传入要查看的研究工作区。安装包用户也可用安装回执里 `plugin` 目录下的 `scripts/research_loop.py`。使用编号打开任务，输入轮号或 `轮号 尝试号`。任务页按 `n` 提交想法。下一次派发读取新想法，交接发布后记为已处理。活动中的轮次也能打开。

```powershell
python -B scripts/research_loop.py browse --workspace "<研究工作区>"
```

```bash
python3 -B scripts/research_loop.py browse --workspace '<研究工作区>'
```

Codex 桌面端可把已有工作会话收在同一个原生历史分组。在保存这些会话的 Windows 或 WSL 终端运行 `python -B scripts/research_loop.py sidebar --run <任务目录>`，WSL 使用 `python3`。然后在使用该 Codex 历史库的桌面端展开 **研究接力 · 任务名称 · 任务短 ID**。同一工作会话只登记一次。登记只调用本地会话与分组接口，新工作会话创建后可再次登记。Windows 原生 Codex 和 WSL 通常各自保存历史，桌面端的代理环境应与研究会话所在环境对应。

在 Codex CLI 中，`codex resume --include-non-interactive` 会列出后台会话，选中后按 `Ctrl+T` 预览整段。用 `browse --run <任务目录>` 直接进入指定任务，查看单轮提示、原始会话中的轮次 ID 和行号、逐次请求用量。留给下一轮的想法仍在任务页按 `n` 提交。桌面侧栏打开整段工作会话，单轮定位和想法提交走终端浏览器。

## DSH · Desktop / Web

在启用了共享状态的 DSH 会话中选提供商、模型和强度，输入 `/research-loop` 启动。命令后可加起始问题。下列命令由适配器直接执行。

| 命令 | 用途 |
| --- | --- |
| `/research-loop-history` | 列任务。加任务 ID 列轮次，再加轮号展开交接 |
| `/research-loop-record <任务ID> <轮号>` | 显示实际输入、活动和逐请求用量。末尾可追加尝试号 |
| `/research-loop-note <任务ID> <想法>` | 把想法交给后续轮次 |
| `/research-loop-status <任务ID>` | 查看当前进度 |
| `/research-loop-pause <任务ID>` | 请求暂停 |
| `/research-loop-resume <任务ID>` | 使用当前选择的提供商、模型和强度继续。检查过中断轮后可追加 `--retry-round` |

后台控制器随 DSH 服务运行。DSH 重启后可从原对话恢复。

## 核对 token

`record --run <任务目录> --round <轮号> [--attempt 尝试号] [--text]` 可以查询本轮。输入含该请求携带的上下文。DSH 同时保留适配器的原始输入字段，并在原始字段按缓存分项计数时据可用的总量还原完整输入。输出、推理和缓存读写使用宿主上报字段。每条记录有来源和定位，字段缺失时显示为未上报。尝试结束后在对应目录保存 `usage.json`，运行中的查询读取宿主实时日志。累计用量是已观测请求的加总，上下文窗口是模型路由报告的容量。旧任务可使用旧版快照或整轮汇总，记录注明所用来源。

## 共享状态与宿主配置

控制器在派发前读取共享状态，核对上一轮已发布的交接，并将相关证据和原件入口交给工作会话。工作会话可直接用宿主的共享状态工具核对或登记。交接记录已形成的判断和证据，可以暂留下一问题。研究的完整分析、计算和材料保存在原件。

如果当前宿主已有兼容的 Project Shared State，研究接力优先使用它的服务和数据库。否则，安装器使用随包提供的服务和本机用户目录。也可用 `--state-server`、`--state-root` 和 `--node` 显式指定运行配置。

从源码接入 Codex 时，先安装 Project Shared State 0.5.x、Python 3.10+ 和 Node.js 24.2+。然后在源码目录注册本地 marketplace。

```text
codex plugin marketplace add .
codex plugin add research-loop@research-loop-local
```

DSH 的 `--dsh-only` 安装会输出 `plugin` 和 `python` 的绝对路径。把该插件目录下的 `dsh/research-loop.mjs` 加到 Web 或 Desktop 的 profile 配置中，并填入相应文件 URL 和 Python 可执行文件。可选配置 `project` 用于选择项目标识，默认是 `review`。

同时在同一 profile 安装 [Project Shared State 的 DSH 适配器](https://github.com/abcdef-user/project-shared-state/tree/main/dsh)。将其 `dataRoot` 指向 Research Loop 使用的共享状态目录。使用随包服务时，取安装回执的 `state_root`。配置后重启 DSH，在发起接力的会话运行 `/shared on`，确认共享状态工具已启用。使用独立工作会话时，该 profile 也须向工作会话提供共享状态工具。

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
python -B scripts/research_loop.py start --workspace "<已有的研究目录>" --dry-run
```

预览返回的 `run` 是运行目录，默认在工作区 `.research-loop/<运行 ID>`。用返回的绝对路径替换下列示例里的占位文本。直接启动时省略 `--dry-run`。可追加 `--starting-question "<起始问题>"`，旧命令中的 `--goal` 也可继续使用。运行器接受终端中断，随后可从已保存的检查点恢复。

```bash
python -B scripts/research_loop.py view --run '<运行目录>'
python -B scripts/research_loop.py status --run '<运行目录>'
python -B scripts/research_loop.py history --workspace '<研究工作区>' --text
python -B scripts/research_loop.py history --run '<运行目录>' --text
python -B scripts/research_loop.py history --run '<运行目录>' --round 2 --text
python -B scripts/research_loop.py resume --run '<运行目录>'
```

- **并发**每次 `start` 创建一段独立运行。运行内逐轮接力，同时最多运行一个研究或评审会话。每段运行持有自己的锁，同一共享项目里的其他运行可以同时推进。
- **模型与强度**在 `start` 或 `resume` 加 `--model '<模型 ID>'` 与 `--reasoning-effort '<档位>'`。选择保存在同一个任务里，用于之后的研究和评审派发。`--reasoning-effort default` 使用当前宿主的推理配置。
- **产物要求**`start` 或 `resume` 的 `--deliverable '<要求>'` 会将要求写进各轮工作上下文。
- **运行限制**新任务默认没有轮数、运行时长、单轮时长、工具调用数和 token 门槛。命令行显式传入 `--rounds`、`--seconds`、`--round-seconds`、`--tool-limit` 或 `--max-tokens` 时，才启用对应限制。恢复读取检查点中保存的设置。
- **运行控制** `start --background` 或 `resume --background` 启动后台控制器。调试时可用 `--one-round` 只运行到一轮交接。`status` 提供本轮问题、工具活动和最后一个发现。`pause --run` 请求结束该任务的活动工作会话，已得到的完整交接仍可发布。
- **历史**`history` 读取工作区的默认任务目录或显式给定的运行目录。`--page` 翻阅较早的记录。查询沿用现有运行留下的交接文件，无需迁移或调用工作模型。
- **排错**优先看状态里的 `reason`，再按需查看本轮 `attempt-*/stderr.log` 和 `events.jsonl`。限流、额度和认证错误暂停。若前一轮可能已读写或启动计算，检查现场后可用 `resume --retry-round` 授权后续派发，原尝试保留用于溯源。
- **收束**输出区分研究者主动结束、研究阻塞、预算停止和可恢复暂停。需要改研究目标或补充原件的长期接力，可以在同一共享项目启动新一段运行。

## 验证与维护

在 Windows 和 WSL 可运行 `python -B -m unittest discover -s tests -v`。集成测试使用临时共享库和模拟工作会话。DSH 入口另用 `node --test tests/test_dsh.mjs` 验证。另一共享状态服务的位置可用 `RESEARCH_LOOP_TEST_SERVER` 指定。

[设计说明](DESIGN.md)记录接力的研究目的、工作方式。[构建安装包](installer/README.md)。
