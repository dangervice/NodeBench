# NodeBench · 节点测速台

**4,700 多个节点，约 11 分钟全部测完。每个“可用”节点，都经过真实浏览器两次验证。**

不用再一个个手动试。填一个你想打开的网站，NodeBench 就从 v2rayN 的节点里，把**真正能用**的挑出来。

- ⚡ **快**：200 个入口同时测，先刷掉连不上的，时间只花在有希望的节点上
- ✅ **真**：不只看延迟，而是用浏览器真正打开你要的网站，隔 1 分钟再验一次
- 👀 **看得见**：测到哪个、还剩多少、预计多久，实时显示；确认一个就显示一个
- 🔒 **本地运行**：节点和结果只留在你的电脑上

> NodeBench tests every node in your local v2rayN profile list and finds the ones that really work: a fast parallel screening first, then a real browser opens your target site twice through each survivor. Windows only; the interface is in Chinese.

## 解决什么问题

免费订阅动辄几千个节点，绝大多数已经失效。常见的测法各有不足：

- **只测延迟**：端口连得上，不代表代理能用。
- **只测一次请求**：可能只是碰巧成功，过一分钟就断。
- **逐个手动试**：准确，但几千个节点根本试不完。

NodeBench 先用很低的成本刷掉连不上的，再把时间花在有希望的节点上，最后用真正的浏览器打开你指定的网站来确认。

## 怎么测

| 阶段 | 做什么 | 目的 |
|---|---|---|
| 1 入口连接 | 并行连接节点端口（默认 200 个同时） | 快速刷掉连不上的节点 |
| 2 代理快测 | 通过节点请求目标网站，每批延迟低的先测 | 确认代理真的能传数据 |
| 3 浏览器确认 | 用 Edge 真正打开网页，检查有没有显示内容 | 排除空白页、拦截页 |
| 4 复验亮灯 | 至少隔 1 分钟，用全新的内核再打开一次 | 排除碰巧成功的节点 |

第一轮没过的节点不会直接淘汰，第二轮会放宽超时再测一次。入口测试用的是 TCP 连接，不是 ping，所以屏蔽了 ping 的节点不会被误判；Hysteria2、TUIC、WireGuard 走 UDP，会跳过这一步。

实测耗时：同一份 4,705 个节点的列表，两次完整测试分别用了 10 分 44 秒和 11 分 38 秒（默认设置）。具体时间取决于你的网络和能用的节点数量。

### 结果的含义

| 结果 | 含义 |
|---|---|
| **可用** | 浏览器两次成功打开目标网站，而且 v2rayN 能运行这个节点 |
| **能连通** | 网站拒绝自动化浏览器（例如 x.com），但两次正常回应了普通请求，浏览器也能通过节点打开对照网页。请用自己的浏览器做最后确认 |
| 不稳定 | 第一次能打开，复验时失败 |
| 待复核 | 有回应，但没能确认网页正常，例如打开太慢 |
| v2rayN 用不了 | 节点本身能通，但按 v2rayN 当前的设置无法运行 |
| 快测通过 | 只在“快速”模式出现，没有经过浏览器确认 |
| 不通 | 两轮都失败 |

## 其他功能

- 实时进度：总数、当前正在测的地址、各阶段进度、预计剩余时间。
- 长期节点：按天累积记录，长期稳定的节点自动收藏；即使订阅里删掉了，也会继续测试。
- 可以只测长期候选，或每天自动测一次。
- 复制分享链接、导出 CSV。
- 重新打开时保留上次的结果，以灰色显示。
- 本机断网期间的失败不会算到节点头上。

## 环境要求

- Windows 10 / 11
- [v2rayN](https://github.com/2dust/v2rayN)，自带 Xray 和 sing-box 内核（在 7.25.6 上测试过）
- Python 3（在 3.13 上测试过），安装时勾选加入 PATH
- Microsoft Edge

## 安装

项目必须放在 **v2rayN 的目录里面**，因为它要读取上一级目录的节点列表和内核：

```
v2rayN\
├─ v2rayN.exe
├─ bin\
├─ guiConfigs\
└─ NodeBench\      ← 放在这里
```

在 v2rayN 目录中打开终端：

```powershell
git clone https://github.com/dangervice/NodeBench.git
cd NodeBench
python -m pip install -r requirements.txt
```

不需要执行 `playwright install`，程序直接使用系统里的 Edge。

## 使用

1. 双击 `start.cmd`，会自动打开 <http://127.0.0.1:8765>。
2. 填写想访问的网站，点“开始测试”。
3. 在“可用”里复制链接，或直接在 v2rayN 里选用同名节点。

程序在后台运行，没有黑色窗口。关掉网页约 10 分钟后会自动退出；测试进行中，或开启了“每天自动测一次”时不会退出。

超时、并发数、节点筛选、页面关键词等都在“更多设置”里。

## 隐私与安全

- 网页只监听 `127.0.0.1`，其他设备无法访问。
- 对 v2rayN 的数据库和设置**只读**，不会修改你的节点或配置。
- 结果只保存在本地，程序不会上传。
- `nodebench.db`、`last-run.json` 和 `run-*` 里含有**完整的节点凭据**，不要分享。`.gitignore` 采用白名单，默认不会提交它们。
- 测试会从你的电脑连接列表里的所有节点。免费节点的运营者能看到你访问了哪些网站，请不要用来登录重要账号。

## 已知限制

- “可用”只代表测试当时、针对你填写的那个网站。
- 遇到验证码或拦截页不会尝试绕过，只会如实标注。
- 部分较新的传输方式和扩展配置尚未支持，会显示为“不支持”并说明原因。

## 开发

```powershell
python -B -m unittest test_app test_nodebench test_protocols
```

`test_protocols` 会在本机启动 sing-box 做端到端测试，需要放在 v2rayN 目录里运行；另外两个可以单独运行。

| 文件 | 作用 |
|---|---|
| `app.py` | 本地网页服务、启动和停止测试 |
| `engine.py` | 测试流程，在独立进程中运行 |
| `browser.py` | 浏览器确认 |
| `nodes.py` | 读取 v2rayN 节点并转换成内核配置 |
| `share.py` | 生成分享链接 |
| `store.py` | 结果保存、长期评级 |
| `index.html` | 界面 |

## 许可证

采用 [PolyForm Noncommercial 1.0.0](LICENSE)，**禁止商业使用**：

- 个人学习、研究、兴趣项目等非商业用途，可以免费使用、修改和分发，但必须附上许可证和版权声明。
- 商业用途需要另外取得授权，请在 [Issues](https://github.com/dangervice/NodeBench/issues) 联系作者。
- 软件按原样提供，不作任何担保。

以上是简要说明，以 [LICENSE](LICENSE) 原文为准。

> Source-available for noncommercial use only. Commercial use requires a separate license; please open an issue.
