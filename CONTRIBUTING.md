# 贡献指南

从 main 创建功能或修复分支。请在 PR 中说明触发条件、实际影响、最小修复和测试结果。修改历史状态、评分或回写逻辑时，加入能够在旧行为下失败的测试，覆盖重复执行和异常分支。

在 macOS 或 Linux 的仓库根目录运行以下命令。首次下载 Python 依赖和固定版本规则需要网络。自动化测试使用模拟平台和模型，无需真实令牌或 Codex 登录。

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install --only-binary=:all: -r requirements-ci.txt
REQUIRE_COVERAGE=1 sh scripts/ci.sh
```

覆盖率统计范围、故障注入检查和可选的真实模型回放见[回归说明](docs/pr-regressions.md)。

仅提交脱敏的测试数据。不要上传 config.json、数据库、日志、会话、密钥或私有 PR 内容。真实模型预览会消耗额度，请和常规测试分开进行。修改命令或配置时同步更新 README 和变更记录。
