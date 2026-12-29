# GPU Radar

**本地优先的多云 GPU 算力比价与余量监控雷达，以及面向事务安全的自动抢卡助手。**

GPU Radar 按**可核验的本次任务预计总花费**（而非宣传“起售价”）横向比较多个云算力平台的实时报价，对每条报价执行独立的**三维证据分级**，记录**时间加权历史价格与近 7 天 P20 好价信号**，并通过**持久化双组并行通知队列**推送愿望单命中提醒——同时内置面向第二阶段安全自动下单（`auto_snipe`）的架构契约与数据模型。

> **当前状态：** **v0.2+（第一阶段增强版：8 平台只读比价、历史好价趋势、双组提醒与 T2 本地一键接力）** 已实现并验证通过。5 家免登录 T1（矩池云 / 智川云 / 智星云 / 仙宫云 / 算家云）+ 1 家官方只读 Key（优云智算）+ 2 家 Chrome 本地一键接力 T2（AutoDL / 恒源云）、`Decimal` 精确任务总价排行、SQLite WAL 单写协程、时间加权好价引擎、明暗双主题极简看板与零构建 MV3 扩展 `browser-relay/` 均已就绪。第二阶段自动下单内核（`trader/`）为后续路线图规划项。

---

## 核心设计原则

- **价格优先、平台平等**：严格按目标运行时长的预计任务总花费升序排列，纳入计费取整、最低计费与已知附加费。
- **精确记账、禁 `float` 禁置零**：所有金额运算统一使用 `Decimal`，入库 SQLite 为微元定点整数（`1 元 = 1,000,000 微元`）；未知附加费与未知库存数量一律保持 `null`，绝不用 `0` 替代。
- **先证据后排行**：宣传起售价（`P0`）、仅区域可售标记（`S1`）、过期快照及估价不完整的条目一律隔离出实时有货低价榜。
- **单进程统一调度**：单一 asyncio 进程持有调度权，统一负责请求合并、优先级限流、退避重试与 SQLite WAL 单写协程。
- **本地优先、零构建看板**：仅监听 `127.0.0.1:8765`，不依赖 Node.js、npm、Vite、ORM 或外部 CDN。
- **安全高于盲目自动化**：不做验证码/反爬绕过，不使用个人微信 Hook/Pad 协议，不对无官方管理 API 的平台做无人值守自动下单。

---

## 实现进度与路线图

| 阶段 / 版本 | 范围 | 状态 |
| :--- | :--- | :--- |
| **v0.1** | 核心契约（`GPUOffer`、`Intent`、`ProviderHealth`）、`Decimal` 任务总价引擎、三维证据准入、SQLite WAL 单写协程、单飞请求合并调度器、四色健康灯、持久化通知队列、FastAPI + SSE 路由、零构建看板、矩池云与优云智算适配器、桌面弹窗 + 消息模板双通道 | 已实现 |
| **v0.2** | `price_intervals` 区间落库、时间加权均价与近 7 天 P20 好价引擎、`/api/v1/history` 接口、好价徽章与原生 SVG 阶梯趋势弹窗、智川云 / 智星云 / 仙宫云三家免登录适配器（五平台同榜 + 单源故障隔离） | 已实现 |
| **v0.2+** | R2 安全/可靠性加固、极简金融风明暗双主题看板（可收放平台健康条 / 市场脉搏 / 硬件抽屉 / 2–4 报价深度对比坞 / `⌘K` 搜索）、T2 本地一键接力底座（`core/relay.py` + `browser-relay/` Chrome MV3 扩展）、**算家云**免登录 T1 与 **AutoDL / 恒源云** T2 适配器（8 平台同榜） | 已实现 |
| **v0.2.x** | 更多官方只读云平台适配器（如阿里云 ECS、腾讯云 CVM 抢占式报价） | 规划中 |
| **v0.3–v0.4（第二阶段）** | `simulate` 独立模拟账本与 `auto_snipe` 安全自动下单内核（`trader/`）：下单前实时复核、`BEGIN IMMEDIATE` 原子预算预占、`UNKNOWN` 态先对账不补单、三账定点数账本及 10 项故障注入测试 | 规划中 |

---

## 系统架构

