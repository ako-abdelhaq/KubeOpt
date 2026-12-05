"""
Catalog Orchestrator, Cache Manager & Schema Validator.
Orchestrates discovery, merges hardware specs with AZ offerings and pricing, computes the 4-tier Kubernetes capacity model, 
handles local snapshot caching (is_cached), and validates the final payload against schemas/instance_catalog_v1.json.
"""

import datetime
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
import uuid

import boto3
from botocore.config import Config
import jsonschema

from kubeopt_catalog.capacity_calculator import compute_kubernetes_capacity_tiers
from kubeopt_catalog.ec2_collector import (
    ALLOWED_FAMILIES,
    collect_az_offerings,
    collect_candidate_hardware_specs,
)
from kubeopt_catalog.pricing_collector import collect_regional_on_demand_prices


def validate_catalog_document(catalog_doc: Dict[str, Any], schema_path: Path) -> None:
    """Validates a catalog dictionary against schemas/instance_catalog_v1.json."""
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.validate(instance=catalog_doc, schema=schema)


def load_cached_catalog(
    output_path: Path,
    max_age_seconds: int,
    schema_path: Path,
) -> Optional[Dict[str, Any]]:
    """
    Loads an existing catalog snapshot from disk if within max_age_seconds,
    marks is_cached=True, and validates against schema.
    """
    if not output_path.is_file():
        return None

    try:
        doc = json.loads(output_path.read_text(encoding="utf-8"))
        source_ts_str = doc.get("cache_source_timestamp_utc") or doc.get("generated_at_utc")
        if not source_ts_str:
            return None

        source_dt = datetime.datetime.fromisoformat(source_ts_str)
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        age_seconds = (now_dt - source_dt).total_seconds()

        if age_seconds > max_age_seconds:
            return None

        doc["is_cached"] = True
        doc["generated_at_utc"] = now_dt.isoformat()
        validate_catalog_document(doc, schema_path)
        return doc
    except Exception:
        return None


def build_instance_catalog(
    region: str = "eu-west-1",
    required_azs: Optional[List[str]] = None,
    allowed_families: Optional[List[str]] = None,
    cni_mode: str = "prefix_delegation",
    max_vcpus: Optional[int] = 16,
    ec2_client: Optional[Any] = None,
    pricing_client: Optional[Any] = None,
    pricing_workers: int = 8,
) -> Dict[str, Any]:
    """
    Builds a complete, normalized AWS EC2 Instance Catalog from AWS APIs.
    """
    req_azs = required_azs or [f"{region}a", f"{region}b"]
    families = allowed_families or ALLOWED_FAMILIES

    retry_cfg = Config(retries={"max_attempts": 6, "mode": "adaptive"})
    if ec2_client is None:
        ec2_client = boto3.client("ec2", region_name=region, config=retry_cfg)
    if pricing_client is None:
        # AWS Price List Service API control plane is hosted in us-east-1
        pricing_client = boto3.client("pricing", region_name="us-east-1", config=retry_cfg)

    # 1. Collect hardware specs & AZ offerings
    hw_specs, quarantined, ec2_types_ts = collect_candidate_hardware_specs(
        ec2_client, allowed_families=families, max_vcpus=max_vcpus
    )
    az_map, offerings_ts = collect_az_offerings(ec2_client)

    # 2. Filter by regional AZ availability before querying Pricing API
    az_eligible_types: List[str] = []
    for inst_type in sorted(hw_specs.keys()):
        offered_azs = az_map.get(inst_type, [])
        if not offered_azs:
            quarantined.append({
                "instance_type": inst_type,
                "reason": f"Not offered in any Availability Zone in {region}",
            })
            continue
        if not all(az in offered_azs for az in req_azs):
            quarantined.append({
                "instance_type": inst_type,
                "reason": f"Offered only in {offered_azs}; missing required cluster AZs {req_azs}",
            })
            continue
        az_eligible_types.append(inst_type)

    # 3. Collect normalized On-Demand Linux prices
    prices, price_failures, pricing_ts = collect_regional_on_demand_prices(
        pricing_client,
        region=region,
        instance_types=az_eligible_types,
        max_workers=pricing_workers,
    )

    # 4. Assemble final enriched records with 4-tier EKS capacity math
    instances: List[Dict[str, Any]] = []
    for inst_type in az_eligible_types:
        if inst_type not in prices:
            quarantined.append({
                "instance_type": inst_type,
                "reason": price_failures.get(inst_type, "Missing On-Demand price"),
            })
            continue

        spec = hw_specs[inst_type]
        hw = spec["hardware_capacity"]
        offered_azs = az_map[inst_type]

        k8s_cap = compute_kubernetes_capacity_tiers(
            vcpu_count=hw["vcpu_count"],
            hardware_memory_mib=hw["memory_mib"],
            max_enis=hw["max_enis"],
            ipv4_per_eni=hw["ipv4_per_eni"],
            cni_mode=cni_mode,
        )

        record = {
            **spec,
            "availability": {
                "region": region,
                "available_azs": offered_azs,
                "az_count": len(offered_azs),
                "offered_in_all_required_azs": True,
            },
            "kubernetes_capacity": k8s_cap,
            "pricing": prices[inst_type],
            "provenance": {
                "ec2_describe_types_utc": ec2_types_ts,
                "ec2_offerings_utc": offerings_ts,
                "pricing_api_utc": pricing_ts,
            },
        }
        instances.append(record)

    instances.sort(key=lambda r: (r["pricing"]["on_demand_hourly_usd"], r["instance_type"]))
    quarantined.sort(key=lambda q: q["instance_type"])

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    total_discovered = len(instances) + len(quarantined)

    return {
        "schema_version": "1.0.0",
        "catalog_id": f"cat-{region}-{uuid.uuid4().hex[:10]}",
        "generated_at_utc": now_iso,
        "aws_region": region,
        "is_cached": False,
        "cache_source_timestamp_utc": now_iso,
        "cluster_assumptions": {
            "eks_version": "1.36",
            "ami_family": "AL2023",
            "cni_mode": cni_mode,
            "required_azs": req_azs,
        },
        "candidate_filter_criteria": {
            "allowed_families": families,
            "architecture": "x86_64",
            "operating_system": "Linux",
            "capacity_type": "On-Demand",
            "exclude_burstable": True,
            "exclude_bare_metal": True,
            "max_vcpus": max_vcpus,
        },
        "summary": {
            "total_discovered_in_families": total_discovered,
            "eligible_count": len(instances),
            "quarantined_count": len(quarantined),
        },
        "instances": instances,
        "quarantined_instances": quarantined,
    }