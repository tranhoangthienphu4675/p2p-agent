---
doc_id: IT-2026
title: IT Department Addendum 2026
version: "2026"
department: IT
status: ACTIVE
effective_from: 2026-01-01
effective_to: 2026-12-31
---

# IT Department Addendum 2026

## 1. Purpose

### 1.1 Relation to the General Policy

This addendum applies to purchase orders of the IT department. It replaces the price tolerance of the Procurement and Invoice Policy 2026. All other clauses of that policy apply without change.

## 2. Price Differences

### 2.1 Price Tolerance for IT Purchases

Hardware and licence prices are agreed by contract, so only small differences are accepted. An invoice for an IT order may be approved automatically only if both limits are met:

- the unit price of every line differs from the order price by no more than 1.00%; and
- the differences of all lines add up to no more than $25.00 for the whole invoice.

A lower price counts in the same way as a higher price, and lines do not offset each other. An invoice outside either limit needs approval from the role named in the general policy.

```yaml
rule_id: IT-2026-TOLERANCE
rule_type: TOLERANCE
params:
  max_pct: "1.00"
  max_abs: "25.00"
```
