# 原生功能对照与验证状态

验证日期：2026-11-12。站点：`webofscience.clarivate.cn`；数据库：Web of Science Core Collection。通过真实 MCP stdio 客户端调用 Python 服务，再经 Chrome DevTools MCP 调用网页接口。

## 已完成的验证

| 原生功能 | 工具参数 | 验证依据 |
| --- | --- | --- |
| DOI 检索 | rows / DO | 原生网页与 MCP 都命中 RSVG 一篇，WoS ID 为 WOS:000961107300016 |
| 高级检索 | query | 从原生 Query Builder 观察请求格式，无 rowField 的 rowText 原样提交 |
| 年份条件 | query / PY 或 year_start + year_end | DOI + PY=2023 命中同一篇；2023—2025 主题搜索返回记录年份均在区间内 |
| 多字段 AND + 年份 | rows、year_start/end | 编译为高级式的 TS、TI、PY 组合与原生高级式比较总数和前两篇 ID；无年份便捷参数的多行原生请求尚待扩展实测 |
| 索引 | editions | SCI 参数真实请求成功；未逐个验证其他索引 |
| 精确检索开关 | exact_search | 使用原生 lemmatize=Off，组合搜索成功；未穷举词形差异 |
| 引用排序 | sort | 连续两页四条记录引用数递减 |
| 真正分页 | page / page_size | 主题搜索 337 条，每页两条，第二页与第一页 ID 不重合，总数一致 |
| 分面 | facets | 返回 DT、PY、OA 分面及原生值，DT.ARTICLE 可正确归一化为 ARTICLE |
| 筛选 | filters | DT=ARTICLE 保留测试论文 |
| 排除 | filters / exclude | 排除 ARTICLE 后测试集合变为零篇 |
| 结果内检索 | filters / ALL | 已观察原生 Search within results 的 ALL=grounding 请求格式；新 MCP 端到端验证待完成 |
| 已筛选集合分页／排序 | search_id | 使用服务端 qid 的 runQueryGetRecordsStream，不重新执行原始查询 |
| HTTP 200 验证失败识别 | 自动 | 真实观察 Server.passiveVerificationRequired，离线回归不允许误报空结果成功 |
| MCP 协议 | stdio | 工具发现、跨多个请求生命周期及正常退出通过实测 |

“请求成功”不等于所有设置语义都已独立验证。例如 SCI、精确检索当前只验证了真实请求可用，后续可用差异样本加强核对。337 是测试时计数，不应视为固定文献数量。

第一次完整真实测试通过（DOI、高级式、年份、筛选、排除、排序）；扩展到组合检索、SCI、精确模式和第二页的测试也通过。随后再次扩展原生多行字段与结果内检索时，WoS 在组合搜索阶段返回 `Server.passiveVerificationRequired`，程序正确报告 `verification_required`，未继续请求或绕过。后两项尚未完成新 MCP 端到端验证，用户手动恢复会话后可重跑显式 live 测试。

## 可透传但尚未逐项核对

- 核心合集原生字段目录中的其他字段，包括作者、单位、期刊、DOP 日期、学科等。
- OR、NOT、NEAR/n、通配符及复杂嵌套：不在本地模拟语义，交给 WoS；参数保留通过单元测试，尚未逐个进行网页对照。
- SCI 以外索引，以及 ALLDB、MEDLINE 等其他数据库的原生 product code：订阅、接口模式及字段可用性需要各自验证。
- 其他原生排序标识可传入，未将所有排序菜单值硬编码为已验证功能。
- 更多分面索引可按原生 index/kind 请求；目前只验证 DT、PY、OA，不宣称任意 index 都可用。
- save_history 显式开启；没有提供历史集合的列举、清理和组合管理工具。

`wos_search_capabilities` 是核心合集的字段目录与支持说明，不会假称已实时探测当前账号全部订阅、字段或索引。

## 明确不在当前版本范围

- Smart Search 的语义检索／研究者搜索。
- Cited Reference Search、化学结构检索等独立模式。
- 报告、提醒、Marked List 管理、批量导出、全文下载。
- Excel 补全、摘要分析与创新点提炼。

## 请求契约

| 操作 | 已观察并验证的接口 |
| --- | --- |
| 字段／高级搜索 | POST /api/wosnx/core/runQuerySearch |
| 结果筛选、排除、结果内检索 | POST /api/wosnx/core/runQueryRefine |
| 已有结果分页与重新排序 | POST /api/wosnx/core/runQueryGetRecordsStream |

SID 在浏览器中从当前同源请求记录取得，仅用于同源 fetch。项目不包含认证样本，不使用反检测参数，不绕过验证。
