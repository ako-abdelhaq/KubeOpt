variable "aws_region" {
  description = "Target AWS region for KubeOpt development infrastructure"
  type        = string
  default     = "eu-west-1"
}

variable "cluster_name" {
  description = "Name of the Amazon EKS cluster"
  type        = string
  default     = "kubeopt-eks"
}

variable "eks_version" {
  description = "Pinned Amazon EKS Kubernetes control plane version"
  type        = string
  default     = "1.36"
}

variable "karpenter_version" {
  description = "Pinned Karpenter Helm chart and CRD version"
  type        = string
  default     = "1.14.3"
}

variable "system_node_instance_types" {
  description = "Instance types for the non-Karpenter System & Stateful Managed Node Group (2 vCPU, 8 GiB RAM)"
  type        = list(string)
  default     = ["t3.large", "m6i.large"]
}

variable "budget_notification_email" {
  description = "Email address to receive AWS Budget alerts at $15, $25, $30, and $50"
  type        = string
  default     = "eng.abdelhaq.mazid@gmail.com" # Override via terraform.tfvars or -var
}

variable "create_budget" {
  description = "Whether to provision the AWS Budget resource (set false if already created globally)"
  type        = bool
  default     = true
}