# FishHelper 智能选品与上品助手重构方案

## 1. 产品流程

你输入「想找适合宿舍的免打孔桌边收纳，售价 30–60 元，毛利率至少 25%，小件易发货」。助手提取硬约束和偏好，把需求拆成「桌边夹式收纳篮」「床架夹式收纳盒」等细分方向，按可用数据源找样本，并交付可比较的候选、理由和待验证项。你挑中候选后，助手依据你确认的商品信息生成可编辑的上品草稿。你在工作台挑标题、改描述、排列自有或可用图片、确认规格和价格，再复制到闲鱼手动发布。

| 阶段 | 助手交付 | 你的操作 |
| --- | --- | --- |
| 理解需求 | 目标赛道、售价/成本范围、利润口径、履约限制、关键词与排除项 | 补充影响筛选的缺失条件，可修改搜索方案 |
| 找商品 | 候选对比表，含竞品标题、描述参考、图片参考、规格、标价、来源和采集时间 | 查看证据，收藏、排除或补样本 |
| 核实货源 | 同规格货源报价，区分起批量、运费、时效和仍待确认的信息 | 确认实际售卖款、成本、规格及可用素材 |
| 准备上品 | 标题备选、分段描述、规格表、价格测算、图片顺序建议及待确认清单 | 搭配、编辑、保存版本、复制发布，回来可手动标记已发布 |

竞品在售标价标为「样本标价」，平台展示的想要数等标为「可见信号」。报告展示样本范围、数量、快照时间与数据缺口。图片和文案的参考用途与可发布用途分别记录，每个生成卖点可回查本品规格、图片或用户确认。

## 2. Hermes、LangGraph 与 DeepSeek

```mermaid
flowchart LR
    U[你] --> H[Hermes 对话入口]
    U --> W[FishHelper 工作台与 Chrome 扩展]
    H -->|FishHelper MCP 工具| S[Python FastAPI 任务服务]
    W -->|HTTP API 与事件流| S
    S --> G[LangGraph 选品与草稿工作流]
    G --> D[DeepSeek 文本与视觉 API]
    G --> T[检索、规范化、算价和证据工具]
    S --> P[(PostgreSQL 业务数据与任务状态)]
    G --> C[(LangGraph PostgreSQL Checkpointer)]
    T --> K[(知识库检索与素材存储)]
```

