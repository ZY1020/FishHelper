const element = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const states = { queued: '排队中', running: '正在分析', waiting: '等待你的答复', completed: '报告已生成', failed: '任务失败' };
const platformNames = { xianyu: '闲鱼', '1688': '1688' };
const sourceStates = { demo: '演示样本', ok: '已查询（含本地记录）', partial: '部分覆盖', unconfigured: '未接入平台 · 本地记录', unavailable: '平台暂不可用 · 本地记录' };
Object.assign(sourceStates,{submitted:'已核对提交', skipped:'未提交', crawled:'网页抓取', not_read:'未能读取'});
let selectedTask;
let currentInterrupt;
let pollVersion = 0;
let pendingRequest;

async function request(url, body, token = sessionStorage.getItem('fish-token')) {
  const headers = { Authorization: 'Bearer '+token };
  const response = body === undefined
    ? await fetch(url, { headers })
    : await fetch(url, { method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (response.status === 401) {
    if (token === sessionStorage.getItem('fish-token')) {
      clearConnection();
      if (document.body.dataset.page !== 'settings') returnPath = location.pathname + location.search;
      navigate('/workbench?view=settings');
    }
    throw new Error('请在连接设置中核对本地服务令牌。');
  }
  const result = await response.json();
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请求失败，请检查输入');
  return result;
}

function append(parent, tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  parent.append(node);
  return node;
}

function platformLink(parent, url, label) {
  const link = append(parent, 'a', label);
  // Preserve the server's platform-specific bytes. URLSearchParams would re-encode as UTF-8.
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
}

function source(parent, sample) {
  const origin = {prepared_page:'任务窗口采集',rendered_page:'浏览器商品卡片',public_page:'公开网页快照', browser:'用户复制的商品片段', user_provided:'用户提供', synthetic_fixture:'演示样本', authorized_connector:'平台快照'}[sample.source_kind];
  const footer = append(parent, 'small', (origin || '样本')+' · '+new Date(sample.observed_at).toLocaleDateString()+' · ');
  footer.className = 'product-source';
  if (sample.source_ref.startsWith('https://')) {
    const link = append(footer, 'a', '查看来源');
    link.href = sample.source_ref;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
  } else {
    append(footer, 'span', sample.source_kind === 'user_provided' ? '未附原始链接' : sample.source_ref);
  }
  if (sample.task_id) {
    append(footer,'a','查看调研报告').href = '/workbench?'+new URLSearchParams({task:sample.task_id,sample:sample.sample_id});
  }
}

function shortTitle(sample) {
  const text = sample.title.replace(/\s+/g,' ').trim();
  if (text.length <= 36) return text;
  const lead = text.split(/[，,！!。；;～~]/).find(s => s.length >= 9);
  if (lead && text.startsWith(lead) && lead.length <= 36) return lead;
  return Array.from(text).slice(0,34).join('')+'…';
}

function priceText(sample) {
  const saved = sample.sample_price_yuan;
  if (saved == null) return '标价待核验';
  // Preserve the submitted price. Older cards sometimes split the decimal across lines.
  const split = sample.description_reference?.match(/[¥￥]\s*(\d{1,6})\s*\n\s*(\.\d{1,2})(?!\d)/);
  if (split && ['prepared_page','rendered_page','browser'].includes(sample.source_kind)
      && Number(saved) === Number(split[1]) && Number(split[2]) > 0)
    return '页面 ¥'+split[1]+split[2]+' · 已存 ¥'+saved;
  return '¥'+saved;
}

function productTitle(parent, sample, status) {
  const head = append(parent,'div','');
  head.className = 'product-heading';
  append(head,'span',platformNames[sample.platform]).className = 'platform-label';
  append(head,'h3',shortTitle(sample)).title = sample.title;
  append(head,'strong',priceText(sample)).className = 'product-price';
  if (status) append(head,'span',status === 'matches' ? '符合已核对条件' : '待核验').className =
    'badge '+(status === 'matches' ? 'on' : '');
}

function originalText(parent, sample, label) {
  const details = append(parent,'details','');
  details.className = 'product-original';
  append(details,'summary',label);
  const tools = append(details,'div','');
  tools.className = 'row';
  append(tools,'strong',canCollectAlbum(sample) ? '采集原文' : '商品原文');
  const copy = append(tools,'button','复制原文');
  copy.type = 'button';
  copy.className = 'secondary';
  // Keep the exact capture on the clipboard, but join the card's fragmented price for reading.
  const readable = canCollectAlbum(sample) ? sample.description_reference.replace(
    /(^|\n)[¥￥]\s*\n\s*(\d{1,6})(?:\s*\n\s*(\.\d{1,2}))?(?=\n|$)/g,
    (_,start,units,decimal) => start+'¥'+units+(decimal || '')).replace(/\n{2,}/g,'\n') : sample.description_reference;
  const raw = append(details,'p',readable);
  raw.className = 'copy';
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(sample.description_reference);
      copy.textContent = '已复制';
    } catch {
      raw.textContent = sample.description_reference;
      const range = document.createRange();
      range.selectNodeContents(raw);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      copy.textContent = '已选中，请手动复制';
    }
    setTimeout(() => copy.textContent = '复制原文',1800);
  };
  return details;
}

function plan(data) {
  const box = element('plan');
  box.replaceChildren();
  const i = data.intent;
  if (!i) return;
  const names = {brand:'品牌',sales:'销量',specs:'规格',images:'图片',copy:'文案',keywords:'关键词',price:'价格'};
  function line(label, value) {
    if (!value) return;
    append(box, 'dt', label);
    append(box, 'dd', value);
  }
  if (i.sale_price_min != null || i.sale_price_max != null)
    line('售价范围', (i.sale_price_min ?? '不限') + ' 至 ' + (i.sale_price_max ?? '不限') + ' 元');
  if (!i.category) {
    line('已补充', data.clarification);
    line('当前进度', '等待补充信息，尚未搜索商品');
    return;
  }
  line('目标', i.category + (i.goal === 'market_research' ? ' · 商品调研' : ' · 选品与货源对照'));
  line('商品限定', i.qualifiers?.join('、'));
  const w = data.research_window;
  line('时间范围', w ? w.start + ' 至 ' + w.end : '未限定');
  line('目标平台', (i.platforms?.length ? i.platforms : ['xianyu','1688']).map(p => platformNames[p]).join('、'));
  line('整理内容', i.requested_fields?.map(f => names[f]).join('、'));
  line('扩展字段', i.extra_fields?.join('、'));
  const activeTerms = data.interrupt?.kind === 'browser' ? [data.interrupt.term]
    : [...new Set(Object.values(data.search_keywords || {}).flat())];
  if (activeTerms.length) {
    line('本次搜索词', activeTerms.join('、'));
    line('其他候选词', i.search_terms.filter(t => !activeTerms.includes(t)).join('、'));
  } else line('搜索词', i.search_terms.join('、'));
  for (const c of Object.values(data.source_coverage || {})) {
    if (c.rendered) line(platformNames[c.platform]+' 浏览器', c.pages+' 个结果页 · '+c.links+' 个链接 · '+c.sample_count+' 张商品卡片');
    else if (c.requests) line(platformNames[c.platform]+' 爬虫', c.requests+' 次请求 · '+c.pages+' 个搜索页 · '+c.links+' 个链接 · '+c.sample_count+' 份详情');
    if (c.issues?.length && c.status !== 'not_read') line(platformNames[c.platform]+' 提示', c.issues.join('；'));
  }
  line('补充说明', data.clarification);
  line('检索结果', Object.values(data.source_coverage || {}).map(c =>
    platformNames[c.platform] + ' · ' + (c.rendered && c.status === 'crawled' ? '商品卡片' : sourceStates[c.status]) +
    ' ' + c.sample_count + ' 条').join('　'));
}

function canCollectAlbum(sample) {
  return ['prepared_page','rendered_page'].includes(sample.source_kind);
}

