# 构建安装包

构建环境需要 Python 3.12+、Node.js 24.2+ 和 npm。下载 [Project State Workbench v0.1.1 源码](https://github.com/abcdef-user/project-state-workbench/tree/7b9421a12f259bc08b2400ec9c8c8466589db58e) 并解压。构建会从该源码复制共享状态服务，用它的锁文件安装生产依赖，并把其中的 `cross-spawn` 固定到 7.1.2。

```sh
python installer/build.py --shared-state /path/to/project-state-workbench
```

Windows 构建机可同时生成双击安装包。需要 Windows .NET Framework C# 编译器、[Python 3.14.10 x64 嵌入版](https://www.python.org/downloads/release/python-31410/)和 [Node.js 24.18.1 x64 node.exe](https://nodejs.org/dist/v24.18.1/win-x64/node.exe)，以及 [Node.js 许可文件](https://github.com/nodejs/node/blob/v24.18.1/LICENSE)。脚本会核验两个运行时的 SHA-256。

```powershell
python installer/build.py --shared-state .\project-state-workbench --python-zip .\python-3.14.10-embed-amd64.zip --node .\node.exe --node-license .\LICENSE.node
```

发布产物及各自的校验文件写入 `dist/`。Windows 安装程序未做代码签名。便携包保留生产依赖，由安装机器上的 Node.js 运行。

卸载 Codex 登记时运行 `codex plugin remove research-loop@research-loop` 和 `codex plugin marketplace remove research-loop`。运行目录保存在各项目中，同步安装的数据目录独立于插件缓存，可在需要时另行备份。
