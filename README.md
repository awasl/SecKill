
# SecKill

Python 3.11+ / PySide6 / Playwright。淘宝购物车默认手动下单，也支持定时演练和提前授权后自动提交一次。京东沿用原有自动化流程。

京东流程分四个阶段：

1. **校时** —— 连接 NTP 服务器取权威时间，UDP 123 被封时改用 HTTP Date 头估算，精度到毫秒
2. **登录** —— 复用保存在本地的登录态，失效时才弹出浏览器扫码
3. **准备** —— 打开商品页、等待加载、按配置选规格
4. **开抢** —— 到点后按配置执行：优先发接口请求，接口未配置时点击页面元素；失败按指数退避重试，次数和总时长都有上限

页面被平台风控拦截时会明确报出命中的特征，方便判断是登录态问题还是频率问题。

## 安装

```powershell
.\seckill.ps1 setup
```

一条命令完成：创建 `.venv`、安装依赖、下载 Chromium 内核（系统装了 Chrome 时内核只作兜底）。

macOS / Linux 可在仓库根目录运行：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt
python -m playwright install chromium
```

## 使用

### 淘宝购物车

#### 先试跑定时演练

1. 提前把目标规格加入购物车，确认默认收货信息。运行 `python main.py`，选淘宝，链接留空，选「定时演练」，设几分钟后的**北京时间**和**含运费实付款上限**，点「提前选品并核对任务」。
2. 本人在弹出的专用浏览器登录。等购物车就绪后取消所有预选，逐行核对规格、先调数量再勾选。切换到「SecKill 本机核对」标签页，点「读取所选商品」。
3. 核对模式、时间、金额上限、商品 ID、SKU、规格和数量。按淘宝确认订单页的显示填写「寄送至」和「收货人」，保留联系方式的脱敏符号，省略字段名。首次不确定格式时可先用下方手动模式到确认页查看，随后点停止。
4. 点「开始演练，不提交」。保持程序、两个标签页和网络连接，电脑保持唤醒。到点后程序会在淘宝**实际进入结算页**，核对通过即结束演练。倒计时可在本机核对页点「取消任务」、在 GUI 点「停止」或在终端按 Ctrl+C。

**准备实际购买时**，重新启动任务，选「定时自动提交一次」，填入将来的北京时间和金额上限，再按上述步骤核对。点「授权本次定时自动提交一次」后，到点会复核选择和库存、自动结算，逐项对照订单明细、收货信息及含运费实付款，通过后直接点一次「提交订单」。这会产生真实订单。付款由本人在淘宝完成。

CLI 需要同样的可见浏览器和提前授权。示例中的时间、金额请替换成自己的值。第一个命令用于演练，第二个用于真实购买。

```bash
python main.py --cli --platform taobao --dry-run --time "2026-12-28 20:00:00" --max-total 99.90 --timeout 300
python main.py --cli --platform taobao --auto-submit --time "2026-12-28 20:00:00" --max-total 99.90 --timeout 300
```

Windows 快捷脚本对应参数为 `-DryRun` 或 `-AutoSubmit`、`-Time` 和 `-MaxTotal`。定时模式按 UTC+8 解释时间，CLI 使用本机时钟，启动前请确认时间准确。`--timeout` 默认 180 秒，分别限制登录选品授权和到点后的结算回执阶段。两者之间的倒计时可更长。

#### 读取失败或任务停止时

- 本机核对页显示「读取失败」时，按提示回购物车修正，取消预选、先调数量、再逐行勾选，返回核对页再次点「读取所选商品」。读取成功只显示核对摘要。若始终无法识别 SKU 或汇总，请取消任务。
- 如果页面仍在加载，等规格和数量显示完整后取消勾选再重新勾选。程序会核对勾选时和读取时的同一行，商品 ID 和 SKU 取自官方商品链接或行内明确标注的属性，全程按字符串核对。任何标识缺失、来源冲突或数量不明确都会拦截。
- 遇到字段错误，核对页和主窗口会显示首个异常行的「本机诊断」，列出商品 ID、SKU、标题、规格、数量的状态、来源和候选数。括号中的数字表示找到的字段数。反馈时只需提供这段诊断文字，省略商品信息、链接、账号和截图。
- 核对页显示剩余准备时间，重读不会延长时限。准备超时或到达目标时间仍未授权时，程序会停止任务并关闭专用窗口。回主窗口查看提示，必要时调长「每阶段时限」后重新开始。
- 授权前已过时、错过结算时刻超过 2 秒、时钟跳变、休眠迟到、登录失效、库存不足或验证提示都会停止任务。请本人在官网处理，核实订单后再决定是否重新设置。
- 桌面版页面需能明确识别逐行复选框、已选行数、商品链接与 SKU ID、规格和数量，确认页还需有总件数、寄送至、收货人、运费或包邮标识、唯一实付款和提交按钮。授权后如遇缺失、冲突、超限、价格在复核期间变化或页面改版，任务会停止。**仅用断网合成页面验证过，登录后的淘宝实际布局、风控和回执仍需本人通过演练及官网查单核实。**
- 仅在本次提交后识别到成功回执和订单号才报告成功。收银台、超时、窗口关闭或回执不明时，先去「我的淘宝」查单，避免重复购买。授权只在本次运行中有效。真实自动任务在结算前于数据目录 `taobao-once/` 写入以目标秒命名的空标记，防止同一目录内并发或重启重提。程序不会自动重试、恢复任务或支付。

#### 默认手动模式

运行 `python main.py`，选择淘宝，链接留空后点「打开淘宝购物车流程」。也可粘贴淘宝购物车或商品 HTTPS 链接。命令行使用同一套可见浏览器流程：

```bash
python main.py --cli --platform taobao --timeout 300
python main.py --cli --url "https://cart.taobao.com/cart.htm"
```

Windows 也可用 `.\seckill.ps1 cli -Platform taobao`。启动后留意终端或图形界面的提示。

1. 在程序打开的浏览器里自行登录、扫码并按官网提示完成验证。商品链接会先打开商品页，请自行选规格、加购，再进入购物车。
2. 等待「淘宝购物车已就绪」，取消已有勾选，核对每行商品、规格和数量，逐行勾选后点官网「结算」。全选、失效、缺货、勾选后发生变化的商品，以及与页面汇总件数不一致的选择会被拦截。修改规格或数量后请重新勾选。
3. 等待核对提示，在淘宝确认页逐项核对商品、规格、数量、收货地址、优惠和实付金额。**仅做验收时，到这里就点停止或按 Ctrl+C 退出。** 确实要购买时，由你在官网点一次「提交订单」。若提示变价且已拦截提交，请重新核对。
4. 程序只在检测到提交操作且淘宝订单页面同时显示成功回执和订单号时报告成功。跳转收银台、超时或关闭窗口后结果仍不明确时，先到「我的淘宝」查单，避免重复下单。付款由你在淘宝自行完成。

手动模式的「定时打开淘宝」只控制打开页面的时间。默认总时限 180 秒，包含登录和订单核对，到期或停止后关闭专用窗口。淘宝 CLI 退出码 `0` 表示已识别回执或演练通过，`1` 表示失败或结果未确认，`2` 表示参数有误，`130` 表示中止。

### 京东图形界面

```powershell
.\seckill.ps1 run
```

粘贴商品链接会自动识别平台并提取 SKU，设置数量和开抢时间后点「开始抢单」。
首次会弹浏览器要求扫码，登录态保存后长期有效。

### 京东无界面模式

```powershell
.\seckill.ps1 cli -Url "https://item.jd.com/100014219124.html" -Time "2026-09-10 20:00:00" -Qty 1
```

`Ctrl+C` 随时中止；加 `-Headless` 不弹浏览器窗口。

### 选择器校准

平台页面改版后，用校准工具核对配置：

```powershell
.\seckill.ps1 calibrate -Platform jd -Url "https://item.jd.com/xxxxx.html"
```

工具会打开真实页面，逐条报告 `dom.prepare` / `dom.specs` / `dom.fire` 里每个选择器的命中情况，
未命中时列出页面上真实存在的可点击元素（id、class、文字），直接抄回 YAML 即可。

## 目录结构

```
SecKill
├─ seckill.ps1                 快捷操作脚本（setup/run/cli/test/release…）
├─ main.py                     入口
├─ config/
│  ├─ config.yaml              全局配置
│  └─ platforms/
│     ├─ jd.yaml               京东
│     ├─ taobao.yaml           淘宝入口
│     ├─ taobao.js             淘宝官网选择、金额和回执校验
│     ├─ taobao_scheduled.js   定时选择与提交前复核
│     └─ taobao_confirm.html   本机核对与授权
├─ seckill/
│  ├─ core/
│  │  ├─ models.py             任务与结果模型
│  │  ├─ events.py             事件总线（核心层无 Qt 依赖）
│  │  ├─ clock.py              NTP / HTTP 校时
│  │  ├─ session.py            登录态管理
│  │  ├─ executor.py           重试引擎：退避、上限、可中断
│  │  └─ scheduler.py          阶段编排：校时 → 登录 → 准备 → 等待 → 开抢
│  ├─ adapters/                平台插件，流程声明在 YAML
│  ├─ drivers/browser.py       Playwright 持久化上下文封装
│  ├─ ui/main_window.py        PySide6 界面
│  └─ cli.py                   无界面模式
├─ tools/calibrate.py          选择器校准工具
├─ tests/                      核心自测 + 端到端测试
└─ release/                    打包产物（不进 Git）
```

核心层不依赖 Qt，`seckill/core/` 里的模块可以单独 import、单独测试，更换界面层时逻辑原样保留。

## 配置

淘宝使用 `seckill/adapters/taobao*.py` 和 `config/platforms/taobao*`，打包或更新时请一并保留。下列 YAML 步骤与接口配置适用于京东等通用适配器。

支持的动作：

| action | 说明 | 关键字段 |
| --- | --- | --- |
| `goto` | 打开地址，支持 `{url}` `{sku}` `{quantity}` 占位符 | `value`, `timeout` |
| `click` | 点击 | `by`, `value`, `timeout` |
| `wait_visible` | 等元素出现 | `by`, `value`, `timeout` |
| `wait_url` | 等 URL 包含某串 | `value`, `timeout` |
| `fill` | 填输入框 | `by`, `value`, `text` |
| `press` | 按键 | `by`, `value`, `key` |
| `js` | 执行 JS | `value` |
| `sleep` | 等待 | `ms` |

定位方式 `by`：`css`（默认）/ `xpath` / `text` / `id` / `role`（形如 `button:提交订单`）。
`optional: true` 的步骤失败只警告不中断，适合「有就点、没有就跳过」的分支。
`dom.success_url` 配置一个 URL 关键字，出现它才算下单成功，失败时会自动截图留证。

### 接口直调

`api` 段配置好后（`enabled: true`）优先走 HTTP 请求，速度快且避开页面渲染，失败自动退回 DOM 点击。
用抓包工具（Chrome DevTools、Fiddler）拿到「加购」和「提交订单」两个真实请求，填进 `api.steps`：

```yaml
api:
  enabled: true
  steps:
    - name: 加入购物车
      request:
        method: GET
        url: "https://cart.jd.com/gate.action"
        params: { pid: "{sku}", pcount: "{quantity}" }
        timeout: 5
      expect:
        status: 200
        not_contains: "商品已售完"
