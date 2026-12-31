# 羊毛情报中心（DealIntel Center）设计文档

## 目标
一个自托管的个人情报中心：每天自动采集全网免费资源/高价值优惠/科技热点/开源动态，
去重、AI 分级、分类整理，生成精选简报 + 分区详情；临期/闪电好东西单独提醒。
数据更新靠 GitHub Actions 每日定时；代码进化靠 Stitch Loop 持续 PR 完善。

## 参考项目（借鉴思路与结构，尊重各自许可证，不直接复制 GPL/AGPL 代码）
- ZiChuanLan/Resource-radar (MIT)：羊毛聚合分频道、屏蔽词初筛→AI 语义分级→跨源去重、单容器+SQLite、Telegram 推送
- sansan0/TrendRadar (GPL-3.0，仅借鉴思路)：多平台热搜、关键词/AI 筛选、话题生命周期、多渠道推送
- newsnext/newsnow (MIT)：实时热榜阅读站、自适应抓取间隔、缓存
- imsyy/DailyHotApi (MIT)：60+ 平台热榜统一 JSON/RSS 路由结构
- DIYgod/RSSHub (AGPL，仅作外部数据源思路)：万物皆可 RSS
- mahdikarray/signal-desk (MIT)：零依赖每日情报站、GitHub Pages 每日重建、AI 模型价格/优惠、GitHub Trending

## 架构（五层）
1. 采集层 collectors/：每源一个模块，统一输出 Item{title,url,source,category_hint,published_at,raw}
   - 热榜：微博/知乎/B站/抖音/HackerNews 等（参考 DailyHotApi 路由结构，自适应间隔+缓存，参考 newsnow）
   - 定向源：LINUX DO 福利/AI/开源板块、GitHub Trending、Reddit、官网活动页、RSS 自定义源
   - X 闪电信号：间接定向搜索（site:x.com 不可用时用关键词+镜像源），标注来源可信度，不假装直读
2. 处理层 pipeline/：身份去重（URL 规范化+标题指纹）→ 屏蔽词/规则初筛（省 AI 调用）→
   AI 分级（价值分/临期标记/可信度/一句话人话解释，OpenAI 兼容接口，模型可配）→ 分类频道
   频道：真免费羊毛 / 付费优惠 / AI·科技情报 / 开源项目 / 模型动态 / 游戏限免
   严格区分：直接免费 vs 条件免费 vs 试用 vs 抽奖 vs 付费（借 Resource Radar）
3. 存储层：SQLite 单文件；条目含 first_seen/last_seen/expire_at/status(active/expired/archived)；
   过期自动归档；保留历史支持话题生命周期（借 TrendRadar）
4. 呈现层：静态站每日生成（GitHub Pages）或单容器服务（VPS Docker）二选一可配；
   首页精选简报 6-8 条（人话解释+来源+可信度标签），下方分区详情；未覆盖源诚实标注
5. 推送层：临期（24h 内截止）/闪电好东西单独推送（Telegram/邮件/Webhook 可配），每日简报可选推送

## 自动运行
- GitHub Actions cron 每日 08:30 CST 采集+处理+生成站点；失败要告警不静默
- 密钥走 Actions Secrets / 环境变量，不落盘；AI 接口 OpenAI 兼容可换模型
- 成本意识：规则初筛在前，AI 只处理候选；记录每轮 hits/candidates/stored/duplicates/filtered/added

## 质量红线
- 不编造：未核实标注「待核实」，来源链接必须真实可达
- 去重是身份去重不是标题相似糊弄；同事件多源合并展示
- 采集遵守源站规则：限速、缓存、不绕登录墙（登录可见内容走人工/授权渠道，不硬闯）
- 每轮运行日志可查：源覆盖率、失败源、新增数

## 里程碑（Loop 按序推进，每轮一个 PR）
M1 骨架：仓库结构+Item 模型+SQLite+2 个采集源（GitHub Trending + RSS）+静态站生成+Actions 每日跑通
M2 热榜层：接入 6+ 平台热榜，自适应间隔与缓存
M3 处理层：去重+屏蔽词+AI 分级+频道分类+临期标记
M4 定向源：LINUX DO/GitHub/Reddit/活动页；X 间接信号
M5 推送层：临期提醒+每日简报推送
M6 打磨：话题生命周期、搜索、收藏、源健康面板

## 技术选型建议（Loop 可调整并在 PR 说明理由）
Python 3.12 + uv，或 Node 22；SQLite；静态站纯 HTML/CSS/JS 无重框架；Docker 单容器可选。
