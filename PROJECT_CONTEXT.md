# 项目上下文（给 AI 协作用）

> 本文件用于把本地开发过程中积累的上下文带到云端开发环境。
> 在新的 Trae 对话里用 `@PROJECT_CONTEXT.md` 引用本文件即可快速恢复背景。

## 项目简介

A 股 K 线形态选股器，Python + PySide6 桌面程序，最终打包为 Windows 单机安装包。
云端只负责源码、开发环境和自动构建，成品软件离线运行。

## 技术栈

- Python 3.13，PySide6 6.12，numpy / pandas / requests，PyInstaller 打包
- 依赖版本固定见 `requirements.txt`
- 行情数据来自东方财富公开接口，DeepSeek 等 AI 通过 OpenAI 兼容协议调用

## 文件职责

| 文件 | 职责 |
| --- | --- |
| `main.py` | 主窗口：筛选面板、结果表、收藏夹、条件管理、AI 交互、数据导入导出 |
| `chart.py` | 自绘 K 线组件：日K/分钟K/分时、均线、叠加指数与板块、画线标注、盈亏比区 |
| `data.py` | 行情获取与本地缓存（东财/腾讯/新浪），板块列表与板块 K 线 |
| `screener.py` | 后台筛选线程，逐只股票拉取并匹配条件 |
| `dsl.py` | 形态条件 DSL 编译与匹配 |
| `deepseek_client.py` | AI 客户端，支持任意 OpenAI 兼容接口 |
| `theme.py` | 主题、强调色、密度与 QSS 生成 |
| `build_installer.py` | 打包脚本，生成单文件安装包 |
| `installer_app.py` | 安装程序界面与注册表卸载项 |
| `train_dialog.py` | 电脑端训练的数据层（train_sessions.json 读写、建仓设置、账户曲线）与旧版双盲训练窗口 |
| `train_intraday.py` | 电脑端「五分钟训练」窗口：选股→开盘→买卖→结算（手机端不受影响） |
| `train_lite.py` | 电脑端简化版入口：只打开五分钟训练窗口，完整版 main.py 保留 |
| `web_app.py` | 手机版服务端：复用 data/dsl，提供登录、筛选、K线、收藏 HTTP 接口 |
| `web/` | 手机版前端（移动优先，原生 JS + canvas 自绘 K 线） |
| `Dockerfile` / `docker-compose.yml` | 手机版公网部署 |

## 运行与打包

```bash
pip install -r requirements.txt
python main.py                 # 本地运行（完整版）
python train_lite.py           # 简化版：只有训练模式
python build_installer.py      # 生成 dist/KLinePicker_Setup_vX.Y.Z.exe
```

云端（Linux）无法显示桌面界面，界面自检请用离屏模式：

```bash
QT_QPA_PLATFORM=offscreen python -c "from PySide6.QtWidgets import QApplication; from main import MainWindow; app=QApplication([]); w=MainWindow(); w.show(); app.processEvents(); w.close()"
```

Windows 安装包由 GitHub Actions（`.github/workflows/windows-build.yml`）在 `windows-latest` 上构建。

## 手机版（网页）

电脑版保持原样，手机版是独立入口，复用 `data.py` / `dsl.py`，不导入 PySide6：

```bash
KLINE_WEB_PASSWORD=你的密码 python web_app.py --port 8080
# 浏览器或手机访问 http://服务器IP:8080
```

- 未设置 `KLINE_WEB_PASSWORD` 时自动生成密码，打印到控制台并写入 `web_password.txt`
- 功能：与电脑版对齐（画线标注、截图除外）：自然语言 AI 梳理/生成/纠错、已存条件增删与关联收藏夹、条件 + 日期（含休市提示）+ 股票池筛选、结果列表、日K/分时/1分钟/5分钟、均线参数与叠加指数/板块、收藏夹新建/重命名/删除/移动、AI 统计、主题/强调色/密度/K线配色、数据导出导入
- 前端在 `web/`，接口由 `web_app.py` 提供；登录态用 HttpOnly Cookie，7 天有效
- 公网部署：`export KLINE_WEB_PASSWORD=... && docker compose up -d --build`，数据落在 `kline-data` 卷
- 生产环境建议在前面加 Caddy/Nginx 反向代理并启用 HTTPS（Cookie 未强制 Secure，兼容 http 内网）

## 数据存储

