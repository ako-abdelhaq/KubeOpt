# Live kind + KWOK Static `kube-scheduler` Reality Check (prefix_delegation)

| Suite | Pods | Arm 1: Raw KubeOpt ($/hr, Live Pending B/S, Sim S) | Arm 2: Scheduler-Safe KubeOpt ($/hr, Strategy, Live Pending B/S) | Arm 3: Real Karpenter ($/hr, Fleet) | Safe KubeOpt vs. Karpenter |
| :--- | :---: | :--- | :--- | :--- | :---: |
| `W1_online_boutique` | 62 | $0.3283 (`1x c6a.2xlarge`) — live **0/0** (sim 0) | **$0.3283** (`raw+no_aff`, `1x c6a.2xlarge`) — live **0/0** | $0.3283 (`1x c6a.2xlarge`) | **+0.00%** |
| `W2_otel_astronomy` | 86 | $0.5746 (`1x c6a.2xlarge, 1x c6a.large, 1x c6a.xlarge`) — live **0/0** (sim 0) | **$0.5746** (`raw+no_aff`, `1x c6a.2xlarge, 1x c6a.large, 1x c6a.xlarge`) — live **0/0** | $0.6566 (`1x c6a.4xlarge`) | **+12.50%** |
| `W3_memory_data_tier` | 32 | $1.5228 (`1x r6a.2xlarge, 1x r6a.4xlarge`) — live **0/0** (sim 0) | **$1.5228** (`raw+no_aff`, `1x r6a.2xlarge, 1x r6a.4xlarge`) — live **0/0** | $1.4004 (`1x m6a.2xlarge, 1x r6a.4xlarge`) | **-8.74%** |
| `W4_high_density_pods` | 200 | $0.4655 (`1x c6a.large, 2x c6a.xlarge, 1x c7a.medium`) — live **0/0** (sim 0) | **$0.4655** (`raw+no_aff`, `1x c6a.large, 2x c6a.xlarge, 1x c7a.medium`) — live **0/0** | $0.5475 (`1x c6a.2xlarge, 1x c6a.xlarge, 1x c7a.medium`) | **+14.99%** |
| `W5a_flash_sale_static_only` | 194 | $1.0400 (`3x c6a.2xlarge, 1x c7a.medium`) — live **0/0** (sim 0) | **$1.0400** (`raw+no_aff`, `3x c6a.2xlarge, 1x c7a.medium`) — live **0/0** | $1.3133 (`2x c6a.4xlarge`) | **+20.81%** |
| `W6_bimodal_cpu_ram` | 34 | $2.1974 (`1x c6a.4xlarge, 2x m6a.4xlarge`) — live **1/2** (sim 2) | **$2.4075** (`single_m6a_a95+no_aff`, `3x m6a.4xlarge, 1x m6a.large`) — live **0/0** | $2.5823 (`2x c6a.4xlarge, 1x r6a.4xlarge, 1x r6a.xlarge`) | **+6.77%** |
