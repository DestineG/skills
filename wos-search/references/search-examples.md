# 最小检索示例

工具命名空间由客户端提供，以下为工具基础名。先调用wos_search_capabilities确认参数，再按用户目标选择。

DOI：wos_search的request为`{"rows":[{"field":"DO","text":"10.1109/TGRS.2023.3250471"}],"page_size":5}`。

主题/年份：`{"query":"TS=(\"remote sensing\" AND \"vision language\") AND PY=(2022-2026)","database":"WOSCC","editions":["WOS.SCI"],"page_size":20}`。示例年份不是默认限制，布尔词和词组必须按用户意思构造。

query与rows互斥；嵌套OR优先用query。exact_search=true会关闭原生词形扩展，不应静默打开。不要声称每个数据库、索引和字段都在当前账号可用。

筛选：wos_refine_search使用返回的search_id及原分面token，如`{"search_id":"返回ID","filters":[{"index":"DT","values":["ARTICLE"],"exclude":false}]}`。使用新返回ID继续分页。wos_get_search_page支持page、page_size和sort（如times-cited-descending）。每页最多50，句柄默认30分钟且只在本MCP进程内有效；不自动导出全部记录。

用户只问检索时不要额外安装Excel依赖、下载全文或进行未经请求的引用分析。需要导出/汇总时先确认范围，实际检索字段缺失不编造。
