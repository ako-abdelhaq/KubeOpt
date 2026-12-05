"""Shared engine for Safe KubeOpt (used by both kubeopt_safe_kwok.py and kubeopt_safe_aws.py).

Pipeline:
  1. Parse user Kubernetes manifests (Deployments, StatefulSets, DaemonSets, Pods, HPAs)
     keyed by `namespace/kind/name`, extracting honest CPU/RAM requests (no fabricated
     100m/128Mi defaults), HPA replica bounds, architecture (amd64/arm64/any), and maxSurge.
  2. Resolve EC2 catalog (load validated --catalog or fetch via build_instance_catalog).
  3. Build multi-scenario Instance (steady + optional worst-case static surge scenarios).
  4. Solve via frozen core `kubeopt.two_phase_annealing` + `find_scheduler_safe_fleet`
     (100% KubeOpt-core optimization, zero hardcoded families, arch-aware 3-class affinity).
  5. Render `catalog_<region>.json`, `fleet_intent.yaml`, Karpenter v1 `nodepools.yaml`
     (Static NodePools + uncapped PreferNoSchedule surge fallback), and non-invasive
     `workloads_ready.yaml` (emitted ONLY when multi-class affinity is required).
"""
from __future__ import annotations

from collections import Counter
import copy
from dataclasses import dataclass
import datetime
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import yaml

