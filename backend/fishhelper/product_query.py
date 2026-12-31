"""Shared search rules for saved listings, research and writing evidence."""
from dataclasses import dataclass
import re


# Alternatives in one group are equivalent for retrieval only, never new product facts.
CATEGORIES = (
    ("围巾", "围脖", "颈巾", "脖套", "颈套", "scarf", "scarves"),
    ("吹风机", "电吹风机", "电吹风", "吹风筒", "电风筒", "风筒", "hair dryer", "hairdryer"),
    ("收纳盒", "整理盒", "储物盒", "置物盒"),
    ("收纳箱", "整理箱", "储物箱"),
    ("收纳袋", "整理袋", "储物袋"),
    ("哑铃凳", "健身凳", "卧推凳"),
    ("保温杯", "保温水杯", "真空杯"),
    ("充电宝", "移动电源", "充电电源"),
    ("风扇", "电风扇", "电扇"),
)
FEATURES = (
    ("免打孔", "无需打孔", "不用打孔"),
    ("礼盒装", "礼盒包装", "礼盒"),
    ("ck", "calvin klein", "卡尔文克莱恩"),
    ("coach", "蔻驰"),
    ("burberry", "巴宝莉", "博柏利"),
)
SCENES = (
    ("通勤", "上下班", "上班族", "上班", "下班", "办公室", "职场", "地铁"),
    ("秋冬", "冬季", "冬天", "入冬", "秋季", "冬日"),
    ("保暖", "御寒", "防寒", "抗寒", "暖和", "怕冷", "挡风", "防风", "防冻"),
    ("送礼", "礼物", "送人", "送朋友", "伴手礼"),
    ("宿舍", "寝室", "宿舍党", "学生宿舍", "大学宿舍"),
    ("旅行", "出差", "旅游", "便携", "随身携带"),
    ("骑行", "骑车", "骑电动车"),
    ("穿搭", "搭配", "百搭", "配大衣", "日常搭配"),
    ("速干", "快干", "快速吹干", "快速干发"),
)
# A need can identify a useful product family without its name being in the request.
USES = (
    (r"脖子怕冷|脖子冷|保护脖子|护脖|护颈|暖脖子|脖子保暖", CATEGORIES[0]),
    (r"吹干头发|头发吹干|干发造型|吹头发|吹头", CATEGORIES[1]),
)


def pattern(term):
    # The same literal expression runs in PostgreSQL and in the final evidence check.
    escaped = re.sub(r"([\\.^$*+?{}\[\]|()])", r"\\\1", term.casefold())
    if term.isascii() and re.fullmatch(r"[a-zA-Z0-9 -]+", term):
        return r"(?<![a-z0-9])" + escaped.replace(" ", r"\s*") + r"(?![a-z0-9])"
    escaped = re.sub(r"(?<=[\u3400-\u9fff0-9])(?=[\u3400-\u9fff])", lambda _: r"\s*", escaped)
    if term[:1].isdigit():
        escaped = r"(?<![0-9.])" + escaped
    if term[-1:].isdigit():
        escaped += r"(?![0-9])"
    return escaped


def alternatives(words):
    return "(?:" + "|".join(pattern(word) for word in sorted(words, key=len, reverse=True)) + ")"


def product_name(term):
    # Keep an accessory listing from qualifying as evidence of the main item.
    return pattern(term) + r"(?!\s*(?:专用)?(?:保护套|防尘罩|配件|替换件|维修|贴膜|外壳|收纳包|套(?!装)))"


def scene_words(text):
    return [group[0] for group in SCENES if re.search(alternatives(group), text.casefold())]


def is_scene_term(term):
    core = re.sub(r"^(?:适合|适用于|用于)|(?:使用|用)?的?$", "", term.strip())
    return any(term in group or core in group for group in SCENES)


