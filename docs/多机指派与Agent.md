# 多机指派与 Agent

一个扫描器充当协调端，负责读表、复核发布、分配任务和回写。每台执行电脑主动拉取任务，在自己的固定 Git 基线创建工作树和会话。两种角色可以在同一台电脑运行。单机项目无需启用这一套配置。

## 指派规则

两张原表都要增加 `指定电脑`、`指定 Agent` 两个可空单选列。建议用登记的别名预先设置选项。两列都参与发布版本核对，改派后要重新发布。`Codex 派单` 仍然决定组件范围。选择电脑或程序不会授予写权限。

| 指定电脑 | 指定 Agent | 结果 |
| --- | --- | --- |
| 空 | 空 | 符合权限、实际能力和名额限制的在线执行端先到先领 |
| 开发机 B | 空 | 只允许 B，离线时显示“等待开发机 B 上线” |
| 空 | 评审助手 | 只允许能提供此 Agent 和对应能力的电脑 |
| 开发机 B | 评审助手 | 两项都必须匹配，能力冲突时提示核对指派 |

能力取协调端许可、执行端配置和本机已启用程序的交集。`review` 只读评审，`execute` 明确授权的实施，`simple` 确定性文案修正，`accept` 独立验收。后两项仅供原生 Codex。无立即执行授权的验收评审还要有 `review`。每台机器 1 至 10 个名额，整个项目最多同时 10 个普通任务和 1 个独立验收任务。

## 首次部署

开始前准备独立的业务项目目录和相同的固定版本。按[表格配置](飞书表格配置.md)准备两张表，首次绑定时不能有已发布的行。已有单机台账请保留原实例，参见[迁移说明](运行与迁移.md)。以下命令在桥接仓库执行，Mac 将 `python` 换成 `python3.12`。所有示例名称、路径和版本都需按本机替换。

### 1. 各执行端在本机生成独立凭据

先在本机私有目录准备凭据，再填写配置。示例使用当前用户的主目录。

```powershell
python -B -X utf8 scripts/bridge_fleet.py key "$HOME/bridge-b.token"
```

命令只显示 `tokenHash`。把摘要交给协调端，令牌文件留在 B 上。每台电脑各生成一次。命令不会覆盖同名文件。仅授权当前用户访问凭据目录，避免把令牌放进代码、命令参数、飞书或聊天记录。

### 2. 配置唯一协调端

在扫描器的 `bridge.local.json` 保留 `project`、`targets`、映射等字段，合入下列配置。`tokenHash` 要换成上一步输出的 64 位小写十六进制值。

```json
{
  "coordinator": {
    "projectId": "example",
    "bind": "192.0.2.10",
    "port": 9443,
    "certFile": "/private/bridge/server.pem",
    "keyFile": "/private/bridge/server.key",
    "devices": {
      "开发机 B": {
        "tokenHash": "替换为开发机 B 的摘要",
        "slots": 2,
        "agents": {
          "Codex": ["review", "execute", "simple"],
          "评审助手": ["review"]
        }
      }
    }
  }
}
```

使用能被执行端验证且匹配主机名的 TLS 证书，私钥只在协调端。`bind` 填实际监听地址，限制网络范围。跨机拒绝明文 HTTP。仅在同机测试时可以把 `bind` 和执行端地址分别改为 `127.0.0.1` 和 `http://127.0.0.1:9443`，并同时移除证书、私钥与客户端 `caFile`。程序不关闭证书校验、不跟随重定向。

```text
python -B -X utf8 scripts/feishu_dispatch.py configure --repos "/path/to/baseline" --index <固定提交>
python -B -X utf8 scripts/feishu_dispatch.py check
python -B -X utf8 scripts/bridge_service.py start
python -B -X utf8 scripts/bridge_service.py status
```

纯协调端无需提供 `--owner` 和 `--accept`。如果启用了 AI 补全或任务建议，还要在协调端提供可用的本机 Codex。需要更多电脑时在 `devices` 中增加独立设备条目并重启协调端。

### 3. 配置执行端

在 B 的 `bridge.local.json` 填本机项目、映射和下列 `worker` 配置。仅执行任务的机器可以省略 `targets`、`links` 及 `coordinator`，不要配置 `autoFill`。同机运行两种角色时在同一份配置中同时保留 `coordinator` 和 `worker`。

