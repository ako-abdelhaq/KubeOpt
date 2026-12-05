"""
Offline Unit Tests for Milestone A4 (AWS EC2 Instance Catalog).
Uses botocore.stub.Stubber to test multi-page pagination, filtering, pricing, and capacity math without network calls.
"""

import json
from pathlib import Path
import sys

import boto3
from botocore.stub import Stubber
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from kubeopt_catalog.builder import (  # noqa: E402
    build_instance_catalog,
    load_cached_catalog,
    validate_catalog_document,
)
from kubeopt_catalog.capacity_calculator import (  # noqa: E402
    calculate_kube_reserved_cpu_m,
    calculate_max_pods_prefix_delegation,
    calculate_max_pods_standard_ip,
    compute_kubernetes_capacity_tiers,
)
from kubeopt_catalog.pricing_collector import parse_on_demand_usd_hourly_price  # noqa: E402


SCHEMA_PATH = PROJECT_ROOT / "src" / "schemas" / "instance_catalog_v1.json"


def test_four_tier_capacity_and_prefix_delegation_math():
    # c6i.large: 2 vCPU, 4096 MiB RAM, 3 ENIs, 10 IPs per ENI
    assert calculate_kube_reserved_cpu_m(2) == 70
    assert calculate_kube_reserved_cpu_m(4) == 80
    assert calculate_max_pods_standard_ip(3, 10) == 29
    assert calculate_max_pods_prefix_delegation(3, 10) == 110

    tiers_prefix = compute_kubernetes_capacity_tiers(
        vcpu_count=2,
        hardware_memory_mib=4096,
        max_enis=3,
        ipv4_per_eni=10,
        cni_mode="prefix_delegation",
    )
    assert tiers_prefix["node_capacity"]["cpu_millicores"] == 2000
    assert tiers_prefix["node_allocatable"]["cpu_millicores"] == 1930
    assert tiers_prefix["pod_capacity"]["effective_max_pods"] == 110
    assert tiers_prefix["pod_capacity"]["max_pods_standard_secondary_ip"] == 29

    tiers_std = compute_kubernetes_capacity_tiers(
        vcpu_count=2,
        hardware_memory_mib=4096,
        max_enis=3,
        ipv4_per_eni=10,
        cni_mode="standard_secondary_ip",
    )
    assert tiers_std["pod_capacity"]["effective_max_pods"] == 29


def test_pricing_sku_disambiguation_ignores_zero_and_non_linux():
    sample_price_list = [
        # 1. Invalid $0.00 placeholder SKU
        json.dumps({
            "product": {
                "sku": "SKU_ZERO",
                "attributes": {
                    "operatingSystem": "Linux",
                    "tenancy": "Shared",
                    "preInstalledSw": "NA",
                    "capacitystatus": "Used",
                },
            },
            "terms": {
                "OnDemand": {
                    "T1": {
                        "priceDimensions": {
                            "D1": {"unit": "Hrs", "pricePerUnit": {"USD": "0.0000000000"}}
                        }
                    }
                }
            },
        }),
        # 2. Valid Shared Linux On-Demand SKU ($0.096/hr)
        json.dumps({
            "product": {
                "sku": "SKU_VALID_C6I",
                "attributes": {
                    "operatingSystem": "Linux",
                    "tenancy": "Shared",
                    "preInstalledSw": "NA",
                    "capacitystatus": "Used",
                },
            },
            "terms": {
                "OnDemand": {
                    "T2": {
                        "priceDimensions": {
                            "D2": {"unit": "Hrs", "pricePerUnit": {"USD": "0.0960000000"}}
                        }
                    }
                }
            },
        }),
    ]
    parsed = parse_on_demand_usd_hourly_price(sample_price_list)
    assert parsed is not None
    rate, sku = parsed
    assert rate == pytest.approx(0.096)
    assert sku == "SKU_VALID_C6I"


