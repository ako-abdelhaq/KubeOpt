"""
AWS Price List API Collector & On-Demand SKU Disambiguator.
Queries the AWS Pricing endpoint (us-east-1) with strict term-match filters for target region.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import json
from typing import Any, Dict, List, Optional, Tuple


def parse_on_demand_usd_hourly_price(price_list_items: List[Any]) -> Optional[Tuple[float, str]]:
    """
    Extracts the exact positive USD/Hr On-Demand rate and SKU from AWS Pricing API PriceList JSON strings.
    Rejects $0.00 reservation/placeholder SKUs and non-hourly units.
    """
    candidates: List[Tuple[float, str]] = []

    for item in price_list_items:
        doc = json.loads(item) if isinstance(item, str) else item
        product = doc.get("product", {})
        sku = product.get("sku", "unknown-sku")
        attributes = product.get("attributes", {})

        # Guard against non-base compute SKUs (e.g., CapacityBlock or Host)
        if attributes.get("operatingSystem") != "Linux":
            continue
        if attributes.get("tenancy") != "Shared":
            continue
        if attributes.get("preInstalledSw", "NA") != "NA":
            continue
        if attributes.get("capacitystatus") != "Used":
            continue

        on_demand_terms = doc.get("terms", {}).get("OnDemand", {})
        for term in on_demand_terms.values():
            price_dimensions = term.get("priceDimensions", {})
            for dim in price_dimensions.values():
                unit = dim.get("unit", "")
                price_per_unit = dim.get("pricePerUnit", {})
                usd_str = price_per_unit.get("USD")
                if unit == "Hrs" and usd_str is not None:
                    try:
                        rate = float(usd_str)
                        if rate > 0.0:
                            candidates.append((rate, sku))
                    except ValueError:
                        continue

    if not candidates:
        return None

    # Sort deterministically by rate and SKU
    candidates.sort(key=lambda x: (x[0], x[1]))
    return candidates[0]


def fetch_single_instance_price(
    pricing_client: Any,
    region: str,
    instance_type: str,
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """
    Fetches the public On-Demand Linux Shared hourly price for a single instance_type in region.
    """
    filters = [
        {"Type": "TERM_MATCH", "Field": "ServiceCode", "Value": "AmazonEC2"},
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
        {"Type": "TERM_MATCH", "Field": "instanceType", "Value": instance_type},
        {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
        {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
        {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
        {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
    ]

    try:
        paginator = pricing_client.get_paginator("get_products")
        all_items: List[Any] = []
        for page in paginator.paginate(ServiceCode="AmazonEC2", Filters=filters):
            all_items.extend(page.get("PriceList", []))

        parsed = parse_on_demand_usd_hourly_price(all_items)
        if parsed is None:
            return instance_type, None, f"No valid positive USD/Hrs On-Demand SKU returned for {region}"

        rate, sku = parsed
        return (
            instance_type,
            {
                "on_demand_hourly_usd": round(rate, 5),
                "currency": "USD",
                "unit": "Hrs",
                "tenancy": "Shared",
                "operating_system": "Linux",
                "sku": sku,
                "pricing_source": "aws_price_list_api_public_on_demand",
                "billing_disclaimer": (
                    "Public On-Demand list price only; excludes EDP, Savings Plans, "
                    "Reserved Instances, Free Tier credits, EBS storage, and data transfer."
                ),
            },
            None,
        )
    except Exception as exc:
        return instance_type, None, f"Pricing API error: {exc}"


def collect_regional_on_demand_prices(
    pricing_client: Any,
    region: str,
    instance_types: List[str],
    max_workers: int = 8,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], str]:
    """
    Concurrently fetches normalized On-Demand prices for all candidate instance_types.
    Returns (prices_by_type, failed_reasons_by_type, collection_timestamp_utc).
    """
    collected_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    prices: Dict[str, Dict[str, Any]] = {}
    failures: Dict[str, str] = {}

    if max_workers <= 1 or len(instance_types) <= 1:
        for itype in instance_types:
            inst, price_obj, err = fetch_single_instance_price(pricing_client, region, itype)
            if price_obj:
                prices[inst] = price_obj
            else:
                failures[inst] = err or "Unknown pricing error"
        return prices, failures, collected_ts

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(fetch_single_instance_price, pricing_client, region, itype): itype
            for itype in instance_types
        }
        for future in as_completed(futures):
            inst, price_obj, err = future.result()
            if price_obj:
                prices[inst] = price_obj
            else:
                failures[inst] = err or "Unknown pricing error"

    return prices, failures, collected_ts