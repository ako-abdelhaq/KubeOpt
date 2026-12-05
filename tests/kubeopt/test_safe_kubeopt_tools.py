from __future__ import annotations

import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "tools"))

import kubeopt_safe_aws
import kubeopt_safe_kwok
import safe_kubeopt_core as core
from scheduler_sim import derive_resource_class_preferences


def _synthetic_catalog() -> dict:
    """Cloud-agnostic synthetic catalog covering 1-vCPU, compute, balanced, memory, and arm64 nodes."""
    def _entry(name, fam, arch, vcpu, mem_mib, alloc_c, alloc_m, pods_pd, pods_std, price):
        return {
            "instance_type": name,
            "instance_family": fam,
            "category": "synthetic",
            "architecture": arch,
            "hardware_capacity": {"vcpu_count": vcpu, "cpu_millicores": vcpu * 1000, "memory_mib": mem_mib},
            "kubernetes_capacity": {
                "node_allocatable": {"cpu_millicores": alloc_c + 150, "memory_mib": alloc_m + 250},
                "daemonset_overhead": {"cpu_millicores": 150, "memory_mib": 250},
                "effective_workload_allocatable": {"cpu_millicores": alloc_c, "memory_mib": alloc_m},
                "pod_capacity": {
                    "effective_max_pods": pods_pd,
                    "max_pods_prefix_delegation": pods_pd,
                    "max_pods_standard_secondary_ip": pods_std,
                },
            },
            "pricing": {"on_demand_hourly_usd": price},
            "availability": {"available_azs": ["zone-a", "zone-b"]},
        }

    return {
        "aws_region": "region-1",
        "cluster_assumptions": {"required_azs": ["zone-a", "zone-b"]},
        "instances": [
            _entry("micro-c",    "fam-c1", "x86_64", 1,  2048,   815,   910, 110, 17, 0.055),
            _entry("small-c-a",  "fam-ca", "x86_64", 2,  4096,  1805,  3050, 110, 29, 0.082),
            _entry("small-c-b",  "fam-cb", "x86_64", 2,  4096,  1805,  2950, 110, 29, 0.091),
            _entry("med-c",      "fam-ca", "x86_64", 4,  8192,  3795,  6676, 110, 58, 0.164),
            _entry("large-c",    "fam-ca", "x86_64", 8, 16384,  7785, 14560, 110, 58, 0.328),
            _entry("large-b",    "fam-b",  "x86_64", 8, 32768,  7785, 30340, 110, 58, 0.385),
            _entry("large-m",    "fam-m",  "x86_64", 8, 65536,  7785, 61900, 110, 58, 0.508),
            _entry("large-m-ar", "fam-ma", "arm64",  8, 65536,  7785, 61900, 110, 58, 0.430),
        ],
    }


def _write_yaml(path: Path, docs: list[dict]) -> Path:
    path.write_text(yaml.safe_dump_all(docs, sort_keys=False), encoding="utf-8")
    return path


def test_arch_eligibility_and_resource_class_affinity_gate(tmp_path: Path):
    cat = _synthetic_catalog()
    mf = _write_yaml(
        tmp_path / "app.yaml",
        [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "web-x86"},
                "spec": {
                    "replicas": 6,
                    "template": {
                        "spec": {
                            "nodeSelector": {"kubernetes.io/arch": "amd64"},
                            "containers": [{"name": "c", "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}}}],
                        }
                    },
                },
            }
        ],
    )
    bundle = core.parse_manifests(mf)
    assert bundle.workloads[0].arch == "x86_64"
    assert bundle.workloads[0].key == "default/Deployment/web-x86"

    inst, svcs, _ = core.build_instance_from_bundle(bundle, cat, min_node_vcpus=core.MIN_VCPUS)
    assert all(t.vcpu >= core.MIN_VCPUS for t in inst.types)
    idx = {t.name: i for i, t in enumerate(inst.types)}
    assert ("micro-c" in idx) == (core.MIN_VCPUS <= 1)

    # Two same-class x86 compute nodes + an ineligible arm64 memory node -> MUST emit {}
    assert derive_resource_class_preferences(
        inst, (idx["small-c-a"], idx["small-c-b"], idx["large-m-ar"]), svcs
    ) == {}

    # Eligible x86 compute + x86 memory (>1.4x spread) -> emits "compute" without touching nodeSelector
    prefs = derive_resource_class_preferences(inst, (idx["large-c"], idx["large-m"]), svcs)
    assert prefs == {"default/Deployment/web-x86": "compute"}

    patched = core._render_patched_workloads(bundle.raw_docs, prefs)
    assert patched is not None
    ps = patched[0]["spec"]["template"]["spec"]
    assert ps["nodeSelector"] == {"kubernetes.io/arch": "amd64"}
    terms = ps["affinity"]["nodeAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"]
    assert terms[0]["preference"]["matchExpressions"][0]["values"] == ["compute"]