function photoStrip(parent, urls, remove) {
  const strip = append(parent,'div','');
  strip.className = 'photo-strip';
  urls.forEach((url,index) => {
    const tile = append(strip,'div','');
    const link = append(tile,'a','');
    const label = '图 '+(index+1);
    Object.assign(link,{href:url, target:'_blank', rel:'noopener noreferrer', title:'打开'+label});
    const img = new Image();
    Object.assign(img,{loading:'lazy', decoding:'async', referrerPolicy:'no-referrer', alt:label});
    img.onerror = () => { link.textContent = label+' ↗'; link.title = '无法预览，点击查看图片链接'; };
    link.append(img);
    img.src = url;
    if (remove) {
      const discard = append(tile,'button','×');
      discard.type = 'button';
      discard.setAttribute('aria-label','移除'+label);
      discard.onclick = () => remove(index);
    }
  });
}

function reportLogin(parent, report) {
  const targets = new Map();
  for (const candidate of report.candidates) {
    for (const item of [candidate, ...(candidate.supplier_matches || [])]) {
      if (canCollectAlbum(item.sample)) targets.set(item.sample.platform,item.sample.sample_id);
    }
  }
  if (!targets.size) return;
  const box = append(parent,'div','');
  box.id = 'report-login';
  box.className = 'product-album';
  append(box,'strong','补采详情图');
  const note = append(box,'small','可先在独立 Chrome 登录，保留窗口，再到下方商品点「补采并保存详情图」。15 分钟未操作会自动关闭。');
  note.setAttribute('role','status');
  const actions = append(box,'div','');
  actions.className = 'tools';
  function addAction(name,action,id) {
    const button = append(actions,'button',name);
    button.className = 'secondary gallery-action';
    button.onclick = async () => {
      const controls = element('report').querySelectorAll('.gallery-action');
      controls.forEach(b => b.disabled = true);
      note.dataset.error = 'false';
      note.textContent = action === 'open' ? '正在打开独立 Chrome…' : '正在关闭独立窗口…';
      try {
        await request('/api/research/'+encodeURIComponent(report.task_id)+'/gallery',{action,sample_id:id});
        note.textContent = action === 'open' ? '请在独立窗口登录。完成后回到下方选一件商品补图，可连续补采多件。' : '已关闭补图窗口，保存的图片仍可查看。';
      } catch (error) {
        note.textContent = error.message;
        note.dataset.error = 'true';
      } finally { controls.forEach(b => b.disabled = false); }
    };
  }
  for (const [platform,id] of targets) addAction('打开'+platformNames[platform]+'登录','open',id);
  addAction('关闭补图窗口','close',targets.values().next().value);
}

function reportAlbum(parent, sample, taskId) {
  if (!canCollectAlbum(sample)) {
    if (!sample.image_reference_urls?.length) append(parent, 'p', '图片 · 没有可用图片链接');
    return;
  }
  const box = append(parent,'div','');
  box.className = 'product-album';
  const current = sample.image_origin === 'detail_gallery';
  const title = append(box,'div','');
  title.className = 'row';
  append(title,'strong',current ? '详情相册 · '+sample.image_reference_urls.length+' 张' : '详情相册 · 待采集');
  const fetch = append(title,'button',current ? '更新详情图' : '补采并保存详情图');
  fetch.className = 'secondary gallery-action';
  if (current) photoStrip(box, sample.image_reference_urls);
  const note = append(box,'small',current ? '点击图片查看大图' :
    (sample.image_reference_urls?.length ? '旧版列表图可能包含头像，已从预览中隐藏。' : '')+'将用独立 Chrome 打开这件商品。');
  note.setAttribute('role','status');
  fetch.onclick = async () => {
    const version = pollVersion;
    const controls = element('report').querySelectorAll('.gallery-action');
    controls.forEach(b => b.disabled = true);
    note.dataset.error = 'false';
    note.textContent = '正在打开商品详情页… 若提示登录，请在独立 Chrome 窗口完成。';
    try {
      const result = await request('/api/research/'+encodeURIComponent(taskId)+'/gallery', {sample_id:sample.sample_id});
      if (version !== pollVersion) return;
      // Refresh the comparison, the evidence links and every occurrence of this supplier together.
      const y = parent.getBoundingClientRect().top;
      const anchor = parent.closest('article').id;
      await watch(taskId);
      const updated = element(anchor);
      if (updated && selectedTask === taskId) {
        const refreshed = [...updated.querySelectorAll('.product-album')].find(el => el.dataset.id === sample.sample_id);
        if (refreshed) {
          refreshed.querySelector('small').textContent = '已保存 '+result.image_reference_urls.length+' 张详情图，点击查看大图。';
          window.scrollBy(0, refreshed.parentNode.getBoundingClientRect().top - y);
        }
      }
    } catch (err) {
      note.textContent = err.message;
      note.dataset.error = 'true';
      append(note,'a',' 返回登录入口').href = '#report-login';
    } finally {
      controls.forEach(b => b.disabled = false);
    }
  };
  box.dataset.id = sample.sample_id;
}

function compare(parent, report) {
  const scroll = append(parent,'div','');
  scroll.className = 'scroll';
  const table = append(scroll,'table','');
  const head = table.createTHead().insertRow();
  const w = report.research_window;
  const extra = report.intent.extra_fields || [];
  for (const col of ['商品 / 平台',...extra,'品牌','标价', w ? '时段销量' : '展示销量','规格','图片']) append(head,'th',col);
  const body = table.createTBody();
  for (const {sample:s} of report.candidates) {
    const r = body.insertRow();
    const period = s.sales?.window;
    const sales = w ? (period?.start === w.start && period?.end === w.end ? s.sales.units+' 件' : null)
      : s.sales?.displayed_text || (period ? s.sales.units+' 件（见明细）' : null);
    const link = append(r.insertCell(),'a',shortTitle(s));
    link.title = s.title;
    link.href = '#item-' + encodeURIComponent(s.sample_id);
    append(r.cells[0],'div',platformNames[s.platform]);
    for (const field of extra) r.insertCell().textContent = s.findings?.[field]?.value || '未提取到';
    for (const value of [s.brand,priceText(s),sales,
      Object.values(s.specs).join(' / '),canCollectAlbum(s) && !s.image_origin ? '待采集' :
        s.image_reference_urls?.length ? s.image_reference_urls.length+' 张' : ''])
      r.insertCell().textContent = value || '未提供';
  }
}

function showEvidence(parent, sample, evidence) {
  const terms = evidence?.search_terms || [];
  const details = originalText(parent,sample,terms.length ? '查看原文与检索依据' : '查看商品原文');
  if (terms.length) append(details,'p','搜索词 · '+terms.map(t =>
    t+(evidence.matched_terms.includes(t) ? '（命中）' : '')).join('、'));
  const origins = {description:'卖家文案',title:'标题',specs:'商品规格',attributes:'来源属性'};
  for (const [name,fact] of Object.entries(sample.findings || {}))
    append(details,'p',name+'依据 · '+origins[fact.origin]+'「'+fact.quote+'」');
  if (sample.image_reference_notes?.length) append(details,'p',sample.image_reference_notes.join(' · '));
  if (!sample.image_origin && sample.image_reference_urls?.length) {
    const pics = append(details,'p',canCollectAlbum(sample) ? '旧版列表图（未核对） · ' : '参考图片 · ');
    sample.image_reference_urls.forEach((url,index) => {
      if (url.startsWith('https://')) platformLink(pics,url,'图 '+(index+1)+'　');
    });
  }
  return details;
}

function showFields(parent, sample, fields) {
  if (!fields?.length) return;
  const list = append(parent,'dl','');
  list.className = 'field-list';
  for (const name of fields) {
    const fact = sample.findings?.[name];
    append(list,'dt',name);
    append(list,'dd',fact?.value || '未提取到');
  }
}

