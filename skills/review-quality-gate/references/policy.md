P0/P1 必须给出直接影响、可达性与反证。性能或精度推测不作缺陷。P3 的 CLI 错误或排障误导可保留，不能因风格主观偏好扣分。
类别用 correctness/security/performance/compatibility/documentation/test 或 style/naming/comment_redundancy/formatting。
验证器参数（path 由宿主提供，expected 表示合理预期，实际不符支持缺陷主张）：
python: op=docstring/definition/decorator/arity/import/call，symbol、expected、line 或 decorator。
yaml: keys 数组、expected。precommit: hook、input、expected，scope=path 仅检查过滤，field 可核对声明。
regex: pattern、input、expected。reference: target、relative。dependency: requirements 列表。
documentation: op=pair/cli/signature、source、symbol、parameter。operator: op=tail/align/shape/arity/capacity、values 正整数数组、expected。
不得输出可执行代码或不可信路径。不得将上次误报继续引用为扣分项。评分理由仅针对通过筛选的问题，非缺陷缺口必须提供具体依据。
多个文件仅在一处修复能解决所有问题时使用同一 root，格式为变更文件路径::符号与必要条件。
dependency 的 section 对 pre-commit 为 Hook ID，对 Dockerfile 为指定 RUN 行号。documentation 支持 environment 读取。