```mermaid
flowchart LR
    UI["本地零构建看板\n(HTML / CSS / JS / 原生 SVG)"] --> API["FastAPI + SSE\n(127.0.0.1:8765)"]
    API --> Sched["统一调度器\n(单飞合并 + 优先级限流)"]
    Sched --> Adapters["各平台只读适配器"]
    Adapters --> Gate["三维证据校验\n& Decimal 任务总价引擎"]
    Gate --> DB["SQLite WAL\n(单写协程)"]
    DB --> UI
    Gate -->|"watch（默认只读）"| Queue["持久化通知队列\n(桌面组 + 消息组并行)"]
    Gate -.->|"simulate（规划）"| Sim["独立模拟账本"]
    Gate -.->|"auto_snipe（规划）"| Trader["实时复核 → 原子锁预算\n→ 下单 / 对账"]
    Trader -.-> Queue
```

### 关键子系统

1. **统一调度与请求合并（`core/scheduler.py`）**
   - 按 `product + credential_scope + region + endpoint + canonical_params + page` 合并在途查询（私有价格与余额严禁跨账号共用）。
   - 优先级：到期保护 / 复核 > 激活愿望单（30s） > 手动刷新 > 全盘扫描（120s）。
   - HTTP `429` 优先遵守 `Retry-After`，否则指数退避 + 随机抖动；`401`/`403` 暂停受影响账号并告警，失败绝不当作缺货。
   - 快照按递增版本发布，晚到的旧响应不得覆盖新数据。

2. **四色平台健康灯（`core/health.py`）**
   - 分维度记录 `last_success_at`、`consecutive_failures`、`success_rate_24h`、`latency_p95`、`rate_limit_count`、`schema_error_count`、`data_age_seconds`、`auth_status`。
   - **灰**：未配置、未首次查询或仅人工入口。
   - **红**：凭据失效、关键字段解析失败或连续失败 >= 3 次（暂停并告警）。
   - **黄**：限流退避、部分分页缺失、连续失败 1–2 次或快照过期（失效条目移入参考区）。
   - **绿**：最近一次完整查询成功、凭据有效且未过期（绿灯不代表必然有货）。

3. **SQLite WAL 单写协程（`db/writer.py`、`db/schema.sql`）**
   - 单写协程执行短 `BEGIN IMMEDIATE` 事务，事务内严禁发起网络请求。
   - 启动强制设置并回读校验 4 条 `PRAGMA`：`journal_mode=WAL`、`synchronous=FULL`、`foreign_keys=ON`、`busy_timeout=5000`。
   - 跨进程排他文件锁防止多实例同时写库。
   - 预置三条关键唯一索引（`ux_orders_active_intent`、`ux_budget_event`、`ux_delivery`），保障通知与未来交易幂等性。

4. **任务总成本算价引擎（`core/pricing.py`）**
   - 按计费粒度向上取整，结合最低时长/最低消费、按卡/按机/套餐口径及已知附加费（`disk_cost`、`network_cost`、`image_cost`、`one_off_cost`）计算预计任务总花费。
   - 存在未知必要附加费时标记估价不完整并隔离至未排名区，严禁置零参与最低价排序。

5. **时间加权历史与好价引擎（`core/history.py`）**
   - 合并重叠的 `price_intervals` 区间并计算：
     - **时间加权均价**：`Σ(价格 × 有效时长) / Σ有效时长`
     - **查询覆盖率** 与 **价格覆盖率**
     - **近 7 天 P20 好价判定**：要求两项覆盖率均 >= 80%、有效有货计价时长 >= 6 小时，且窗口内非恒价（恒定价格不标好价）。
   - 缺测留白与确认缺货段严格断线，不填零误导视觉。

6. **持久化双组并行通知队列（`notifier/queue.py`）**
   - **桌面组**（`notifier/desktop.py`）：固定 WinRT PowerShell 脚本通过环境变量传入 XML（零脚本注入），发送 Windows 原生 Toast 弹窗；非 Windows 环境安全降级。
   - **消息组**（`notifier/wechat_sandbox.py`）：直连官方模板消息 API，内置 `access_token` 缓存（~7000s TTL 钳位）、过期单飞刷新及 HTTP 日志脱敏。
   - 桌面组与消息组**并行投递、互不抑制**；故障转移仅在消息组内进行，任一通道成功即停。
   - 发送前实时复核匹配有效性、愿望单版本、快照版本与过期时间，过期命中自动作废不发。

