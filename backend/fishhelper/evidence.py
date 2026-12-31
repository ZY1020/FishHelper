from .sourcing import normalized


def sample_evidence(sample, keywords):
    specs = sample.get("specs", {})
    index_text = normalized(" ".join([sample["title"], sample["description_reference"],
                                      *sample.get("tags", []), *specs.keys(), *specs.values()]))
    platform = sample.get("platform", "xianyu")
    terms = keywords.get(platform, [])
    return {
        "snapshot_id": sample["sample_id"],
        "platform": platform,
        "source_ref": sample["source_ref"],
        "source_kind": sample["source_kind"],
        "observed_at": sample["observed_at"],
        "title": sample["title"],
        "brand": sample.get("brand"),
        "sales": sample.get("sales"),
        "description_reference": sample["description_reference"],
        "tags": sample.get("tags", []),
        "search_terms": terms,
        "matched_terms": [term for term in terms if normalized(term) in index_text],
        "specs": specs,
        "attributes": sample.get("attributes", {}),
        "findings": sample.get("findings", {}),
        "comparable_specs": sample.get("comparable_specs"),
        "sample_price_yuan": sample.get("sample_price_yuan"),
        "offer": sample.get("offer"),
        "no_drill": sample.get("no_drill"),
        "image_origin": sample.get("image_origin"),
        "image_references": [{"url": url, "usage": "reference"} for url in sample.get("image_reference_urls", [])],
        "image_reference_notes": sample.get("image_reference_notes", []),
    }


def evidence_packages(report):
    keywords = report.get("search_keywords", {})
    return {
        "task_id": report["task_id"], "source_mode": report.get("source_mode", "demo"),
        "source_scope": report["source_scope"], "search_keywords": keywords,
        "research_window": report.get("research_window"),
        "brand_sample_counts": report.get("brand_sample_counts", {}),
        "field_coverage": report.get("field_coverage", {}),
        "samples_with_period_sales": report.get("samples_with_period_sales", 0),
        "products": [
            {
                "candidate_id": candidate["sample"]["sample_id"],
                "status": candidate["status"], "gaps": candidate["gaps"],
                "competitor": sample_evidence(candidate["sample"], keywords),
                "suppliers": [{
                    "listing": sample_evidence(match["sample"], keywords), "match": match["match"],
                    "gaps": match["gaps"], "estimated_total_cost_yuan": match["estimated_total_cost_yuan"],
                    "estimated_gross_margin": match["estimated_gross_margin"],
                } for match in candidate.get("supplier_matches", [])],
            } for candidate in report["candidates"]
        ],
    }
