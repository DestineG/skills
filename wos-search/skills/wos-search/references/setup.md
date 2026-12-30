# 智能体安装引导

## 环境检查

SKILL_ROOT是当前SKILL.md所在目录，不可硬编码作者的C/D盘路径。先运行`python SKILL_ROOT/scripts/check_environment.py`。该脚本只报告可执行路径、版本、内置源码是否齐全和当前技能目录对应的配置片段，不读取凭证、不改配置、不联网、不启动Chrome。找不到python时先指导用户从可信发行渠道安装Python≥3.12或uv。依赖需要uv、Node.js LTS、npm/npx和Chrome144+。

## 安装连接器

推荐通过 `skill-hub` 一键隔离构建与注册（会在不可变修订目录外侧创建 `.venv`、按 `assets/wos-mcp/requirements.lock` 纯 SHA-256 哈希安装依赖，并自动注册 `shub-wos-search--wos-mcp`）：

```text
shub install wos-search --to agy,claude,codex
shub doctor --unit wos-search --mcp-smoke
```

手动离线/源码安装方式（仅在未用 `skill-hub` 时使用，须先经用户确认）：

```text
uv pip install --python .venv --no-cache --no-config --require-hashes --only-binary :all: --no-deps -r assets/wos-mcp/requirements.lock
uv pip install --python .venv --no-cache --no-config --no-deps --no-build-isolation ./assets/wos-mcp
```

Python锁定环境只在本机创建，不随技能分享。下游Chrome DevTools由npx启动固定版本1.13.0，首次运行会联网取得该包，也需告知用户。不要分享.node_modules、.browser-tools或浏览器数据。

## 客户端配置

先查是否已有wos-search，不打印整个客户端配置或env。已有配置能用就复用。若路径失效，说明将改哪个连接器并取得同意，备份配置且只更新该条目，不覆盖其他服务器。

Codex CLI可在用户同意后执行（参数数组传递，路径含空格需正确引用）：

```text
codex mcp add wos-search -- uv --directory SKILL_ROOT/assets/wos-mcp run --locked wos-mcp
```

没有codex CLI时，用环境检查脚本返回的TOML片段引导用户配置；通用MCP客户端使用对应JSON，详见内置assets/wos-mcp/docs/configuration.md。不要把服务的配置安装当成当前会话已经发现新工具。客户端按自身要求刷新或重开会话。

## 用户手动步骤

让用户保持Chrome打开，在chrome://inspect/#remote-debugging开启Chrome支持的远程调试，连接授权由用户确认；打开机构可访问的WoS页面，登录并手动完成一次简单检索。支持https://www.webofscience.com、webofscience.com和webofscience.clarivate.cn。不得把调试服务开放到公网或共享浏览器会话。

## 验证

1. 内置连接器协议和单元测试：在隔离虚拟环境中运行 `pytest -q assets/wos-mcp/tests`（默认跳过 `@pytest.mark.live` 真实浏览器测试）。
2. 新客户端会话中发现5个WoS工具，调用capabilities和session_status。
3. 用户同意后以其关键词或一个DOI做一次最小真实搜索。不自动启用整套live测试或批量检索；验证码/登录/权限失败时停止并提示。

随包可重复验证脚本：使用 `skill-hub` 托管的 `.venv` Python 运行 `scripts/test_connection.py`（或 `shub doctor --unit wos-search --mcp-smoke`）只检查MCP协议和工具目录，不连接Chrome；用户允许真实搜索后加`--live`，会检查会话并检索一个固定DOI，不自动绕过验证。可加`--query`替换检索式。此脚本在同一个MCP会话中调用工具，结果仅打印总数及少量记录，不保存凭证。

常见问题：chrome_unavailable=Chrome设置/连接；no_session/session_expired=请用户手动检索登录；verification_required=用户验证码；access_denied=机构订阅；rate_limited=停止稍后再试。安装成功、工具发现成功和真实检索成功是三种不同结果，分开报告。

## 分享

将完整wos-search目录打包，只包含skill说明、脚本、连接器源码/锁定文件/文档/测试。排除.git、.venv、__pycache__、.pytest_cache、.ruff_cache、.browser-tools、dist、环境配置及凭证。接收方解压到自己的技能目录，再由智能体按本文引导。原作者客户端配置不一起分享。

可用`python SKILL_ROOT/scripts/package_skill.py --output 技能目录之外/wos-search.zip`生成干净压缩包并逐文件核对内容；默认不覆盖已有压缩包。该脚本不会自动上传或发布。
