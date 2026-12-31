# AGENTS.md — 羊毛情报中心

先读 DESIGN.md，按 M1→M6 里程碑推进，每轮一个聚焦 PR。
参考项目借鉴思路与结构，尊重许可证：MIT 可参考实现，GPL/AGPL（TrendRadar/RSSHub）只借鉴思路不复制代码。
质量红线：不编造链接/数据，未核实标「待核实」；身份去重；临期（24h）单独标记推送；
采集限速+缓存，不绕登录墙；每轮运行记录 hits/candidates/stored/duplicates/filtered/added。
密钥走环境变量/Actions Secrets，不落盘。AI 分级用 OpenAI 兼容接口，规则初筛在前省调用。
