# Live kind + KWOK Static `kube-scheduler` Reality Check (prefix_delegation)

| Suite | Pods | Arm 1: Raw KubeOpt ($/hr, Live Pending B/S, Sim S) | Arm 2: Scheduler-Safe KubeOpt ($/hr, Strategy, Live Pending B/S) | Arm 3: Real Karpenter ($/hr, Fleet) | Safe KubeOpt vs. Karpenter |
| :--- | :---: | :--- | :--- | :--- | :---: |
| `W1_online_boutique` | 62 | $0.3283 (`1x c6a.2xlarge`) — live **0/0** (sim 0) | **$0.3283** (`raw+no_aff`, `1x c6a.2xlarge`) — live **0/0** | $0.3283 (`1x c6a.2xlarge`) | **+0.00%** |
| `W2_otel_astronomy` | 86 | $0.5746 (`1x c6a.2xlarge, 1x c6a.large, 1x c6a.xlarge`) — live **0/0** (sim 1) | **$0.6296** (`parity_add+no_aff`, `1x c6a.2xlarge, 1x c6a.large, 1x c6a.xlarge, 1x c7a.medium`) — live **0/0** | $0.6566 (`1x c6a.4xlarge`) | **+4.11%** |
| `W3_memory_data_tier` | 32 | $1.5228 (`1x r6a.2xlarge, 1x r6a.4xlarge`) — live **0/0** (sim 1) | **$1.5779** (`parity_add+shape_aff`, `1x c7a.medium, 1x r6a.2xlarge, 1x r6a.4xlarge`) — live **0/0** | $1.5646 (`1x c6a.xlarge, 1x m6a.2xlarge, 1x r6a.4xlarge`) | **-0.85%** |
| `W4_high_density_pods` | 200 | $0.4837 (`1x c6a.large, 1x c6a.xlarge, 1x c6i.xlarge, 1x c7a.medium`) — live **0/0** (sim 0) | **$0.4837** (`raw+no_aff`, `1x c6a.large, 1x c6a.xlarge, 1x c6i.xlarge, 1x c7a.medium`) — live **0/0** | $0.5475 (`1x c6a.2xlarge, 1x c6a.xlarge, 1x c7a.medium`) | **+11.66%** |
| `W5a_flash_sale_static_only` | 194 | $1.0762 (`1x c6a.2xlarge, 1x c6a.4xlarge, 1x c6i.large`) — live **5/0** (sim 8) | **$1.0670** (`single_c6a+no_aff`, `3x c6a.2xlarge, 1x c6a.large`) — live **0/0** | $1.3133 (`2x c6a.4xlarge`) | **+18.75%** |
| `W6_bimodal_cpu_ram` | 34 | $2.2704 (`1x c6i.4xlarge, 2x m6a.4xlarge`) — live **3/2** (sim 1) | **$2.3616** (`parity_add+fam_aff`, `1x c6i.4xlarge, 1x c6i.large, 2x m6a.4xlarge`) — live **0/0** | $2.8361 (`2x c6a.4xlarge, 1x r6a.2xlarge, 1x r6a.4xlarge`) | **+16.73%** |