```json
{
  "project": "D:/projects/example-product",
  "worker": {
    "projectId": "example",
    "device": "开发机 B",
    "url": "https://bridge.example.invalid:9443",
    "tokenFile": "C:/Users/example/bridge-b.token",
    "caFile": "C:/Users/example/bridge-ca.pem",
    "slots": 2,
    "agents": {
      "Codex": ["review", "execute", "simple"],
      "评审助手": ["review"]
    }
  }
}
```

若使用系统已信任的 CA，省略 `caFile`。两个角色的 `projectId`、固定提交、组件范围和路径、`repositories`、`worktreePrefix`、`documents`、`taskPolicy` 和 `gitProgress.branches` 要一致。使用同一个项目示例时也要复制这些项目级字段。设备上的绝对路径可以不同。指纹不匹配会拒绝任务。

```text
python -B -X utf8 scripts/bridge_worker.py configure --repos "/path/to/baseline" --index <固定提交> --owner <本机协调会话UUID>
python -B -X utf8 scripts/bridge_worker.py check
python -B -X utf8 scripts/bridge_service.py start --role worker
python -B -X utf8 scripts/bridge_service.py status --role worker
python -B -X utf8 scripts/bridge_service.py stop --role worker
```

`configure` 只执行一次。只配置 ACP 时可去掉 `--owner`。有 `accept` 权限时先按 [README](../README.md) 准备该机器的独立验收批次，并在执行端配置命令中加 `--accept <批次>`。`check` 只核对本机。实际连通性看启动后的执行端状态，以及协调端下一轮状态中的 `devices`，包含在线状态、忙碌数、空闲名额与实际能力。

### 4. 可选的本机 ACP Agent