7. **零构建单页看板（`web/static/`）**
   - 纯原生 HTML/CSS/JS + SSE 实时刷新，零 `innerHTML`、零外部请求，支持明暗双主题 GPU 合成丝滑切换（`startViewTransition`）。
   - 提供可收放 4 列平台健康条、热门卡型市场脉搏、实时有货低价榜、行内硬件详情抽屉、2–4 报价并排深度对比坞、`⌘K` / `/` 快捷搜索、T2 接力管理抽屉、未完整估价隔离区、原生 `<details>/<summary>` 默认收起参考区、愿望单 CRUD、好价徽章及原生 SVG 阶梯趋势弹窗（`24h` / `3天` / `7天` / `30天`）。

8. **T2 本地浏览器一键接力层（`core/relay.py`、`browser-relay/`）**
   - 面向无个人免登录市场 API 的平台，采用零构建 Chrome MV3 自用扩展（最小权限白名单，仅本机回环 `127.0.0.1:8765` + 已登记平台域名）。
   - 32 字节本地随机配对口令 + `hmac.compare_digest` 恒定时间校验 + `chrome-extension://` 精确 Origin 放行；凭据仅写入系统 `keyring`（SQLite 仅保存脱敏元数据）。
   - 强制低频随机抖动（≥ 60s + 0~15s）、遇 `401`/`429`/验证码首次即红灯熔断停扫，并向桌面与微信并行推送 P1 去重续期提醒。

---

## 三维证据分级模型

每条 `GPUOffer` 独立记录三个维度的证据（`core/models.py`）：

| 维度 | 枚举值 | 含义 |
| :--- | :--- | :--- |
| **`access_mode`** | `PUBLIC` / `AUTH_READONLY` / `AUTH_GENERAL` / `MANUAL` | 公开免登录 / 只读授权 / 通用授权（默认不启用） / 仅人工 |
| **`stock_level`** | `S0` / `S1` / `S2` / `S3` / `S4` | `S0` 仅目录 · `S1` 仅区域可售 · `S2` 目标规格可售（未知数量） · `S3` 已知可用数量与单位 · `S4` 按目标配置校验容量（布尔结果，`available_count` 恒为 `null`） |
| **`price_level`** | `P0` / `P1` / `P2` / `P3` | `P0` 宣传起售价 · `P1` 官方标准价 · `P2` 指定配置当前报价 · `P3` 当前账号应付价（不等于结算锁价） |

**实时有货榜准入规则：**
- 单卡须满足 `availability == "available"`、`stock_level >= S2`、`price_level >= P2` 且库存与价格均未过期；
- 多卡须额外满足同机（`same_host == True`）或精确到目标组合的 `S4` 肯定校验；
- 其余条目一律归入**参考区**并展示拦截原因。

---

## 已接入平台（v0.2+ · 共 8 家）

| 平台 | 模块 | 访问方式 | 证据等级 | 鉴权要求 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **矩池云 MatPool** | `adapters/matpool.py` | `PUBLIC` | `S2 × P2` | 无需 | 解析公开市场页 Schema.org JSON-LD |
| **智川云 GpuHome** | `adapters/gpuhome.py` | `PUBLIC` | `S3 × P2` | 无需 | 公开机房与 SKU 列表，含剩余节点数 |
| **智星云 AI Galaxy** | `adapters/aigalaxy.py` | `PUBLIC` | `S3 × P2` | 无需 | 公开选项、库存与价格接口（按 `ValidCards` 判定） |
| **仙宫云 Xiangongyun** | `adapters/xiangongyun.py` | `PUBLIC` | `S2 × P2` | 无需 | 公开机器列表（`price_per_hour / 1e8` 与 `max > 0` 判定） |
| **算家云 SuanJiaYun** | `adapters/suanjiayun.py` | `PUBLIC` | `S3 × P2` | 无需 | 公开物理节点实时库存（`gpuSum - gpuUsed`）与按量时价，过滤离线/无卡机 |
| **优云智算 CompShare** | `adapters/compshare.py` | `AUTH_READONLY` | `S4 × P3` | 可选 API 密钥对 | 只读 OpenAPI 请求签名，`available_count` 恒为 `null` |
| **AutoDL** | `adapters/autodl.py` | `AUTH_READONLY` | `S3 × P2` | 可选 T2 本地接力 | 30 分钟动态缓存公共区域列表 + 低频只读市场接口（毫元精算、同机多卡） |
| **恒源云 GpuShare** | `adapters/gpushare.py` | `AUTH_READONLY` | `S3 × P2` | 可选 T2 本地接力 | 最小 Cookie 白名单同步 `gpu_share_token` + 低频只读市场接口（同机多卡） |

