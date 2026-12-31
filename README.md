# Review Robot · ReviewTwin

**已发布版本 `v6.7.5`** · [首次部署](#快速部署) · [从旧版升级](docs/upgrade.md) · [命令速查](#命令与行为) · [配置与验证](docs/v6.6.md)

在 GitHub 或 GitCode 的 PR 主讨论区发送 `@alex-ai review`，本机服务就会调用 Codex 检视代码，优先把问题写在对应的新增行，并在主评论中给出五维评分和扣分依据。支持复检、增量检视、变更摘要和独立评分。无需公网服务器、Webhook 或机器人订阅。项目代码采用 [MIT](LICENSE) 许可，Codex 用量按所用账号计费。

`alex-ai` 是可自行命名的命令前缀。平台显示的实际评论作者是令牌所属账号。无需注册同名账号，也无需平台将 @ 识别为有效用户。

[English](README_EN.md) · [版本记录](CHANGELOG.md) · [升级与回滚](docs/upgrade.md) · [架构](docs/architecture.md) · [开发路线](ROADMAP.md) · [贡献指南](CONTRIBUTING.md)

## v6.7.5 使用指南

沿用现有配置，向 PR 发送一条新的 `@alex-ai review fresh` 顶层评论。请将 alex-ai 替换为配置中的分身名称。检视过程中可按疑问查找调用方、测试及其他段落，比较当前 PR、目标分支与共同祖先。引文和关键结论仍需核实。

默认在服务本地保存检视原文和调查记录。私人目录 `.review-archive/` 应与数据库一样保护。只读验证最新 PR 可用 `.venv/bin/python regression.py live --pr 1302 --repo 0`，需要仓库读取权限和模型额度，不回写评论。详见[调查、回放、成本和限制](docs/v6.7.md)。

## post6.5.23 更新要点

使用 `@alex-ai review fresh` 可从头复查之前提示引文有误的 PR。服务在实际送达的原文中定位引用，对重复行结合相邻代码和 Python 调用关系消歧。行内意见还须匹配本轮新增行。必要证据不足或反例未排除时保留待核实。升级不会自动改写旧评论。

大型文档检视会按需查找其他段落保留的限制，避免仅根据参数表删除行判断整份文档。已有配置无需迁移。默认开启 `quality_gate.citation_repair`，只在确有多个可区分的候选时，按剩余预算合并进行一次局部复核。关闭此选项仍可使用本地确定性定位。详见[四阶段设计与验收](docs/evidence-20-23.md)。

## post6.5.19 更新要点

升级后发送 `@alex-ai review fresh`，可重新核查此前待核实的文档 PR。机器人按文件分配补读额度，追踪入口、导出、基类及分支实现。主检视因输入长度裁掉的完整定义会在独立复核时按剩余空间恢复。

默认开启 `review.doc_gap_retry`。开启独立复核时，纯文档 PR 的分段疑点仍未解决且补到新源码，可额外调用模型一次。仍受任务的文件、字符、调用和 Token 总预算约束。设为 `false` 可禁用这次额外调用。关键证据不足仍暂不评分，升级不会自动改写历史评论。

## post6.5.18 更新要点

纯 Markdown PR 可通过 `@alex-ai review fresh` 按新规则重新完整检视，无需新增配置。分段检视提出缺口后，主检视优先获取相关示例、指南及调用定义。对超长函数仅截取完整判断片段，保留原始行号。检视会给独立核实和评分预留预算。缺少关键证据时仍会保留待核实，不覆盖有效基线。详见[回归记录](docs/pr-regressions.md)。

## post6.5.17 更新要点

无需修改配置。发送 `@alex-ai review fresh` 可按新规则重新完整检视。对于涉及注册表或跨文件条件的 Python 变更，开启独立复核且预算充足时，机器人会额外核查入口、后端约束和已有测试，可能增加一次模型调用。详见[回归记录与限制](docs/pr-regressions.md)。

## post6.5.16 更新要点

针对 GitCode Ascend/MindIE-SD 合入 dev 的大型 experimental PR，机器人会核对上游来源、优先读取最新差异，并单列上游历史意见。分段未完成时暂不评分，在同一快照下新发 `@alex-ai review` 或 `@alex-ai recheck` 继续。将 alex-ai 替换为配置的名称。`review fresh` 会清空当前范围的分段进度。[适用条件与限制](docs/v6.6.md#大型同步-pr)

## post6.5.15 更新要点

P2 问题独立复核超时、预算耗尽或缺少有效结论时，机器人会暂停评分。复检按 Python 类、函数和分支核对历史引用。更换提交后，已匹配的人工误报纠正会交给独立复核重新判断。

现有命令和部署配置保持兼容。使用 `@alex-ai review fresh` 重新完整检视，使用 `@alex-ai recheck` 核对已有意见。大 PR 会考虑分类实际用量，优先保留未覆盖的差异。复检会核对原始证据和新测试，无法确认的旧意见保留待核实。人工修改过 GitCode 评论后，可按[修订指南](docs/manual-revisions.md)显式同步本地记录。


使用当前源码时，`score` 分开显示已读差异、关键源码、关键证据和变更文件全文。完整的结构片段可以满足关键证据要求。例如 3 个变更文件中有 2 个送入全文，另 1 个送入完整结构片段，并覆盖 1 个必需的外部调用文件时，可能显示“关键证据 4/4 · 变更文件全文 2/3”。此时可以得到 A。必要证据缺失时仍暂停评分。详见[覆盖规则](docs/v6.6.md)。

## 检视与复核

本版改进了小改动涉及大型 Python 文件时的检视。服务会按关键源码大小调整读取额度，检查可定位的共享函数调用方，必要时最多补读两轮。默认配置自动启用这些能力，已有配置中的较小上限仍然生效。

在打开的 PR 主讨论区用授权账号新发一条评论。将示例中的 `alex-ai` 换成配置里的 `name`，每条评论只发一个命令。

| 场景 | 发送的评论 | 预期结果 |
|---|---|---|
| 首次检视 | `@alex-ai review` | 新增行上的问题优先发为行内意见，主评论列出评分和扣分原因 |
| 升级后重新检查曾提示覆盖不足的 PR | `@alex-ai review fresh` | 即使提交未变，也会开启新会话从头检视。覆盖不完整时保留原基线 |
| 作者已修复，需要逐项核对旧意见 | `@alex-ai recheck` | 沿用历史编号，给出每项复核状态 |
| 想核对证据和覆盖范围 | `@alex-ai score` | 查看详细扣分依据和可用的覆盖统计。命中缓存时直接返回，未命中时可能调用模型 |

**如何看覆盖等级**　A 表示没有记录到材料缺口或裁剪。B 表示使用了源码片段，或有辅助材料未完整送达。即使关键源码为 `3/3`，使用完整的 Python 结构片段也可能得到 B。C 表示检视不完整或有评分项待核实。D 表示没有可读差异。覆盖等级衡量材料完整程度，与百分制代码评分分开计算。

升级前先按[升级指南](docs/upgrade.md)停机并备份配置、数据库和会话目录。安装后在项目目录执行 `.venv/bin/python -c "import adjudication; print(adjudication.VERSION)"`，应输出 `6.7.5`。使用后台服务时还要核对其启动目录，避免继续使用旧代码。

## 快速部署

### 1. 准备环境

| 依赖 | 要求与检查 |
|---|---|
| 系统 | macOS 或 Linux，使用普通用户运行。已在 macOS 验证。依赖 Unix 文件锁，原生 Windows 不适用 |
| Python | 3.9+，执行 `python3 -c "import sqlite3, ssl, fcntl"` 检查标准库。部署向导通过 pip 自动安装固定版本的 PyYAML、packaging、identify 和 tomli，需要 venv 支持，详见 [requirements.txt](requirements.txt) |
| Git | 建议 2.25+，执行 `git --version`。需要通过 HTTPS 访问 GitHub 以获取项目及检视规则 |
| Codex | 安装 [Codex CLI](https://github.com/openai/codex)，例如已有 npm 时执行 `npm install -g @openai/codex`，随后 `codex login` 和 `codex login status`。也会查找 macOS ChatGPT 应用内置的 CLI。需要支持结构化输出、临时会话和 exec resume |
| 平台令牌 | 仅为要监听的平台准备。需读取目标仓库的 PR、文件差异和评论、当前用户 ID。发布模式还需写入 PR 主评论与行内评论。GitHub 可从 [细粒度令牌](https://github.com/settings/personal-access-tokens/new) 选择目标仓库和 Pull requests 权限。GitCode 从个人设置创建私人令牌。尽量限制仓库范围，避免授予推送代码权限 |

### 2. 启动向导

```bash
git clone --branch v6.7.5 --single-branch https://github.com/number1roy/review-robot.git
cd review-robot
python3 deploy.py
```

依次输入平台、仓库路径（例如 `Ascend/MindIE-SD`）和分身名称（回车使用 `alex-ai`）。如果本机没有平台凭证，终端将隐藏输入令牌。向导会校验 Codex 登录、下载规则、读取令牌所属用户 ID 和 PR 列表，生成仅允许该 ID 触发的 `config.json`，然后启动前台预览。再次运行沿用配置。令牌不会写进配置文件，临时输入的令牌在进程结束后失效。

| 命令 | 用途 |
|---|---|
| `python3 deploy.py --check` | 安装并检查连接，完成配置后退出。不会调用模型或发评论，也不测试写权限 |
| `python3 deploy.py` | 持续预览，结果打印到本地。除 help 外，检视可能将 PR 内容发给模型并消耗额度 |
| `python3 deploy.py --publish` | 持续监听并真实回写。也可首次直接使用 |
| `python3 deploy.py --once` | 预览一轮后退出，可与 `--publish` 组合 |

### 3. 验证与上线

看到“扫描成功”后，用授权账号在打开的 PR 主讨论区**新发一条** `@alex-ai help`。默认约一分钟后可在终端看到帮助表。再发 `@alex-ai review` 验证模型输出。按 Ctrl+C 停止预览，运行 `python3 deploy.py --publish`，待扫描成功后重新发 help 验证回写。两种模式独立建立基线，不会补发预览结果。前台进程随终端关闭而停止，macOS 常驻方式见下文。

## 配置多个仓库

单仓库使用向导即可。要同时监听两个平台，可在首次启动前运行 `cp -n config.example.json config.json`，或编辑向导生成的配置。参考 [完整示例](config.example.json)，移除不用的仓库，替换所有占位符，再运行 `python3 deploy.py --check`。已有配置不会自动查询或更改白名单。

- `name` 填名称，不含 @。所有仓库共用一个名称。每个 `platform` 使用 `github` 或 `gitcode`，`repo` 为 OWNER/REPO。
- `allowed_ids` 填平台评论对象中 `user.id` 的字符串数组，不能用昵称。授权在入队及执行时检查。使用 `["*"]` 会允许任何评论者消耗你的模型额度。
- `codex` 可以填可执行文件绝对路径或 `auto`。向导会记录找到的 CLI 路径，移动或更新 CLI 后可改回 auto。
- 每个平台独立读取 `GITHUB_TOKEN` 或 `GITCODE_TOKEN`，其次查找 macOS 钥匙串。无人值守运行时请通过服务管理器安全注入环境变量，或在 macOS 仅执行所需平台对应的命令，按提示输入令牌。

```bash
security add-generic-password -U -a review-twin -s review-twin.github -w
security add-generic-password -U -a review-twin -s review-twin.gitcode -w
```

## 规则与验证

部署脚本用 Git 从 [agent-skills](https://github.com/number1roy/agent-skills) 读取 [锁定版本和 SHA-256 清单](skills.lock.json) 中的 Markdown，放入本项目 `.review-skills/`。不覆盖全局技能。已有缓存会重新校验。外部规则的许可和使用条件以原仓库为准。摘要规则随项目提供。

默认启用 `imreview-v3`（Revision 3.1），算子片段另用 `ascend-op-review`。首次启动从锁定提交的 `skills/` 目录安装规则，无需在 Codex 中预装。旧的本地副本不再参与加载。重启时校验缓存，校验失败会停止启动。需修复损坏的缓存时，移走 `.review-skills/<锁定提交>/` 后重新运行 `python3 rules.py`。如需兼容 v2，启动时设置环境变量 `REVIEW_ROBOT_SKILL=imreview-v2`。

```bash
python3 rules.py          # 仅安装或校验规则，无需平台令牌
.venv/bin/python -m unittest -q    # 规则就绪后可离线运行，无模型调用
.venv/bin/python smoke.py          # 可选，虚构差异调用真实 Codex，消耗额度
```

## 命令与行为

| 指令 | 作用 |
|---|---|
| `@alex-ai` 或 `@alex-ai review` | 完整检视、行内意见与评分 |
| `@alex-ai review fresh` | 新会话从头完整检视，成功且覆盖充分才替换基线 |
| `@alex-ai recheck` | 强制复检，逐项核对历史问题 |
| `@alex-ai summary` | 总结目的、修改和影响，仅发主评论 |
| `@alex-ai incremental` | 检视上次成功检视后的净变化，无可靠基线时完整检视 |
| `@alex-ai score` | 详细评分、扣分依据及关联问题，仅发主评论 |
| `@alex-ai help` | 显示用法，不调用模型 |

请在打开的 PR 主讨论区新建一条评论，只写完整指令。不监听行内回复。编辑已观察到的主评论可触发新命令，受下方回看窗口限制。

- 通用规则支持 imreview-v3.1 和 imreview-v2，专项规则见下文。执行器将其内容和差异经 stdin 传给 Codex，在每个 PR 独立的持久工作目录运行，不检出 PR，不运行 PR 代码，不转发两平台的令牌环境变量。只读沙箱不等同于完整的虚拟机隔离。请仅对可信请求开放。
- 首次启动按本机时间建立基线，忽略之前的评论。请保持系统时钟准确。GitHub 查询仓库增量评论并重叠 90 秒。GitCode 每轮列出打开的 PR，按更新时间和评论数筛选变动，按 PR 读取倒序评论，扫至已记录 ID 后按需回看近期评论。每 30 分钟复查未变动的 PR，避免仅靠统计字段漏读。轮询默认间隔 60 秒，扫描与检视可同时进行。间隔从每轮扫描结束后计算。活跃 PR 多时可调大 scheduler.poll_interval。
- 状态保存在配置文件旁的 *.sqlite，包含评分及评论正文，请私密保管。按仓库、原评论 ID 和标准化命令去重。首次执行失败后最多重试三次，发布失败复用已生成的结果并检查回执标记。提交改变则记为 stale，重新发指令即可。若平台改写评论标记或延迟可见，网络超时后仍有重复发布可能。
- 检视 API 返回的差异并按需补充上下文，完整检视默认最多 180000 个差异字符，摘要默认 60000 个字符，过大或无文本的文件会跳过。平台自身截断可能无法识别。没有完整仓库上下文，评分仅供参考。合入建议仅供参考，不调用批准、拒绝或合并接口。
- `.venv/bin/python -m unittest -v` 中故意模拟超时，出现 TimeoutError 警告且最终 OK 为正常。排查任务可运行 `sqlite3 config.live.sqlite 'select repo,pr,cmd,status,attempts from tasks order by rowid desc limit 20;'`。

## V6 检视与证据

- `review fresh` 先在新工作目录和新会话完成独立检视，再比对历史根因。本轮未触及的旧问题保留在历史中，既不参与本轮打分和合入建议，也不显示为待核实。再次命中的问题沿用原编号。用 `recheck` 逐项复核旧问题。覆盖不足、过期和失败的 fresh 不切换活动线程。未更改的普通请求收到一条本地提示，不消耗模型额度。
- `open`、`regressed`、`unknown` 继续跟踪，`fixed`、`false_positive`、`obsolete` 分别标记修复、撤销和失效。每轮记录存于 tasks.review_json，不自动删除旧评论。评分仅引用有效问题或具体独立缺口。
- 质量规则和独立反证规则随项目发布。结构化候选必须说明根因、触发条件、影响及证据。无影响的风格建议和无关存量问题不发表。高风险、复杂或证据冲突项合并成一次额外的临时 Codex 复核。默认最多 4 个并发任务，同 PR 串行。
- V6 会把同仓库关联 Issue、PR 说明、必要的修改前后文件和相关测试片段发给已登录 Codex。确保允许处理这些内容。默认最多 3 条关联记录、24 个文件版本与最多 120,000 字符额外源码。按规模分配，明确配置的旧上限继续生效。关键源码缺失时暂缓评分，非关键缺口只在 score 中显示覆盖等级。遇到未取得的合并基点，目标分支内容只作参考。元数据不能证明目标版本执行了测试。
- 本地验证器使用只读文件内容，在独立限时的 Python 进程检查 YAML/JSON、正则、pre-commit 匹配、Python AST、路径引用、简单依赖约束、文档声明和算子算术契约。模型无法指定执行命令。未确认的路径、动态调用、复杂依赖、目标设备性能和线上 CI 留作待核实。默认单次 5 秒、每轮最多 30 次及 60 秒、单文件 512 KiB。缓存限进程内，重启清空。
- `config.example.json` 中的 review、interaction、quality_gate、local_verification 为缺省值。V5 用户可保留原配置，按需覆盖。可将 `interaction.detect_comment_edits` 或 `interaction.reply_duplicate` 设为 false。V6 不支持开启不可信代码执行。
- GitHub 按更新时间查询。GitCode 对近 30 分钟活跃 PR 回看首屏，每轮额外轮转 4 个较冷的 PR，长讨论轮转第 2–10 页。编辑窗口由 `comment_lookback_minutes` 控制。首次开启不回放历史编辑，空白与大小写变化、已经执行的同一语义不重放。修改为另一条合法命令可产生新任务。编辑后旧排队任务会再次检查权限和当前内容，失效记为 superseded。漏过窗口、平台排序或分页上限时请另发主评论。
- 执行 `.venv/bin/python metrics.py config.live.sqlite` 查看本地统计，含过滤原因、验证覆盖、复核反转、历史状态和可获得的 Token 数据。比例分母为零时返回 null，平台讨论是否标记解决需另查平台。统计从升级后开始。`.venv/bin/python smoke_fresh.py` 可选执行三次真实模型预览，不访问仓库，消耗模型额度。

## 可选后台启动

先在前台完成真实回写验证，停止前台进程。后台请使用钥匙串，不依赖终端环境变量。以下命令生成并加载登录时运行的正式发布服务，日志在 service.log。登录后机器唤醒、网络可用时才能执行。

```bash
mkdir -p ~/Library/LaunchAgents
plist="$HOME/Library/LaunchAgents/local.review-twin.plist"
python3 launch.py --publish > "$plist"
launchctl bootstrap "gui/$(id -u)" "$plist"
```

停用时运行 `launchctl bootout "gui/$(id -u)/local.review-twin"`，再将对应 plist 移出 LaunchAgents。移动项目后需重新生成 plist。

## 平台接口

[GitHub 评论](https://docs.github.com/en/rest/issues/comments) · [GitCode 评论列表](https://docs.gitcode.com/docs/apis/get-api-v-5-repos-owner-repo-pulls-number-comments/) · [GitCode 差异](https://docs.gitcode.com/docs/apis/get-api-v-5-repos-owner-repo-pulls-number-files/) · [GitCode 发布](https://docs.gitcode.com/docs/apis/post-api-v-5-repos-owner-repo-pulls-number-comments/)

## MindIE-SD 专项配置

仅在 GitCode 的 Ascend/MindIE-SD 下，可能包含实现改动的差异先由 Codex 做一次语义分类，会产生额外模型用量。仅确认算子实现、注册、绑定、tiling 或直接构建改动时才读取 ascend-op-review，按片段限制适用范围。仅框架调用、文档、测试等不触发算子专项。归属不清时说明缺口。
实际评审使用已启用规则的本地静态模式，按算子路由结果调用 ascend-op-review，先检查算子契约，再按需选取目标架构、同步、DSL、验证及版本依据。一次评审内部两轮核验，不接入 Direct、知识库或设备。五维加权由程序计算。重要覆盖缺口、跳过文件或维度未评估时暂不输出总分。

## 并发调度

使用 scheduler 配置，修改后重启生效。监听线程先将新增指令连同当时的提交写入 SQLite，再由独立线程领取。每个线程使用自己的数据库连接、HTTP 客户端和按 PR 隔离的 Codex 工作目录。队列会保留任务结果和错误类型。

| 参数 | 默认值 | 含义 |
| --- | ---: | --- |
| max_workers | 4 | 同时处理的 PR 上限。遇到频繁限流可调到 2 |
| poll_interval | 60 | 两次扫描间隔秒数 |
| task_timeout | 1200 | 每次任务尝试的时间预算，分类和检视共享。每次 Codex 调用仍最多 600 秒 |
| max_retries | 3 | 首次失败后的重试次数 |
| retry_delay | 60 | 第一次退避秒数，之后依次 120、240 秒 |
| same_pr_concurrency | 1 | 同仓库同 PR 强制互斥，固定为 1 |
| deduplicate_commit | true | 同一 PR、head、base、标题、描述、必要关联材料和检视配置的普通重复请求回复使用提示。强制执行用 recheck 或 review fresh |

- 运行 `.venv/bin/python twin.py --status` 查看预览队列，`.venv/bin/python twin.py --publish --status` 只读查看正式队列。显示各状态总数和最多 100 条任务，优先展示排队和执行中任务，不会发评论。
- pending 为等待执行或退避，running 为执行中，done 为完成，failed 为重试耗尽，duplicate 为重复提交，stale 为版本变化，unauthorized 为不再授权。队列启动时恢复上次异常退出的 running 任务。未保存结果的任务可能重新推理。已保存结果的任务优先检查远端回执，避免重复发布。
- 入队时记录扫描时看到的版本。过期任务启动时跳过，执行中版本改变则在回写前丢弃结果，不会强行中断正在进行的推理。GitCode 429 暂停该仓库新任务，识别到 Codex 限流则暂停新任务领取。已启动任务继续。
- 常驻模式按时间自动重试。`--once` 只执行本轮到期的任务，保留延期重试，不原地等待。Ctrl+C 停止领取任务并等待当前任务完成。避免同时运行预览和正式进程，二者拥有独立队列和并发额度。

## 会话与复检

- 正式检视（含本地预览）使用持久 Codex 线程。算子分类仍使用临时线程。预览、正式发布按各自 SQLite 文件隔离。工作目录位于 `config.preview.sqlite.work/` 或 `config.live.sqlite.work/` 下，按仓库和 PR 分开。会话正文由 Codex 保存在 `$CODEX_HOME/sessions`（默认 `~/.codex/sessions`），里面可能包含 PR 正文、差异和模型输出，请按源代码的保密要求管理。不要共享整个运行目录。
- 首次有效检视成功后保存会话 ID。普通检视遇到新提交，或显式发送 `@alex-ai recheck`，均按本 PR 的 UUID 续接。每次重新读取差异、判断算子范围。相同提交可用 recheck 或 review fresh 强制执行。旧版临时会话无法恢复，首次使用持久模式时建立新记录。
- 只有状态为 done 的正式评审结果会成为后续基线。若恢复时 Codex 明确报告找不到记录，会用已保存的上轮问题和本轮差异创建新线程。网络错误、限流和 ID 不匹配不会触发静默换号。手动交流或过期轮次可能出现在模型上下文中，但程序选择的评分与问题清单只来自本地已完成任务。
- 问题按首次出现轮次编号，未关闭的问题延续到下轮。缺少复核证据时保持待核实。只有两轮均有总分且适用维度相同时才展示分差。分差是静态检视建议，不能代表设备验证结果。
- `.venv/bin/python smoke_session.py` 以虚构 PR 执行两次真实 Codex 检视并验证重启后会话复用，消耗模型额度，测试会话会保存在本机，不访问 GitCode。

### 手动继续会话

在 review-robot 目录运行。预览库将下方 config.live.sqlite 替换成 config.preview.sqlite。没有结果时该模式下还没有成功的 持久检视，勿用 --last 猜测会话。建议先暂停监听，避免人工和机器人并行写入同一个线程。手动对话会进入后续上下文，不会自动发评论。

```bash
sqlite3 -readonly config.live.sqlite "SELECT repo,pr,session_id,sha FROM pr_sessions ORDER BY completed DESC;"
sqlite3 -readonly config.live.sqlite "SELECT sha,answer FROM tasks WHERE repo='gitcode:Ascend/MindIE-SD' AND pr=1199 AND status='done' AND review_json IS NOT NULL ORDER BY completed;"
```

将下方 UUID 替换为上面查到的完整 ID。如果 Codex 已在 PATH 中也可以直接用 codex resume。

```bash
"/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex" resume --sandbox read-only UUID
```

## 行内检视和整体报告

默认 @ 和 review 使用同一流程。recheck 仍会复用历史会话并复核旧问题。预览模式只在本地输出，正式模式会在目标 PR 先逐条发送行内意见，再提交整体报告。仅主评论区接受触发命令。无需更改原来的指令或授权账号。

- 只有实际新增或修改后的代码行能收到行内意见。按文件路径和 unified diff 的新侧行号验证代码原文。行号错误时，仅当该行文本在文件的新增行中唯一时才重新定位。删除行、位置有歧义、缺少可靠证据等情况只写入整体报告。
- 整体评论开头是五维评分表，随后仅列非满分项的扣分依据。证据不足时标明具体缺口并暂缓总分。已在行内发表的问题不在主评论中重复，整体或跨 PR 问题、无法定位或行内发布失败的问题才在主评论中说明。复检用问题编号和状态标记变化，后台保留完整证据。
- 每条行内意见的状态及回执保存在 tasks.inline_json。遇到网络故障，先核查远端回执标记再重试。复检时旧问题只进入汇总复核，不自动关闭讨论。去重依赖本机记录和平台保留标记，不保证识别其他人已发表的相似评论。
- 每次发送前复核版本。多个 API 写入不具有事务性，发送期间 PR 更新时会停止后续发布，已经发表的意见会保留。行内定位被拒绝时改为汇总展示。首次正式使用前建议在自己维护的 PR 上验证平台的显示位置和账号权限。

## 摘要、增量与评分

在打开的 PR 主讨论区单独评论完整指令。授权范围、并发上限、默认 review 和 recheck 保持不变。

**验证材料与重试**　完整检视优先保留 PR 描述。长文超出输入预算时，每份材料最多分 8 批提取原文，受任务调用次数和 Token 预算共同限制。包含验收、依赖、验证或 Fixes 等提示的引用优先作为必要材料读取，普通背景引用读取不全不会单独阻止评分。同一句内可写「验收依据，详见 #658」或「Fixes #569，#658」。换行或分号后需重写关键词。未读完必要材料、缺失代码或模型无法判断时暂缓总分，再发一条 score 会重新计算。分片普通执行错误在预算内重试一次，限流由调度器处理。

**关联材料与跨版本检视**　直接依赖和验收依据优先，单纯试合并引用作为背景。按固定提交检查新增部署链接的配置变化，并按实际源码长度调整预算。对于 Python 共享函数，优先查找同一提交的直接调用方，必要时最多补读两轮。当前范围及限制见[检视上下文设计](docs/review-context-repair.md)。

**文件清单与分片**　各分段共享全局路径。描述数量与加载数量不一致，或大型变更缺少平台总数时，服务在启用全文读取且有明确合并基线时核对两棵文件树。GitCode 每棵最多读取 50 页，每页 100 条。核对结果在进程内按提交对复用。引文逐条核对，必要时在调用预算内补摘一次。短片缺少独立上下文时可以原样交给主模型。GitCode 外层或 patch 内部标明截断时，相关差异按未读处理。分片检视按原文位置保留实验 CSV 表头、样本与条件，必要证据超出预算时暂缓评分。详见[回归案例与边界](docs/pr-regressions.md)。

**评分与合入建议**　完整检视会核对关键主张、版本、证据位置及验收范围。零分、主张与评级冲突、同快照声明证据评级变化等争议会触发至多一次独立复核，计入现有调用与 Token 预算。无法完成必要复核时保留待核实状态。`score` 可以显示已核对的行内问题编号和证据来源。字符偏移从 0 开始，文件偏移基于差异文本。

复检复用原问题编号，已核实的严重度变化会显示在历史问题下。独立复核若要采信原本无法定位或跨版本的证据，须重新提交可唯一定位的原文。对于历史实验，还须从 PR 正文引用与本次主张的版本关系。同一段历史原文不能改标为当前实测。数字评级缺少适用主张时会触发核对。共享问题的相同扣分依据只计算一次，无法分离的混合原因暂缓评分。GitHub 文件清单核验会调用 Git Commits 和 Git Trees 接口，需要仓库内容读取权限。

程序按已核实的问题生成合入建议。P0/P1 建议暂缓合入，P2 建议修改后复检。没有上述问题时，检视不完整、历史问题待核实或声明证据低于 2 档时需人工确认。P3 中明确的测试或功能缺口建议修改后复检，其余建议由人工判断。完整检视通过且无遗留问题时建议合入。结论只用于评论，不执行合并。详见[评分和决策验证](docs/review-context-repair.md)。

**发布一致性**　发评论前复核代码与材料。首次发布前发现描述或必要材料变更时自动重算一次。已开始行内发布、重试时材料变化或材料再次变化会停止发送旧结果，已发出的行内评论不会撤回。新任务分别保存材料和检视策略指纹。策略升级后可重新检视同一提交。对升级前已生成但尚未发完的答复，服务会核验旧材料指纹并跳过已发的行内意见。旧指纹包含当时的配置，若配置同时变化或缺失指纹，无法确认一致时会停止续发。

**缓存与隐私**　summary 使用独立临时会话，score 优先读取同版本的完整检视或评分数据。缺少新版结构化依据时，score 在临时会话重新评估，只读取已有问题，不更新主会话或问题状态。缓存按仓库、PR、基线和目标提交、标题、描述与规则版本区分，评分还考虑 PR 接口返回的 CI、合并状态。没有主动监控外部证据文件。需要强制刷新评分时使用完整 recheck。SQL 数据和 Git 缓存仅保存在本机，不要提交或分享。

**扣分追踪**　总分按适用权重折算后一次四舍五入。每个根因只计入一个主要维度，E 编号标记该维度的独立依据，R 编号引用已记录的问题。已发布的行内问题优先展示编号、路径和行号。GitCode 暂不拼接未经验证的网页定位链接。证据不足时保留分项和证据缺口，暂缓总分。

**增量范围**　使用本机 git 和 .review-git/ 下的裸仓库缓存，按 PR 引用抓取最近 64 层历史，验证祖先关系后比较两个提交。不检出文件，不运行 PR 代码，不向 git 传入平台令牌。首次无基线、基线分支变动、非快进、历史或缓存不可用、二进制或超预算差异等情况回退到完整检视，并在评论中注明。正常增量不评分，只有仍在当前 PR 可评论范围的新增行才发到行内。无净变更不调用模型。完整检视及成功覆盖的增量推进基线，失败、过期、跳过文件或未完整覆盖的增量不推进。summary 和 score 不影响基线。

## 升级与排错

升级前先阅读[升级和回滚操作](docs/upgrade.md)。按标签安装的目录处于固定版本，升级时明确指定新标签。不要让两个实例同时监听同一仓库并回写。V5 旧库首次启动会自动迁移，请先备份。

| 现象 | 检查方法 |
|---|---|
| 找不到 Codex 或缺少参数 | 检查 CLI 路径、版本和登录账号。后台与终端应使用同一个用户及 Codex 主目录 |
| 规则下载或校验失败 | 检查 GitHub 网络，移走损坏的 .review-skills 缓存再运行 `python3 rules.py`，保留锁文件 |
| HTTP 401、403、404 | 检查令牌有效期、OWNER/REPO、读取权限及组织授权。读取成功但无法回写时检查评论权限 |
| @ 后没有回复 | 检查当前是否为预览模式、授权 ID、首次扫描时间和评论位置。相同提交重复 review 可改发 recheck |
| 队列停滞或文件锁冲突 | 查看 `.venv/bin/python twin.py --publish --status` 和 service.log，确认无重复进程。限流后等待退避结束 |
| 需要单独的配置或实例 | 使用 `.venv/bin/python twin.py --config other.json`，自行保护该文件。部署向导仅管理当前项目的 config.json |

### V6.2.1 检视一致性修复

- 同版本普通检视仅复用完整结果。覆盖不完整可重新发送 review。每次写入行内意见前都会再检查触发评论，失效时停止后续发布，保留已发布回执。
- 临时评分使用独立编号。只有原任务和提交能对应到已发送回执时才引用行内位置。旧数据缺少来源时显示问题原文。
- 扣分依据尚未核实的维度显示待核实并暂缓总分。已修复、误报和单纯风格建议不扣分。只有已修复的根因再次出现才能判为回归。
- 独立复核区分直接证据与无关检查。单次验证超时且任务还有时间时保留主检视结果。review.max_verification_rounds 默认 1，调高时仅补查漏答或格式无效的项目。关闭 independent_verification 会保留必须独立确认的风险为待核实，无法发表为已确认缺陷。
- Python 验证遇到同名导入等不确定绑定时保留待核实。新记录按符号跟踪文档字符串，旧记录不根据历史行号猜测函数。
- 平台提供文件总数或截断标记时计入未覆盖文件。若接口无总数、无截断标记且不支持分页，仍无法排除平台静默截断。

### V6.2.2 评分、去重和回写

- 评分阶段保留原始候选编号，完成过滤和扣分核对后才映射展示编号。有效问题与已过滤问题混合扣分且不能拆分时，该维度待核实，暂缓总分。
- 历史根因文字改变时，使用位置、代码、标题、类别、触发条件、影响和证据进行唯一匹配。唯一新增行所在的完整差异块仅移动行号时也能关联。旧数据缺少结构化签名时，仅在位置和完整问题正文均相同时复用。
- 不完整的 fresh 和增量检视不提升为有效会话。相同 head 和 base 的已发送行内回执可按签名复用。无法唯一确认时保留独立候选。
- 模型用 verification_required 标注本地验证是否必要。缺少必要证据时不发表该项、不据此扣分并暂缓总分。补充性验证不会单独否定不相关的源码证据。
- 发布行内和整体意见前先核对指令，再核对 head 和 base。平台的版本查询与写入分开执行，两次请求之间仍可能发生变化。
