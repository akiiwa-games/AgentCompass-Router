# 关键决议归档

本文件记录本工程经确认的设计、架构、范围与口径决议。开启新功能、修改既有行为或发起决策卡前请先查阅本文件，已定事项直接遵循，不再重复提问。

- **2026-12-03 · dispatch-monitoring-and-p1-fixes · AgentCompass 本机派发持续监控与下一步修复方案**：选 `A`（建每日 09:00 Paseo 巡检，并立刻依次修 dispatch.sqlite3 性能与非 Paseo 降级污染） <!-- kd:d-6352eb008e -->
- **2026-12-03 · ac-uf-pool-reset-fallback · 统一 UF 与 AC 托盘多账号池到期时间口径**：选 `B`（UF 与 AC 托盘展示层无论消耗多少均统一取 counted 有效成员中的最早重置时间 `min`，保持路由层 `usage_reading.pooled_reading` 既有契约不变） <!-- kd:d-26ff8f5e48 -->
- **2026-12-04 · dispatch-health-schedule-permission · 每日巡检定时任务怎么免确认：需要你本人点一下**：放行今天这条命令，定时任务设为 bypassPermissions，告警改发本会话 <!-- kd:d-c66f4af9a1 -->
- **2026-12-04 · AgentCompass · 取消勾选后的续用 · 取消勾选后，已有 worker 还能不能续用**：取消勾选后续用也拦截：父会话给已有 worker 发新一轮、roll --resume、LiWork 续派都拒绝，只有你点名的路线放行 <!-- kd:d-a433cc43a2 -->
- **2026-12-04 · release-0713-and-usage-float · 两处修复已合入本地 main：发哪些版本**：发 AgentCompass v0.7.13 和 Usage Float v1.3.8 <!-- kd:d-bdc6b53a8f -->
