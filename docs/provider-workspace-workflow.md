# Provider 工作区接入与归档

将当前线程的真实用户请求保存为声明文件。声明应包含项目 ID 和仓库绝对路径。新项目还需包含显示名称，并用 `--name` 传入。重跑已登记的项目可以省略 `--name`。Provider 在写入前会校验声明的线程、原始消息及任务登记凭据。

```bash
rtk bash ~/codex/scripts/knowledge-provider.sh register --connect \
  --project example --name example --cwd /absolute/path/example \
  --declaration-file /tmp/actual-user-request.txt --dry-run
```

需要登记 Git 远端时同时传入 `--repository-id` 和 `--remote-url`。Provider 检查远端身份确实存在于指定仓库根目录。把 `--dry-run` 改为 `--apply` 后，Provider 分步登记主体、绑定目录、登记可选的仓库身份并回查路由。`CONNECTED` 且 `persisted=true` 表示接入完成。发生部分写入时先检查 `steps` 和 `failed_step`，再以同一已核验的请求重跑；已完成的步骤会复用。若凭据过期，使用当前线程仍有效的真实请求重新授权。

常规项目归档固定使用接入时核验过的仓库目录。其他项目的源码、构建目录与工作树可以用于取证，归档仍指向目标项目。

```bash
rtk bash ~/codex/scripts/knowledge-provider.sh archive --require-workspace \
  --cwd /absolute/path/example --subject project:example \
  --source /tmp/sanitized-note.md --kind debug-record --sanitized --dry-run
```

`WORKSPACE_UNBOUND` 或 `WORKSPACE_STALE` 时核对目录绑定。`ROUTE_CONFLICT` 时核对期望项目和解析到的项目。回执用目录摘要标识传入路径，避免暴露本地目录。预检成功后以同一组参数执行 `--apply`，并以 `ARCHIVED` 或 `ALREADY_ARCHIVED` 且 `persisted=true` 确认候选落盘。
