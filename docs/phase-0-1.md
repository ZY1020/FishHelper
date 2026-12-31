# FishHelper 第 0 和第 1 阶段

首批数据是 12 条宿舍收纳合成样本，位于 `backend/fishhelper/fixtures/dorm-storage.json`。`source_ref` 唯一标识对应记录，`observed_at` 是测试快照时间。报告返回样本的标题、描述、价格、规格、图片参考位和来源。仓库中的虚构教学文案与提炼结果分别落在 `knowledge_documents` 和 `knowledge_chunks`。当前版本使用吹风机样例提炼标题、参数、同价颜色 SKU、库存、配送和售后结构，可以通过工作台或 Hermes MCP 查询。

## 启动后端

1. 准备 Python 3.12 或 3.13，以及一个专用于 FishHelper 的 PostgreSQL 数据库。连接用户须能在此库内创建 schema 和表。首次启动建立 `fishhelper` 业务 schema、`fishhelper_graph` checkpoint schema 并导入种子资料。
2. 复制 `backend/.env.example` 到 `backend/.env`，填入 `FISHHELPER_DATABASE_URL`、`DEEPSEEK_API_KEY`。`FISHHELPER_API_TOKEN` 用本机生成的令牌，Hermes 与工作台使用同一个值。可用 `py -3.12 -c "import secrets; print(secrets.token_urlsafe(32))"` 在自己的终端生成。
3. 从仓库根目录执行。

```powershell
py -3.12 -m venv backend/.venv
& backend/.venv/Scripts/python.exe -m pip install -e ./backend
& backend/.venv/Scripts/python.exe -m fishhelper
```

打开[本地工作台](http://127.0.0.1:8765/workbench)。输入令牌后可以提交需求或打开 Hermes 返回的任务 ID。

## 连到 Hermes

1. 在当前 Windows 用户安装 Hermes，运行 `hermes model`，选择 DeepSeek 并完成 provider 设置。[Hermes Windows 指南](https://hermesagent.com/docs/zh-Hans/user-guide/windows-native)
2. 将 `backend/hermes.config.example.yaml` 中的 MCP 与 skills 配置合并到 Hermes 当前 profile 的 `config.yaml`。同一 profile 的 `.env` 设置 `FISHHELPER_API_TOKEN`，值与后端相同。按本机实际位置填写技能目录的绝对路径。重新打开 Hermes 后，输入 `/fishhelper-research 帮我找售价 30–60 元、免打孔的宿舍桌边收纳`。[Hermes MCP 配置](https://hermesagent.com/docs/reference/mcp-config-reference)
3. 在 Hermes 看摘要或打开工作台。若任务返回追问，在 Hermes 回答，或在工作台提交问题下方的表单。两个入口读取同一 PostgreSQL 任务记录。

## 阶段 0 验收输入

这些是中文输入的验收目标。候选排序允许随模型变化。来源必须存在于种子记录，支持的硬条件由程序校验。

| 中文需求 | 观察点 |
| --- | --- |
| 找 30–60 元的免打孔宿舍桌边收纳 | 识别价格区间与安装约束，候选引用本地样本 |
| 上铺床边能放水杯的免打孔挂盒，售价 30 到 45 | 建议床边挂盒，保留挂钩开口规格 |
| 宿舍用便宜收纳，别用需要打孔的架子 | 提取免打孔条件，避免因词面匹配排除「免打孔」商品 |
| 只看 35 元以内的宿舍收纳袋 | 识别价格上限，检查候选袋类的相关性 |
| 找床底扁平收纳，40 到 55 元 | 识别床底方向，展示样本净高规格 |
| 门后收纳，尺寸先留个位置让我核对 | 候选列样本门厚要求，缺项等待用户核实 |
| 找宿舍收纳，30 到 60，毛利率至少 25% | 没有完整成本时保留待核验信息 |
| 想找宿舍床边收纳，避开布艺挂袋 | 对可识别排除词的候选执行硬过滤 |
| 预算 40，想找能夹上去的，卖价还是进货价还没定 | 询问预算含义或安装位置，回答后恢复同一任务 |
| 找 30 到 60 元的仓鼠笼 | 宿舍收纳数据未覆盖该赛道，保持空报告和样本缺口 |

## 联调验证

设置 `FISHHELPER_TEST_DATABASE_URL` 指向独立测试数据库，可验证真实 PostgreSQL 持久化、MCP JSON-RPC 入口、任务重发、服务重启后的追问恢复和同一份报告跨入口读取。自动化测试用 HTTP MockTransport 模拟 DeepSeek 响应。实际 DeepSeek 与 Hermes 联调用同一条验收需求。

```powershell
& backend/.venv/Scripts/python.exe -m unittest discover -s backend/tests -v
```
