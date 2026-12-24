# 运行架构

```text
GitHub / GitCode 主评论
  → platforms.py 拉取变更，events.py 解析指令、校验作者和去重
  → twin.py 持久化任务，scheduler.py 按 PR 串行、跨 PR 并发执行
  → context.py 获取关联需求和代码，delta.py 计算增量
  → agent.py 调用 Codex，quality_gate.py 和 verification/ 核对证据
  → review_memory.py 关联历史，reports.py 生成评分，inline.py 处理行内回执
  → 预览输出或重新校验后发布
```

- 状态以仓库、PR 和任务为边界。预览和正式分别使用 SQLite 数据库、文件锁和工作目录。默认四个工作线程，同一 PR 只允许一个运行中的任务。
- help 无需调用模型。summary 和 score 可复用匹配快照的缓存，不替换主会话。正常增量只处理净变化，缺乏可信基线时回退到完整检视。
- 检视规则由 skills.lock.json 锁定。外部规则通过 rules.py 校验；质量门槛和独立复核规则随本项目发布。模型读取有限差异和额外上下文，静态验证器不安装 PR 依赖、不执行 PR 脚本。
- 行内意见只绑定可核对的新增行，失败时可回退到主评论。平台请求没有跨评论事务，已发送的内容不会因后续提交变化自动删除。回执和隐藏标记用于降低重复发布风险。

详见 [命令](../README.md#命令与行为)、[调度](../README.md#并发调度)与[迁移](upgrade.md)。