function showReport(report, evidence, platformLinks) {
  const view = element('report');
  view.replaceChildren();
  view.hidden = false;
  const isResearch = report.intent.goal === 'market_research';
  plan(report);
  const unread = (report.source_coverage || []).filter(c => c.status === 'not_read');
  const problems = new Set();
  if (unread.length) {
    const recovery = append(view, 'section', '');
    recovery.className = 'recovery';
    append(recovery,'h2','可以在自己的浏览器里继续搜索');
    for (const item of unread) {
      const name = platformNames[item.platform];
      for (const issue of item.issues || []) {
        const message = name+' · '+issue;
        problems.add(message);
        append(recovery, 'p', message);
      }
      const links = append(recovery,'div','');
      links.className = 'platform-links';
      for (const {term, url} of platformLinks[item.platform] || [])
        platformLink(links, url, '去'+name+'搜「'+term+'」 ↗');
    }
    append(recovery,'p','可改用独立任务窗口手动登录，也可以复制带链接的商品卡片，在半自动任务中粘贴并提交。');
    const fallback = append(recovery,'button','沿用需求，改为半自动采集');
    fallback.onclick = () => {
      element('mode').value = 'browser';
      element('crawl-site').value = unread.length === 1 ? unread[0].platform : 'both';
      setMode();
      edit([report.query, report.clarification].filter(Boolean).join('，'));
      element('source-settings').textContent = '已保留需求。点「解析需求」，在任务窗口登录，或展开手动粘贴。';
    };
  }
  append(view, 'h2', (report.source_mode === 'demo' ? '演示 · ' : '') + (isResearch ? '商品调研报告' : '选品报告'));
  append(view, 'p', report.source_scope);
  reportLogin(view,report);
  const coverage = Object.entries(report.field_coverage || {});
  if (coverage.length && report.candidates.length) {
    append(view,'p','字段覆盖 · ' + coverage.map(([key,n]) => key+' '+n+'/'+report.candidates.length).join('　'));
    append(view,'small','原文提取结果请对照引文核实。未提取到不代表商品没有该属性。');
  }
  const window = report.research_window;
  if (report.candidates.length && isResearch) compare(view, report);
  const brands = Object.entries(report.brand_sample_counts ?? {});
  if (brands.length) append(view, 'p', '品牌样本数 · ' + brands.map(([b,n]) => b+' '+n+' 条').join('、'));
  const searches = Object.entries(platformLinks).filter(([p]) => !unread.some(c => c.platform === p));
  if (searches.length) {
    const manual = append(view, 'details','');
    append(manual, 'summary','查看检索词和手动搜索链接');
    append(manual, 'p','链接只会打开平台搜索页，页面内容不会自动回传。');
    const searchLinks = append(manual, 'div', '');
    searchLinks.className = 'platform-links';
    for (const [platform, links] of searches) {
      for (const {term, url} of links) platformLink(searchLinks, url, platformNames[platform]+' · '+term);
    }
  }
  const materials = new Map(evidence.products.map((item) => [item.candidate_id, item]));
  const intent = report.intent;
  const filters = [intent.category];
  if (intent.required_locations?.length) filters.push(intent.required_locations.join(' / '));
  if (intent.sale_price_min !== null || intent.sale_price_max !== null) {
    filters.push(`¥${intent.sale_price_min ?? '不限'} 至 ¥${intent.sale_price_max ?? '不限'}`);
  }
  if (intent.requires_no_drill) filters.push('免打孔');
  if (intent.gross_margin_min !== null) filters.push(`毛利率至少 ${Number(intent.gross_margin_min) * 100}%`);
  append(view, 'p', `筛选条件 · ${filters.join(' · ')}`);
  append(view, 'p', `检查 ${report.reviewed_sample_count} 条 · 排除 ${report.excluded_sample_count} 条 · 候选 ${report.candidates.length} 条`);
  for (const note of report.notes) if (!problems.has(note)) append(view, 'p', note);
  for (const candidate of report.candidates) {
    const sample = candidate.sample;
    const article = append(view, 'article', '');
    article.id = 'item-' + sample.sample_id;
    const evidence = materials.get(sample.sample_id);
    productTitle(article,sample,candidate.status);
    showFields(article, sample, intent.extra_fields);
    if (sample.tags.length) append(article, 'p', '商品关键词 · ' + sample.tags.join('、'));
    if (sample.brand || report.intent.requested_fields?.includes('brand')) append(article, 'p', `品牌 · ${sample.brand ?? '来源未提供'}`);
    if (sample.sales) {
      const period = sample.sales.window;
      const inWindow = window && period && period.start === window.start && period.end === window.end;
      if (period) append(article, 'p', `${inWindow ? '调研时段销量' : '来源时段销量'} · ${sample.sales.units} 件（${period.start} 至 ${period.end}）`);
      if (sample.sales.displayed_text) append(article, 'p', `平台展示 · ${sample.sales.displayed_text}`);
    } else if (report.intent.requested_fields?.includes('sales')) append(article, 'p', '销量 · 来源未提供');
    if (Object.keys(sample.specs).length)
      append(article, 'p', Object.entries(sample.specs).map(([key, value]) => key+' '+value).join(' · '));
    reportAlbum(article,sample,report.task_id);
    if (candidate.gaps.length) append(article, 'p', candidate.gaps.join('；'));
    source(article, sample);
    showEvidence(article,sample,evidence?.competitor);
    for (const match of candidate.supplier_matches ?? []) {
      const supplier = match.sample;
      const box = append(article, 'blockquote', '');
      box.dataset.supplier = supplier.sample_id;
      append(box, 'h3', '1688 货源 · '+shortTitle(supplier)).title = supplier.title;
      showFields(box, supplier, intent.extra_fields);
      if (canCollectAlbum(supplier)) reportAlbum(box,supplier,report.task_id);
      const minOrder = supplier.offer?.min_order_packs;
      const offerPrice = supplier.sample_price_yuan;
      append(box, 'p', `${match.match === 'same_spec' ? '关键规格一致' : '规格待核验'} · ${offerPrice == null ? '报价待确认' : `¥${offerPrice}/包`} · ${minOrder == null ? '起批量待确认' : `${minOrder} 包起批`}`);
      append(box, 'p', Object.entries(supplier.specs).map(([key, value]) => `${key} ${value}`).join(' · '));
      if (match.estimated_gross_margin != null) append(box, 'p', `按竞品标价估算毛利率 ${(100 * Number(match.estimated_gross_margin)).toFixed(1)}%`);
      if (match.gaps.length) append(box, 'p', match.gaps.join('；'));
      source(box, supplier);
      showEvidence(box,supplier,evidence?.suppliers.find(s => s.listing.snapshot_id === supplier.sample_id)?.listing);
    }
  }
}

function productLink(raw) {
  let url;
  try { url = new URL(raw.startsWith('//') ? 'https:'+raw : raw); } catch { return null; }
  if (url.protocol !== 'https:' || url.username || url.password) return null;
  if (url.host === 'www.goofish.com' && url.pathname === '/item') {
    const id = url.searchParams.get('id');
    if (/^\d{1,32}$/.test(id)) return {platform:'xianyu', id, href:'https://www.goofish.com/item?id='+id};
  }
  const match = url.pathname.match(/^\/offer\/(\d{1,32})\.html$/);
  if (url.host === 'detail.1688.com' && match) return {platform:'1688', id:match[1], href:'https://detail.1688.com'+url.pathname};
  return null;
}

function parseCards(html, plain) {
  if (html.length > 2000000 || plain.length > 200000) throw new Error('内容过长，请分批复制。');
  const cards = new Map();
  function add(link, text, images = []) {
    if (!link) return;
    const previous = cards.get(link.href);
    const body = text.trim().replace(/[ \t]+/g,' ').replace(/\n{3,}/g,'\n\n');
    cards.set(link.href,{link, body:previous?.body.length > body.length ? previous.body : body,
      images:[...new Set([...(previous?.images || []),...images])].slice(0,10)});
  }
  if (html) {
    // Keep all pasted markup inert. Render only strings and validated links.
    const root = document.createElement('template');
    root.innerHTML = html;
    root.content.querySelectorAll('script,style,iframe,object,svg,form,noscript').forEach(n => n.remove());
    for (const a of root.content.querySelectorAll('a[href]')) {
      const link = productLink(a.getAttribute('href'));
      if (!link) continue;
      const images = [];
      for (const img of a.querySelectorAll('img')) {
        const raw = img.getAttribute('data-src') || img.getAttribute('src') || '';
        try {
          const u = new URL(raw.startsWith('//') ? 'https:'+raw : raw);
          if (u.protocol === 'https:' && !u.username && !u.password && !u.hash && u.href.length <= 2048) images.push(u.href);
        } catch {}
      }
      a.querySelectorAll('br,div,p,li').forEach(node => node.before('\n'));
      add(link, a.textContent.trim() || a.getAttribute('title') || a.querySelector('img')?.alt || '', images);
    }
  }
  const urls = [...plain.matchAll(/https:\/\/[^\s，。；]+/g)].map(m => productLink(m[0])).filter(Boolean);
  if (urls.length === 1 && !cards.get(urls[0].href)?.body)
    add(urls[0], plain.replace(/https:\/\/[^\s，。；]+/g,''));
  return [...cards.values()].filter(c => c.body.length >= 2 && c.body.length <= 20000);
}

