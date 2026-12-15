# 审计与告警

**审计**记录管理面的每一次操作，用于事后回答谁在什么时候做了什么。每个管理请求在 `state/audit.db` 的 `auth_audit` 表写一条记录，包含主体类、主体、issuer、serial、fingerprint、路由、决策、原因与 request_id，不记录 secret 与 token 明文。审计使用独立 SQLite 库与专用写入线程，按批提交，不与业务台账争用写锁；请求路径不直接执行 SQLite 写入。

审计表是固定容量的滚动窗口：保留最近 50 万行或 365 天（先到先裁），超出部分按最旧记录裁剪；行数裁剪在批次提交后摊销执行，时间裁剪由维护线程每日执行。`auth_audit` 与 `operations` 共用同一留存策略但分属两个库。

写入失败或审计队列不可用时请求返回 503（fail-closed）：审计未写入，请求不放行。已认证主体按主体限速（默认 600 次/分钟，可用 `KURRENT_CP_RATE_LIMIT_MANAGEMENT` 覆盖），匿名失败请求按来源与全局预算采样；超限请求返回 429 并只保留节流后的告警，避免洪泛放大审计写入。

## 告警事件

八类事件写为 `event=alarm`，供管理员与外部系统关注：

- 引导凭据注入但 TPM 证明未通过；
- 组件或 control 主体进入管理路由；
- 未知 issuer / CRL 命中；
- 同源认证失败风暴；
- bootstrap 身份或 CN 不符；
- 用户/管理员证书签发、CRL 更新、CA 生成；
- 审计写入失败。

## 外投

配置 `KURRENT_CP_ALARM_WEBHOOK` 后，告警事件以 JSON POST 外投；投递在后台队列中完成，不进入请求路径。

## 接下来

- 返回[身份与访问](../identity.md)
- 威胁模型中的审计约束：[安全模型](../../concepts/architecture/security.md)
- 告警排查：[故障排查](../../tasks/troubleshooting.md)