[ACP v1](https://agentclientprotocol.com/protocol/v1/initialization) 负责协商和会话通信。需要在执行端使用[标准输入输出](https://agentclientprotocol.com/protocol/v1/transports)启动可信的本机程序，凭据由程序自身的登录机制管理。登记表存放在本机运行目录的 `agents.json`。不在参数中传密钥。Windows 直接提供原生 `.exe`，固定参数可重复传 `--arg`，以短横开头的参数使用 `--arg=...`。

```text
python -B -X utf8 scripts/bridge_agents.py register 评审助手 /absolute/path/to/isolated-launcher --arg acp --mode plan --isolated-read-only
python -B -X utf8 scripts/bridge_agents.py check 评审助手
python -B -X utf8 scripts/bridge_agents.py enable 评审助手
python -B -X utf8 scripts/bridge_agents.py list
python -B -X utf8 scripts/bridge_agents.py disable 评审助手
```

- 只读接入要求可信的本机隔离环境确实限制写操作，并提供可核对的评审模式。`--isolated-read-only` 表示操作者已独立验证这一点。ACP 权限回调和 `plan` 模式本身不能证明系统级隔离。无法保证时请保留原生只读评审。
- 对明确授权的实施，单独登记实施程序，例如 `register 实施助手 /absolute/path/to/trusted-launcher --arg acp --mode build --allow-execute`，在两侧 `agents` 增加 `"实施助手": ["execute"]`。通过受信任的本机启动器限制工作目录、凭据和网络。桥接拒绝工具提权及客户端读写、终端请求，第三方程序自身的权限由宿主控制。
- 检查会启动真实本机程序，协商协议并在临时目录尝试打开空白会话。需要登录时先完成本机认证。`--model provider/model` 可要求 [会话配置](https://agentclientprotocol.com/protocol/v1/session-config-options) 确认特定模型，确认前不发任务。二进制或固定参数更新后，先停用，再加 `--replace` 重新登记、检查、启用。
- 会话重用按 [loadSession 能力](https://agentclientprotocol.com/protocol/v1/session-setup)执行。原生 Codex 回写桌面链接。ACP 仅显示电脑、Agent、阶段与下一步，清理旧的桌面链接。完整交接摘要只在原执行端查看。

## 断线、改派与回执

协调端 `fleet.sqlite3` 保留预约和开工事实。执行端约每 8 秒轮询。45 秒没有心跳就视为离线。预约在 60 秒后可以释放。发出开工许可前重读发布、身份和指派，并在事务中复核预约。开工后失联 120 秒会转入“结果不明”，不会自动转派。凭据匹配的原执行端可以补送确定的结果。服务时钟回拨也会保守地重新核对。

| 情况 | 操作 |
| --- | --- |
| 尚未开工，需要改派 | 先撤回，修改指派，再重新发布 |
| 已开始，想中断 | 在执行端用 `bridge_worker.py cancel <完整版本>`。等待原会话和回执确认中断 |
| 原执行端断线且结果不明 | 用 `bridge_fleet.py list` 查版本，回原电脑核对进程、会话、工作树和提交。未确认停止时不要交接 |
| 已确认停止，需要换设备或 Agent | 先保存并交接改动，在协调端执行 `bridge_fleet.py handoff <原完整版本> --confirmed-stopped`。核对新的指派和版本。交接操作不会自动搬运未提交文件 |
| ACP 无法加载旧会话 | 在执行端用 `bridge_worker.py summary <待交接版本>` 核对摘要。决定另开时执行 `bridge_worker.py new-session <待交接版本> --confirmed-stopped`，再重新发布 |
| 派单结果已完成，但回执发送超时 | 保留 `worker-state/pending` 和 `receipts`。执行端重启后只重送回执，不会重发任务 |

表中的脚本均从 `python -B -X utf8 scripts/` 启动。完整版本是协调端 `list` 或执行端状态中显示的 64 位标识。中断遵循 [ACP 取消协议](https://agentclientprotocol.com/protocol/v1/prompt-turn)，未得到明确确认时仍需核对。

执行端按[仓库证据](运行与迁移.md#git-进度核对)检查工作树与目标分支，只上报已验证的组件、阶段、提交号和分支。协调端核对设备、版本、领取凭据和允许的目标。多机回执不转发远端 URL。模型输出不能作为合并证据。

### 在原行确认交付

负责人复测后按[合并后确认验收](../COOKBOOK.md#合并后确认验收)在原行输入 `确认验收`。协调端看到指令后，等待原执行设备再上报一次相同交付。原设备离线时保留指令，恢复后自动核对。如果期间提交或目标分支变化，原行会显示新进度，需重新复测。签收后的回执形如 `开发机 B · 实施助手 · 已验收 · 客户端 main a1b2c3d4`。原设备离线时仍可查看或撤销已记录的验收。

升级时保留 `fleet.sqlite3` 与 `ledger.json`。协调端启动时自动扩展原队列，旧版保存的短提交号仅用于展示，等同一执行端补报完整证据后才可确认。`feishu_dispatch.py progress` 以只读方式查看，不迁移队列、不回收预约、不消费指令。

## 兼容性与实测范围

| 对象 | 已核对 | 边界 |
| --- | --- | --- |
| 原生 Codex 桌面 app-server | Windows 临时项目、工作树关联、只读评审、结构化补全和原生链接 | 模型使用本机 Responses 模拟服务 |
| OpenCode 2.0.24，ACP v1 | Windows 本机程序协商、`plan` 模式、等待指定模型、流式回复、拒绝读文件请求、中断确认、退出后恢复原会话 | 本机模拟模型。没有认证其他版本或第三方启动器的操作系统隔离能力 |
| 独立协议测试进程 | 两平台的权限拒绝、错误会话、旧版模式、失联、接续、不支持恢复、授权后修改临时 Git 文件 | 只处理合成内容 |
| 双执行端 | 两平台各自运行两个隔离设备实例，覆盖定向等待、竞争、改派和重启 | 未将用户的两台物理电脑连入同一项目 |

## 真实客户端离线联调

常规测试不需要安装客户端。Windows 下具备本地程序时，可为本次终端设置两个变量后重跑。将路径换成本机 OpenCode 原生程序。

```powershell
$env:BRIDGE_TEST_CODEX_LOCAL = '1'
$env:BRIDGE_TEST_OPENCODE = 'C:\path\to\opencode.exe'
python -B -X utf8 -m unittest discover -s scripts -p 'test_*.py'
```

仅设置第一个变量时，原生测试只核对会话与关联。第二个变量启用独立 OpenCode 进程测试。两者都设置时会额外运行同表联调。测试在临时用户目录使用回环模型接口和模拟飞书，不需要填入任何真实账号、表格标识或模型密钥。
