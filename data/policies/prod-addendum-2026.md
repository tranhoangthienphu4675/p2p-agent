---
doc_id: PROD-2026
title: Production Department Addendum 2026
version: "2026"
department: PROD
status: ACTIVE
effective_from: 2026-01-01
effective_to: 2026-12-31
---

# Production Department Addendum 2026

## 1. Purpose

### 1.1 Relation to the General Policy

This addendum applies to purchase orders of the Production department. It replaces the freight rule of the Procurement and Invoice Policy 2026. All other clauses of that policy, including the price tolerance, apply without change.

## 2. Deliveries

### 2.1 Freight Charges for Production Orders

Most vendors of the Production department deliver under a fixed freight agreement. A freight charge that is not on the purchase order may be approved automatically only if the order is marked as urgent and the freight charges of the invoice are no more than $50.00 in total. Any other freight charge needs approval from the role named in the general policy.

```yaml
rule_id: PROD-2026-FREIGHT
rule_type: SURCHARGE
params:
  surcharge_type: FREIGHT
  requires_urgent: true
  max_amount: "50.00"
```

### 2.2 Partial Deliveries

Production orders often arrive in several deliveries. The quantities of all completed goods receipts of the order are added up before they are compared with the invoice.
