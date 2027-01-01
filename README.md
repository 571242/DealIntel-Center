# 羊毛情报中心 · DealIntel Center

自托管每日羊毛与科技情报中心（M2 热榜层）。基于 Python 3.12、`uv`、标准库 `sqlite3` 与零重框架纯 HTML/CSS/JS 静态站点构建。

## 目录结构

- `collectors/`：采集层，统一输出 `Item(title, url, source, category_hint, published_at, raw)`，内置按域名限速与本地 HTTP 缓存（TTL + ETag）。M2 包含 GitHub Trending、自定义 RSS/Atom 与模块化直连热榜采集器（`collectors/hotlist/`：7 个 Tier-1 公开热榜默认启用 + 3 个 Tier-2 登录敏感源按需开启，不绕登录墙）。
- `pipeline/`：处理层与静态站生成器，负责 URL 规范化、`(source, canonical_url)` 身份去重、频道映射、`待核实` 可信度标注、JSON/Markdown 审计日志与 `site/` 静态输出。
- `storage/`：单文件 SQLite 生命周期存储（`first_seen`、`last_seen`、`expire_at`、`status`），支持过期自动标记 `expired` 并归档为 `archived`，同时保留完整生命周期历史。
- `site/`：生成的纯 HTML/CSS/JS 静态站输出目录（可直接部署到 GitHub Pages 或单容器 VPS）。
- `tests/`：基于本地 fixture 的单元测试与集成测试。
- `.github/workflows/`：每日 08:30 CST（`30 0 * * *` UTC）自动采集、构建、部署与非静默失败告警工作流。

## 快速开始

```bash
# 安装开发依赖（pytest / ruff）
uv sync

# 运行全部测试
uv run pytest

# 本地运行 M1 采集 -> SQLite 归档 -> 静态站生成 -> 审计日志
uv run dealintel run

# 本地预览生成的静态站
python3 -m http.server 8080 --directory site
```

## 环境变量（密钥仅走环境变量 / Actions Secrets，不落盘）

| 变量名 | 说明 | 默认值 |
| --- | --- | --- |
| `DEALINTEL_RSS_FEEDS` | 自定义 RSS/Atom 源（逗号分隔 URL，或 `name\|url\|category_hint`） | GitHub Blog（HN 热榜启用时自动跳过重复 HN RSS） |
| `DEALINTEL_HOTLIST_SOURCES` | 热榜源选择（`tier1`/`tier2`/`all`/`none` 或逗号分隔平台 key，支持 `-key` 排除） | `tier1`（7 个公开热榜） |
| `DEALINTEL_HOTLIST_LIMIT` | 单个热榜源保留条目上限 | `15` |
| `DEALINTEL_DB_PATH` | SQLite 数据库路径 | `storage/dealintel.db` |
| `DEALINTEL_SITE_DIR` | 静态站输出目录 | `site` |
| `DEALINTEL_CACHE_DIR` | 本地 HTTP 缓存目录 | `storage/cache` |
| `DEALINTEL_AUDIT_DIR` | 运行审计日志输出目录 | `storage/runs` |
| `DEALINTEL_ALERT_WEBHOOK_URL` | GitHub Actions 失败告警 Webhook（可选） | 未配置 |

## 可选单容器 Docker 部署

```bash
docker build -t dealintel-center .
docker run --rm -p 8080:8080 dealintel-center
# 启动时先执行一次在线采集：
docker run --rm -p 8080:8080 -e RUN_COLLECT_ON_START=1 dealintel-center
```