def test_surge_fallback_uncapped_and_static_maxsurge_pod_slots(tmp_path: Path):
    cat = _synthetic_catalog()
    cat_path = tmp_path / "cat.json"
    cat_path.write_text(json.dumps(cat), encoding="utf-8")

    # 28 lightweight pods in standard_secondary_ip (small-c-a caps at 29 pods; 25% maxSurge adds 7 -> >=35 slots)
    mf = _write_yaml(
        tmp_path / "dense.yaml",
        [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "tiny-edge"},
                "spec": {
                    "replicas": 28,
                    "template": {
                        "spec": {
                            "nodeSelector": {"kubernetes.io/arch": "amd64"},
                            "containers": [{"name": "c", "resources": {"requests": {"cpu": "40m", "memory": "64Mi"}}}],
                        }
                    },
                },
            }
        ],
    )

    with patch.object(core, "validate_catalog_document"):
        plan_fb = core.run_safe_kubeopt_plan(
            manifests_path=mf, region="region-1", cni_mode="standard_secondary_ip",
            surge_mode="karpenter-fallback", provider="kwok", node_class="default",
            catalog_path=cat_path, iterations=800, sim_trials=30,
        )
        surge_nps = [n for n in plan_fb.nodepools if n["metadata"]["name"] == "kubeopt-surge-fallback"]
        assert len(surge_nps) == 1
        assert "limits" not in surge_nps[0]["spec"]
        assert any(t["effect"] == "PreferNoSchedule" for t in surge_nps[0]["spec"]["template"]["spec"]["taints"])

        plan_st = core.run_safe_kubeopt_plan(
            manifests_path=mf, region="region-1", cni_mode="standard_secondary_ip",
            surge_mode="static", provider="eks", node_class="prod-nc",
            catalog_path=cat_path, iterations=800, sim_trials=30,
        )
        total_slots = sum(
            next(i["kubernetes_capacity"]["pod_capacity"]["max_pods_standard_secondary_ip"]
                 for i in cat["instances"] if i["instance_type"] == p["instance_type"]) * p["replicas"]
            for p in plan_st.fleet_intent["static_pools"]
        )
        assert total_slots >= 35
        assert plan_st.fleet_intent["scheduler_verification"]["surge_pending"] == 0
        assert plan_st.fleet_intent["overflow_pool"] is None


