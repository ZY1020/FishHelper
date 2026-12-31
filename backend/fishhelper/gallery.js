// Evaluated only on the selected product's detail page. Keep the advertised URLs intact.
({listingId, platform, hosts, target}) => {
  const host = location.hostname;
  const matchesItem = raw => {
    try {
      const url = new URL(raw, location.href);
      return url.hostname === host && (platform === 'xianyu'
        ? url.pathname === '/item' && url.searchParams.get('id') === listingId
        : url.pathname === '/offer/' + listingId + '.html');
    } catch { return false; }
  };
  if (!matchesItem(location.href)) return [];
  const gallery = /gallery|swiper|carousel|slider|thumb|magnif|preview|album|pic(?:ture)?[-_]?list|(?:img|image|photo|pic)[-_]?(?:list|box|wrap|container|viewer|slide|preview)|(?:main|item|product|offer|detail|big|small)[-_]?(?:image|img|photo|pic|media)|主图|相册|缩略图/i;
  const unrelated = /recommend|related|similar|guess|suggest|feed[-_]?list|waterfall|hot[-_]?sale|other[-_]?item|avatar|seller|shop[-_]?(?:card|info|logo)|user[-_]?(?:info|pic|icon|card)|comment|(?<!p)review|qrcode|qr-code|badge|banner|advert|footer|logo|icon|video|推荐|猜你喜欢|头像|二维码|评价|广告/iu;
  const levels = [new Map(), new Map(), new Map()];
  function candidate(raw, priority = 0) {
    if (typeof raw !== 'string' || !raw.trim() || raw.length > 2048) return null;
    let u;
    try { u = new URL(raw, document.baseURI); } catch { return null; }
    if (u.protocol !== 'https:' || u.username || u.password || u.hash || u.href.length > 2048 ||
        !hosts.some(h => u.hostname === h || u.hostname.endsWith('.'+h)) ||
        /(?:avatar|logo|badge|qrcode|sprite|placeholder|loading|mytaobao|[-_]tps[-_]|\.svg$|\.gif$|\.mp4$)/i.test(u.pathname) ||
        /[?&](?:token|access_token|auth|signature|expires|key|session|cookie|ossaccesskeyid)=/i.test(u.search)) return null;
    const size = u.pathname.match(/[_-](\d{1,5})x(\d{1,5})(?=[qQ_.-]|$)/);
    if (size && +size[1] <= 120 && /mtopupload|avatar|userpic/i.test(u.pathname)) return null;
    // A thumbnail and a full-size preview commonly share the same original file path.
    const key = u.pathname.replace(/(\.(?:jpe?g|png|webp|avif|bmp))_(?:\d+x\d+|sum|b\b|\.).*$/i, '$1')
      + (u.search && !/^\?(?:x-oss-process=image|imageMogr2|imageView2)/i.test(u.search) ? u.search : '');
    const width = size ? +size[1] : Number(u.search.match(/(?:,w_|[?&]w=)(\d+)/)?.[1] || 0);
    return {url:u.href, key, score:(width || (key === u.pathname ? 10000 : 500)) + priority,
            thumbnail:width ? width < 400 : /_sum\./.test(u.pathname)};
  }
  function add(level, image) {
    if (!image) return;
    const bucket = levels[level];
    if (!bucket.has(image.key) || bucket.get(image.key).score < image.score) bucket.set(image.key, image);
  }
  for (const el of document.querySelectorAll('img,[style*="url("],[data-src],[data-original],[data-lazy-src],[data-zoom-image],[data-lazyload]')) {
    if (el.closest('header,footer,nav,video,script,style,template')) continue;
    const link = el.closest('a[href]');
    if (link && /\/item\?|\/offer\/|\/personal\?|\/shop\//.test(link.href) && !matchesItem(link.href)) continue;
    let album = false, skip = false;
    for (let p = el; p && p !== document.body; p = p.parentElement) {
      const label = [p.id, p.className, p.getAttribute('aria-label'), p.getAttribute('alt'), p.dataset.role].join(' ');
      if (unrelated.test(label)) { skip = true; break; }
      if (gallery.test(label)) album = true;
    }
    if (skip) continue;
    const options = [];
    for (const name of ['data-zoom-image','data-big-image','data-large','data-full','data-original','data-lazy-src','data-src','data-lazyload']) {
      options.push(candidate(el.getAttribute(name), 200));
    }
    for (const source of [el, ...(el.closest('picture')?.querySelectorAll('source') || [])]) {
      for (const src of (source.getAttribute('srcset') || source.getAttribute('data-srcset') || '').split(',')) {
        const [url, width] = src.trim().split(/\s+/);
        options.push(candidate(url, Math.min(parseInt(width) || 0, 5000)));
      }
    }
    options.push(candidate(el.currentSrc), candidate(el.getAttribute('src')));
    for (const match of el.style.backgroundImage.matchAll(/url\(["']?([^"')]+)["']?\)/g)) options.push(candidate(match[1]));
    const best = options.filter(Boolean).sort((a,b) => b.score - a.score)[0];
    if (!best) continue;
    if (target && best.key === target && album && best.thumbnail && !link &&
        el.getBoundingClientRect().width > 0) return el;
    if (album || el.getAttribute('itemprop') === 'image') add(0, best);
    else if (!link && /[-_]xy_item[.~-]/i.test(best.url)) add(1, best);
  }
  if (target) return null;
  // Product metadata can supply original sizes when the gallery only exposes thumbnails.
  const products = [];
  for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
    if (script.textContent.length > 500000) continue;
    try {
      for (const obj of [JSON.parse(script.textContent)].flat()) {
        for (const p of [obj, ...(obj?.['@graph'] || [])]) {
          if ([p?.['@type']].flat().includes('Product')) products.push(p);
        }
      }
    } catch { /* ignore malformed markup */ }
  }
  for (const p of products) {
    if (p.url ? !matchesItem(p.url) : p.productID ? String(p.productID) !== listingId : products.length !== 1) continue;
    for (const pic of [p.image].flat()) add(1, candidate(pic?.contentUrl || pic?.url || pic));
  }
  for (const meta of document.querySelectorAll('meta[property="og:image"],meta[itemprop="image"]')) add(2, candidate(meta.content));
  for (const image of levels[1].values()) add(0, image);
  for (const image of levels[2].values()) if (!levels[0].size || levels[0].has(image.key)) add(0, image);
  return Array.from(levels[0].values()).slice(0, 10);
}
