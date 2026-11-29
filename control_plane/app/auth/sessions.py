"""服务端会话登记：委托 storage.sessions（SQLite）。

Cookie 只携带随机 `jti`（经 HMAC 签名），身份与组一律以登记为准：删条目即
下一请求失效。登记键是 `sha256(jti)`。`epoch` 用于全部踢下线。
"""

from ..storage import sessions as _store  # noqa: F401  (re-export 便于依赖注入/测试)
from ..storage.sessions import (  # noqa: F401
    create,
    epoch,
    list_sessions,
    renew,
    resolve,
    revoke,
    revoke_all,
    revoke_by_cert_fp,
    revoke_by_jti,
    revoke_user,
    touch,
)
