# 从 V5 或较早的 V6 升级到 v6.7.5

适用于通过 Git 部署、使用默认 config.json 的实例。自定义配置的数据库文件名随配置文件的主名变化。先在原目录执行命令，确认操作的是实际服务目录。

本次升级沿用原有 SQLite 表和会话。完整更新代码、JSON 响应格式及内置复核规则，勿仅复制 Python 文件。升级后按新版规则生成评分缓存，旧评论保持原样。

v6.7.5 沿用数据库与已有会话。请同步新工具和 JSON 文件，确保服务可运行 Git。升级后首次按需拉取只读 Git 对象。本地 `.review-archive/` 包含私有材料，迁移时单独安全保管。回滚前移除旧版不识别的新增配置键。参阅[只读验收与配置](v6.7.md)。

## 1. 停止并备份

1. 检查队列，等待运行和排队中的任务完成。前台服务使用 Ctrl+C。通过 launchd 安装的实例执行 `launchctl bootout "gui/$(id -u)/local.review-twin"`。Linux 使用原来的服务管理器停止实例。
2. 保留原目录、Codex 会话和登录环境。下面的备份包含代码版本、配置及 SQLite 快照。配置、会话、评论和报告均需保密。

```bash
set -e
umask 077
backup=$(mktemp -d "$HOME/review-backup.XXXXXX")
git rev-parse HEAD > "$backup/revision"
cp config.json "$backup/"
for db in config.live.sqlite config.preview.sqlite; do
  if test -f "$db"; then
    sqlite3 "$db" ".backup '$backup/$db'"
    test "$(sqlite3 "$backup/$db" 'pragma integrity_check')" = ok
  fi
done
echo "$backup"
```

如果使用源码压缩包，保留旧版解压目录并跳过 Git 命令。另行保留自定义配置、服务文件及本地改动。

## 2. 在新目录验证

```bash
new="$HOME/review-robot-6.7.5"
git clone --branch v6.7.5 --single-branch https://github.com/number1roy/review-robot.git "$new"
cp "$backup/config.json" "$new/"
for db in config.live.sqlite config.preview.sqlite; do
  if test -f "$backup/$db"; then cp "$backup/$db" "$new/"; fi
done
cd "$new"
python3 deploy.py --check
.venv/bin/python -m unittest -q
```

检查配置中的 Codex 路径和授权 ID。用同一系统用户和同一 Codex 主目录运行。新目录不会自动复制历史工作目录，如需保留，应在停机时将原目录的两个 `*.sqlite.work` 目录一并复制。不要复制虚拟环境。

## 3. 启动并核对

先运行 `python3 deploy.py --once`。该命令只处理预览库，可能消耗模型额度。查验通过后，运行 `python3 deploy.py --publish` 或按 [README](../README.md) 重新生成后台服务文件，二选一。

首次打开各自数据库时程序自动迁移旧表，保留原评论 ID 并增加任务 ID。检查日志是否扫描成功，另开终端运行 `.venv/bin/python twin.py --publish --status`。在测试 PR 主讨论区新发一条 help 检查回写。确认无重复监听。

## 4. 回滚

停止新实例，单独备份升级后的库。重新启用保留的旧目录和升级前数据库。切勿用旧程序写入新库。若新版本已发布评论，先核对新旧任务和平台回执，避免旧游标重放新指令。后台服务文件应指回旧目录。无法确认时先用预览模式检查。