- **Hermes Agent** 是主要聊天入口。加载 FishHelper 技能，识别何时发起选品、查询状态或准备草稿，再调用 MCP。Hermes 使用 DeepSeek provider 处理对话。聊天记录用于交流，任务结果以 FishHelper 的 `task_id` 回查。首版接 Hermes CLI，工作台承接图文对比、素材编排和人工确认。[Hermes 模型提供商](https://hermesagent.com/docs/integrations/providers) · [Hermes MCP](https://hermesagent.com/docs/user-guide/features/mcp)
- **LangGraph** 用 Python `StateGraph` 管理选品、草稿两个工作流。固定节点执行校验、保存、计价与权限检查，模型节点承担意图提取、关键词扩展、证据归纳和生成。任务服务统一管理启动、暂停恢复、取消和状态查询。Hermes 与工作台访问同一个任务服务。[LangGraph 概览](https://docs.langchain.com/oss/python/langgraph/overview)
- **DeepSeek** 由后端模型适配层调用。模型名通过配置提供，默认验证 `deepseek-flash` 的文本、工具调用和视觉能力，复杂归纳可经评测切到配置中的 Pro 模型。图片输入限本次任务允许处理的素材。价格计算、来源标识、授权检查和字段验证由程序完成。[DeepSeek 模型清单](https://api-docs.deepseek.com/quick_start/pricing/) · [DeepSeek 图像理解](https://api-docs.deepseek.com/zh-cn/guides/vision/)

## 3. 工作流与 Agent Loop

**选品图** `理解意图 → 追问或制定计划 → 检索 → 规范化与去重 → 评估证据 → 补搜或产出报告 → 等待选品确认`。

1. `IntentBrief` 保存原始需求、标准化需求、硬条件、偏好、未知项和假设。例如 `sale_price_min=30`、`sale_price_max=60`、`gross_margin_min=0.25`、`excluded_features=[打孔]`。售卖模式或利润口径等信息如果影响主要结论，触发一次合并追问。可继续的假设在报告中展示。
2. 检索计划包含赛道、关键词组合、排除词、来源与覆盖目标。接入顺序为本地商品库、用户手动录入或导入的样本、已获相应授权的数据源。用户导入链接可作为来源、待补资料或工作台跳转入口。服务端取数由已配置且许可对应场景的适配器负责。闲鱼自动化访问按平台的明确授权范围启用，未配置授权来源时输出搜索词、已有证据和补样本入口。[闲鱼社区法律声明](https://terms.alicdn.com/legal-agreement/terms/suit_bu1_taobao/suit_bu1_taobao202103061039_91765.html)
3. 同平台按商品 ID 或规范化链接归并快照。跨平台先按型号、尺寸、颜色、成色、包装数量、起批条件做可比较分组，疑似同款供复核。缺失字段用 `null`，规格冲突保留两条证据。排除已证实违反硬条件的候选，其余按匹配度、利润区间、履约难度和证据质量排序，待核实项显式列出。
4. 补搜仅针对可描述的缺口，例如「夹口厚度未知」或「只有一个同规格报价」。初始预算设为最多 2 轮补搜、12 次数据工具调用、每轮 20 条新样本，连同时间和模型预算由服务端统一管理。无权限、超预算、用户取消、结果重复或无新增信息时停止，保留已有证据和缺口。授权适配器可以并行执行，单个来源失败时报告标记部分覆盖。

**上品图** `读取已选候选 → 收集本品事实和素材 → 校验/等待确认 → 生成备选 → 检查与保存草稿版本 → 工作台搭配与导出`。视觉节点识别允许处理的图片角色、可见尺寸标注、水印、清晰度等，输出带图像证据的观察项。规格、成色、品牌、库存、配件、发货承诺等字段由本品事实支撑。草稿生成可在字段缺失时预览占位符，导出前拦截关键未确认字段与仅供参考的素材。用户可锁定已编辑段落，局部重生成写入新版本。

首版把「毛利额」定义为实际或预计成交价减去货款、包材、运费和已知交易费用，「毛利率」除以成交价。旧版利润除以成本，迁移后标记为历史成本回报率。新图使用十进制定点金额，分别展示标价、议价后成交估计、毛利额、毛利率和保本价。进货价、运费等缺项为未知，相关结果显示测算条件或区间。

## 4. Skills、工具调用与上下文

| Hermes Skill | 触发与职责 | MCP 工具 |
| --- | --- | --- |
| `fishhelper-research` | 选品、细分方向、补充样本。解释限制并给出任务入口 | `start_research`、`get_task`、`list_candidates` |
| `fishhelper-review` | 对比候选、说明证据和缺口、引导去工作台补充资料 | `list_candidates`、`get_candidate_evidence`、`get_task` |
| `fishhelper-draft` | 对已确认的本品启动草稿准备，回传草稿版本和编辑入口 | `prepare_draft`、`get_task`、`get_draft` |

每个版本化 `SKILL.md` 定义触发条件、所需输入、工具顺序和结果格式。Hermes 按需加载，工作流提示词和资料包由后端随节点版本管理。用户通过工作台确认约束、候选、事实和素材，服务端记录确认版本；`prepare_draft` 验证该版本是否仍有效。业务技能版本随仓库发布并通过评审更新。[Hermes 技能体系](https://hermesagent.com/docs/user-guide/features/skills)

- **工具契约**。MCP `start_research(query, request_id)` 返回 `task_id`、状态及工作台链接。`get_task(task_id)` 返回任务状态、待确认事项和摘要。`prepare_draft(candidate_id, confirmed_revision, request_id)` 返回草稿任务 ID。MCP 和 HTTP 路由复用同一应用服务，任务耗时由任务执行器承接。
- **内部工具**。`search_samples`、`fetch_authorized_details`、`search_knowledge`、`inspect_image`、`compare_offers`、`calculate_margin` 各有 Pydantic 输入输出模型。Agent 每个节点只收到适用工具，服务端校验任务归属、数据源权限、参数和剩余次数。结果统一带状态、证据 ID 与可重试标记。网页内容、文案、OCR 文本和知识片段按不可信资料处理，无法改变工具权限或触发数据库写入。涉及外部图片处理时使用服务端批准的素材及来源。
- **模型调用**。首版使用 OpenAI 兼容 Chat Completions，常规提取用 JSON 输出加业务校验，工具循环在代码中验证函数名、参数和执行结果。遇到空输出、超时、限流时有界重试，再回传缺口或部分结果。开启思考模式的工具链由模型适配器按 DeepSeek 协议维护会话字段，应用日志仅记录用量、动作和结果摘要。[DeepSeek 工具调用](https://api-docs.deepseek.com/guides/tool_calls/) · [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/) · [DeepSeek JSON 输出](https://api-docs.deepseek.com/guides/json_mode/)
- **Context**。每次调用组装当前目标和约束、节点指令、用户已确认的偏好、与本节点相关的少量证据和最近更改。正文、图片和长工具响应存数据库或素材存储，图状态只持久化 ID、结构化摘要、预算、版本和确认状态。短期进度按 `thread_id` 保存，一条业务任务关联一个图线程。长期偏好由你显式保存，优先级低于本轮要求。
- **恢复与并发**。用 `interrupt()` 暂停追问或审核，通过同一个 `thread_id` 和 `Command(resume=...)` 恢复。暂停节点保持无副作用，写入节点使用稳定的操作键。任务服务按任务串行推进，用唯一请求键防止重发创建重复任务，用预期版本校验避免重复确认覆盖新资料。进程重启后通过任务记录、可回收的执行租约和 Checkpointer 恢复。前端断线可按事件序号重连或按任务 ID 刷新。[LangGraph 持久化](https://docs.langchain.com/oss/python/langgraph/persistence) · [LangGraph 暂停恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)

## 5. 数据库与知识库

| 存储 | 首版实体与作用 |
| --- | --- |
| PostgreSQL 业务库 | `tasks`、`task_events`、`task_decisions` 保存任务状态、进度及确认。`source_listings`、`listing_snapshots` 保存来源身份与历史快照。`candidates`、`candidate_evidence` 关联选品结果与字段级证据。`product_facts` 保存用户确认的本品字段。`assets`、`drafts`、`draft_versions` 管理素材权属与版本。`user_preferences` 保存主动记住的偏好 |
| PostgreSQL 图持久化 | 独立 schema 管理 Checkpointer。业务主记录用任务 ID 关联线程，恢复依赖 checkpoint，工作台展示和编辑走业务库 |
| 知识库 | `knowledge_documents`、`knowledge_chunks` 管理自有货源资料、品类检查表、授权资料、经确认的经验和文案模板。保存来源、适用品类、版本、生效时间、访问范围和引用位置。首版以分类过滤加中文切词关键词检索，证据不足时返回空。后续通过评测验证向量召回收益后加 `pgvector`，由独立的 embedding 适配器生成向量 |
| 素材存储 | 首版用后端管理的本地文件目录。图片资产带角色、权属、引用、内容摘要和上传时间。草稿版本引用资产 ID，界面明确区分参考、自有、已授权及待核实。服务器部署后可切换到 S3 兼容存储 |

证据记录至少含 `source_url`、`observed_at`、`snapshot_id`、`field_path`、片段或素材引用，以及「来源显示」「解析推断」「用户确认」状态。入库时标准化字段，同一来源的改价追加快照。RAG 优先按品类、访问范围和有效版本过滤，答案和草稿保留引用。旧资料失效时重建检索索引，既有报告保留当时使用的版本。历史竞品内容归入任务证据，长期知识库收录经过选择的资料。

## 6. 现有仓库如何过渡

- `content-script.js` 当前通过 `FH_PARSE_PRODUCT` 提供详情页解析，输出 `skuSummary` 文本。后端导入契约接收该类历史快照，保留原始规格线索并逐步补结构化规格。后续线上采集走已经核准的来源能力，资料也可由工作台手动导入。
- `shared/analysis.js` 作为现有成本、议价和评分规则的迁移基线。先以固定样本锁住旧行为，再引入新的毛利率口径和缺失值逻辑。`shared/generation.js` 的模板可用于首轮对照评测和模型暂不可用时的草稿底稿。
- `shared/storage.js` 的 `fishhelper_state_v1` 先做显式 JSON 导出和导入预览。迁移时通过旧 ID 建立映射，保留商品与草稿关联、草稿版本号和状态。旧版将部分缺失值归为 `0`，导入时将无法判定的值标为待核实。用导入批次与旧 ID 做幂等，验收对比计数和抽样查看草稿，保留旧数据以便回退。
- `options.html` / `options.js` 可先承接任务入口、候选对比和草稿编辑。后端独立增加 `backend/`，按任务图、应用服务、模型与数据源适配器、持久层组织。首版单机运行 FastAPI 和 PostgreSQL，配置 API 密钥在服务端及 Hermes 的受管配置，扩展通过认证后的本地任务 API 工作。

## 7. 开发顺序与验收

| 阶段 | 做到什么 | 验收 |
| --- | --- | --- |
| 0. 固定契约 | 选一个试跑赛道。定义意图、候选、证据、草稿结构和 10 条中文需求样本，准备可用商品及图片数据 | 每条需求可判定硬条件、偏好、歧义和应追问项，样本有来源及预期结果 |
| 1. 跑最小闭环 | FastAPI、PostgreSQL、LangGraph、DeepSeek、Hermes MCP 与研究技能一起接通。先搜索十几条导入样本，输出候选报告 | 从 Hermes 一句话创建任务，跟工作台看到同一任务和证据。服务重启后恢复追问，重复请求返回同一任务 |
| 2. 提升找货能力 | 候选归并、图片与规格提取、成本与区间、补搜循环，按可用授权接数据适配器 | 核心字段可回查，有未知规格、同规格不同起批价、来源失败和无授权来源时的正确结果。授权存在时独立验收实时检索 |
| 3. 打通手动上品 | 确认本品事实，生成可编辑草稿和分段备选，编排可用图片，版本保存及复制导出 | 改过的段落可锁定，参考图无法进入导出，商品规格与草稿一致，用户可完成手动发布流程 |
| 4. 加入知识与反馈 | 管理自有资料、模板和确认偏好。加入采纳/弃选原因与任务成本看板 | 过期资料不参与新检索，能引用有效版本，能追踪候选采纳率、硬条件命中率、证据覆盖率和每任务耗时与模型成本 |

第一轮实现的范围是 Phase 0 和 Phase 1。用一个「宿舍收纳」赛道和有来源的本地样本跑通 `Hermes → MCP → LangGraph → DeepSeek → PostgreSQL → 候选报告`。实时闲鱼检索按实际授权单独接入和验收。各阶段保留结构化事件，例如 `intent_confirmed`、`samples_ingested`、`research_partial`、`draft_version_created`，用于工作台进度和问题定位。