def test_end_to_end_paginated_catalog_build_and_cache(tmp_path: Path):
    ec2_client = boto3.client("ec2", region_name="eu-west-1")
    pricing_client = boto3.client("pricing", region_name="us-east-1")

    with Stubber(ec2_client) as ec2_stub, Stubber(pricing_client) as price_stub:
        # Page 1 of DescribeInstanceTypes (Valid c6i.large + Excluded burstable t3.large)
        ec2_stub.add_response(
            "describe_instance_types",
            {
                "InstanceTypes": [
                    {
                        "InstanceType": "c6i.large",
                        "CurrentGeneration": True,
                        "BareMetal": False,
                        "BurstablePerformanceSupported": False,
                        "InstanceStorageSupported": False,
                        "ProcessorInfo": {
                            "SupportedArchitectures": ["x86_64"],
                            "Manufacturer": "Intel",
                            "SustainedClockSpeedInGhz": 3.5,
                        },
                        "VCpuInfo": {"DefaultVCpus": 2},
                        "MemoryInfo": {"SizeInMiB": 4096},
                        "NetworkInfo": {
                            "MaximumNetworkInterfaces": 3,
                            "Ipv4AddressesPerInterface": 10,
                            "NetworkPerformance": "Up to 12.5 Gigabit",
                        },
                        "EbsInfo": {
                            "EbsOptimizedSupport": "default",
                            "EbsOptimizedInfo": {"BaselineBandwidthInMbps": 650},
                        },
                    },
                    {
                        "InstanceType": "c6i.metal",
                        "CurrentGeneration": True,
                        "BareMetal": True,
                        "BurstablePerformanceSupported": False,
                        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                        "VCpuInfo": {"DefaultVCpus": 128},
                        "MemoryInfo": {"SizeInMiB": 262144},
                    },
                ],
                "NextToken": "page2-token",
            },
        )
        # Page 2 of DescribeInstanceTypes (Valid m6i.large + Missing-AZ r6i.large)
        ec2_stub.add_response(
            "describe_instance_types",
            {
                "InstanceTypes": [
                    {
                        "InstanceType": "m6i.large",
                        "CurrentGeneration": True,
                        "BareMetal": False,
                        "BurstablePerformanceSupported": False,
                        "InstanceStorageSupported": False,
                        "ProcessorInfo": {
                            "SupportedArchitectures": ["x86_64"],
                            "Manufacturer": "Intel",
                        },
                        "VCpuInfo": {"DefaultVCpus": 2},
                        "MemoryInfo": {"SizeInMiB": 8192},
                        "NetworkInfo": {
                            "MaximumNetworkInterfaces": 3,
                            "Ipv4AddressesPerInterface": 10,
                            "NetworkPerformance": "Up to 12.5 Gigabit",
                        },
                        "EbsInfo": {"EbsOptimizedSupport": "default"},
                    },
                    {
                        "InstanceType": "r6i.large",
                        "CurrentGeneration": True,
                        "BareMetal": False,
                        "BurstablePerformanceSupported": False,
                        "InstanceStorageSupported": False,
                        "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                        "VCpuInfo": {"DefaultVCpus": 2},
                        "MemoryInfo": {"SizeInMiB": 16384},
                        "NetworkInfo": {
                            "MaximumNetworkInterfaces": 3,
                            "Ipv4AddressesPerInterface": 10,
                            "NetworkPerformance": "Up to 12.5 Gigabit",
                        },
                    },
                ]
            },
        )

        # DescribeInstanceTypeOfferings (r6i.large only in eu-west-1a, missing eu-west-1b)
        ec2_stub.add_response(
            "describe_instance_type_offerings",
            {
                "InstanceTypeOfferings": [
                    {"InstanceType": "c6i.large", "Location": "eu-west-1a", "LocationType": "availability-zone"},
                    {"InstanceType": "c6i.large", "Location": "eu-west-1b", "LocationType": "availability-zone"},
                    {"InstanceType": "m6i.large", "Location": "eu-west-1a", "Location": "eu-west-1a"},
                    {"InstanceType": "m6i.large", "Location": "eu-west-1b", "LocationType": "availability-zone"},
                    {"InstanceType": "r6i.large", "Location": "eu-west-1a", "LocationType": "availability-zone"},
                ]
            },
        )

        # Pricing for c6i.large ($0.096) and m6i.large ($0.107)
        for itype, rate in [("c6i.large", "0.0960"), ("m6i.large", "0.1070")]:
            price_stub.add_response(
                "get_products",
                {
                    "PriceList": [
                        json.dumps({
                            "product": {
                                "sku": f"SKU_{itype}",
                                "attributes": {
                                    "operatingSystem": "Linux",
                                    "tenancy": "Shared",
                                    "preInstalledSw": "NA",
                                    "capacitystatus": "Used",
                                },
                            },
                            "terms": {
                                "OnDemand": {
                                    "TERM1": {
                                        "priceDimensions": {
                                            "DIM1": {"unit": "Hrs", "pricePerUnit": {"USD": rate}}
                                        }
                                    }
                                }
                            },
                        })
                    ]
                },
            )

        catalog = build_instance_catalog(
            region="eu-west-1",
            required_azs=["eu-west-1a", "eu-west-1b"],
            ec2_client=ec2_client,
            pricing_client=pricing_client,
            pricing_workers=1,
        )

    validate_catalog_document(catalog, SCHEMA_PATH)
    assert catalog["is_cached"] is False
    assert catalog["summary"]["eligible_count"] == 2
    assert catalog["summary"]["quarantined_count"] == 2
    assert [i["instance_type"] for i in catalog["instances"]] == ["c6i.large", "m6i.large"]

    # Test cache save & reload
    out_file = tmp_path / "catalog.json"
    out_file.write_text(json.dumps(catalog), encoding="utf-8")

    cached_doc = load_cached_catalog(out_file, max_age_seconds=3600, schema_path=SCHEMA_PATH)
    assert cached_doc is not None
    assert cached_doc["is_cached"] is True