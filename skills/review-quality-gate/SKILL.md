---
name: review-quality-gate
description: 按变更归因、证据和影响筛选正式意见。
---
每条候选回答：本次变更如何引入或扩大缺陷，合法输入与触发路径，实际影响，证据与反例，设计目标，不改的后果，修复收益和已有工具覆盖情况。
未核实影响不得扣分或列为正式问题。无关存量、命名偏好、等价重写、无实际影响的冗余注释、工具已处理的纯格式问题均省略。
低价值用 value=low；确有影响填写 trigger、impact、evidence。introduced_by_pr 表示归因已核实。design_conflict 表示需求与缺陷判断相冲突。
root 填稳定的根因符号及错误条件，不含行号。仅同一处修复可消除的情况共享 root。complex 表示跨文件或复杂推断。
verification 填 none 或适用验证器名，arguments 填 JSON 对象字符串，包含 basis（具体契约依据），没有时填 {}。无权执行任何命令。
旧问题状态 open 仅用于问题确实成立。原判断错误标 false_positive，需求失效标 obsolete，已证实修复标 fixed，证据不足 unknown，确认回归 regressed。
不要把原有行为当成需求，优先比对关联验收标准。按单条证据判定，其他文件未覆盖不影响已确认修复。缺自动化用例需指明未覆盖的实际风险。
verification_required 表示本地验证是否是确认该缺陷的必要条件。必须依靠验证才能证明的事实填 true 并选择对应验证器。源码已直接证明、验证仅作补充时填 false。verification=none 时填 false。不能取得必要证据时保留待核实，不能因验证失败扣分。
