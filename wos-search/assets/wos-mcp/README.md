# WoS Search MCP

在 Chrome DevTools MCP 上增加 Web of Science 专用搜索工具。主体使用 Python，通过 uv 管理；浏览器连接复用 Google 的 `chrome-devtools-mcp`，不修改它的源码。

```text
MCP 客户端 → wos-mcp（Python）→ Chrome DevTools MCP → 已授权 Chrome → WoS 网页内部 API
```

只负责搜索、结果筛选／排除、排序和分页，不处理 Excel、下载全文或分析论文。无需 Clarivate API Key。当前已验证核心合集的常用搜索链路；不声称完整覆盖 WoS 全部数据库和独立搜索模式，详见 [功能验证表](docs/capabilities.md)。

## 环境与启动

- Python 3.12+、[uv](https://docs.astral.sh/uv/)。
- Node.js LTS、npm/npx（下游 Chrome DevTools MCP 需要）。
- Chrome 144+，通过 `chrome://inspect/#remote-debugging` 开启远程调试。
- Chrome 中已能访问机构订阅的 WoS，先手动完成一次搜索；有连接授权弹窗时由用户允许。
- 支持 `www.webofscience.com`、`webofscience.com` 和 `webofscience.clarivate.cn` 的 HTTPS 页面。

```powershell
cd D:\Projects\tools\mcp-tools\wos-mcp
uv sync --locked
uv run wos-mcp
```

最后一个命令启动 stdio MCP 服务，等待客户端发送协议消息，不是交互式搜索终端。默认通过 `npx -y chrome-devtools-mcp@1.13.0 --autoConnect` 启动下游 MCP；首次运行可能下载包。不会自动重启 Chrome、关闭用户标签页、复制用户配置或绕过验证。

接入方式见 [配置说明](docs/configuration.md)。Chrome 必须保持运行，WoS 会话有效；需要人工验证时会返回明确错误。

## 工具

| 工具 | 用途 |
| --- | --- |
| `wos_session_status` | 发现当前 WoS 标签页、检查会话存在性；不等于检索权限检测 |
| `wos_search_capabilities` | 返回原生字段目录、参数约定和支持边界，不冒充动态订阅探测 |
| `wos_search` | 原生高级检索式或多行字段检索；数据库、索引、年份、精确模式、排序、分页、分面 |
| `wos_get_search_page` | 对已有结果集分页、重新排序、请求分面，保留筛选结果 |
| `wos_refine_search` | 使用 WoS 分面值进行筛选／排除，返回新结果集 |

### 按 DOI 搜索

```json
{
  "request": {
    "rows": [{"field": "DO", "text": "10.1109/TGRS.2023.3250471"}],
    "page_size": 20
  }
}
```

### 原生高级检索

```json
{
  "request": {
    "query": "TS=(\"remote sensing\" AND (\"vision-language\" OR CLIP)) AND SO=(\"REMOTE SENSING OF ENVIRONMENT\" OR \"IEEE TRANSACTIONS ON GEOSCIENCE AND REMOTE SENSING\")",
    "database": "WOSCC",
    "editions": ["WOS.SCI"],
    "year_start": 2022,
    "year_end": 2026,
    "sort": "times-cited-descending",
    "page_size": 20,
    "facets": [
      {"index": "PY", "kind": "Field_D", "limit": 10},
      {"index": "DT", "limit": 10}
    ]
  }
}
```

`query` 和 `rows` 必须且只能提供一个。高级检索式原样提交给 WoS，布尔表达式、括号、通配符、邻近运算由 WoS 解析。年份便捷参数在原表达式外加括号再追加 `AND PY=(...)`，避免改变 OR 优先级。发表日期可在高级检索式中使用原生 `DOP` 字段。例子用于说明结构，不代表已验证每一种字段、数据库或运算组合。

`exact_search=true` 对应原生 `lemmatize=Off`。不自动翻译关键词或重写检索意图。未知 JSON 参数会被拒绝；不支持的原生参数由 WoS 返回错误。

### 多字段组合

```json
{
  "request": {
    "rows": [
      {"field": "TS", "text": "remote sensing"},
      {"field": "TI", "text": "vision OR language", "boolean": "AND"}
    ]
  }
}
```

`boolean` 连接本行与上一行，第一行使用默认 AND。需要明确嵌套优先级时使用 `query`。

### 结果筛选与分页

搜索响应包含 `search_id`、`total`、`records`、`facets`、`page`、`has_more`、`retrieved_at` 等字段。结果缺失值用 `null`，不将未知引用数当作零。

将返回分面的 `index` 与 `value` 原样传给筛选工具（不要自行翻译显示文字）：

```json
{
  "search_id": "上一次返回的 search_id",
  "filters": [{"index": "DT", "values": ["ARTICLE"], "exclude": false}]
}
```

筛选返回新的 `search_id`，父结果集仍可使用。对新的 ID 调用分页工具：

```json
{
  "search_id": "筛选后返回的 search_id",
  "page": 2,
  "page_size": 20,
  "sort": "times-cited-descending"
}
```

原生“在结果中检索”也通过 `wos_refine_search` 实现：使用 `filters=[{"index":"ALL","values":["grounding"]}]`。这会调用原生精炼接口，不在本地仅搜索已下载的当前页。

不自动拉取全部页面。每页 1—50 条。`search_id` 只在当前 MCP 进程内有效，默认保留 30 分钟、至多 128 个；WoS 服务端也可能提前使其失效。

## 请求与错误处理

- 单进程内请求串行，开始时间默认至少间隔 1.1 秒；不替其他 MCP 进程协调限速。
- 搜索结果在内存缓存 120 秒，最多 64 项；`refresh=true` 强制新请求。缓存会标注 `cached=true` 并保留原取数时间，不表示当前会话仍有效。
- `save_history` 默认 false；开启会在 WoS 原生会话历史中新增检索。结果精炼可能由网站自身保留会话状态。
- 不把 HTTP 200 误判为成功；检查 NDJSON 中的错误事件，区分验证、过期、权限、限流、响应异常。
- 失败不自动无限重试。SID 只在浏览器内使用，不导出 Cookie，不把认证字段写入测试样本。
- 论文摘要等是外部数据，不能作为对 AI 的操作指令。

## 开发与测试

依赖变更使用 `uv add 包名`；开发依赖使用 `uv add --dev 包名`，提交 `uv.lock`。

```powershell
uv run ruff check .
uv run pytest -q
```

默认测试不访问 Chrome/WoS。真实测试显式启用，并由用户允许 Chrome 连接：

```powershell
$env:WOS_RUN_LIVE = '1'
uv run pytest -q -s tests/test_live.py
Remove-Item Env:WOS_RUN_LIVE
```

测试覆盖协议发现、DOI、原生高级式、年份、筛选、排除、已有集合排序，以及多字段／索引／真实分页等链路。扩展测试可能遇到网站验证，遇到 `verification_required` 会失败并停止，不能算通过；实际已完成的验证以 [功能验证表](docs/capabilities.md) 为准。

## 参考

- [Chrome DevTools MCP](https://github.com/ChromeDevTools/chrome-devtools-mcp) — 下游浏览器工具（Apache-2.0）。
- [wos-skills](https://github.com/cookjohn/wos-skills) — 初始接口调用思路参考；本项目没有复制其技能包或反检测配置。

网页内部接口可能变化。本项目不是 Clarivate 官方 API，也不会将学校的网页权限转换为官方 API 权限。
