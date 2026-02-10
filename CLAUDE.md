# Project: FinTechCo Payment Infrastructure

## What This Is
Production monitoring and incident response tooling for FinTechCo's 
payment processing platform. Handles ~50,000 transactions/day across 
US customers.

## Tech Stack
- Python, shell scripts, Go
- AWS and GCP infrastructure
- Kubernetes for container orchestration
- Datadog for monitoring/alerting
- PagerDuty for incident management

## Services
- payment-gateway: processes card and ACH transactions
- fraud-engine: real-time fraud scoring on every transaction
- ledger-service: maintains transaction records and reconciliation
- auth-service: handles merchant and customer authentication

## Incident Response Standards
- All incidents classified as SEV1-SEV4
- SEV1/SEV2 require root cause analysis within 24 hours
- Post-mortems follow blameless format
- Runbooks stored in /docs/runbooks/

## Code Conventions
- Python scripts use logging module, not print statements
- All scripts include error handling and exit codes
- Output formats: JSON for machine consumption, markdown for human review