def test_manifest_parsing_besteffort_hpa_namespaces_daemonsets_and_selectors(tmp_path: Path):
    # 1. BestEffort container -> honest 0m/0Mi + warning, rejected under --strict-requests
    be_mf = _write_yaml(
        tmp_path / "be.yaml",
        [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "no-req"},
                "spec": {"replicas": 2, "template": {"spec": {"containers": [{"name": "app"}]}}},
            }
        ],
    )
    b_be = core.parse_manifests(be_mf)
    assert b_be.workloads[0].cpu_m == 0 and b_be.workloads[0].mem_mib == 0
    assert any("BestEffort" in w for w in b_be.warnings)
    with pytest.raises(ValueError, match="strict-requests"):
        core.parse_manifests(be_mf, strict_requests=True)

    # 2. Multi-namespace same-name Deployments + HPA + kube-system vs user DaemonSet handling
    multi_mf = _write_yaml(
        tmp_path / "multi.yaml",
        [
            {
                "apiVersion": "apps/v1",
                "kind": "DaemonSet",
                "metadata": {"name": "sys-agent", "namespace": "kube-system"},
                "spec": {"template": {"spec": {"containers": [{"name": "a", "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}}}]}}},
            },
            {
                "apiVersion": "apps/v1",
                "kind": "DaemonSet",
                "metadata": {"name": "user-agent", "namespace": "observability"},
                "spec": {"template": {"spec": {"containers": [{"name": "u", "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}}}]}}},
            },
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "api", "namespace": "ns-a"},
                "spec": {"template": {"spec": {"containers": [{"name": "c", "resources": {"requests": {"cpu": "500m", "memory": "256Mi"}}}]}}},
            },
            {
                "apiVersion": "autoscaling/v2",
                "kind": "HorizontalPodAutoscaler",
                "metadata": {"name": "api-hpa", "namespace": "ns-a"},
                "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "api"}, "minReplicas": 4, "maxReplicas": 10},
            },
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "api", "namespace": "ns-b"},
                "spec": {"replicas": 2, "template": {"spec": {"containers": [{"name": "c", "resources": {"requests": {"cpu": "500m", "memory": "4Gi"}}}]}}},
            },
        ],
    )
    b_min = core.parse_manifests(multi_mf, hpa_mode="min")
    assert b_min.extra_daemonset_cpu_m == 50  # kube-system skipped, user-namespace counted
    assert b_min.extra_daemonset_mem_mib == 64
    by_key = {w.key: w for w in b_min.workloads}
    assert by_key["ns-a/Deployment/api"].replicas == 4
    assert by_key["ns-b/Deployment/api"].replicas == 2

    b_max = core.parse_manifests(multi_mf, hpa_mode="max")
    assert {w.key: w.replicas for w in b_max.workloads}["ns-a/Deployment/api"] == 10

    patched = core._render_patched_workloads(
        b_min.raw_docs,
        {"ns-a/Deployment/api": "compute", "ns-b/Deployment/api": "memory"},
    )
    assert patched is not None
    deps = {d["metadata"]["namespace"]: d for d in patched if d["kind"] == "Deployment"}
    assert deps["ns-a"]["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"][0]["preference"]["matchExpressions"][0]["values"] == ["compute"]
    assert deps["ns-b"]["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"][0]["preference"]["matchExpressions"][0]["values"] == ["memory"]

    # 3. Inconsistent workload-tier taint fails fast
    bad_tier_mf = _write_yaml(
        tmp_path / "bad_tier.yaml",
        [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "a"},
                "spec": {"replicas": 1, "template": {"spec": {"nodeSelector": {"kubeopt.io/workload-tier": "application"}, "containers": [{"name": "c", "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}}}]}}},
            },
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "b"},
                "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "c", "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}}}]}}},
            },
        ],
    )
    with pytest.raises(ValueError, match="Inconsistent"):
        core.parse_manifests(bad_tier_mf)

    # 4. Unknown custom nodeSelector fails fast unless --ignore-custom-selectors
    custom_ns_mf = _write_yaml(
        tmp_path / "custom.yaml",
        [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "nvme-job"},
                "spec": {"replicas": 1, "template": {"spec": {"nodeSelector": {"disktype": "nvme"}, "containers": [{"name": "c", "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}}}]}}},
            }
        ],
    )
    with pytest.raises(ValueError, match="custom nodeSelector"):
        core.parse_manifests(custom_ns_mf)
    assert core.parse_manifests(custom_ns_mf, ignore_custom_selectors=True).warnings


def test_kwok_apply_and_verify_detects_surge_spill(tmp_path: Path):
    np_file = tmp_path / "nodepools.yaml"
    wk_file = tmp_path / "workloads.yaml"
    np_file.write_text("kind: NodePool\n", encoding="utf-8")
    wk_file.write_text("kind: Deployment\n", encoding="utf-8")

    def _fake_kubectl_json(args):
        if args[:2] == ["get", "nodes"] and "kubeopt.io/pool=static" in args[-1]:
            return {"items": [{"metadata": {"name": "static-0"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]}
        if args[:2] == ["get", "nodes"] and "kubeopt.io/pool=surge" in args[-1]:
            return {"items": [{"metadata": {"name": "surge-0"}}]}
        if args[:2] == ["get", "pods"]:
            return {
                "items": [
                    {"status": {"phase": "Running"}, "spec": {"nodeName": "static-0"}},
                    {"status": {"phase": "Running"}, "spec": {"nodeName": "surge-0"}},
                ]
            }
        return {"items": []}

    with patch.object(kubeopt_safe_kwok.subprocess, "run"), \
         patch.object(kubeopt_safe_kwok, "_kubectl_json", side_effect=_fake_kubectl_json):
        with pytest.raises(RuntimeError, match="STATIC PACKING FAILURE"):
            kubeopt_safe_kwok.apply_and_verify_live(
                nodepools_path=np_file,
                workloads_path=wk_file,
                intent_id="test-intent",
                expected_static_nodes=1,
                expected_pods_by_ns={"default": 2},
                timeout_s=10,
            )


def test_credential_policy_kwok_offline_vs_aws_mandatory(tmp_path: Path):
    cat_path = tmp_path / "cat.json"
    cat_path.write_text(json.dumps(_synthetic_catalog()), encoding="utf-8")
    mf = _write_yaml(
        tmp_path / "app.yaml",
        [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "api"},
                "spec": {
                    "replicas": 4,
                    "template": {
                        "spec": {
                            "containers": [{"name": "c", "resources": {"requests": {"cpu": "250m", "memory": "256Mi"}}}]
                        }
                    },
                },
            }
        ],
    )

    with patch.object(core, "verify_aws_credentials", side_effect=AssertionError("AWS creds should NOT be called!")), \
         patch.object(core, "validate_catalog_document"):
        plan = core.run_safe_kubeopt_plan(
            manifests_path=mf, region="region-1", cni_mode="prefix_delegation",
            surge_mode="karpenter-fallback", provider="kwok", node_class="default",
            catalog_path=cat_path, iterations=500, sim_trials=20, require_aws_creds=False,
        )
        paths = core.write_plan_artifacts(plan, tmp_path / "out_kwok")
        assert paths["catalog"].is_file()
        assert paths["fleet_intent"].is_file()
        assert paths["nodepools"].is_file()
        assert paths["workloads_ready"] is None

    with patch.object(core, "verify_aws_credentials", side_effect=RuntimeError("no creds")):
        with pytest.raises(RuntimeError, match="no creds"):
            core.run_safe_kubeopt_plan(
                manifests_path=mf, region="region-1", cni_mode="prefix_delegation",
                surge_mode="karpenter-fallback", provider="kwok", node_class="default",
                catalog_path=None, require_aws_creds=True,
            )

    with patch.object(kubeopt_safe_aws, "verify_aws_credentials", side_effect=RuntimeError("no aws creds")):
        with pytest.raises(RuntimeError, match="no aws creds"):
            sys.argv = ["kubeopt_safe_aws.py", "--manifests", str(mf), "--catalog", str(cat_path), "--region", "region-1"]
            kubeopt_safe_aws.main()