`--live` 模式默认自动启用上述 **5 家免登录平台**；配置优云智算密钥对与消息通知凭据后自动挂载第 6 家平台与提醒通道；通过 Chrome 扩展 `browser-relay/` 一键接力后即自动激活 **AutoDL** 与 **恒源云**（未接力时保持灰灯且零外网请求）。

---

## 运行模式

| 模式 | 行为 |
| :--- | :--- |
| **`watch`**（默认） | 对各平台严格只读，写入本地快照、计算历史好价并发送提醒 |
| **`simulate`**（规划中） | 独立模拟订单与账本，输出排行与拦截原因，严禁发平台写请求 |
| **`auto_snipe`**（规划中） | 按产品、账号、地域、动作显式授权；切回 `watch` 时停止新购，但继续对账保护已有订单 |

---

## 第二阶段架构蓝图（路线图：v0.3–v0.4）

- **动作级能力声明**：按 `product + account_id + region + action + billing_type` 登记 `verified` / `unsupported` / `unknown`，覆盖发现、付费动作（`CREATE` / `START` / `CLONE`）、幂等性、限价与报价锁、自动关机/释放、抢占中断事件与账单能力。
- **单愿望单单名额**：同一 `intent_id` 同一时间最多保留 **1 个**活跃购买名额。
- **下单前强制实时复核**：严禁复用榜单快照，发起前必须重新实时校验库存与价格。
- **三账定点数账本**：以 `BEGIN IMMEDIATE` 事务隔离维护*已结算*、*已发生未结算*与*未来预占*三本整数账。
- **`UNKNOWN` 态保护**：丢回执进入 `UNKNOWN` 态，保留名额与预算，先对账再决定，绝不盲目跨平台补单。
- **崩溃重启先对账**：重启后先禁止新下单，待全部未决/`UNKNOWN` 订单核清后再放开。

---

## 快速开始

### 环境要求

- **Python 3.12**
- **uv**（推荐）或已有 Python 3.12 虚拟环境

### 安装依赖

```bash
uv sync
```

### 离线 Mock 演练（默认）

使用内置示例数据与预置 7 天历史（写入 `data/mock.sqlite3`），浏览器访问 `http://127.0.0.1:8765/`：

```bash
uv run python -B -m gpu_radar.main --mock
```

### 实机只读监控

免登录直连矩池云、智川云、智星云、仙宫云、算家云；如 `.env` 已配置优云智算及通知凭据则自动启用；通过 Chrome 扩展 `browser-relay/` 同步会话后自动启用 AutoDL 与恒源云（写入 `data/radar.sqlite3`）：

```bash
uv run python -B -m gpu_radar.main --live
```

启动后浏览器打开 `http://127.0.0.1:8765/` 即可使用。

---

## 使用指南

### 1. 各平台接入方式：哪些免登录、哪些需要 API / 登录态？

| 类别 | 平台 | 接入状态 | 是否需要账号 / API / 登录 | 使用说明 |
| :--- | :--- | :--- | :--- | :--- |
| **开箱免登录（零配置）** | **矩池云 MatPool**<br>**智川云 GpuHome**<br>**智星云 AI Galaxy**<br>**仙宫云 Xiangongyun**<br>**算家云 SuanJiaYun** | ✅ 已实现 | **不需要登录，不需要 API Key** | 直接运行 `--live` 即自动启用，全程不携带 Cookie 与 Authorization。 |
| **官方只读 API Key** | **优云智算 CompShare** | ✅ 已实现 | **需要个人 API 密钥对**（无需浏览器登录） | 在平台控制台「账户中心 → API 密钥」创建 `PublicKey` / `PrivateKey`（注意区别于大模型 API Key），填入 `.env` 即可自动挂载。 |
| **T2 浏览器一键接力** | **AutoDL**<br>**恒源云 GpuShare** | ✅ 已实现 | **需在 Chrome 正常登录目标平台**（可选） | 在 Chrome 加载已解压扩展 `browser-relay/`，从看板顶栏「T2 接力」复制一次本机配对口令保存；登录目标平台后点扩展「同步到 GPU Radar」写入本机系统钥匙串（≥ 60s 低频只读，遇 `401`/`429`/验证码立刻红灯熔断并推送提醒；未接力时保持灰灯且零外网请求）。 |
| **官方只读 API Key（规划）** | **阿里云 ECS GPU**<br>**腾讯云 CVM GPU** | 🗓️ 规划中 | **需要最小只读子账号 API Key**（无需浏览器登录） | 仅需创建最小只读 RAM / CAM 子账号密钥（如 `AliyunECSReadOnlyAccess` / `QcloudCVMReadOnlyAccess`），不授予下单或写权限。 |

