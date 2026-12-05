# Live Upstream Karpenter (kind + KWOK) vs. KubeOpt Benchmark (prefix_delegation)

| Suite | Pods | Demand (vCPU / GiB) | Naive FFD ($/hr) | Real Karpenter ($/hr, Bal, Fleet) | KubeOpt 2-Phase ($/hr, Bal, Fleet) | KubeOpt vs. Real Karpenter |
| :--- | :---: | :---: | :---: | :--- | :--- | :---: |
| `W1_online_boutique` | 62 | 7.77 / 6.13 | $0.5506 | **$0.3283** (Bal=0.0000) `1x c6a.2xlarge` | **$0.3283** (Bal=0.0000) `1x c6a.2xlarge` | **+0.00%** |
| `W2_otel_astronomy` | 86 | 12.4 / 15.96 | $0.8239 | **$0.6566** (Bal=0.0000) `1x c6a.4xlarge` | **$0.5746** (Bal=0.0288) `1x c6a.large, 1x c6a.xlarge, 1x c6a.2xlarge` | **+12.50%** |
| `W3_memory_data_tier` | 32 | 23.0 / 141.0 | $1.8744 | **$1.5646** (Bal=0.0872) `1x c6a.xlarge, 1x m6a.2xlarge, 1x r6a.4xlarge` | **$1.5228** (Bal=0.0060) `1x r6a.2xlarge, 1x r6a.4xlarge` | **+2.67%** |
| `W4_high_density_pods` | 200 | 9.86 / 15.62 | $0.7158 | **$0.5475** (Bal=0.1544) `1x c6a.2xlarge, 1x c6a.xlarge, 1x c7a.medium` | **$0.4837** (Bal=0.0155) `1x c7a.medium, 1x c6a.large, 1x c6a.xlarge, 1x c6i.xlarge` | **+11.66%** |
| `W5a_flash_sale_static_only` | 194 | 23.68 / 18.5 | $1.6518 | **$1.3133** (Bal=0.0129) `2x c6a.4xlarge` | **$1.0762** (Bal=0.0044) `1x c6i.large, 1x c6a.2xlarge, 1x c6a.4xlarge` | **+18.06%** |
| `W6_bimodal_cpu_ram` | 34 | 45.0 / 133.0 | $3.0840 | **$3.3437** (Bal=0.1672) `2x c6a.4xlarge, 2x r6a.4xlarge` | **$2.2704** (Bal=0.0055) `1x c6i.4xlarge, 2x m6a.4xlarge` | **+32.10%** |
