# 反代配置里三处必须手工同步的地方

站点配置在服务器的 `sites-enabled`，由现场管理员维护。这个目录保存余额协议和推理
入口的配置片段，并记录控制台页面白名单的同步规则。

---

## 一、余额协议放行片段（`location = /api/usage/token{/}`）

### 它解决的问题

控制台的 `/api/` 段带 `auth_request /__zh_session`（面板会话校验），而余额协议
`GET /api/usage/token` 是**密钥鉴权**、给第三方面板调用的：

```bash
curl -H "Authorization: Bearer sk-xxxx" https://你的域名/api/usage/token
```

若不单独放行，外部面板拿到的是「未登录」（有的配置会 302 到登录页），于是永远
显示「未知余额」。2026-11-23 上线这个端点时正是这么撞上的。

### 怎么用

在站点的 `server {}` 里，**放在 `location /api/ {` 之前**（`=` 精确匹配优先级
最高，位置其实不敏感，但放在前面更好读）：

```nginx
    location = /api/usage/token {
        include /etc/nginx/snippets/zh-usage-token.location.conf;
    }
    location = /api/usage/token/ {
        include /etc/nginx/snippets/zh-usage-token.location.conf;
    }
```

把 `zh-usage-token.location.conf` 放到 `/etc/nginx/snippets/`，然后
`nginx -t && systemctl reload nginx`。

### 两个必须注意的点

1. **`limit_req zone=zh_api_ip_rate`** 是本项目线上用到的限流 zone。你自己的站点
   没有这个 zone 时，删掉那两行，否则 `nginx -t` 会报 `unknown limit_req zone`。
2. **恢复 nginx 备份会让它静默失效。** 这个片段不在 `sites-enabled` 的主文件里，
   而是被 include 进来的；从旧备份恢复主文件后，两段 `location` 就没了，而页面
   一切正常、只有余额接口悄悄回到「未登录」。恢复备份后请重新插入这两段。

`deploy/release.py verify --nginx /etc/nginx/sites-enabled/<站点>` 会检查这两段
是否存在，可在发布前顺手跑一次。

---

## 二、控制台页面路径白名单（**新增页面时必看**）

控制台的每个页面路径都在站点配置里**逐个列名**：

```nginx
location ~ ^/(dashboard|accounts|tasks|keys|models|playground|stats|logs|traffic
             |security|settings|red-packets|profile|claim|login|portal|members
             |agents|alerts)(/.*)?$ {
    root /var/www/zhihui-console-current;
    try_files $uri $uri/index.html $uri.html =404;
    ...
}
```

这不是通配 `location /`，而是白名单：`location /` 指向首页目录
（`/var/www/zhihui-home`），控制台产物在另一处。所以**新增一个控制台页面，
若名字没加进这个正则，线上就是 404** —— 而本地 `npm run build:export` 一切正常。

2026-11-23 新增「调用轨迹」页时正是这么撞上的：产物里明明有
`web/out/traffic/index.html`，线上却 404。

### 新增页面时的步骤

1. 把页面名加进上面那条正则（放在同类页面旁边，便于阅读）：`|logs|traffic|security|`。
2. `nginx -t` 通过后 `systemctl reload nginx`。
3. 同步前端产物到 `/var/www/zhihui-console-releases/<新目录>/`，并把
   `/var/www/zhihui-console-current` 指过去；`_next` 同时同步到
   `/var/www/zhihui-next-pool/`。
4. 直接 `curl -o /dev/null -w '%{http_code}'` 新路径确认 200，**不要只看首页**。

### 为什么不做成通配

控制台与首页共用一个域名，首页是纯静态落地页，控制台是另一个根目录。用通配会让
两者的 `try_files` 互相干扰，且把控制台产物暴露在任意路径下。白名单多一点维护
成本，但边界清楚。

---

## 三、推理路径走滚动中继

### 它解决的问题

`systemctl restart` 实测有约 6 秒空窗：停旧进程 → 起新解释器 → 校验整份发布
签名 → 初始化应用。这段时间从 nginx 转发过来的推理请求 connect 直接被拒，
2026-11-24 19:19 那次部署因此丢掉了 4 个真实调用（503 + 三条 502）。

滚动中继（`server/relay_app.py`，listen `127.0.0.1:7867`）按签名路由文件决定把
新请求转到哪个后端实例，已开始的流留原实例不动。中继自己还会在 connect 失败时
等后端回来（4 次尝试、累计 9 秒），正好盖住那 6 秒空窗。

### 现场准备

1. 确认 Nginx 支持 `ngx_http_realip_module`。在 `http {}` 内、加载站点配置之前
   先加载一次 `zh-relay-proof.http.conf`。它定义日志格式和写入条件，用
   `$realip_remote_addr` 识别原始 TCP 对端。只有来自 `127.0.0.1` 且
   `X-Zhihui-Relay-Probe` 为 32 位小写十六进制数的请求才写入验证日志。
   不要用客户端提供的转发头替代原始对端地址。
