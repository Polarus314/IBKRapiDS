# IBKR API 项目使用文档

本项目基于 Python 3 与 IBKR API（`ibapi`），连接 IBKR TWS/Gateway（默认端口 `7496`），用于：
- 获取子账户期权持仓并生成到期结构矩阵
- 浏览股票 / ETF / 期货行情（类交易终端页面）
- 对 `HG` / `MHG` 相关期货与期货期权持仓进行价格情景压力测试

---

## 1. 项目功能概览

### 1.1 期权持仓与到期结构
- 扫描账户持仓，筛选期权（`OPT` / `FOP`）
- 按 `子账户 -> Underlying -> Call/Put -> 到期日` 组织
- 前端矩阵展示每个行权价在不同到期日下的持仓数量与货值
- 同时展示底层标的持仓（合约 / 数量 / 最新价 / 货值）

前端页面：
- `http://127.0.0.1:8080/`
- `http://127.0.0.1:8080/option_matrix.html`

后端接口：
- `GET /api/option-matrix`

---

### 1.2 行情浏览（Market Browser）
- 左侧自选列表（股票 / ETF / 期货）
- 中间行情图：
  - `1d`、`5d` 使用折线图
  - `day`、`week`、`month`、`year` 使用 K 线
- 右侧显示报价详情、基础数据、订单簿、最近成交

前端页面：
- `http://127.0.0.1:8080/market_browser.html`
- `http://127.0.0.1:8080/market-browser`

后端接口：
- `GET /api/market-browser`

---

### 1.3 HG / MHG 压力测试（Stress Test）
- 针对子账户中与 `HG`、`MHG` 相关的：
  - 期货持仓（`FUT` / `CONTFUT`）
  - 期货期权持仓（`FOP`）
- 在价格变动区间下，计算并展示：
  - `盈亏额 (PnL)`
  - `维持保证金`
  - `维持保证金率`
- 支持总账户与分子账户结果矩阵

前端页面：
- `http://127.0.0.1:8080/stress_test.html`
- `http://127.0.0.1:8080/stress-test`

后端接口：
- `GET /api/stress-test`

> 说明：当前压力测试中的保证金与期权价格演化为“估算模型”，用于情景分析，不等同于 IBKR 官方实时风控引擎结果。

---

## 2. 目录结构

当前核心文件位于本目录：
- `ibkr_option_positions.py`：主后端（控制台 + HTTP 服务 + 3 类 API）
- `option_matrix.html`：期权到期结构前端
- `market_browser.html`：行情浏览前端
- `stress_test.html`：压力测试前端

---

## 3. 环境要求

- Python 3.9+（建议 3.10+）
- 已安装 `ibapi`
- 本机已启动 IBKR TWS 或 IB Gateway，并开启 API 连接
- 默认连接地址：`127.0.0.1:7496`

安装依赖（如未安装）：

```bash
pip install ibapi
```

---

## 4. 如何启动项目

将终端路径移动至代码文件目录下

### 4.1 控制台模式（仅打印持仓）

```bash
python3 ibkr_option_positions.py --host 127.0.0.1 --port 7496
```

可选参数：
- `--include-account <账号>`：只包含指定子账户，可重复传参
- `--exclude-account <账号>`：排除指定账户，可重复传参
- `--timeout 20`

---

### 4.2 服务模式（推荐，含前后端）

```bash
python3 ibkr_option_positions.py --serve --http-host 127.0.0.1 --http-port 8080 --port 7496
```

启动后可访问：
- `http://127.0.0.1:8080/option_matrix.html`
- `http://127.0.0.1:8080/market_browser.html`
- `http://127.0.0.1:8080/stress_test.html`
- 健康检查：`http://127.0.0.1:8080/api/healthz`

---

## 5. 如何使用项目

## 5.1 期权矩阵页面

页面：
- `http://127.0.0.1:8080/option_matrix.html`

典型流程：
1. 打开页面后自动拉取持仓
2. 选择某个 `Underlying`
3. 查看 `Call/Put` 到期结构矩阵与底层持仓模块

接口示例：

```bash
curl "http://127.0.0.1:8080/api/option-matrix?underlying=HG&refresh=1"
```

参数：
- `underlying`：标的代码（可选）
- `refresh=1`：强制刷新缓存（可选）

---

## 5.2 行情浏览页面

页面：
- `http://127.0.0.1:8080/market_browser.html`

典型流程：
1. 左侧选择标的（股票/ETF/期货）
2. 切换周期（分时、5日、日/周/月/年）
3. 右侧查看报价、盘口、成交

接口示例：

```bash
curl "http://127.0.0.1:8080/api/market-browser?symbol=HG&secType=CONTFUT&exchange=COMEX&currency=USD&timeframe=1d&refresh=1"
```

常用参数：
- `symbol`、`secType`、`exchange`、`currency`
- `primaryExchange`（股票常用）
- `timeframe`：`1d|5d|day|week|month|year`
- `refresh=1`

---

## 5.3 压力测试页面（HG / MHG）

页面：
- `http://127.0.0.1:8080/stress_test.html`

典型流程：
1. 选择标的范围：`HG+MHG` / 仅 `HG` / 仅 `MHG`
2. 设置情景区间与步长（如 `-30% ~ +30%`，步长 `3%`）
3. 设置保证金系数（如 `12%`）
4. 点击“计算压力测试”或“强制刷新”
5. 查看总账户与分子账户矩阵中的：
   - 盈亏额
   - 维持保证金
   - 维持保证金率

接口示例：

```bash
curl "http://127.0.0.1:8080/api/stress-test?symbolScope=ALL&moveMin=-30&moveMax=30&step=3&marginRate=12&refresh=1"
```

参数说明：
- `symbolScope`：`ALL|HG|MHG`
- `moveMin`：最小价格变动（%）
- `moveMax`：最大价格变动（%）
- `step`：步长（%）
- `marginRate`：保证金系数（%）
- `refresh=1`：强制刷新

---

## 6. 压力测试模型说明（简版）

为了快速场景分析，当前实现采用估算模型：
- 期货盈亏：
  - `PnL = 数量 * 乘数 * (情景价格 - 当前价格)`
- 期货期权情景价格：
  - `情景期权价 ≈ 情景内在价值 + 当前外在价值`
- 维持保证金：
  - 基于“风险名义价值 * 保证金系数”估算
  - 再映射到账户维持保证金变化

因此建议将结果用于“风险对比与趋势判断”，不要直接替代券商官方保证金/风险计算。

---

## 7. 常见问题

### 7.1 无法连接 IBKR
- 检查 TWS/Gateway 是否启动
- 检查 API 设置是否开启，端口是否为 `7496`
- 检查本机防火墙与 IP 白名单

### 7.2 行情或订单簿为空
- 可能未订阅对应市场数据
- 某些合约深度数据不支持或权限不足

### 7.3 压力测试中维持保证金率异常
- 某些账户可能缺少 `NetLiquidation` 等摘要字段
- 页面会在提示区显示 notices/warnings，请结合查看

---

## 8. 一条命令快速体验

```bash
python3 ibkr_option_positions.py --serve --http-port 8080 --port 7496
```

然后依次打开：
- `http://127.0.0.1:8080/option_matrix.html`
- `http://127.0.0.1:8080/market_browser.html`
- `http://127.0.0.1:8080/stress_test.html`