### 2. 开启桌面弹窗 + 微信通知（可选）

不配置任何通知变量时，系统仍可正常比价与在网页内通过 SSE 查看实时命中。若希望愿望单命中时同时触发 **Windows 桌面弹窗 + 微信卡片提醒**：

1. 复制 `.env.example` 为 `.env`；
2. 填齐微信公众平台测试号 4 项凭据：`WECHAT_APP_ID`、`WECHAT_APP_SECRET`、`WECHAT_OPENID`、`WECHAT_TEMPLATE_ID`；
3. 重启 `--live`，看板右侧愿望单区提示「桌面 + 微信就绪」即生效。

> **Windows 弹窗排查提示**：桌面弹窗与微信组并行投递、互不抑制。若微信已收到卡片但电脑未弹横幅，请按 `Win + N` 打开系统通知中心检查是否开启了 **Windows 勿扰模式 / 专注助手**（勿扰模式下系统仍会受理通知并静默收进通知中心，关闭勿扰即可恢复横幅弹出）。

### 3. 日常看板操作

1. **按本次任务时长比价**：在顶部选择 `1h / 2h / 4h / 8h / 24h` 或输入任意整数分钟（1–525600），并可按卡型、卡数、最高总价筛选；实时榜严格按**本次任务预计总花费**升序排列。
2. **区分三个报价分区**：
   - **实时有货低价榜**：满足 `S2+` 库存、`P2+` 实价、未过期且附加费完整，可直接横向比价；
   - **有货但估价不完整**：存在未知附加费，禁止置零参与最低价排名，也不亮「近 7 天好价」徽章；
   - **参考区**（默认折叠）：缺货、宣传起售价（`P0`）、过期或证据冲突条目隔离于此，支持点击标题栏展开核对。
3. **查看近 7 天好价与 SVG 趋势**：点击任意条目的 **「价格趋势」**，可切换 `24h / 3天 / 7天 / 30天` 查看原生 SVG 阶梯实价曲线、时间加权基础均价、P20 门槛线、确认缺货带与缺测留白区。
4. **愿望单监控与红灯恢复**：
   - 在右侧表单填写目标卡型、卡数、预计时长及可选预算上限/最低显存；存在启用中的愿望单时，后台自动将轮询从 120s 加速至 30s；
   - 若某平台因限流或异常变为**黄灯/红灯**，其余平台照常出榜不受影响；排除故障或更新凭据后，可在对应健康灯卡片触发单次人工探测恢复绿灯。

---

## 环境变量配置

复制 `.env.example` 为 `.env`（切勿提交 `.env`），按需填写可选凭据。进程环境变量优先级高于 `.env` 文件。

| 变量 | 必填 | 默认值 | 用途 |
| :--- | :--- | :--- | :--- |
| `GPU_RADAR_MODE` | 否 | `watch` | 运行模式（`watch` / `simulate` / `auto_snipe`） |
| `GPU_RADAR_DATA_DIR` | 否 | `data` | SQLite 文件存放目录（相对项目根） |
| `COMPSHARE_PUBLIC_KEY` | 否 | — | 启用优云智算只读适配器（需与私钥成对） |
| `COMPSHARE_PRIVATE_KEY` | 否 | — | 优云智算请求签名私钥 |
| `WECHAT_APP_ID` | 否 | — | 启用微信测试号模板提醒（需同时填齐 4 项） |
| `WECHAT_APP_SECRET` | 否 | — | 微信测试号 Secret |
| `WECHAT_OPENID` | 否 | — | 接收提醒的 OpenID |
| `WECHAT_TEMPLATE_ID` | 否 | — | 消息模板 ID |
| `ALIYUN_ACCESS_KEY_ID` / `ALIYUN_ACCESS_KEY_SECRET` | 否 | — | 预留：后续阿里云 ECS 只读适配器 |
| `TENCENT_SECRET_ID` / `TENCENT_SECRET_KEY` | 否 | — | 预留：后续腾讯云 CVM 只读适配器 |
| `PUSHPLUS_TOKEN` / `QQ_EMAIL_PASSWORD` | 否 | — | 预留：后续备用通知通道 |

---

## HTTP 与 SSE 接口概览

