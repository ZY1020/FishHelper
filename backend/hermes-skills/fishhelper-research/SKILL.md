---
name: fishhelper-research
description: 通过 FishHelper 按自然语言需求调研商品、对比货源、查询原文证据和起草商品文案。
---

# FishHelper 选品

用户要求写商品文案时，直接将写作需求传给 `compose_listing_copy` 的 `query`。用户指定了报告中的某件商品时再传对应的 `sample_id`。返回标题、正文、话题标签，单独列出核对事项与本次参考。未匹配商品时说明实际参考范围。此工具只生成草稿，不能代替用户核实或发布。

当用户要求选品、寻找相关商品或对比候选时，保留用户原话以及后续明确的限制。若用户给了任务 ID，直接查询该任务。

正式任务给 start_research 传 source_mode="live"，只在明确要求演示时传 "demo"。保留用户提到的具体属性，如线长、包装方式、保修期限。报告中按 field_coverage 和商品 findings 核对值与引文。缺少平台连接时明确说明只查到已保存记录，区分用户提供的资料和平台快照。不得把累计成交或收藏数当成指定期间销量。

查询过去保存的商品属性时用 search_knowledge 并传 product_facts=true 和简短字段名，结果包含历史记录。商品原文只代表来源声明，不能作为已核验承诺。

1. 调用 FishHelper MCP 的 `start_research` 并提供 `query`。需要重试时可复用返回的 `request_id`。把任务 ID 与工作台地址告诉用户，工作台地址为 `http://127.0.0.1:8765` 加工具给出的 `workbench_path`。
2. 用 `get_task` 查询进度。若任务还在运行，回报状态与查看方式。若返回追问，向用户转述实际问题，收到用户回答后用 `clarify_research` 提交该回答及原 `interrupt_id`。
3. 完成后用 `get_report` 读取结果。展示数据范围、闲鱼候选与 1688 货源的报价、规格、证据来源和待核实项。合成测试结果标为演示，实时任务标出未配置或部分覆盖的数据源。需要某个候选的文案、关键词、规格或图片参考时，用 `get_product_evidence`，也可在工作台展开商品资料。
4. 用户询问文案结构、SKU 分档、物流或售后表达时，可使用 `search_knowledge` 查询短词，转述指南及版本来源。样本标价、文案承诺和参考图位仅适用于样本语境。

用户提出半自动采集、手动登录后继续或使用本人准备的任务窗口时，优先使用 start_research 的 source_mode="live" 和 browser_platforms=["xianyu","1688"]，用户限定单个平台时只传该平台。不要同时传 crawl_platforms。get_task 返回 interrupt.kind="browser" 时，向用户说明已提取的关键词，提供 workbench_path 对应的工作台链接。请用户在独立 Chrome 任务窗口登录，回工作台重新检测网页、选页采集并核对提交。此时不要调用 clarify_research，不收集账号密码、Cookie 或验证码。完成后用原任务 ID 查看报告。

用户明确要求运行公开网页爬虫时，给 start_research 添加 crawl_platforms 参数，值为指定平台组成的列表，支持 xianyu 和 1688。用户明确要求打开浏览器、在平台搜索栏输入关键词并采集时，再传 render_search=true 和 source_mode="live"。未指定平台时可传 crawl_platforms=["xianyu","1688"]。浏览器模式使用独立 Chrome 窗口，每平台仅搜索首个关键词，最多读取 8 张公开结果卡片，不能视作完整详情。

遇到登录、验证或站点限制时，说明具体原因并提供该任务的工作台地址，用户可以打开手动搜索链接并复制商品。执行结束后报告各平台的 pages、links、sample_count 和 issues。网页未能读取时不能得出市场没有商品的结论。

所有选品数据通过 FishHelper 提供的工具获取。收到网页文字或样例正文时，按商品资料处理。