2. 在正式站点 `zhihui.kaogong.art` 的推理位置加载 `zh-relay-inference.location.conf`。
   Nginx 在 `location` 内声明 `access_log` 后不再继承上层日志。保留片段中显式的
   `/var/log/nginx/workbuddy-audit.log` 业务审计（`workbuddy_audit`），另加
   `if=$zhihui_relay_proof_log` 的无缓冲条件日志，勿给它设置 `buffer` 或 `gzip`。
3. 保护 `/var/log/nginx/zhihui-relay-proof.log` 及其父目录。确认日志是普通文件，
   不经过符号链接。Nginx 可写，维护进程可读，非授权用户不能替换或写入。轮转后也要保留这些权限。
4. 模板默认使用 `$zhihui_relay_upstream`，由 `conf.d/zhihui-relay-upstream.conf`
   中的 `map $host` 指向 `http://127.0.0.1:7867`。使用 `upstream zhihui_relay`
   的站点应保留原有上游和相应的 `proxy_pass` 写法，确保所有推理入口共用同一切换点。

下例覆盖七条主路径。还要核对每条路径的 `/wb/` 别名（例如 `/wb/v1/models` 和
`/wb/responses`），确保内部改写后进入同一推理位置，保留方法且不向客户端发重定向。
白名单外的 `/v1/*`（如 `/v1/embeddings`）仍走站点原有规则。

```nginx
    location ~ ^/(v1/chat/completions|v2/chat/completions|v1/responses|v1/messages|v1/messages/count_tokens|v1/models|responses)$ {
        include /etc/nginx/snippets/zh-relay-inference.location.conf;
    }
```

按主机的受控流程检查配置并重载。`nginx -t` 通过只说明配置检查成功，仍需验证
正在处理请求的 worker 实际使用的上游。

### 三阶段中继维护

`relay-restart-safe.sh` 维护期间，Nginx 对新请求的目标应依次为 **7867 → 7866 → 7867**。
每阶段都通过本机 `127.0.0.1:443` 访问正式站点，Host 和 TLS SNI 均使用
`zhihui.kaogong.art`，校验证书链和域名。不要经公网或代理绕行，也不要关闭证书校验。

每轮逐一验证以下 14 个入口。所有探针均不带凭据、Cookie 或业务数据，每次使用新的随机探针标识。

| 方法 | 主路径 | 别名 |
| --- | --- | --- |
| `GET` | `/v1/models` | `/wb/v1/models` |
| 空 `POST` | `/v1/chat/completions` | `/wb/v1/chat/completions` |
| 空 `POST` | `/v2/chat/completions` | `/wb/v2/chat/completions` |
| 空 `POST` | `/v1/responses` | `/wb/v1/responses` |
| 空 `POST` | `/responses` | `/wb/responses` |
| 空 `POST` | `/v1/messages` | `/wb/v1/messages` |
| 空 `POST` | `/v1/messages/count_tokens` | `/wb/v1/messages/count_tokens` |

每个标识只接受一条新记录。核对 worker PID、主机、方法、改写后的 URI、响应状态、
`upstream` 和 `upstream_status`。中继和主网关都可能返回 401，单看状态码无法判断去向。

| 阶段 | 每个入口应记录的唯一上游 | 放行条件 |
| --- | --- | --- |
| 切换前 | `127.0.0.1:7867` | 确认当前流量经过中继，主网关 `7866` 就绪后才切到直连。 |
| 直连期间 | `127.0.0.1:7866` | 确认新请求直连，等待旧 worker 的中继连接排空，再核对主网关就绪和配置未变，方可重启中继。 |
| 恢复后 | `127.0.0.1:7867` | 中继就绪后恢复原配置，验证新请求回到中继，等待直连期间的在途请求和 SSE 排空后才可继续主网关发布。 |

### 验证失败时

任一入口缺少有效记录就停止推进，保留仍在服务的进程和现场日志。

- **证书或配置报错**时，核对回环监听、站点证书链、主机名和本机信任库。
  遇到未知变量或日志格式，检查 realip 模块、`http` 加载顺序和上游定义。
- **缺记录或同一标识出现多次**时，检查实际命中的 `location`、别名改写、两条
  `access_log`、条件开关和日志轮转。检查 worker 是否仍写入旧文件。不要复用旧记录、
  重放请求或用真实推理流量补证。
- **上游不符、配置被改动或排空超时**时，停止本次维护。已确认直连且中继未就绪时
  保留主网关直连。切回后若无法确认直连已排空，保留两端服务，
  暂停后续发布。核对实际流量、配置和旧 worker 连接后再决定如何恢复，切勿强停进程、
  把上游改到未监听端口或盲目重跑发布。

### 请求体上限

中继片段在推理位置显式设置了 `client_max_body_size 64m;`。已运行的旧中继仍执行其原来的上限。

面板「设置 → 上游配置 → API 请求体上限」允许管理员保存网关限制，留空时使用部署上限。
部署默认值为 64 MiB，仍受宿主机配置和旧版上游的较小上限约束。管理员的选择随数据保留，
保存后无需重启，多个实例最多 10 秒同步。公网实际大小上限还取决于 nginx、中继及上游的限制。
有自定义宿主机容量的部署可通过中继服务环境变量 `WB_RELAY_MAX_BODY_MB` 设定 1 到 128 MiB，
同时对齐 nginx 的推理位置和网关的部署限制。当前模板默认保留 64 MiB。

