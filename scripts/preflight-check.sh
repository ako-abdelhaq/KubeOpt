#!/usr/bin/env bash
set -euo pipefail

REGION="eu-west-1"
MIN_VCPU=16

echo "=== [1/2] Checking AWS Caller Identity ==="
aws sts get-caller-identity
echo 

echo "=== [2/2] Checking EC2 On-Demand Standard vCPU Quota (L-1216C47A) in ${REGION} ==="
QUOTA_VAL=$(aws service-quotas get-service-quota \
  --service-code ec2 \
  --quota-code L-1216C47A \
  --region "${REGION}" \
  --query "Quota.Value" \
  --output text)
echo 

QUOTA_INT=${QUOTA_VAL%.*}
echo "Detected On-Demand Standard vCPU Quota in ${REGION}: ${QUOTA_INT} vCPUs"

if [ "${QUOTA_INT}" -lt "${MIN_VCPU}" ]; then
  echo "ERROR: Quota (${QUOTA_INT}) is below the required minimum of ${MIN_VCPU} vCPUs."
  echo "Request an increase to 16 vCPUs in AWS Service Quotas for ${REGION} before applying."
  exit 1
fi

echo "PASS: Preflight checks succeeded."