- 运行期数据在 `data.app_data_dir()`：源码运行时为项目目录，打包后为 `%LOCALAPPDATA%\KLinePicker`
- 手机版可用环境变量 `KLINE_DATA_DIR` 指定独立数据目录（Docker 中为 `/data` 卷）
- `favorites.json` 收藏夹、`patterns.json` 已存条件、`drawings/<code>.json` 画线标注、`cache/` 行情缓存
- 手机版另有 `web_settings.json`（会话密钥）与 `web_password.txt`（自动生成的访问密码）
- 这些都是用户个人数据，**不提交到仓库**（见 `.gitignore`）
- 「数据」菜单支持整体导出/导入 JSON

## 已实现功能

1. 自然语言描述形态 → AI 梳理条件 → 生成筛选公式 → 保存
2. 条件成套保存：形态描述 + AI 梳理结果 + 公式一起存，「已存条件」下拉选择后三个框同时回填
3. AI 设置支持 DeepSeek / OpenAI / 通义千问 / 智谱 GLM / Kimi / 自定义接口与模型
4. 筛选结果双击查看 K 线，支持日K、1/5 分钟、分时，可叠加指数与板块日K
5. K 线画线：直线、水平线、射线、百分位线、黄金分割线、文字标注
6. 盈亏比区：止损→止盈→拖动建仓区，三区不同配色，显示价位与盈亏比，可拖动修改
7. 收藏夹与筛选条件关联，收藏直接进入关联夹；多选结果按 Insert 批量收藏
8. 数据导出/导入、主题与均线颜色自定义
9. 手机版（公网网页）：同一套条件与筛选逻辑，AI 条件/统计、日K与分钟图、指数叠加、收藏夹管理、外观设置、数据导入导出（画线与截图除外）
10. 双盲K线训练（手机版「训练」菜单）：选股范围/起点日期范围/起点前K线/训练K线/模拟本金可配并记住，逐日揭示、满仓买卖，买入/条件单前填写的建仓记录五项（信号K、走势类型、风险、盈亏比、胜率）可在「建仓设置」里逐项勾选是否必填，取消勾选的项训练时不显示也不校验；信号K、走势类型、风险只能从下拉候选选择（候选可在同一对话框维护，未设置用默认候选），盈亏比、胜率可手填（候选为历史填写最多的8条），买入后必须先设止盈止损才能「下一日」（图上横线 + 加减按钮调价，每下=买入价0.2%，可长按，已确认的价位只能上移），突破/回调条件单触发自动成交，触及止盈止损自动卖出，买入当天不能卖出（T+1，含条件单成交当日），K线到底时持仓按结束日收盘价结算；历史按「每一笔建仓」记录并可回放（截止卖出后5根），回放K线视图简洁显示该笔的信号K、走势类型、风险、盈亏比、胜率，并用虚线标出买入价与卖出价，回放K线图可保存每笔复盘笔记（最多2000字），资金曲线按笔，跨局资金结转与账户总资金重置
11. 电脑端训练（「训练」菜单 → 五分钟训练，[train_intraday.py](file:///workspace/train_intraday.py)）：先选交易日加载股票列表，点个股看截止该日的日K，满意的加入自选（训练专用，独立于收藏夹）；从自选进入个股点「开盘」，按 5 分钟 K 线推进，可自动播放/暂停/下一根，最多覆盖 5 个交易日；可主动买入（当前5分钟收盘价、满仓100股整数倍）或挂单买入（突破/回调触发），T+1 次日起才能主动卖出或挂单卖出；结算后资金结转账户，账户总资金/累计盈亏/收益率/胜率/资金曲线与训练记录跨局累计
12. 手机版训练规则：打开软件先全屏显示规则，可修改并保存（存服务端 `rules.json`），必须点「已阅读」才能进入主界面；进入后右上角「规则」可再次查看

## 版本与发布

- 版本号需同时修改 `build_installer.py` 的 `SETUP_NAME` 和 `installer_app.py` 的 `APP_VER`
- 当前版本 1.3.26
- 推送 `v*` 标签会触发 Release 并上传安装包

## 协作约定

- 界面文案用中文，简洁直白
- 修改后至少通过语法检查与主窗口离屏启动检查
- 不要提交个人数据、API Key、构建产物
- 自绘 K 线坐标统一用 `(bar_index, price)` 存储，便于缩放和拖动
