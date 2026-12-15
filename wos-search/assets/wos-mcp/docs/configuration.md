# 客户端与运行配置

## Codex

```powershell
codex mcp add wos-search -- uv --directory D:\Projects\tools\mcp-tools\wos-mcp run --locked wos-mcp
```

等价 TOML：

```toml
[mcp_servers.wos-search]
command = "uv"
args = ["--directory", "D:\\Projects\\tools\\mcp-tools\\wos-mcp", "run", "--locked", "wos-mcp"]
startup_timeout_sec = 60
tool_timeout_sec = 120
```

修改客户端配置后，按客户端要求刷新 MCP 或重新开启会话。本项目延迟到第一次需要浏览器时才启动下游，工具发现本身不依赖 Chrome。

## 通用 MCP 客户端

```json
{
  "mcpServers": {
    "wos-search": {
      "command": "uv",
      "args": ["--directory", "D:\\Projects\\tools\\mcp-tools\\wos-mcp", "run", "--locked", "wos-mcp"]
    }
  }
}
```

## 环境变量

| 名称 | 默认值 | 作用 |
| --- | --- | --- |
| `WOS_CHROME_COMMAND` | Windows 为 cmd，其他系统为 npx | 下游 MCP 可执行程序 |
| `WOS_CHROME_ARGS` | JSON 数组，默认 npx 启动固定版 1.13.0，并开启 autoConnect、关闭使用统计与 CrUX | 下游启动参数 |
| `WOS_PAGE_ID` | 自动选择 | 多个 WoS 标签页时固定目标；否则优先当前选中的 WoS 页，再选最后一个 |
| `WOS_TIMEOUT_SECONDS` | 60 | 下游 MCP 调用超时 |
| `WOS_REQUEST_TIMEOUT_SECONDS` | 40 | 页面内 fetch 超时 |
| `WOS_MIN_INTERVAL_SECONDS` | 1.1 | 单进程请求开始时间间隔 |
| `WOS_CACHE_TTL_SECONDS` | 120 | 搜索内存缓存时长；0 禁用 |
| `WOS_CACHE_SIZE` | 64 | 缓存上限；0 禁用 |
| `WOS_SEARCH_TTL_SECONDS` | 1800 | 本地结果集句柄时长 |
| `WOS_MAX_SEARCHES` | 128 | 本地结果集句柄上限 |

`.env` 不自动加载。首次安装想避免每次依赖 npx 查包，可在项目内安装官方包（`.browser-tools` 已被忽略）：

```powershell
npm install --prefix .browser-tools chrome-devtools-mcp@1.13.0 --no-audit --no-fund
$env:WOS_CHROME_COMMAND = (Get-Command node).Source
$env:WOS_CHROME_ARGS = ConvertTo-Json -Compress -InputObject @(
  'D:\Projects\tools\mcp-tools\wos-mcp\.browser-tools\node_modules\chrome-devtools-mcp\out\Default\gen\src\bin\chrome-devtools-mcp.js',
  '--autoConnect', '--no-usage-statistics', '--no-performance-crux'
)
uv run wos-mcp
```

MCP 客户端也可以在其服务配置的 `env` 中设置上述变量。本地路径只指向这个子项目，不依赖调研聊天的临时目录。

SID、Cookie、学校账号均不作为工具参数，不应填进此配置。授权只通过 Chrome 自身正常会话完成。

## 常见错误

| code | 处理 |
| --- | --- |
| `chrome_unavailable` / `chrome_tool_error` | 检查 Chrome 运行、远程调试及连接授权 |
| `wos_tab_missing` / `wrong_page` | 在 Chrome 打开支持的 WoS 页面 |
| `no_session` / `session_expired` | 在 WoS 页面手动完成一次搜索 |
| `verification_required` | 用户在 Chrome 处理网站验证后再请求；不自动绕过 |
| `access_denied` | 检查机构订阅与所选数据库 |
| `rate_limited` | 停止请求，稍后再试 |
| `search_expired` | 重新执行检索获取新 search_id |
| `incomplete_response` / `invalid_response` | 页面可能返回非预期内容，或接口格式已变化 |
| `wos_api_error` | 检查原生检索语法、字段和参数；错误消息已做基础脱敏 |
