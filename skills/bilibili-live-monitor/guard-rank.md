# 大航海月榜 / 周榜 / 总榜只读查询

使用 `bili-live guard-rank` 只读查询 B 站直播间大航海新版接口（`xlive/app-room/v2/guardTab/topListNew`），支持单房匿名/登录查询与本账号全站在船房间批量扫描。

## 命令用法

以下 ID、端口与路径均为虚构占位示例；实际账号 CDP 端口与落盘路径仅保留在本机私有配置或 `.local/`。

```bash
# 1. 免登录查询单房月榜/周榜/总榜（默认第 1 页；加 --all-pages 翻全页）
bili-live guard-rank room --room-id 123456 --anchor-uid 789012 --types month,week,total

# 2. 复用本机已登录 Chrome 的内存 Cookie 查询单房（不打开网页、不进直播间）
bili-live guard-rank room --room-id 123456 --anchor-uid 789012 \
  --types month,week,total --cdp-url http://127.0.0.1:9222 --format table

# 3. 扫描当前登录账号全站所有在船房间的月/周/总榜位置与前后一名亲密度分
bili-live guard-rank mine --cdp-url http://127.0.0.1:9222 \
  --types month,week,total --delay 0.35 --format table --output /PRIVATE/guard_ranks.json
```

## 榜单类型与 `score` 可见性契约

- `--types` 支持逗号组合：`month`（`typ=3`，月大航海亲密度榜）、`week`（`typ=4`，周大航海亲密度榜）、`total`（`typ=5`，默认大航海总榜）、`accompany`（`typ=1`，陪伴天数榜）。
- **匿名模式**：不传 `--cdp-url` 时不读取任何 Cookie；`rank`、总舰数（`guard_total`）、舰等、牌子等级与陪伴天数完整返回，但 B 站上游屏蔽分值，本 CLI 将所有 `score` 规范为 `null`（不伪装为 `0`）。
- **登录模式**：仅允许回环地址 `--cdp-url`（`127.0.0.1` / `localhost`）。在 `month` 与 `week` 榜中，B 站只对本人及紧邻的前一名、后一名（`my_rank ± 1`）返回真实亲密度分；CLI 保留这 3 条记录的真实整数 `score`（含真实为 `0` 的情况），其余上游掩码行统一规范为 `null`。若本人排名超出第 1 页，CLI 按 `my_follow_info.rank` 精准补拉包含 `my_rank ± 1` 的那一页，不盲翻百舰大房全页。

## 零进房与风控边界

- **严格零进房**：仅通过 CDP `context.cookies()` 在内存读取 Cookie 后直接发只读 HTTP `GET`，不新建标签页、不打开直播间页面、不连接弹幕 WebSocket，不会触发公屏进房提示或留下观看足迹。Cookie 永不落盘、永不写入 stdout/stderr。
- **风控熔断**：`mine` 模式内置串行间隔（默认 `0.35s` 加轻微抖动）；遇到 HTTP `401/403/412/429` 或 B 站登录失效/风控码（如 `-101`、`-352`、`-412`）立即中止后续房间，保留已拉取结果并退出码 `2`（若传入 `--output` 仍会原子落盘已采集部分）。
- **周期任务分离**：周期性抓取应由外部调度器独立运行并写入私有 SQLite，不耦合进常驻直播采集进程，也不将登录态注入匿名采集实例。