所有写接口均强制校验回环 `Host`、同源策略（`Origin` / `Referer` / `Sec-Fetch-Site`）及 16 KB 请求体上限。

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `GET` | `/` | 本地零构建看板页面 |
| `GET` | `/api/v1/offers` | 返回 `live` / `unranked` / `reference` 三区报价与近 7 天好价摘要（支持 `runtime_minutes`、`gpu_model`、`gpu_count`、`max_cost`、`section` 筛选） |
| `GET` | `/api/v1/history` | 返回归一化 `price_intervals` 与统计摘要（`source`、`config_hash`、`window_hours` 1–720） |
| `GET` | `/api/v1/intents` | 获取愿望单列表 |
| `POST` | `/api/v1/intents` | 新建愿望单 |
| `PATCH` | `/api/v1/intents/{intent_id}` | 修改愿望单 |
| `DELETE` | `/api/v1/intents/{intent_id}` | 删除愿望单 |
| `GET` | `/api/v1/health` | 各平台健康灯、后台任务状态与通知通道降级状态 |
| `POST` | `/api/v1/health/probe` | 对已暂停（红灯）数据源执行单次人工探测（仅回环） |
| `POST` | `/api/v1/refresh` | 触发全部活跃源的合并刷新 |
| `GET` | `/api/v1/events/stream` | SSE 实时事件流（`snapshot`、`health`、`intent_hit`、`alert`、`heartbeat`、`resync`） |
| `GET` | `/api/v1/auth/status` | 返回本机钥匙串可用性与已登记 T2 平台脱敏接力状态（不含任何密文） |
| `POST` | `/api/v1/auth/pairing-token` | 生成、读取或轮换本地 32 字节扩展配对口令（仅本机同源，`Cache-Control: no-store`） |
| `POST` | `/api/v1/auth/sync` | 供 `browser-relay/` 扩展经 `X-Radar-Relay-Token` 同步 T2 只读会话并热探恢复（仅回环 + 精确扩展源） |
| `DELETE` | `/api/v1/auth/sync/{provider}` | 撤销指定 T2 平台凭据、失效旧快照并退回灰灯（仅本机同源） |

---

## 目录结构

```text
.
├── .env.example                # 可选环境变量模板（不含密钥）
├── .gitignore                  # 忽略 .env、SQLite 库、运行锁与缓存
├── .python-version             # 锁定 Python 3.12
├── LICENSE                     # Apache License 2.0
├── pyproject.toml              # 依赖及 ruff / pyright (strict) / pytest 配置
├── uv.lock                     # 锁定依赖版本
├── browser-relay/              # 零构建 Chrome MV3 本地一键接力扩展（AutoDL / 恒源云）
├── src/gpu_radar/
│   ├── config.py               # 配置加载与 SecretStr 脱敏
│   ├── main.py                 # 应用装配入口与 CLI（--mock / --live）
│   ├── adapters/               # base.py 与 8 家平台适配器（5 免登录 T1 + CompShare + AutoDL + 恒源云）
│   ├── core/                   # models、money、pricing、evidence、health、history、scheduler、relay
│   ├── db/                     # schema.sql 与 SQLite WAL 单写协程
│   ├── notifier/               # base.py、持久化队列、Windows Toast 与消息模板通道
│   └── web/                    # FastAPI / SSE 路由与零构建双主题静态看板
└── tests/                      # 离线单元、并发、API、8 平台装配、T2 接力与静态契约测试
```

---

## 离线校验与测试

全部测试均使用临时 SQLite 数据库与 `respx` 离线拦截，无需联网或真实凭据：

```bash
node --check src/gpu_radar/web/static/app.js
node --check browser-relay/background.js
node --check browser-relay/popup.js
uv run ruff format --check --no-cache
uv run ruff check --no-cache
uv run pyright
uv run python -B -m pytest -v -W error
```

当前基线：**49 files formatted · ruff 0 errors · pyright strict 0 errors · 367 passed**。

---

## 安全与隐私说明

- 凭据使用 `SecretStr` 保存，排除在 `repr` 与 JSON 序列化之外，并禁止直接作为 `credential_scope` 或 `recipient_id` 标识。
- 平台直达链接（`deep_link`）仅允许已登记 HTTPS 域名与公共路径，拒绝查询参数、锚点及任意跳转地址。
- 运行时数据库（`data/*.sqlite3*`）、进程锁与 `.env` 已通过 `.gitignore` 排除在版本控制之外。
- 不实现也不支持任何验证码绕过、凭据爆破或未授权自动化行为。

---

## 开源协议

基于 [Apache License, Version 2.0](./LICENSE) 开源。