let capturePlan;
let windowBusy = false;
const captured = new Map();
function showCaptureAlbum(item) {
  const {listing,album} = item;
  const urls = listing.image_reference_urls;
  album.replaceChildren();
  const head = append(album,'div','');
  head.className = 'row';
  append(head,'strong',urls.length ? '详情相册 · '+urls.length+' 张' : '详情相册');
  const retry = append(head,'button',urls.length ? '重新取图' : '采集详情图');
  retry.type = 'button';
  retry.className = 'secondary gallery-action';
  retry.disabled = windowBusy;
  retry.onclick = () => operateWindow('gallery',item.platform,undefined,item);
  if (urls.length) photoStrip(album,urls,index => {
    urls.splice(index,1);
    if (!urls.length) delete listing.image_origin;
    item.issue = '';
    showCaptureAlbum(item);
  });
  const note = append(album,'small',item.issue || (urls.length ? '点开查看大图，可移除不需要的图片。' : '尚未取图，可单独采集或直接提交。'));
  if (item.issue) note.dataset.error = 'true';
}

function renderCards() {
  const view = element('capture-list');
  view.replaceChildren();
  for (const [href,item] of captured) {
    const {platform,listing,fromPage} = item;
    const row = append(view,'article','');
    const head = append(row,'div','');
    head.className = 'row';
    const link = append(head,'a',platformNames[platform]+' · '+listing.title);
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    const remove = append(head,'button','移除');
    remove.type = 'button';
    remove.onclick = () => { captured.delete(href); renderCards(); };
    append(row,'p',listing.description_reference).className = 'copy';
    append(row,'small',fromPage ? '任务窗口采集' : '手动粘贴').className = 'capture-origin';
    append(row,'small',listing.sales?.displayed_text || '未识别销量');
    if (fromPage) {
      item.album = append(row,'div','');
      item.album.className = 'product-album';
      showCaptureAlbum(item);
    } else {
      append(row,'small',' · 粘贴图片链接 '+listing.image_reference_urls.length+' 张');
      for (const url of listing.image_reference_urls) append(row,'small',' · '+new URL(url).host);
    }
    const input = append(append(row,'label','标价（元，可修改或清空）'),'input','');
    Object.assign(input,{type:'number',min:'0',max:'1000000',step:'0.01',value:listing.sample_price_yuan ?? ''});
    input.oninput = () => listing.sample_price_yuan = input.value || null;
  }
  element('capture-count').textContent = captured.size+' 件';
  element('send-capture').textContent = '提交 '+captured.size+' 件商品并分析';
  element('send-capture').disabled = !captured.size || windowBusy;
}

