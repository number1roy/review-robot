# 将人工修订同步回本地

适用于 GitCode 上由当前令牌账号发布、已手工修改的检视。只读取远端。不会自动监听编辑，也不会发布或解决评论。操作前备份数据库，保留原汇总的任务标记和五维评分表。

在项目目录创建私有文件 `local.revision.json`。示例假定仅撤回一条误报，远端其他维度均为满分或不适用，声明证据待核实，汇总显示 **暂不评分**。替换示例仓库、PR、任务、提交和评论编号。

```json
{
  "repo": "owner/project",
  "pr": 42,
  "task": "task-id",
  "head": "head-sha",
  "base": "target-sha",
  "summary": 123,
  "issues": {
    "R1-1": {"status": "false_positive", "comment": 124, "reason": "原提交已覆盖该分支"}
  },
  "ratings": {
    "声明证据": {"reason": "尚未取得设备验证数据", "refs": []}
  }
}
```

`task` 取自汇总末尾的 `<!-- review-twin:机器人名:任务ID -->`。对每个扣分或待核实维度填写原因，refs 只能引用仍活动的编号，同一编号只能扣一次。已解决的行内讨论可填 fixed、obsolete、false_positive。未解决的填 open 或 partially_fixed，并额外填写 path、line、severity、title 和可选 category。行号使用新文件的新增行，标题须能在对应评论中找到。GitCode 返回的行内数据可能只有行号，预览时请人工确认文件路径。

```sh
python3 revisions.py config.live.sqlite local.revision.json --config config.json
python3 revisions.py config.live.sqlite local.revision.json --config config.json --apply PREVIEW_DIGEST
```

第一条只读预览。确认状态、评分和对应评论后，将第二条中的 PREVIEW_DIGEST 替换为预览末行摘要。使用实际数据库和配置路径，沿用服务的令牌环境变量。若当前提交或目标分支已变化，请重新检视，避免把旧结论套到新版本。

第二条重新校验远端与本地记录，有待处理或运行中任务时拒绝写入。事务内更新本地检视状态、评分、答复、行内计划和指纹，在 review_revisions 保存修订前后内容。数据库及备份含私有材料，请勿提交。重复应用同一修订不会追加相同记录。