@dataclass(frozen=True)
class ProductQuery:
    required: tuple[str, ...]
    preferred: tuple[str, ...]
    categories: tuple[str, ...]
    scenes: tuple[str, ...]
    semantic_text: str
    original: str = ""
    aliases: tuple[str, ...] = ()
    learned: tuple[str, ...] = ()
    notice: str = ""
    inferred: bool = False

    def search_info(self):
        return {"categories": self.categories, "scenes": self.scenes, "aliases": self.aliases,
                "learned_aliases": self.learned, "notice": self.notice, "inferred": self.inferred}

    def matched_alias(self, title):
        title = title.casefold()
        if not self.aliases or re.search(self.original, title):
            return None
        return next((name for name in self.aliases if re.search(product_name(name), title)), None)

    def score(self, product):
        if product.get("source_kind") == "synthetic_fixture":
            return None
        fields = [product.get(k) for k in ("title", "description_reference", "brand", "listing_id")]
        fields.extend(product.get("tags", []))
        for key in ("specs", "attributes"):
            fields.extend(product.get(key, {}).values())
        fields.extend(fact.get("value") for fact in product.get("findings", {}).values())
        text = "\n".join(str(v) for v in fields if v).casefold()
        if not all(re.search(expr, text) for expr in self.required):
            return None
        if (self.inferred or self.aliases) and not (
                (not self.inferred and re.search(self.original, text))
                or re.search(self.required[0], product["title"].casefold())):
            return None
        return sum(bool(re.search(expr, text)) for expr in self.preferred)


def product_query(text, *, qualifiers=(), hints=(), category="", aliases=(), learned=(), notice=""):
    """Require product/brand/spec evidence. Scenes are ranking signals within that set."""
    text = " ".join(text.casefold().split())
    hints = [*hints, *(scene for q in qualifiers if is_scene_term(q) for scene in scene_words(q))]
    qualifiers = [q for q in qualifiers if not is_scene_term(q)]
    rest = text
    categories, scenes, required, preferred = [], [], [], []
    original = ""
    if category and re.search(pattern(category), rest):
        # Consume only the actual name, before e.g. a scene word embedded in a product name.
        original = product_name(category)
        categories.append(category)
        required.append("(?:" + "|".join(product_name(n) for n in (category, *aliases)) + ")")
        rest = re.sub(pattern(category), " ", rest, count=1)
    else:
        aliases = learned = ()
    for group in CATEGORIES:
        expr = alternatives(group)
        if re.search(expr, rest):
            categories.append(group[0])
            required.append(expr)
            rest = re.sub(expr, " ", rest)
    for cue, group in USES:
        if re.search(cue, rest):
            if not categories:
                categories.append(group[0])
                required.append(alternatives(group))
            rest = re.sub(cue, " ", rest)
    for group in FEATURES:
        expr = alternatives(group)
        if re.search(expr, rest) or any(q.casefold() in group for q in qualifiers):
            required.append(expr)
            rest = re.sub(expr, " ", rest)
    for q in qualifiers:
        if q and not any(q.casefold() in group for group in FEATURES):
            # A verbatim qualifier remains mandatory even if it is adjacent to another word.
            rest = re.sub(pattern(q), " ", rest)
    for group in SCENES:
        expr = alternatives(group)
        if re.search(expr, rest) or any(h in group for h in hints):
            scenes.append(group[0])
            preferred.append(alternatives((*group, "礼盒")) if group[0] == "送礼" else expr)
            rest = re.sub(expr, " ", rest)
    for hint in hints:
        if hint and not is_scene_term(hint) and hint not in scenes:
            scenes.append(hint)
            preferred.append(pattern(hint))
    if categories or scenes:
        rest = re.sub(r"洗完头后?|洗头后|我想要?|帮我找|适合|用于|给朋友|路上|日常|快速|的时候|可以|推荐|一条|一款|用的|的|用来", " ", rest)
    # Keep unknown words, explicit brands, materials, model numbers and colours mandatory.
    words = [w for w in re.split(r"[\s，。、！,]+", rest) if w]
    words.extend(q for q in qualifiers if not any(q.casefold() in group for group in FEATURES))
    required.extend(pattern(w) for w in words if w.strip())
    if not required and not preferred and text:
        required.append(pattern(text))
    query = " ".join(dict.fromkeys([text, *qualifiers, *categories, *scenes, *hints])).strip()
    return ProductQuery(tuple(dict.fromkeys(required)), tuple(preferred), tuple(categories), tuple(scenes), query,
                        original, tuple(aliases), tuple(learned), notice)
