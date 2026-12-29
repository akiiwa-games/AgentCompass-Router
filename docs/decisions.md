# 关键决议归档

本文件记录本工程经确认的设计、架构、范围与口径决议。开启新功能、修改既有行为或发起决策卡前请先查阅本文件，已定事项直接遵循，不再重复提问。

- **2026-12-03 · dispatch-monitoring-and-p1-fixes · AgentCompass 本机派发持续监控与下一步修复方案**：选 `A`（建每日 09:00 Paseo 巡检，并立刻依次修 dispatch.sqlite3 性能与非 Paseo 降级污染） <!-- kd:d-6352eb008e -->
- **2026-12-03 · ac-uf-pool-reset-fallback · 统一 UF 与 AC 托盘多账号池到期时间口径**：选 `B`（UF 与 AC 托盘展示层无论消耗多少均统一取 counted 有效成员中的最早重置时间 `min`，保持路由层 `usage_reading.pooled_reading` 既有契约不变） <!-- kd:d-26ff8f5e48 -->
- **2026-12-04 · dispatch-health-schedule-permission · 每日巡检定时任务怎么免确认：需要你本人点一下**：放行今天这条命令，定时任务设为 bypassPermissions，告警改发本会话 <!-- kd:d-c66f4af9a1 -->
- **2026-12-04 · AgentCompass · 取消勾选后的续用 · 取消勾选后，已有 worker 还能不能续用**：取消勾选后续用也拦截：父会话给已有 worker 发新一轮、roll --resume、LiWork 续派都拒绝，只有你点名的路线放行 <!-- kd:d-a433cc43a2 -->
- **2026-12-04 · release-0713-and-usage-float · 两处修复已合入本地 main：发哪些版本**：发 AgentCompass v0.7.13 和 Usage Float v1.3.8 <!-- kd:d-bdc6b53a8f -->
- **2026-12-07 · gemini-desktop-antigravity-where · Gemini 桌面版内置 Antigravity：在哪台机器上接入**：在本机安装 Gemini 桌面版并实测内置 Antigravity <!-- kd:d-f91a75210e -->
- **2026-12-07 · gemini-task-mode-consent · Gemini Task 模式首次使用同意：要不要启用**：我来点 Continue 并打开远程电脑网络访问，worker 继续实测跑仓库测试 <!-- kd:d-1fa36a1e46 -->
- **2026-12-07 · workspace-local-only-for-github-repos · 仓库工作能否自动路由到 Dot 等远端**：自定义做法（改代码的应该也能路由到远端吧？我印象里是有这个能力的。此外还有私有仓库应该也能路由到远端？） <!-- kd:d-79b313ec9c -->
- **2026-12-07 · remote-surfaces-auto-selection · 远端仍不会被自动选中：按哪种范围解决**：同分时优先不占有限额度的路线，并把 Gemini Task 和 ChatGPT Web 只读评审接入自动路由 <!-- kd:d-e990011be6 -->
- **2026-12-07 · gemini-app-capacity-value · Gemini 应用额度大小没有公开数据：用什么值**：先按 Antigravity Gemini 档的 5 倍声明估计值（每 5 小时 100 美元、每周 645 美元），标注为维护者估计 <!-- kd:d-76fb7e7607 -->
- **2026-12-07 · remote-routes-still-not-first · 远端路线用不上的真因：未推送的工作送不出去**：推到私有中转仓库，远端按提交取用 <!-- kd:d-77b59bec9b -->
- **2026-12-08 · gemini-github-link · Gemini 读私有中转仓库要先关联 GitHub：是否关联**：在一个 Gemini 账号上关联 GitHub，随后实测 <!-- kd:d-c0c9db83a9 -->
- **2026-12-08 · release-clean-machine-check-remote · 沙箱验证移到远端：Dot 跑不了 Windows，改用哪里**：把安装包的安装、使用、卸载检查移到 GitHub Windows 运行机，本机不再开沙箱 <!-- kd:d-cba6d05dc0 -->
- **2026-12-08 · gemini-app-routable · Gemini app 浏览器没开时，过了重置的窗口怎么读**：过了重置的窗口按重置后已清零读，下次重置往后推一个窗口长度；被选中时由任务运行自己启动 Chrome（最小化，跑完关掉）｜备注：主会话依惯例确认：依既有决议代答：方案 B 违反用户 2026-11-05 定的「检查不在桌面弹窗」规则，也违反产品现有设计（gemini_task.py 文档：从不为读额度启动已停止的浏览器）。方案 A 沿用路由器已有的整窗重置假设（quota_pools.after_reset），真撞到额度用完会锁到页面给的重置时间并自行解除，符合「不留只能靠人解开的状态」（2026-11-24）。 <!-- kd:d-c88a880dea -->
- **2026-12-08 · KeyDecision 卡片形态 · 已撤回/已决策卡片在时间线里怎么显示**：撤回卡收成一行灰色小条，已决策卡收成一行「已选：X · 主题」，点开可展开原卡 <!-- kd:d-ea4547f18f -->
- **2026-12-08 · quota-penalty-strength · 额度扣分偏轻：怎么加重**：自定义做法（额度感觉不应该看总额度，而是应该看这个账号自己的额度，我的理解是否正确？） <!-- kd:d-4941bdb69b -->
- **2026-12-08 · tray-tuning-input · 可调设置输入框打不进字 · 三个输入框「输入不了」具体是哪种表现**：点进去没光标，按键完全没反应 <!-- kd:d-de9304ffde -->
- **2026-12-10 · Croli 用量显示 · 把 Croli 账号单独显示出来？**：新增 Croli 行并参与自动路由 <!-- kd:d-8a980b0ff8 -->
- **2026-12-10 · Croli 参与路由的容量口径 · Croli 积分怎么折算成美元容量？**：你给固定换算（如 1 积分 = X 美元） <!-- kd:d-61ab8c5e8a -->
- **2026-12-10 · Croli 积分换算 · Croli 积分兑美元的固定值用多少？**：1 积分 = 0.01 美元（100 积分/$） <!-- kd:d-e3267b0eef -->
- **2026-12-15 · quota-pace-scoring · 额度算分改为按进度设计：选哪种结合方式？**：未选预设选项，本人原话：超前比例*1档位 这里档位超过任务需求不加分 <!-- kd:d-c1524c5aa2 -->
- **2026-12-16 · codex-credit-routing · Codex/Pi 订阅 0% 但有 credit 时怎么放行？**：点名与续用直接放行，自动路由仅作兜底（分类器仍跳过） <!-- kd:d-8bb9be29ba -->
- **2026-12-17 · gemini-web-code-audit · gemini-web 在代码审查中的定位怎么定？**：后续确认 Gemini Task 使用 Neon (high)，按 Gemini 4 Neon 的 high 档计分。 <!-- kd:d-7ab72126c3 -->
- **2026-12-20 · quota-economy-formula · 额度经济公式怎么改，才让经济分真正起判定作用？**：未选预设选项，本人原话：可以整体方案改成一个额度健康曲线，和扣分相乘。 <!-- kd:d-be893564ab -->
- **2026-12-21 · release-0.7.22-tag-s23 · v0.7.22 标签流水线 S23 失败，怎么继续发版？**：仅重跑 v0.7.22 失败 job 完成发版，随后在 main 补修 S13 与立即取消窗口 <!-- kd:d-56713f19f1 -->
- **2026-12-22 · unified-quota-formula · 压力与消耗合一计分，选哪套公式？**：采用等效压力平方曲线 Q = D · [t√r / (a + t√r)]²（更早保护紧池） <!-- kd:d-798d68faa6 -->
- **2026-12-22 · remove-pro-consult-scope · 移除 pro-consult 的范围与 v0.7.23 发版节奏怎么定？**：未选预设选项，本人原话：dot我感觉不应该依赖这个东西。 <!-- kd:d-da29fd4148 -->
- **2026-12-22 · remove-pro-consult-decouple-dot · 彻底删桥后 Dot 重连怎么解耦、v0.7.23 节奏怎么定？**：先发 v0.7.23；v0.7.24 彻底删桥与 pro-consult，Dot 改用独立 Chrome+CDP 自动重连 <!-- kd:d-b5ac565344 -->
- **2026-12-22 · v0723-local-xdist-crash-gate · 本地全量门禁遇原生崩溃，v0.7.23 如何调整门禁与推进？**：改 verify_release 落盘完整日志并限制本地并发，修完两处超时后重跑全量门禁 <!-- kd:d-de3ae5b0e8 -->
- **2026-12-24 · remote-audit-diff-and-skills · 远端只读审查缺历史与仓外技能的治理路线**：扩展远端只读打包携带基线 diff 与附加只读文件，同时收紧分类边界 <!-- kd:d-623c45540a -->
- **2026-12-24 · usage-float-wallpaper-weight-max · 壁纸随机权重超 100 被截断的修复方案**：放开 usage-float 权重上限至 1000000，加宽输入框并标明范围，同步插件并重启 Usage Float 生效 <!-- kd:d-cc9e3302f5 -->
- **2026-12-28 · 评分与额度定价终审 · 二轮仿真审查后选定生产定价路线**：先补跑Z1/Z2与P_burst_e四方案定向仿真再定板 <!-- kd:d-813383afbd -->
- **2026-12-29 · 额度定价与评分公式重设计 · 选定生产额度定价公式并落地P0修复**：落地 M2_fixed（P_burst_0）与 5 项 P0 补丁 <!-- kd:d-c0afd773f5 -->