```

`expect` 判断步骤成败：`status` 比对状态码，`contains` / `not_contains` 匹配响应体。
Cookie 会自动从浏览器会话带入，无需手填。

## 测试结论

以下是 2026-09 在真实页面上实测的结果，已写进配置：

- **京东商品页对未登录的自动化访问直接返回 403 频控页**（跳转 `pc-frequent-pro.pf.jd.com`，页面提示「暂时无法展示该商品的信息」）。配置里已加 `block_markers` 特征检测，命中时报出明确提示。应对办法：先在界面点「重新扫码登录」建立登录态，再开抢。
- 京东登录页默认展示二维码（`.qrcode-login`），无需切换。
- 京东未登录时页面顶部也有「我的京东」入口，登录判定只认登录后才存在的 Cookie（`thor` / `pin`）。

### 测试覆盖

```bash
PYTHONPATH=. python tests/test_core.py    # 核心逻辑，含联网 NTP 检查
PYTHONPATH=. python tests/test_e2e.py     # 本地模拟商店
python -m unittest discover -s tests -p test_taobao.py -v  # 淘宝离线回归，需 Playwright Chromium
```

`tests/test_taobao.py` 使用断网的临时浏览器上下文和合成页面，覆盖手动流程，并用假时钟验证提前授权、倒计时超过准备时限、取消、迟到、时钟跳变、演练、一次提交、SKU 和数量变化、收货信息、含运费金额上限、点击瞬间变价、回执不明及重启防重。

`tests/test_core.py`（10 项）：重试次数有硬上限、停止指令立刻终止循环、退避等待中可被打断、
占位符渲染、NTP 偏移量计算、事件总线监听器异常隔离。

`tests/test_e2e.py`（3 项）基于 `tests/fixtures/mock_shop.html` 模拟商店，
页面会模拟「开抢前按钮不可点、到点才解禁」的真实行为：

| 用例 | 验证内容 |
| --- | --- |
| 定时抢购 | 开抢时刻早于按钮解禁时刻，前几次点击失败并退避，到点后成功下单 |
| 立即抢购 | 按钮已解禁，一次尝试直接走完「抢购 → 订单页 → 提交 → 成功页」 |
| 等待中止 | 300 秒的定时等待在 2 秒内被停止指令打断并正常收尾 |

## 数据目录

运行期数据在 `%LOCALAPPDATA%\SecKill\`（其它平台 `~/.seckill/`），含 `sessions/`（登录态）、
`logs/seckill.log`（轮转日志）、`screenshots/`（失败截图）。设 `SECKILL_HOME` 可改位置。

## 打包

```bash
pyinstaller --noconfirm --clean --name SecKill --windowed --onedir ^
  --add-data "config;config" --add-data "icons;icons" ^
  --distpath release --workpath build --specpath build main.py
```

产物在 `release/SecKill/`，整个目录拷走即可运行；`config/` 放在 exe 同级，
改配置直接编辑，无需重新打包。`release/` 已加入 `.gitignore`。

## TODO

- **交互式页面自适应**：登录后进入商品页时，支持交互式获取当前页面信息，自动定位购买/下单按钮，免去手动校准选择器的步骤。登录页结构相对稳定不需要自适应，重点是商品页和下单页。
- **京东校准**：京东商品页对未登录自动化访问返回 403 频控页，需要先建立登录态再实测校准选择器。当前京东配置沿用的是旧版页面结构，大概率需要更新。

## 风控与合规

- 高频请求会被平台判定为异常。默认退避参数已偏保守，调小会更快被拦。
- 平台官方的「预约 + 开售提醒」在大部分场景下更可靠。
- 连续长时间批量抢单有限制账号的风险。
- 本工具仅供个人学习研究，请勿用于转售、囤货或任何经营性用途。