function readCards(html, plain) {
  const hint = element('capture-hint');
  let cards;
  try { cards = parseCards(html, plain); } catch (e) { hint.textContent = e.message; return; }
  let added = 0;
  for (const {link,body,images} of cards) {
    if (!capturePlan.platforms.includes(link.platform) || captured.has(link.href)) continue;
    if ([...captured.values()].filter(item => item.platform === link.platform).length >= 10) continue;
    const price = body.match(/[¥￥]\s*(\d{1,6}(?:\s*\.\d{1,2})?)(?![.,\d])/);
    const sale = body.match(/(?:已售|已成交|月销|累计销量|销量)\s*[:：]?\s*[\d,.]+[万千+]*\s*(?:件|单|笔)?/);
    const tags = [...new Set([...body.matchAll(/#([^\s#]{1,40})/g)].map(m => m[1]))].slice(0,15);
    captured.set(link.href,{platform:link.platform,listing:{
      listing_id:link.id,source_url:link.href,observed_at:new Date().toISOString(),tags,
      title:body.split('\n').find(s => s.trim().length>2 && !/^[¥￥]/.test(s.trim()))?.trim().slice(0,120) || body.slice(0,120),
      description_reference:body,image_reference_urls:images,sample_price_yuan:price?.[1].replace(/\s/g,'') || null,
      sales:sale ? {displayed_text:sale[0].trim()} : null
    }});
    added++;
  }
  hint.textContent = !cards.length ? '未识别到带文字的商品链接。可将详情页网址和商品文案粘贴在同一框内，每次一件。'
    : '新增 '+added+' 件。重复、超出每平台 10 件或平台不符的商品会跳过。';
  if (added) element('paste').value = '';
  renderCards();
}
element('paste').onpaste = e => {
  if (!e.clipboardData) return;
  const html = e.clipboardData.getData('text/html');
  if (!html || !/<a\s/i.test(html)) return;
  e.preventDefault();
  readCards(html, e.clipboardData.getData('text/plain'));
};
element('parse-text').onclick = () => readCards('',element('paste').value);

function showWindowSites(state) {
  const previous = new Map([...element('window-sites').querySelectorAll('select')].map(s => [s.dataset.platform, s.value]));
  element('close-window').hidden = !state.open;
  const sites = element('window-sites');
  sites.replaceChildren();
  for (const platform of capturePlan.platforms) {
    const name = platformNames[platform];
    const pages = state.pages.filter(page => page.platform === platform);
    const row = append(sites,'div','');
    row.className = 'row window-site';
    const label = append(row,'div','');
    append(label,'strong',name+' · '+capturePlan.term);
    const tools = append(row,'div','');
    tools.className = 'tools';
    if (!pages.length) {
      append(label,'small','未检测到首页或搜索页，请先打开并登录。');
      const open = append(tools,'button','打开'+name+'登录');
      open.type = 'button';
      open.onclick = () => operateWindow('open', platform);
      continue;
    }
    append(label,'small','已找到 '+pages.length+' 个页面，请自行确认登录状态。');
    const picker = append(tools,'select','');
    picker.dataset.platform = platform;
    picker.setAttribute('aria-label',name+'任务窗口网页');
    for (const page of pages) {
      const kind = page.home ? '首页' : page.matches ? '当前关键词结果页' : '其他搜索页';
      append(picker,'option','标签页 '+page.position+' · '+kind).value = page.id;
    }
    picker.value = (pages.find(page => page.matches) || pages.find(page => page.id === previous.get(platform)) || pages[0]).id;
    const collect = append(tools,'button','');
    collect.type = 'button';
    picker.onchange = () => {
      const current = pages.find(page => page.id === picker.value);
      collect.textContent = current.matches ? '读取此页商品' : '我已登录，搜索并采集';
    };
    picker.onchange();
    collect.onclick = () => operateWindow('collect', platform, picker.value);
  }
}

function mergePreview(platform, listings) {
  const added = [];
  let count = [...captured.values()].filter(item => item.platform === platform).length;
  for (const listing of listings) {
    const link = productLink(listing.source_url);
    if (count >= 10 || !link || link.platform !== platform || link.id !== listing.listing_id || captured.has(link.href)) continue;
    const item = {platform,listing,fromPage:true};
    captured.set(link.href,item);
    count++;
    added.push(item);
  }
  renderCards();
  return added;
}

async function operateWindow(action, platform, pageId, single) {
  if (windowBusy || !capturePlan || !selectedTask) return;
  const version = pollVersion;
  const plan = capturePlan;
  const path = '/api/research/'+encodeURIComponent(selectedTask)+'/window';
  const note = element('window-note');
  const panel = element('window-panel');
  const skip = element('skip-gallery');
  function busy(value) {
    windowBusy = value;
    panel.querySelectorAll('button,select').forEach(control => control.disabled = value);
    element('capture-list').querySelectorAll('.gallery-action').forEach(control => control.disabled = value);
    element('send-capture').disabled = value || !captured.size;
  }
  async function collectAlbums(queue, summary) {
    let stopped = false;
    let success = 0;
    skip.hidden = queue.length < 2;
    skip.disabled = false;
    skip.onclick = () => {
      stopped = true;
      skip.disabled = true;
      note.textContent = '正在完成当前商品，随后停止取图。';
    };
    for (const [index,item] of queue.entries()) {
      if (stopped || version !== pollVersion) break;
      if (captured.get(item.listing.source_url) !== item) continue;
      const listing = item.listing;
      note.textContent = summary+' 正在采集详情图 '+(index+1)+' / '+queue.length+' · '+listing.title;
      item.album.querySelector('small').textContent = '正在读取这件商品的相册…';
      try {
        const result = await request(path,{action:'gallery', interrupt_id:plan.id, platform, listing_id:listing.listing_id});
        if (version !== pollVersion) return;
        if (result.image_reference_urls.length) {
          listing.image_reference_urls = result.image_reference_urls;
          listing.image_origin = 'detail_gallery';
          success++;
        }
        item.issue = result.issue;
      } catch (err) {
        item.issue = err.message;
        throw err;
      } finally {
        if (version === pollVersion) showCaptureAlbum(item);
      }
    }
    if (version === pollVersion) note.textContent = summary+' 已为 '+success+' 件商品取得详情图。'+
      (stopped ? '已跳过剩余取图。' : '')+(success < queue.length ? '可逐件重试或直接提交。' : '请核对下方图片。');
  }
  busy(true);
  note.dataset.error = 'false';
  note.textContent = {open:'正在打开独立 Chrome 窗口…', detect:'正在检测本任务的网页…',gallery:'正在打开商品详情页…',
    collect:'正在核对页面并读取「'+plan.term+'」的商品，请暂时不要切换该页。', close:'正在关闭任务窗口…'}[action];
  try {
    if (single) {
      await collectAlbums([single],'');
      return;
    }
    const state = await request(path,{action,interrupt_id:plan.id,platform,page_id:pageId});
    if (version !== pollVersion) return;
    showWindowSites(state);
    if (action === 'collect') {
      const added = mergePreview(platform, state.listings);
      const summary = platformNames[platform]+' 读取 '+state.listings.length+' 件，新增 '+added.length+' 件。';
      note.textContent = summary+'重复或超出每平台 10 件的商品已跳过。';
      if (added.length) {
        busy(true);
        action = 'gallery';
        await collectAlbums(added, summary);
      }
    } else if (action === 'close') {
      note.textContent = '任务窗口已关闭。下方的商品仍可提交。';
    } else {
      note.textContent = state.open ? '如已跳转或新开标签页，登录完成后点「重新检测网页」。' : '';
    }
  } catch (error) {
    if (version !== pollVersion) return;
    note.dataset.error = 'true';
    note.textContent = error.message === 'Failed to fetch' ? '本机助手连接中断，请检查服务后重新检测。' : error.message;
    if (action === 'gallery') note.textContent += ' 已暂停取图，已读取的资料仍可提交。';
    if (action === 'collect' || action === 'open') {
      if (error.message.includes('robots.txt')) note.textContent += '。登录后该限制仍然有效，可在下方手动提交商品。';
      element('manual-capture').open = true;
      try {
        const state = await request(path, {action:'detect', interrupt_id:plan.id});
        if (version === pollVersion) showWindowSites(state);
      } catch { /* Keep the original error visible. */ }
    }
  } finally {
    if (version === pollVersion) {
      skip.hidden = true;
      busy(false);
    }
  }
}
element('detect-window').onclick = () => operateWindow('detect');
element('close-window').onclick = () => operateWindow('close');
function openCapture(plan, platformLinks) {
  if (capturePlan?.id !== plan.id) {
    captured.clear();
    element('capture-hint').textContent = '';
    element('paste').value = '';
    element('manual-capture').open = false;
  }
  capturePlan = plan;
  windowBusy = false;
  element('skip-gallery').hidden = true;
  element('status').textContent = '已提取关键词「'+plan.term+'」，请准备平台页面并核对商品。';
  element('window-sites').replaceChildren();
  element('close-window').hidden = true;
  const links = element('capture-links');
  links.replaceChildren();
  for (const p of plan.platforms) {
    for (const {term, url} of platformLinks[p] || [])
      platformLink(links, url, platformNames[p]+' 搜「'+term+'」');
  }

  renderCards();
  element('capture-form').hidden = false;
  operateWindow('detect');
  element('window-panel').scrollIntoView({block:'nearest'});
}
onSubmit('capture-form', async () => {
  if (windowBusy || !captured.size) throw new Error('请等网页操作结束并核对商品后再提交。');
  const id = selectedTask;
  const answer = Object.fromEntries(capturePlan.platforms.map(p => {
    const rows = [...captured.values()].filter(row => row.platform === p);
    return [p, {listings:rows.map(row => row.listing),
      page_listing_ids:rows.filter(row => row.fromPage).map(row => row.listing.listing_id)}];
  }));
  element('capture-form').inert = true;
  try {
    await request('/api/research/'+encodeURIComponent(id)+'/browser',{interrupt_id:currentInterrupt, answer});
  } finally { element('capture-form').inert = false; }
  if (selectedTask === id) await watch(id);
}, showError);

async function watch(id) {
  const version = ++pollVersion;
  selectedTask = id;
  element('answer').value = '';

  element('progress').hidden = false;
  element('report').hidden = true;
  element('clarify-form').hidden = true;
  element('capture-form').hidden = true;
  element('plan').replaceChildren();
  element('status').textContent = '读取任务中…';
  element('original').textContent = '';
  while (version === pollVersion) {
    const task = await request(`/api/research/${encodeURIComponent(id)}`);
    if (version !== pollVersion) return;
    element('original').textContent = task.query;
    element('status').dataset.state = task.status;
    const stages = { render:'正在打开独立浏览器、搜索并读取商品卡片…', interpret:'正在理解需求', crawl:'爬虫正在读取搜索页和商品详情，每个平台最长 55 秒', search:task.search_calls ? '正在补充检索' : '正在检索可用数据源',
      review:'正在核对商品与需求', report:'正在提取属性、核对原文并整理报告', clarify:'需要补充信息' };
    element('status').textContent = task.error || (task.status === 'running' && stages[task.stage]) || states[task.status];
    plan(task);
    if (task.status === 'waiting') {
      currentInterrupt = task.interrupt.id;
      if (task.interrupt.kind === 'browser') {
        openCapture(task.interrupt, task.search_links);
        return;
      }
      element('question').textContent = task.interrupt.question;
      element('clarify-form').hidden = false;
      return;
    }
    if (task.status === 'completed') {
      const [report, evidence] = await Promise.all(['report', 'evidence'].map(
        (view) => request(`/api/research/${encodeURIComponent(id)}/${view}`),
      ));
      if (version === pollVersion) {
        showReport(report, evidence, task.search_links);
        const selected = new URLSearchParams(location.search).get('sample');
        if (selected) {
          const item = element('item-'+selected) || [...element('report').querySelectorAll('[data-supplier]')]
            .find(box => box.dataset.supplier === selected);
          if (item) {
            item.classList.add('selected-product');
            item.scrollIntoView({block:'start'});
          }
        }
        const unread = report.source_coverage?.length && report.source_coverage.every(c => c.status === 'not_read');
        element('status').dataset.state = unread ? 'empty' : 'completed';
        element('status').textContent = report.candidates.length ? '已整理 ' + report.candidates.length + ' 条商品资料'
          : unread ? '未能读取平台商品，请查看下方原因和手动搜索入口' : '未获得匹配商品，原因见下方报告';
      }
      return;
    }
    if (task.status === 'failed') {
      if (task.error?.includes('字段校验'))
        element('status').textContent = '这次未能识别完整需求。点「修改需求」，补上商品名后重新提交，例如“围巾，售价30到50元”。';
      return;
    }
    await sleep(1200);
  }
}

function onSubmit(id, handle, onError) {
  element(id).addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector('button[type=submit]') || event.currentTarget.querySelector('button');
    element('notice').hidden = true;
    button.disabled = true;
    try { await handle(); }
    catch (error) { onError(error.message); }
    finally { button.disabled = false; }
  });
}

function showError(message) {
  element('notice').hidden = false;
  element('notice').textContent = message === 'Failed to fetch' ? '本地服务连接中断，请检查 FishHelper 是否运行，然后刷新页面。' : message;
  element('notice').scrollIntoView({block:'nearest'});
}

onSubmit('research-form', async () => {
  if (!capabilities) {
    returnPath = '/workbench';
    navigate('/workbench?view=settings');
    element('token').focus();
    return;
  }
  const query = element('query').value.trim();
  if (!query) throw new Error('请写下想了解的商品，例如围巾。');
  const mode = element('mode').value;
  const site = element('crawl-site').value;
  const platforms = site === 'both' ? ['xianyu','1688'] : [site];
  const params = {
    query, source_mode:mode === 'demo' ? 'demo' : 'live',
    browser_platforms:mode === 'browser' ? platforms : []
  };
  const key = JSON.stringify(params);
  if (pendingRequest?.key !== key) pendingRequest = { key, id:crypto.randomUUID() };
  const version = routeVersion;
  const task = await request('/api/research', {...params,request_id:pendingRequest.id});
  pendingRequest = undefined;
  if (version === routeVersion) navigate('/workbench?task='+encodeURIComponent(task.id));
}, showError);
onSubmit('open-form', () => navigate('/workbench?task='+encodeURIComponent(element('task-id').value.trim())), showError);
onSubmit('clarify-form', async () => {
  const task = selectedTask;
  await request(`/api/research/${encodeURIComponent(task)}/clarification`,
    { interrupt_id: currentInterrupt, answer: element('answer').value.trim() });
  if (task === selectedTask) {
    element('answer').value = '';
    await watch(task);
  }
}, showError);
const material = element('material');
let resumeMaterial = false;
function openMaterial() {
  element('saved').textContent = '';
  element('material-error').textContent = '';
  material.showModal();
  material.querySelector('.material-fields').scrollTop = 0;
}
element('material-toggle').onclick = openMaterial;
element('material-close').onclick = element('material-cancel').onclick = () => material.close();
material.onclose = () => {
  if (!material.open && document.body.dataset.page === 'home') element('material-toggle').focus({preventScroll:true});
};
element('material-form').oninput = () => { element('material-error').textContent = ''; };
onSubmit('material-form', async () => {
  if (!capabilities) {
    returnPath = '/workbench';
    navigate('/workbench?view=settings');
    element('token').focus();
    return;
  }
  element('material-error').textContent = '';
  const title = element('material-title').value.trim();
  const copy = element('material-copy').value.trim();
  if (!title || !copy) throw new Error('请填写商品标题和原始商品文案。');
  const links = element('material-images').value.split(/\s+/).filter(Boolean);
  if (links.length > 10) throw new Error('最多保存 10 张图片链接。');
  const fields = material.querySelector('.material-fields');
  fields.inert = true;
  let item;
  try {
    item = await request('/api/listings', {
      title, platform:element('material-platform').value,
      source_url:element('material-url').value.trim() || null, image_reference_urls:links,
      sample_price_yuan:element('material-price').value || null,
      description_reference:copy
    });
  } finally {
    fields.inert = false;
  }
  element('material-form').reset();
  material.close();
  element('mode').value = 'live';
  element('mode').onchange();
  element('saved').textContent = '已保存「'+item.title+'」，可继续添加商品或输入调研需求。';
}, message => {
  if (!material.open) return showError(message);
  element('material-error').textContent = message === 'Failed to fetch' ? '本机助手连接中断，请检查服务后重试。' : message;
});
const titles = {home:'调研工作台',history:'最近任务',knowledge:'商品文案知识库',settings:'连接设置',task:'调研任务'};
let routeVersion = 0, returnPath, capabilities, currentPath;
let recentItems = [];
let library = 'products', libraryVersion = 0, searchedTerm = '';
let expandSubmitted = false;

function navigate(path) {
  if (location.pathname + location.search !== path) history.pushState(null,'',path);
  route();
}

function route() {
  currentPath = location.pathname + location.search;
  const params = new URLSearchParams(location.search);
  const id = params.get('task');
  const view = id ? 'task' : (['history','knowledge','settings'].includes(params.get('view')) ? params.get('view') : 'home');
  if (view === 'knowledge') {
    expandSubmitted = false;
    element('knowledge-query').value = (params.get('q') || '').slice(0,120);
    setLibrary('products');
  } else ++libraryVersion;
  if (material.open && view !== 'home') {
    resumeMaterial = view === 'settings';
    material.close();
  }
  if (view !== 'settings') resumeMaterial = false;
  const version = ++routeVersion;
  ++pollVersion;
  selectedTask = undefined;
  const locked = !capabilities && ['task','history','knowledge'].includes(view);
  element('notice').hidden = true;
  element('locked').hidden = !locked;
  document.title = titles[view]+' · FishHelper';
  document.body.dataset.page = view;
  for (const item of document.querySelectorAll('nav a')) {
    if (item.dataset.view === (view === 'task' ? 'history' : view)) item.setAttribute('aria-current','page');
    else item.removeAttribute('aria-current');
  }
  for (const page of document.querySelectorAll('main > [data-page]')) {
    page.hidden = locked || view !== page.dataset.page;
  }
  window.scrollTo(0,0);
  if (view !== 'settings') returnPath = undefined;
  if (locked) {
    element('locked').querySelector('strong').textContent = titles[view];
    return;
  }
  const loading = view === 'history' ? loadHistory() : view === 'knowledge' ? loadKnowledge() : view === 'task' ? watch(id) : null;
  loading?.catch(e => { if (version === routeVersion) showError(e.message); });
}

window.addEventListener('popstate', () => {
  if (location.pathname + location.search !== currentPath) route();
});
document.addEventListener('click', e => {
  const link = e.target.closest('a[href]');
  if (!link || link.target || link.origin !== location.origin || link.pathname !== '/workbench' ||
      link.hash || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  if (link.closest('#locked')) returnPath = location.pathname + location.search;
  navigate(link.pathname + link.search);
});

function displayHistory() {
  const list = element('history-list');
  const labels = {queued:'排队中',running:'进行中',waiting:'待补充',completed:'已完成',failed:'失败'};
  const query = element('history-query').value.trim().toLowerCase();
  const filter = element('history-filter').value;
  list.replaceChildren();
  for (const item of recentItems) {
    if (!(item.query+' '+item.id).toLowerCase().includes(query)) continue;
    if (filter && (filter === 'working' ? !['queued','running'].includes(item.status) : filter !== item.status)) continue;
    const row = append(list,'a','');
    row.href = '/workbench?task='+encodeURIComponent(item.id);
    row.className = 'history-item';
    const content = append(row,'div','');
    append(content,'strong',item.query).title = item.query;
    const time = new Date(item.created_at).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
    append(content,'time',time+'　·　'+(item.channel || (item.source_mode === 'demo' ? '演示样本' : '商品调研')));
    const empty = item.status === 'completed' && item.result_count === 0;
    const label = item.status === 'completed' && item.result_count ? item.result_count+' 件商品' : labels[item.status];
    append(row,'span',item.unread ? '未能读取' : empty ? '未匹配' : label).className =
      'badge '+(item.unread ? 'unread' : empty ? 'empty-result' : item.status);
    append(row,'span','›').className = 'chevron';
  }
  if (!list.childElementCount) append(list,'div',recentItems.length ? '没有匹配的任务，请调整筛选条件。' : '暂无任务。点击「新建调研」开始。').className = 'empty';
}

async function loadHistory() {
  const version = routeVersion;
  element('history-list').textContent = '正在加载任务…';
  element('refresh-history').disabled = true;
  try {
    const items = await request('/api/research');
    if (version === routeVersion) { recentItems = items; displayHistory(); }
  } finally { element('refresh-history').disabled = false; }
}
element('history-query').oninput = displayHistory;
element('history-filter').onchange = displayHistory;
element('refresh-history').onclick = () => loadHistory().catch(e => showError(e.message));

let writerVersion = 0;
let writerSample = null;
const pinnedPrompt = '请参考这件商品，帮我写一份自然、简洁的闲鱼文案。';
const writerInput = element('writer-query');

function writerNotice(message, error=false) {
  const status = element('writer-status');
  status.hidden = !message;
  status.dataset.error = String(error);
  status.textContent = message;
}

function pinProduct(sample) {
  writerSample = sample;
  const selected = element('writer-selection');
  selected.hidden = !sample;
  selected.querySelector('span').textContent = sample ?
    '指定参考 · '+platformNames[sample.platform]+' · '+shortTitle(sample) : '';
  if (sample) {
    if (!writerInput.value.trim()) writerInput.value = pinnedPrompt;
    writerInput.focus({preventScroll:true});
    element('writer').scrollIntoView({block:'start',behavior:'smooth'});
  }
}

function writerBusy(busy) {
  const submit = element('writer-submit');
  submit.disabled = writerInput.readOnly = element('writer-example').disabled = element('writer-unpin').disabled = busy;
  submit.firstChild.textContent = busy ? '生成中…' : (element('writer-output').hidden ? '生成文案' : '重新生成');
  element('writer').setAttribute('aria-busy',String(busy));
  document.querySelectorAll('.use-product').forEach(button => button.disabled = busy);
}

function clearWriter() {
  ++writerVersion;
  pinProduct(null);
  writerInput.value = '';
  element('writer-output').hidden = true;
  for (const id of ['draft-title','draft-body','draft-tags','draft-manual']) element(id).value = '';
  for (const id of ['draft-checks','draft-method','draft-products']) element(id).replaceChildren();
  element('draft-guidance').querySelector('div').replaceChildren();
  element('draft-manual').hidden = true;
  writerNotice('');
  writerBusy(false);
}

element('writer-unpin').onclick = () => {
  pinProduct(null);
  if (writerInput.value === pinnedPrompt) writerInput.value = '';
  writerInput.focus();
};
element('writer-example').onclick = () => {
  pinProduct(null);
  writerInput.value = '帮我写一份围巾的闲鱼文案，面向上班族，突出秋冬通勤搭配，语气自然一点。';
  writerInput.focus();
};

function displayDraft(result) {
  element('draft-title').value = result.title;
  element('draft-body').value = result.body;
  element('draft-tags').value = result.tags.map(t => '#'+t).join(' ');
  element('draft-manual').hidden = true;
  element('writer-copy').textContent = '复制整篇';
  const checks = element('draft-checks');
  checks.replaceChildren();
  for (const item of result.checks) append(checks,'li',item);
  const products = element('draft-products');
  products.replaceChildren();
  const method = {keyword:'关键词检索',local_vector:'本机文字向量',embedding:'语义向量'}[result.retrieval];
  const terms = result.selected ? '指定商品' : result.terms.join('、');
  const scenes = result.scenes?.length ? '场景  '+result.scenes.join('、') : '';
  element('draft-method').textContent = [terms,scenes,...aliasSignals(result.search_info),method].filter(Boolean).join(' · ');
  if (result.products.length) {
    append(products,'strong','商品资料 · '+result.products.length+' 件');
    for (const product of result.products) {
      const name = platformNames[product.platform]+' · '+shortTitle(product);
      if (product.source_ref?.startsWith('https://')) platformLink(products,product.source_ref,name+' ↗');
      else append(products,'span',name);
      products.lastElementChild.title = product.title;
    }
  } else {
    append(products,'p','未找到符合要求的已存商品，本稿仅参考写作需求和可用的写作指导。');
  }
  const guidance = element('draft-guidance');
  guidance.hidden = !result.references.length;
  guidance.open = false;
  guidance.querySelector('summary').textContent = '文案参考 · '+result.references.length+' 条';
  const guidelines = guidance.querySelector('div');
  guidelines.replaceChildren();
  for (const ref of result.references) {
    append(guidelines,'strong',ref.section);
    append(guidelines,'p',ref.guidance);
  }
  element('writer-output').hidden = false;
}

onSubmit('writer-form',async () => {
  const query = writerInput.value.trim();
  if (!query) {
    writerInput.focus();
    return writerNotice('请写下商品名称和文案需求。',true);
  }
  const version = ++writerVersion;
  const requestBody = {query, sample_id:writerSample?.sample_id};
  writerBusy(true);
  writerNotice('正在检索商品和文案参考，生成后会核对草稿…');
  try {
    const data = await request('/api/copy/draft',requestBody);
    if (version !== writerVersion) return;
    displayDraft(data);
    writerNotice('');
    if (document.body.dataset.page === 'knowledge')
      element('writer-output').scrollIntoView({block:'nearest',behavior:'smooth'});
  } catch (error) {
    if (version !== writerVersion) return;
    const message = error.message === 'Failed to fetch' ? '本机连接中断，请检查助手服务。' : error.message;
    writerNotice(message+(element('writer-output').hidden ? '' : ' 下方仍是上一次生成的草稿。'),true);
  } finally {
    if (version === writerVersion) writerBusy(false);
  }
},message => writerNotice(message,true));

element('writer-copy').onclick = async () => {
  const text = ['draft-title','draft-body','draft-tags'].map(id => element(id).value.trim()).filter(Boolean).join('\n\n');
  if (!text) return writerNotice('草稿为空，请填写正文后再复制。',true);
  const version = writerVersion;
  try {
    await navigator.clipboard.writeText(text);
    if (version !== writerVersion) return;
    element('writer-copy').textContent = '已复制';
    setTimeout(() => element('writer-copy').textContent = '复制整篇',1800);
  } catch {
    if (version !== writerVersion) return;
    const manual = element('draft-manual');
    manual.hidden = false;
    manual.value = text;
    manual.focus();
    manual.select();
    writerNotice('浏览器未允许自动复制，已在草稿下方选中整篇文案，请手动复制。');
  }
};

function savedProduct(view, sample, query) {
  const article = append(view,'article','');
  productTitle(article,sample);
  if (sample.retrieval_signals?.alias) append(article,'small','命中别称 · '+sample.retrieval_signals.alias);
  const fields = new Map([...Object.entries(sample.specs || {}), ...Object.entries(sample.attributes || {})]);
  if (sample.brand) fields.set('品牌',sample.brand);
  for (const [key,fact] of Object.entries(sample.findings || {})) fields.set(key,fact.value);
  if (fields.size) append(article,'p',[...fields].map(([k,v]) => k+' '+v).join(' · '));
  if (sample.tags?.length) append(article,'p',sample.tags.join(' · '));
  const full = sample.description_reference.replace(/\s+/g,' ');
  const hit = query.split(/\s+/).find(word => word && !shortTitle(sample).toLowerCase().includes(word.toLowerCase())
    && full.toLowerCase().includes(word.toLowerCase()));
  if (hit) {
    const at = full.toLowerCase().indexOf(hit.toLowerCase());
    const excerpt = append(article,'p',(at > 24 ? '…' : '')+full.slice(Math.max(0,at-24),at));
    append(excerpt,'mark',full.slice(at,at+hit.length));
    excerpt.append(full.slice(at+hit.length,at+hit.length+34)+(full.length > at+hit.length+34 ? '…' : ''));
  }
  source(article,sample);
  const pin = append(article.querySelector('.product-source'),'button','用这件写文案');
  pin.type = 'button';
  pin.className = 'use-product secondary';
  pin.disabled = element('writer-submit').disabled;
  pin.onclick = () => pinProduct(sample);
  const details = showEvidence(article,sample);
  if (sample.image_origin === 'detail_gallery') photoStrip(details,sample.image_reference_urls);
}

function aliasSignals(info) {
  const learned = info?.learned_aliases || [];
  const temporary = (info?.aliases || []).filter(word => !learned.includes(word));
  return [learned.length ? '已学别称  '+learned.join('、') : '',
    temporary.length ? '本次扩展  '+temporary.join('、') : '', info?.notice].filter(Boolean);
}

function resetKnowledgeResults() {
  ++libraryVersion;
  expandSubmitted = false;
  searchedTerm = '';
  document.querySelector('[data-library=products]').textContent = '商品资料';
  element('knowledge-results').replaceChildren();
  element('knowledge-hint').hidden = false;
  element('knowledge-form').querySelector('button[type=submit]').disabled = false;
}

async function loadKnowledge(offset = 0) {
  const text = element('knowledge-query').value.trim();
  if (!text) return resetKnowledgeResults();
  const version = ++libraryVersion;
  searchedTerm = text;
  const query = encodeURIComponent(text);
  const view = element('knowledge-results');
  const products = document.querySelector('[data-library=products]');
  if (!offset) {
    products.textContent = '商品资料';
    element('knowledge-hint').hidden = true;
    view.textContent = expandSubmitted ? '正在检索商品并核对别称…' : '正在检索…';
  }
  // Ignore late failures as well as late results after an edit, tab switch or navigation.
  const read = url => request(url).catch(error => {
    if (version !== libraryVersion) return;
    if (!offset) view.textContent = '检索失败，请稍后重试。';
    throw error;
  });
  const result = await read('/api/listings?query='+query+'&offset='+offset+'&expand='+expandSubmitted);
  if (version !== libraryVersion) return;
  products.textContent = '商品资料（'+result.total+'）';
  if (library === 'products') {
    if (!offset) view.replaceChildren();
    const signals = [];
    if (result.categories?.length) signals.push((result.inferred ? '按用途推测  ' : '商品  ')+result.categories.join('、'));
    signals.push(...aliasSignals(result));
    if (result.scenes?.length) signals.push('优先考虑  '+result.scenes.join('、'));
    if (!offset && signals.length) {
      const info = append(view,'div','');
      info.className = 'search-intent';
      for (const signal of signals) append(info,'span',signal);
      if (result.aliases?.length || result.inferred) {
        const details = append(info,'details','');
        append(details,'summary','匹配依据');
        append(details,'p',result.inferred
          ? '根据你描述的用途推测品类，再用商品标题和语义相似度核对。这次推测不会保存为别称。'
          : '本次扩展的叫法通过了语义筛选，并出现在已保存的商品标题里。至少两件不同商品的标题同时使用两种叫法，并通过更严格的语义筛选，才会记为已学别称。');
      }
    }
    if (!result.total) {
      append(view,'div','已保存的商品中没有匹配项。可以放宽品牌或规格限制，或从「半自动采集」补充商品。').className = 'empty';
      return;
    }
    view.querySelector('.load-more')?.remove();
    for (const sample of result.items) savedProduct(view,sample,text);
    const next = offset + result.items.length;
    if (next < result.total) {
      const more = append(view,'button','加载更多 · 已显示 '+next+' / '+result.total);
      more.className = 'secondary load-more';
      more.onclick = () => {
        more.disabled = true;
        loadKnowledge(next)
          .catch(e => { more.disabled = false; showError(e.message); });
      };
    }
    return;
  }
  const items = await read('/api/knowledge?query='+query);
  if (version !== libraryVersion) return;
  view.replaceChildren();
  if (result.total) {
    const found = append(view,'button','查看 '+result.total+' 件匹配商品的原文 →');
    found.className = 'secondary load-more';
    found.onclick = () => products.click();
  }
  if (!items.length) append(view,'div','暂无匹配的文案写法。采集的商品原文保存在「商品资料」。').className = 'empty';
  for (const item of items) {
    const article = append(view,'article','');
    append(article,'h3',item.section);
    append(article,'p',item.guidance);
    append(article,'p',item.example_notes);
    append(article,'small','文案结构参考 · 版本 '+item.version+' · '+item.source_ref);
  }
}
function setLibrary(name) {
  library = name;
  document.querySelectorAll('[data-library]').forEach(t => t.setAttribute('aria-pressed',String(t.dataset.library === name)));
}
element('smart-aliases').checked = localStorage.getItem('fish-smart-aliases') !== 'off';
element('smart-aliases').addEventListener('change', () => {
  localStorage.setItem('fish-smart-aliases',element('smart-aliases').checked ? 'on' : 'off');
  resetKnowledgeResults();
});
onSubmit('knowledge-form',() => {
  expandSubmitted = !!capabilities?.smart_aliases && element('smart-aliases').checked && library === 'products';
  return loadKnowledge();
},showError);
element('knowledge-query').addEventListener('input', () => {
  resetKnowledgeResults();
  const params = new URLSearchParams(location.search);
  if (params.has('q')) {
    params.delete('q');
    currentPath = location.pathname+'?'+params;
    history.replaceState(history.state,'',currentPath);
  }
});
document.querySelectorAll('[data-library]').forEach(tab => tab.onclick = () => {
  setLibrary(tab.dataset.library);
  if (!searchedTerm || searchedTerm !== element('knowledge-query').value.trim()) return resetKnowledgeResults();
  loadKnowledge().catch(e => showError(e.message));
});

function setMode() {
  const mode = element('mode').value;
  const site = mode === 'browser';
  element('crawl-site').hidden = !site;
  const connected = capabilities?.connected_platforms.map(p=>platformNames[p]).join('、');
  const messages = {
    browser:'先解析关键词，再由你在独立 Chrome 窗口登录。确认页面后采集，每个平台最多 10 件。',
    demo:'使用本地合成的围巾与宿舍收纳样本，不访问平台。',
    live: connected ? '检索正式资料库和已配置来源 · '+connected : '仅搜索已保存的商品。要查找新商品，请切换到「半自动采集」。'
  };
  const actions = {browser:'解析需求',demo:'运行演示',live:'开始调研'};
  element('source-settings').textContent = capabilities ? messages[mode] : '尚未连接本机助手。连接后可提交调研需求。';
  element('submit-text').textContent = capabilities ? actions[mode] : '连接助手';
  element('query').required = !!capabilities;
}
function setConnection(settings) {
  capabilities = settings;
  element('alias-options').hidden = !settings?.smart_aliases;
  const ok = !!settings;
  element('material-save').textContent = ok ? '保存商品' : '先连接助手';
  element('material-save').formNoValidate = !ok;
  element('connected').textContent = ok ? '已连接' : '未连接';
  element('connected').classList.toggle('on',ok);
  element('connection-dot').classList.toggle('on',ok);
  element('disconnect').hidden = !ok;
  element('connect-btn').textContent = ok ? '验证并保存' : '连接助手';
  element('address').textContent = location.origin;
  element('engine').textContent = !ok ? '待连接' : settings.semantic_engine === 'keyword' ? '关键词检索' : '向量检索 · '+settings.semantic_engine;
  if (settings?.writing_engine === 'local_vector') element('engine').textContent += ' · 文案生成另用本机文字向量';
  element('platform-info').textContent = !ok ? '待连接' : settings.connected_platforms.map(p=>platformNames[p]).join('、') || '暂无已配置接口';
  setMode();
}
function clearConnection() {
  sessionStorage.removeItem('fish-token');
  clearWriter();
  element('token').value = '';
  ++pollVersion;
  ++libraryVersion;
  recentItems = [];
  for (const id of ['history-list','knowledge-results','report','plan','capture-list']) element(id).replaceChildren();
  captured.clear();
  capturePlan = undefined;
  setConnection(null);
}
async function connect() {
  const value = element('token').value.trim();
  if (!value) throw new Error('请填写本地服务令牌。');
  const settings = await request('/api/capabilities',undefined,value);
  sessionStorage.setItem('fish-token',value);
  setConnection(settings);
  if (returnPath) {
    const reopen = resumeMaterial;
    navigate(returnPath);
    if (reopen) openMaterial();
  }
  else element('connected').textContent = '连接成功';
}
onSubmit('connect',connect,showError);
element('disconnect').onclick = () => { clearConnection(); route(); };
element('mode').onchange = setMode;
function edit(text) {
  if (document.body.dataset.page !== 'home') navigate('/workbench');
  element('query').value = text;
  element('query').focus();
}
element('edit').onclick = () => edit(element('original').textContent);
document.querySelectorAll('[data-query]').forEach(b => b.onclick = () => edit(b.dataset.query));
async function start() {
  element('token').value = sessionStorage.getItem('fish-token') || '';
  setConnection(null);
  route();
  if (element('token').value) {
    try {
      const settings = await request('/api/capabilities');
      setConnection(settings);
      route();
    } catch (error) { showError(error.message); }
  }
}
start();