import kubeopt
from kubeopt.models import Instance, InstanceType, Reservation, Scenario, Workload
from kubeopt_catalog.builder import build_instance_catalog, validate_catalog_document
from scheduler_sim import (
    SafeFleetResult,
    find_scheduler_safe_fleet,
    resource_class_of_type,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_SCHEMA_PATH = PROJECT_ROOT / "schemas" / "instance_catalog_v1.json"
MIN_VCPUS = 1 # The minimum number of vCPU allowed for the nodes.

# Host/CNI DaemonSets already accounted for in catalog `daemonset_overhead`
"""
_CATALOG_HOST_DAEMONSETS = frozenset(
    {
        "kube-proxy",
        "aws-node",
        "vpc-cni",
        "eks-pod-identity-agent",
        "kindnet",
        "coredns",
    }
)
"""

_KNOWN_NODE_SELECTOR_KEYS = frozenset(
    {
        "kubernetes.io/arch",
        "beta.kubernetes.io/arch",
        "kubernetes.io/os",
        "beta.kubernetes.io/os",
        "kubeopt.io/workload-tier",
        "kubeopt.io/pool",
        "kubeopt.io/resource-class",
    }
)


@dataclass(frozen=True)
class ParsedWorkloadSpec:
    key: str                     # "{namespace}/{kind}/{name}"
    name: str
    kind: str
    namespace: str
    replicas: int
    cpu_m: int
    mem_mib: int
    arch: Optional[str]          # "x86_64", "arm64", or None (any)
    max_surge: int               # exact Kubernetes RollingUpdate maxSurge pod count
    uses_app_tier_taint: bool    # True if manifest selects/tolerates kubeopt.io/workload-tier=application


@dataclass(frozen=True)
class ParsedManifestBundle:
    workloads: Tuple[ParsedWorkloadSpec, ...]
    extra_daemonset_cpu_m: int
    extra_daemonset_mem_mib: int
    raw_docs: Tuple[Dict[str, Any], ...]
    uses_app_tier_taint: bool
    warnings: Tuple[str, ...] = ()


@dataclass(frozen=True)
class SafeKubeOptPlan:
    region: str
    cni_mode: str
    surge_mode: str
    provider: str
    catalog_doc: Dict[str, Any]
    bundle: ParsedManifestBundle
    instance: Instance
    safe_result: SafeFleetResult
    raw_cost_usd_hr: float
    fleet_intent: Dict[str, Any]
    nodepools: List[Dict[str, Any]]
    patched_docs: Optional[List[Dict[str, Any]]]
    warnings: Tuple[str, ...] = ()


def verify_aws_credentials() -> Dict[str, Any]:
    """Fail-fast check that valid AWS credentials are configured (sts:GetCallerIdentity)."""
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeError("boto3 is required for AWS operations. Install boto3 and retry.") from exc
    try:
        sts = boto3.client("sts")
        return dict(sts.get_caller_identity())
    except Exception as exc:
        raise RuntimeError(
            "Valid AWS credentials are required (sts:GetCallerIdentity failed). "
            "Configure AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_PROFILE or run `aws sso login`."
        ) from exc


def parse_k8s_cpu_m(raw: Any) -> int:
    if raw is None:
        return 0
    s = str(raw).strip()
    if not s:
        return 0
    if s.endswith("n"):
        return int(round(float(s[:-1]) / 1_000_000.0))
    if s.endswith("u"):
        return int(round(float(s[:-1]) / 1_000.0))
    if s.endswith("m"):
        return int(round(float(s[:-1])))
    return int(round(float(s) * 1000.0))


def parse_k8s_mem_mib(raw: Any) -> int:
    if raw is None:
        return 0
    s = str(raw).strip()
    if not s:
        return 0
    multipliers = {
        "Ki": 1.0 / 1024.0,
        "Mi": 1.0,
        "Gi": 1024.0,
        "Ti": 1024.0 * 1024.0,
        "K": 1000.0 / (1024.0 * 1024.0),
        "M": 1_000_000.0 / (1024.0 * 1024.0),
        "G": 1_000_000_000.0 / (1024.0 * 1024.0),
    }
    for suffix, mult in multipliers.items():
        if s.endswith(suffix):
            val = float(s[: -len(suffix)]) * mult
            return 0 if val <= 0 else max(1, int(round(val)))
    val = float(s) / (1024.0 * 1024.0)
    return 0 if val <= 0 else max(1, int(round(val)))


def _pod_requests_m_mib(
    pod_spec: Dict[str, Any],
    workload_key: str,
    strict_requests: bool,
    warnings: List[str],
) -> Tuple[int, int]:
    """Exact Kubernetes scheduling request math without fabricating fake defaults.

    If a container omits both `requests` and `limits`, Kubernetes schedules it as BestEffort
    (0m CPU / 0Mi RAM). In strict mode, raises ValueError; otherwise uses honest 0 and warns.
    """
    reg_cpu = 0
    reg_mem = 0
    missing_containers: List[str] = []

    for idx, c in enumerate(pod_spec.get("containers", []) or []):
        cname = str(c.get("name") or f"container-{idx}")
        res = c.get("resources") or {}
        req = res.get("requests") or {}
        lim = res.get("limits") or {}
        raw_cpu = req.get("cpu") if req.get("cpu") is not None else lim.get("cpu")
        raw_mem = req.get("memory") if req.get("memory") is not None else lim.get("memory")
        if raw_cpu is None or raw_mem is None:
            missing_containers.append(cname)
        reg_cpu += parse_k8s_cpu_m(raw_cpu) if raw_cpu is not None else 0
        reg_mem += parse_k8s_mem_mib(raw_mem) if raw_mem is not None else 0

    if missing_containers:
        msg = (
            f"BestEffort/partial requests on '{workload_key}' (containers={missing_containers}): "
            "using honest 0m/0Mi for omitted fields."
        )
        if strict_requests:
            raise ValueError(f"--strict-requests rejected manifest: {msg}")
        warnings.append(msg)

    max_init_cpu = 0
    max_init_mem = 0
    for ic in pod_spec.get("initContainers", []) or []:
        res = ic.get("resources") or {}
        req = res.get("requests") or {}
        lim = res.get("limits") or {}
        raw_cpu = req.get("cpu") if req.get("cpu") is not None else lim.get("cpu")
        raw_mem = req.get("memory") if req.get("memory") is not None else lim.get("memory")
        ic_cpu = parse_k8s_cpu_m(raw_cpu) if raw_cpu is not None else 0
        ic_mem = parse_k8s_mem_mib(raw_mem) if raw_mem is not None else 0
        if ic.get("restartPolicy") == "Always":
            reg_cpu += ic_cpu
            reg_mem += ic_mem
        else:
            max_init_cpu = max(max_init_cpu, ic_cpu)
            max_init_mem = max(max_init_mem, ic_mem)

    return max(reg_cpu, max_init_cpu), max(reg_mem, max_init_mem)


def _norm_arch(val: str) -> Optional[str]:
    v = val.strip().lower()
    if v in ("amd64", "x86_64", "x86"):
        return "x86_64"
    if v in ("arm64", "aarch64"):
        return "arm64"
    return None


def _karpenter_arch(catalog_arch: str) -> str:
    return "arm64" if str(catalog_arch).strip().lower() in ("arm64", "aarch64") else "amd64"


def _parse_pod_arch(pod_spec: Dict[str, Any]) -> Optional[str]:
    """Extract hard architecture constraint from nodeSelector or required nodeAffinity."""
    arch_keys = ("kubernetes.io/arch", "beta.kubernetes.io/arch")
    ns = pod_spec.get("nodeSelector") or {}
    for k in arch_keys:
        if k in ns and ns[k]:
            return _norm_arch(str(ns[k]))

    req = ((pod_spec.get("affinity") or {}).get("nodeAffinity") or {}).get(
        "requiredDuringSchedulingIgnoredDuringExecution"
    ) or {}
    terms = req.get("nodeSelectorTerms") or []
    found_arches = set()
    for term in terms:
        for expr in term.get("matchExpressions") or []:
            if expr.get("key") in arch_keys and expr.get("operator") == "In":
                for val in expr.get("values") or []:
                    na = _norm_arch(str(val))
                    if na:
                        found_arches.add(na)
    if len(found_arches) == 1:
        return next(iter(found_arches))
    return None


def _has_app_tier_toleration(pod_spec: Dict[str, Any]) -> bool:
    for t in pod_spec.get("tolerations") or []:
        if t.get("key") == "kubeopt.io/workload-tier" and t.get("value") == "application":
            return True
    ns = pod_spec.get("nodeSelector") or {}
    return ns.get("kubeopt.io/workload-tier") == "application"


def _check_pod_constraints(
    pod_spec: Dict[str, Any],
    workload_key: str,
    ignore_custom_selectors: bool,
    warnings: List[str],
) -> None:
    ns = pod_spec.get("nodeSelector") or {}
    unknown_keys = sorted(k for k in ns.keys() if k not in _KNOWN_NODE_SELECTOR_KEYS)
    if unknown_keys:
        msg = (
            f"Workload '{workload_key}' declares custom nodeSelector keys {unknown_keys} "
            "which Safe KubeOpt NodePools do not automatically label."
        )
        if not ignore_custom_selectors:
            raise ValueError(f"{msg} Pass --ignore-custom-selectors to override.")
        warnings.append(msg)

    aff = pod_spec.get("affinity") or {}
    if aff.get("podAntiAffinity"):
        warnings.append(
            f"Workload '{workload_key}' uses podAntiAffinity (not modeled by v1 single-AZ solver; verify via KWOK)."
        )
    if pod_spec.get("topologySpreadConstraints"):
        warnings.append(
            f"Workload '{workload_key}' uses topologySpreadConstraints (not modeled by v1 single-AZ solver; verify via KWOK)."
        )


def _parse_deployment_max_surge(spec: Dict[str, Any], replicas: int) -> int:
    strategy = spec.get("strategy") or {}
    if strategy.get("type") == "Recreate":
        return 0
    ru = strategy.get("rollingUpdate") or {}
    raw = ru.get("maxSurge", "25%")
    if isinstance(raw, int):
        return max(0, raw)
    s = str(raw).strip()
    if s.endswith("%"):
        pct = float(s[:-1])
        return max(0, int(math.ceil(replicas * pct / 100.0)))
    return max(0, int(s))


def parse_manifests(
    manifests_path: Path,
    hpa_mode: str = "min",
    strict_requests: bool = False,
    ignore_custom_selectors: bool = False,
) -> ParsedManifestBundle:
    """Parse a Kubernetes YAML file or directory of YAML files with full HPA & constraint checks."""
    if hpa_mode not in ("min", "max", "ignore"):
        raise ValueError(f"Unsupported hpa_mode: {hpa_mode}")
    if not manifests_path.exists():
        raise FileNotFoundError(f"Manifests path not found: {manifests_path}")

    files = (
        [manifests_path]
        if manifests_path.is_file()
        else sorted(p for p in manifests_path.rglob("*") if p.is_file() and p.suffix.lower() in (".yaml", ".yml"))
    )
    if not files:
        raise ValueError(f"No .yaml/.yml files found under {manifests_path}")

    raw_docs: List[Dict[str, Any]] = []
    for fpath in files:
        for doc in yaml.safe_load_all(fpath.read_text(encoding="utf-8")):
            if isinstance(doc, dict) and doc.get("kind"):
                raw_docs.append(doc)

    # First pass: index HorizontalPodAutoscalers by (namespace, target_kind, target_name)
    hpa_map: Dict[Tuple[str, str, str], Tuple[int, int]] = {}
    for doc in raw_docs:
        if doc.get("kind") != "HorizontalPodAutoscaler":
            continue
        meta = doc.get("metadata") or {}
        ns = str(meta.get("namespace") or "default")
        spec = doc.get("spec") or {}
        ref = spec.get("scaleTargetRef") or {}
        t_kind = str(ref.get("kind") or "")
        t_name = str(ref.get("name") or "")
        if t_kind and t_name:
            min_r = int(spec.get("minReplicas", 1))
            max_r = max(min_r, int(spec.get("maxReplicas", min_r)))
            hpa_map[(ns, t_kind, t_name)] = (min_r, max_r)

    workloads: List[ParsedWorkloadSpec] = []
    seen_keys: set[str] = set()
    warnings: List[str] = []
    extra_ds_cpu = 0
    extra_ds_mem = 0

    for doc in raw_docs:
        kind = str(doc["kind"])
        meta = doc.get("metadata") or {}
        name = str(meta.get("name") or "")
        ns = str(meta.get("namespace") or "default")
        spec = doc.get("spec") or {}
        wkey = f"{ns}/{kind}/{name}"

        if kind == "DaemonSet":
            if ns == "kube-system":
                warnings.append(
                    f"Skipping kube-system DaemonSet '{wkey}' (covered by catalog daemonset_overhead)."
                )
                continue
            pod_spec = (spec.get("template") or {}).get("spec") or {}
            c_m, m_mib = _pod_requests_m_mib(pod_spec, wkey, strict_requests, warnings)
            extra_ds_cpu += c_m
            extra_ds_mem += m_mib
            continue

        if kind in ("Deployment", "StatefulSet"):
            raw_rep = spec.get("replicas")
            replicas = int(raw_rep) if raw_rep is not None else 1
            hpa = hpa_map.get((ns, kind, name))
            if hpa is not None:
                hpa_min, hpa_max = hpa
                if hpa_mode == "min":
                    replicas = hpa_min if raw_rep is None else max(replicas, hpa_min)
                    if hpa_max > replicas:
                        warnings.append(
                            f"HPA on '{wkey}' scales {replicas} -> {hpa_max} replicas "
                            f"(hpa_mode=min sizes static for {replicas}; bursts rely on surge fallback)."
                        )
                elif hpa_mode == "max":
                    replicas = hpa_max
                else:
                    warnings.append(
                        f"Ignoring HPA ({hpa_min}..{hpa_max}) on '{wkey}' due to --hpa-mode ignore."
                    )

            if replicas <= 0:
                continue
            if wkey in seen_keys:
                raise ValueError(f"Duplicate workload definition '{wkey}' in manifests")
            seen_keys.add(wkey)

            pod_spec = (spec.get("template") or {}).get("spec") or {}
            _check_pod_constraints(pod_spec, wkey, ignore_custom_selectors, warnings)
            c_m, m_mib = _pod_requests_m_mib(pod_spec, wkey, strict_requests, warnings)
            max_surge = _parse_deployment_max_surge(spec, replicas) if kind == "Deployment" else 0
            workloads.append(
                ParsedWorkloadSpec(
                    key=wkey,
                    name=name,
                    kind=kind,
                    namespace=ns,
                    replicas=replicas,
                    cpu_m=c_m,
                    mem_mib=m_mib,
                    arch=_parse_pod_arch(pod_spec),
                    max_surge=max_surge,
                    uses_app_tier_taint=_has_app_tier_toleration(pod_spec),
                )
            )
        elif kind == "Pod":
            if wkey in seen_keys:
                raise ValueError(f"Duplicate Pod definition '{wkey}' in manifests")
            seen_keys.add(wkey)
            _check_pod_constraints(spec, wkey, ignore_custom_selectors, warnings)
            c_m, m_mib = _pod_requests_m_mib(spec, wkey, strict_requests, warnings)
            workloads.append(
                ParsedWorkloadSpec(
                    key=wkey,
                    name=name,
                    kind="Pod",
                    namespace=ns,
                    replicas=1,
                    cpu_m=c_m,
                    mem_mib=m_mib,
                    arch=_parse_pod_arch(spec),
                    max_surge=0,
                    uses_app_tier_taint=_has_app_tier_toleration(spec),
                )
            )

    if not workloads:
        raise ValueError(f"No schedulable Deployments/StatefulSets/Pods found in {manifests_path}")

    tier_flags = {w.uses_app_tier_taint for w in workloads}
    if len(tier_flags) > 1:
        with_tier = [w.key for w in workloads if w.uses_app_tier_taint]
        without_tier = [w.key for w in workloads if not w.uses_app_tier_taint]
        raise ValueError(
            "Inconsistent `kubeopt.io/workload-tier=application` selectors/tolerations across manifests: "
            f"present on {with_tier}, missing on {without_tier}. "
            "Align all workloads so generated NodePool taints match every pod."
        )

    return ParsedManifestBundle(
        workloads=tuple(workloads),
        extra_daemonset_cpu_m=extra_ds_cpu,
        extra_daemonset_mem_mib=extra_ds_mem,
        raw_docs=tuple(raw_docs),
        uses_app_tier_taint=next(iter(tier_flags)),
        warnings=tuple(warnings),
    )


def resolve_catalog(
    region: str,
    cni_mode: str,
    catalog_path: Optional[Path],
    max_vcpus: int = 16,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
    require_aws_creds: bool = False,
) -> Dict[str, Any]:
    """Load and validate `--catalog`, or generate a fresh regional catalog via AWS APIs."""
    if require_aws_creds or catalog_path is None:
        verify_aws_credentials()

    if catalog_path is not None:
        if not catalog_path.is_file():
            raise FileNotFoundError(f"Catalog file not found: {catalog_path}")
        catalog_doc = json.loads(catalog_path.read_text(encoding="utf-8"))
        if schema_path.is_file():
            validate_catalog_document(catalog_doc, schema_path)
        cat_region = catalog_doc.get("aws_region")
        if region and cat_region and cat_region != region:
            raise ValueError(f"Catalog region '{cat_region}' does not match requested --region '{region}'")
        return catalog_doc

    catalog_doc = build_instance_catalog(region=region, cni_mode=cni_mode, max_vcpus=max_vcpus)
    if schema_path.is_file():
        validate_catalog_document(catalog_doc, schema_path)
    return catalog_doc


def _derive_allowed_azs(catalog_doc: Dict[str, Any], chosen_types: Sequence[str]) -> List[str]:
    """Derive AZ list honestly from catalog metadata/availability (never hardcoded a/b)."""
    assumed = catalog_doc.get("cluster_assumptions", {}).get("required_azs")
    if isinstance(assumed, list) and assumed:
        return list(assumed)

    cat_map = {item["instance_type"]: item for item in catalog_doc.get("instances", [])}
    az_sets = [
        set(cat_map[t].get("availability", {}).get("available_azs", []))
        for t in chosen_types
        if t in cat_map and cat_map[t].get("availability", {}).get("available_azs")
    ]
    if az_sets:
        common = sorted(set.intersection(*az_sets))
        if common:
            return common
        return sorted(set.union(*az_sets))

    all_azs = sorted(
        {
            az
            for item in catalog_doc.get("instances", [])
            for az in item.get("availability", {}).get("available_azs", [])
        }
    )
    if all_azs:
        return all_azs
    raise ValueError("Catalog contains no `required_azs` or per-instance `available_azs`.")


def _make_workload(name: str, cpu: float, ram_gib: float, **kwargs: Any) -> Workload:
    """Create a Workload cleanly supporting honest 0m/0Mi BestEffort pods."""
    try:
        return Workload(name=name, cpu=cpu, ram_gib=ram_gib, **kwargs)
    except ValueError:
        # Fallback only if core Workload enforces strictly positive numbers
        return Workload(name=name, cpu=max(cpu, 1e-6), ram_gib=max(ram_gib, 1e-6), **kwargs)


def build_instance_from_bundle(
    bundle: ParsedManifestBundle,
    catalog_doc: Dict[str, Any],
    cni_mode: str = "prefix_delegation",
    surge_mode: str = "karpenter-fallback",
    min_node_vcpus: int = MIN_VCPUS,
) -> Tuple[Instance, Tuple[str, ...], Tuple[int, ...]]:
    """Build Workstream B Instance with exact arch eligibility and optional static surge scenarios."""
    if cni_mode not in ("prefix_delegation", "standard_secondary_ip"):
        raise ValueError(f"Unsupported cni_mode: {cni_mode}")

    tier_labels = frozenset({"kubeopt.io/workload-tier=application"}) if bundle.uses_app_tier_taint else frozenset()
    tier_taints = frozenset({"kubeopt.io/workload-tier=application:NoSchedule"}) if bundle.uses_app_tier_taint else frozenset()

    ws_types: List[InstanceType] = []
    ds_cpu_vcpu = 0.0
    ds_ram_gib = 0.0

    for item in catalog_doc.get("instances", []):
        hw = item["hardware_capacity"]
        vcpus = int(hw["vcpu_count"])
        if vcpus < min_node_vcpus:
            continue

        k8s = item["kubernetes_capacity"]
        alloc = k8s["node_allocatable"]
        ds = k8s["daemonset_overhead"]
        pod_cap = k8s["pod_capacity"]

        max_pods = int(
            pod_cap["max_pods_prefix_delegation"]
            if cni_mode == "prefix_delegation"
            else pod_cap["max_pods_standard_secondary_ip"]
        )
        cpu_res = max(0.0, (int(hw["cpu_millicores"]) - int(alloc["cpu_millicores"])) / 1000.0)
        ram_res = max(0.0, (int(hw["memory_mib"]) - int(alloc["memory_mib"])) / 1024.0)
        ds_cpu_vcpu = (int(ds["cpu_millicores"]) + bundle.extra_daemonset_cpu_m) / 1000.0
        ds_ram_gib = (int(ds["memory_mib"]) + bundle.extra_daemonset_mem_mib) / 1024.0

        ws_types.append(
            InstanceType(
                name=item["instance_type"],
                price=float(item["pricing"]["on_demand_hourly_usd"]),
                vcpu=float(vcpus),
                ram_gib=int(hw["memory_mib"]) / 1024.0,
                bw_mbps=0.0,
                reservation=Reservation(cpu_fixed=cpu_res, ram_fixed=ram_res),
                arch=item.get("architecture", "x86_64"),
                family=item.get("instance_family", ""),
                max_pods=max_pods,
                max_count=None,
                labels=tier_labels,
                taints=tier_taints,
            )
        )

    if not ws_types:
        raise ValueError(f"Catalog contains zero eligible instance types with vcpus >= {min_node_vcpus}")

    # Up to 3 worst-case single-Deployment surge specs (CPU, RAM, pods) when surge_mode == "static"
    surge_targets: Dict[str, ParsedWorkloadSpec] = {}
    if surge_mode == "static":
        surgeable = [w for w in bundle.workloads if w.max_surge > 0]
        if surgeable:
            for picker in (
                lambda w: (w.max_surge * w.cpu_m, w.key),
                lambda w: (w.max_surge * w.mem_mib, w.key),
                lambda w: (w.max_surge, w.key),
            ):
                top = max(surgeable, key=picker)
                surge_targets[top.key] = top

    workloads: List[Workload] = []
    steady_members: List[int] = []
    steady_svc_keys: List[str] = []
    surge_extra_members: Dict[str, List[int]] = {}

    for w in bundle.workloads:
        w_kwargs: Dict[str, Any] = {
            "node_selector": tier_labels,
            "tolerations": tier_taints,
        }
        if w.arch is not None:
            w_kwargs["arch"] = w.arch

        for i in range(w.replicas):
            idx = len(workloads)
            workloads.append(_make_workload(f"{w.key}#{i}", w.cpu_m / 1000.0, w.mem_mib / 1024.0, **w_kwargs))
            steady_members.append(idx)
            steady_svc_keys.append(w.key)

        if w.key in surge_targets:
            extra_idxs: List[int] = []
            for j in range(w.max_surge):
                idx = len(workloads)
                workloads.append(
                    _make_workload(f"{w.key}#{w.replicas + j}", w.cpu_m / 1000.0, w.mem_mib / 1024.0, **w_kwargs)
                )
                extra_idxs.append(idx)
            surge_extra_members[w.key] = extra_idxs

    scenarios: List[Scenario] = [
        Scenario.from_base_requests("steady", workloads, steady_members, epsilon=0.0)
    ]
    surge_indices: List[int] = []
    for w_key, extra_idxs in surge_extra_members.items():
        surge_indices.append(len(scenarios))
        scenarios.append(
            Scenario.from_base_requests(
                f"surge_{w_key}",
                workloads,
                steady_members + extra_idxs,
                epsilon=0.0,
            )
        )

    inst = Instance(
        types=tuple(ws_types),
        workloads=tuple(workloads),
        scenarios=tuple(scenarios),
        daemonset_overhead=(ds_cpu_vcpu, ds_ram_gib, 0.0),
        bandwidth_active=False,
        n_max_total=None,
        name=f"safe_kubeopt_{catalog_doc.get('aws_region', 'unknown')}_{cni_mode}",
    )
    return inst, tuple(steady_svc_keys), tuple(surge_indices)


def _render_nodepools(
    fleet_intent: Dict[str, Any],
    provider: str,
    uses_app_tier_taint: bool,
) -> List[Dict[str, Any]]:
    """Render Karpenter v1 Static NodePools + optional uncapped PreferNoSchedule surge pool."""
    intent_id = str(fleet_intent["intent_id"])
    node_class = str(fleet_intent["node_class"])
    cap_type = str(fleet_intent.get("capacity_type", "on-demand"))
    allowed_azs = list(fleet_intent["allowed_azs"])

    if provider == "kwok":
        nc_ref = {"group": "karpenter.kwok.sh", "kind": "KWOKNodeClass", "name": node_class}
    else:
        nc_ref = {"group": "karpenter.k8s.aws", "kind": "EC2NodeClass", "name": node_class}

    base_labels = {"kubeopt.io/workload-tier": "application"} if uses_app_tier_taint else {}
    base_taints = (
        [{"key": "kubeopt.io/workload-tier", "value": "application", "effect": "NoSchedule"}]
        if uses_app_tier_taint
        else []
    )

    manifests: List[Dict[str, Any]] = []
    for pool in fleet_intent["static_pools"]:
        itype = pool["instance_type"]
        replicas = int(pool["replicas"])
        headroom = int(pool.get("drift_headroom", 1))
        k_arch = str(pool["architecture"])
        res_class = str(pool["resource_class"])
        pool_name = f"kubeopt-static-{itype.lower().replace('.', '-')}"

        node_spec: Dict[str, Any] = {
            "nodeClassRef": dict(nc_ref),
            "requirements": [
                {"key": "node.kubernetes.io/instance-type", "operator": "In", "values": [itype]},
                {"key": "karpenter.sh/capacity-type", "operator": "In", "values": [cap_type]},
                {"key": "kubernetes.io/arch", "operator": "In", "values": [k_arch]},
                {"key": "kubernetes.io/os", "operator": "In", "values": ["linux"]},
                {"key": "topology.kubernetes.io/zone", "operator": "In", "values": allowed_azs},
            ],
        }
        if base_taints:
            node_spec["taints"] = copy.deepcopy(base_taints)

        manifests.append(
            {
                "apiVersion": "karpenter.sh/v1",
                "kind": "NodePool",
                "metadata": {
                    "name": pool_name,
                    "labels": {
                        "kubeopt.io/managed-by": "kubeopt-safe",
                        "kubeopt.io/intent-id": intent_id,
                        "kubeopt.io/capacity-mode": "static",
                    },
                },
                "spec": {
                    "replicas": replicas,
                    "limits": {"nodes": replicas + headroom},
                    "template": {
                        "metadata": {
                            "labels": {
                                **base_labels,
                                "kubeopt.io/pool": "static",
                                "kubeopt.io/intent-id": intent_id,
                                "kubeopt.io/capacity-mode": "static",
                                "kubeopt.io/resource-class": res_class,
                                "kubeopt.io/pool-name": pool_name,
                            }
                        },
                        "spec": node_spec,
                    },
                },
            }
        )

    overflow = fleet_intent.get("overflow_pool")
    if overflow:
        surge_taints = copy.deepcopy(base_taints) + [
            {"key": "kubeopt.io/pool", "value": "surge", "effect": "PreferNoSchedule"}
        ]
        surge_spec: Dict[str, Any] = {
            "disruption": {
                "consolidationPolicy": "WhenEmptyOrUnderutilized",
                "consolidateAfter": str(overflow.get("consolidate_after", "30s")),
            },
            "template": {
                "metadata": {
                    "labels": {
                        **base_labels,
                        "kubeopt.io/pool": "surge",
                        "kubeopt.io/intent-id": intent_id,
                        "kubeopt.io/capacity-mode": "surge-fallback",
                    }
                },
                "spec": {
                    "nodeClassRef": dict(nc_ref),
                    "taints": surge_taints,
                    "requirements": [
                        {
                            "key": "node.kubernetes.io/instance-type",
                            "operator": "In",
                            "values": list(overflow["instance_types"]),
                        },
                        {"key": "karpenter.sh/capacity-type", "operator": "In", "values": [cap_type]},
                        {
                            "key": "kubernetes.io/arch",
                            "operator": "In",
                            "values": list(overflow["architectures"]),
                        },
                        {"key": "kubernetes.io/os", "operator": "In", "values": ["linux"]},
                        {"key": "topology.kubernetes.io/zone", "operator": "In", "values": allowed_azs},
                    ],
                },
            },
        }
        # Only attach limits when explicitly requested so fallback truly guarantees availability
        limits: Dict[str, str] = {}
        if overflow.get("max_cpu"):
            limits["cpu"] = str(overflow["max_cpu"])
        if overflow.get("max_memory"):
            limits["memory"] = str(overflow["max_memory"])
        if limits:
            surge_spec["limits"] = limits

        manifests.append(
            {
                "apiVersion": "karpenter.sh/v1",
                "kind": "NodePool",
                "metadata": {
                    "name": "kubeopt-surge-fallback",
                    "labels": {
                        "kubeopt.io/managed-by": "kubeopt-safe",
                        "kubeopt.io/intent-id": intent_id,
                        "kubeopt.io/capacity-mode": "surge-fallback",
                    },
                },
                "spec": surge_spec,
            }
        )

    return manifests


def _render_patched_workloads(
    raw_docs: Sequence[Dict[str, Any]],
    class_affinity: Dict[str, str],
) -> Optional[List[Dict[str, Any]]]:
    """Append soft `kubeopt.io/resource-class` preference keyed by namespace/kind/name."""
    if not class_affinity:
        return None

    out: List[Dict[str, Any]] = []
    for doc in raw_docs:
        cloned = copy.deepcopy(doc)
        kind = str(cloned.get("kind") or "")
        meta = cloned.get("metadata") or {}
        name = str(meta.get("name") or "")
        ns = str(meta.get("namespace") or "default")
        wkey = f"{ns}/{kind}/{name}"
        pref_cls = class_affinity.get(wkey) or class_affinity.get(name)
        if kind in ("Deployment", "StatefulSet") and pref_cls:
            pod_spec = cloned.setdefault("spec", {}).setdefault("template", {}).setdefault("spec", {})
            aff = pod_spec.setdefault("affinity", {})
            na = aff.setdefault("nodeAffinity", {})
            prefs = na.setdefault("preferredDuringSchedulingIgnoredDuringExecution", [])
            prefs[:] = [
                p for p in prefs
                if not any(
                    e.get("key") == "kubeopt.io/resource-class"
                    for e in (p.get("preference") or {}).get("matchExpressions", [])
                )
            ]
            prefs.append(
                {
                    "weight": 100,
                    "preference": {
                        "matchExpressions": [
                            {
                                "key": "kubeopt.io/resource-class",
                                "operator": "In",
                                "values": [pref_cls],
                            }
                        ]
                    },
                }
            )
        out.append(cloned)
    return out


def run_safe_kubeopt_plan(
    manifests_path: Path,
    region: str,
    cni_mode: str,
    surge_mode: str,
    provider: str,
    node_class: str,
    catalog_path: Optional[Path] = None,
    max_vcpus: int = 16,
    min_node_vcpus: int = MIN_VCPUS,
    hpa_mode: str = "min",
    strict_requests: bool = False,
    ignore_custom_selectors: bool = False,
    surge_max_cpu: Optional[str] = None,
    surge_max_memory: Optional[str] = None,
    iterations: int = 5000,
    seed: int = 42,
    sim_trials: int = 100,
    require_aws_creds: bool = False,
) -> SafeKubeOptPlan:
    """Execute the full manifest -> catalog -> Safe KubeOpt -> Karpenter v1 artifact pipeline."""
    bundle = parse_manifests(
        manifests_path,
        hpa_mode=hpa_mode,
        strict_requests=strict_requests,
        ignore_custom_selectors=ignore_custom_selectors,
    )
    catalog_doc = resolve_catalog(
        region=region,
        cni_mode=cni_mode,
        catalog_path=catalog_path,
        max_vcpus=max_vcpus,
        require_aws_creds=require_aws_creds,
    )
    actual_region = str(catalog_doc.get("aws_region") or region)
    inst, svc_keys, surge_indices = build_instance_from_bundle(
        bundle,
        catalog_doc,
        cni_mode=cni_mode,
        surge_mode=surge_mode,
        min_node_vcpus=min_node_vcpus,
    )

    cfg = kubeopt.SAConfig(iterations=iterations, seed=seed, final_reference="min")
    tp = kubeopt.two_phase_annealing(
        inst, cfg, eta=0.0, phase2_iterations=max(1500, iterations // 3), phase1_runs=4, phase2_runs=2
    )
    if tp.evaluation.violation > 0.0:
        raise RuntimeError(f"KubeOpt found no feasible static fleet (violation={tp.evaluation.violation:.4f})")

    safe = find_scheduler_safe_fleet(
        inst,
        tp.solution,
        service_names=svc_keys,
        sa_config=cfg,
        target_success_rate=1.0,
        require_staggered_zero=True,
        surge_scenario_indices=surge_indices,
        n_trials=sim_trials,
        seed=seed,
    )

    counts = Counter(safe.node_types)
    static_pools: List[Dict[str, Any]] = []
    for j, cnt in sorted(counts.items(), key=lambda kv: inst.types[kv[0]].name):
        t = inst.types[j]
        static_pools.append(
            {
                "instance_type": t.name,
                "replicas": int(cnt),
                "drift_headroom": 1,
                "architecture": _karpenter_arch(t.arch),
                "resource_class": resource_class_of_type(inst, j),
            }
        )

    workload_arches = {_karpenter_arch(w.arch) for w in bundle.workloads if w.arch is not None}
    static_arches = {p["architecture"] for p in static_pools}
    surge_arches = sorted(workload_arches or static_arches or {"amd64"})

    overflow_pool: Optional[Dict[str, Any]] = None
    if surge_mode == "karpenter-fallback":
        broad_types = [
            item["instance_type"]
            for item in catalog_doc.get("instances", [])
            if _karpenter_arch(item.get("architecture", "x86_64")) in surge_arches
        ]
        overflow_pool = {
            "instance_types": broad_types,
            "architectures": surge_arches,
            "consolidate_after": "30s",
        }
        if surge_max_cpu:
            overflow_pool["max_cpu"] = str(surge_max_cpu)
        if surge_max_memory:
            overflow_pool["max_memory"] = str(surge_max_memory)

    ts_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    allowed_azs = _derive_allowed_azs(catalog_doc, [p["instance_type"] for p in static_pools])

    fleet_intent: Dict[str, Any] = {
        "intent_id": f"kubeopt-safe-{provider}-{ts_tag}",
        "provider": provider,
        "region": actual_region,
        "cni_mode": cni_mode,
        "surge_mode": surge_mode,
        "hpa_mode": hpa_mode,
        "min_node_vcpus": min_node_vcpus,
        "allowed_azs": allowed_azs,
        "architecture": surge_arches[0] if len(surge_arches) == 1 else "multi-arch",
        "capacity_type": "on-demand",
        "node_class": node_class,
        "static_pools": static_pools,
        "overflow_pool": overflow_pool,
        "resource_class_affinity": dict(safe.family_preferences),
        "scheduler_verification": {
            "strategy": safe.strategy,
            "rand_success_rate": round(safe.report.success_rate, 4),
            "staggered_pending": int(safe.report.staggered_pending),
            "surge_pending": int(safe.report.surge_pending),
            "raw_cost_usd_hr": round(float(tp.evaluation.cost), 5),
            "safe_cost_usd_hr": round(safe.cost_usd_hr, 5),
            "estimated_monthly_usd": round(safe.cost_usd_hr * 730.0, 2),
        },
    }

    nodepools = _render_nodepools(fleet_intent, provider=provider, uses_app_tier_taint=bundle.uses_app_tier_taint)
    patched_docs = _render_patched_workloads(bundle.raw_docs, safe.family_preferences)

    return SafeKubeOptPlan(
        region=actual_region,
        cni_mode=cni_mode,
        surge_mode=surge_mode,
        provider=provider,
        catalog_doc=catalog_doc,
        bundle=bundle,
        instance=inst,
        safe_result=safe,
        raw_cost_usd_hr=float(tp.evaluation.cost),
        fleet_intent=fleet_intent,
        nodepools=nodepools,
        patched_docs=patched_docs,
        warnings=bundle.warnings,
    )


def write_plan_artifacts(plan: SafeKubeOptPlan, out_dir: Path) -> Dict[str, Optional[Path]]:
    """Write catalog, fleet_intent.yaml, nodepools.yaml, and optional workloads_ready.yaml."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cat_path = out_dir / f"catalog_{plan.region.replace('-', '_')}.json"
    intent_path = out_dir / "fleet_intent.yaml"
    np_path = out_dir / "nodepools.yaml"
    wk_path: Optional[Path] = None

    cat_path.write_text(json.dumps(plan.catalog_doc, indent=2), encoding="utf-8")
    intent_path.write_text(yaml.safe_dump(plan.fleet_intent, sort_keys=False), encoding="utf-8")
    np_path.write_text(yaml.safe_dump_all(plan.nodepools, sort_keys=False), encoding="utf-8")

    if plan.patched_docs is not None:
        wk_path = out_dir / "workloads_ready.yaml"
        wk_path.write_text(yaml.safe_dump_all(plan.patched_docs, sort_keys=False), encoding="utf-8")

    return {
        "catalog": cat_path,
        "fleet_intent": intent_path,
        "nodepools": np_path,
        "workloads_ready": wk_path,
    }