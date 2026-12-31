from decimal import Decimal

from .contracts import Candidate, IntentBrief, Sample, SupplierMatch
from .product_query import product_query


def normalized(text: str) -> str:
    return "".join(text.casefold().split())


def matching_samples(samples: list[Sample], terms: list[str], *, limit: int) -> list[Sample]:
    ranked = []
    for sample in samples:
        text = normalized(" ".join([sample.title, *sample.tags, sample.description_reference]))
        matches = sum(normalized(term) in text for term in terms)
        if matches:
            ranked.append((matches, sample))
    ranked.sort(key=lambda pair: (-pair[0], pair[1].sample_id))
    return [sample for _, sample in ranked[:limit]]


def supplier_match(candidate: Sample, supplier: Sample, intent: IntentBrief) -> SupplierMatch | None:
    left = candidate.comparable_specs
    right = supplier.comparable_specs
    if left is None or right is None or normalized(left.product_type) != normalized(right.product_type):
        return None
    if left.clamp_range_mm and supplier.no_drill is False:
        return None
    gaps = []
    for field, label in (("size_mm", "尺寸"), ("units_per_pack", "包装数量"), ("clamp_range_mm", "夹口范围")):
        a, b = getattr(left, field), getattr(right, field)
        if field == "clamp_range_mm" and a is None and b is None and "夹" not in left.product_type:
            continue
        if a is None or b is None:
            gaps.append(f"{label}待确认")
        elif a != b:
            return None
    match = "needs_verification" if gaps else "same_spec"
    offer = supplier.offer
    if supplier.sample_price_yuan is None:
        gaps.append("货源报价待确认")
    if not offer or offer.min_order_packs is None:
        gaps.append("起批量待确认")
    elif intent.purchase_quantity is None and offer.min_order_packs > 1:
        gaps.append(f"确认采购是否达到 {offer.min_order_packs} 包起批")
    elif intent.purchase_quantity is not None and intent.purchase_quantity < offer.min_order_packs:
        gaps.append(f"计划采购量低于 {offer.min_order_packs} 包起批")
    if not offer or offer.inbound_shipping_per_pack_yuan is None:
        gaps.append("每包采购运费待确认")
    if intent.fulfillment_cost_yuan is None:
        gaps.append("每包销售履约费用待确认")
    cost = None
    margin = None
    if not gaps:
        cost = supplier.sample_price_yuan + offer.inbound_shipping_per_pack_yuan + intent.fulfillment_cost_yuan
        if candidate.sample_price_yuan and candidate.sample_price_yuan > 0:
            margin = ((candidate.sample_price_yuan - cost) / candidate.sample_price_yuan).quantize(Decimal("0.0001"))
        else:
            gaps.append("竞品样本标价待确认")
    return SupplierMatch(sample=supplier, match=match, gaps=gaps, estimated_total_cost_yuan=cost,
                         estimated_gross_margin=margin)


def assess(sample: Sample, intent: IntentBrief, suppliers: tuple[Sample, ...] | list[Sample] = ()) -> Candidate | None:
    if intent.qualifiers and sample.source_kind != "synthetic_fixture":
        constraints = product_query("", qualifiers=intent.qualifiers)
        if constraints.score(sample.model_dump(mode="json")) is None:
            return None
    price = sample.sample_price_yuan
    if price is not None:
        if intent.sale_price_min is not None and price < intent.sale_price_min:
            return None
        if intent.sale_price_max is not None and price > intent.sale_price_max:
            return None
    if intent.requires_no_drill and sample.no_drill is False:
        return None
    gaps = []
    locations = {word + "收纳" for word in ("桌边", "桌面", "床边", "床底", "门后", "衣柜")}
    stated_locations = locations.intersection(sample.tags)
    requested_locations = {f"{location}收纳" for location in intent.required_locations}
    if requested_locations and not stated_locations.intersection(requested_locations):
        if stated_locations or sample.source_kind == "synthetic_fixture":
            return None
        gaps.append("安装位置待确认")
    title_and_tags = normalized(" ".join([sample.title, *sample.tags]))
    excluded_terms = [normalized(term) for term in intent.exclusions]
    if sample.no_drill is True:
        excluded_terms = [term for term in excluded_terms if term != "打孔"]
    if any(term in title_and_tags for term in excluded_terms):
        return None
    if intent.requires_no_drill and sample.no_drill is None:
        gaps.append("安装方式待确认")
    if price is None and (intent.sale_price_min is not None or intent.sale_price_max is not None):
        gaps.append("样本标价待确认")
    matches = [match for supplier in suppliers if (match := supplier_match(sample, supplier, intent)) is not None]
    matches.sort(key=lambda match: (match.match != "same_spec", len(match.gaps), match.sample.sample_id))
    margins = [match.estimated_gross_margin for match in matches if match.estimated_gross_margin is not None]
    if sample.cost_yuan is not None and price:
        margins.append(((price - sample.cost_yuan) / price).quantize(Decimal("0.0001")))
    margin = max(margins, default=None)
    if intent.gross_margin_min is not None:
        if margin is None:
            gaps.append("完整货源及履约成本待确认，无法计算毛利率")
        elif margin < intent.gross_margin_min:
            if not any(match.gaps for match in matches):
                return None
            gaps.append("已可测算的货源低于目标毛利率，其他报价待核验")
    return Candidate(sample=sample, status="needs_verification" if gaps else "matches", gaps=gaps,
                     estimated_gross_margin=margin, supplier_matches=matches[:4])
