---
doc_id: GEN-2024
title: Procurement and Invoice Policy 2024
version: "2024"
department: ALL
status: EXPIRED
effective_from: 2024-01-01
effective_to: 2024-12-31
---

# Procurement and Invoice Policy 2024

## 1. Purpose and Scope

### 1.1 Purpose

This policy sets out how the Company checks vendor invoices in US dollars against purchase orders and goods receipts before they are entered as vendor bills.

## 2. Three-Way Match

### 2.1 Billed Quantity

The billed quantity of a product must not be higher than the quantity received. If it is higher, the invoice is disputed and a payment hold is placed.

## 3. Price Differences and Extra Charges

### 3.1 Price Tolerance

An invoice may be approved automatically if both limits are met:

- the unit price of every line differs from the order price by no more than 10.00%; and
- the differences of all lines add up to no more than $500.00 for the whole invoice.

An invoice outside either limit needs approval under clause 4.1.

```yaml
rule_id: GEN-2024-TOLERANCE
rule_type: TOLERANCE
params:
  max_pct: "10.00"
  max_abs: "500.00"
```

### 3.2 Freight Charges

A freight charge that is not on the purchase order may be approved automatically only if the order is marked as urgent and the freight charges of the invoice are no more than $100.00 in total.

```yaml
rule_id: GEN-2024-FREIGHT
rule_type: SURCHARGE
params:
  surcharge_type: FREIGHT
  requires_urgent: true
  max_amount: "100.00"
```

## 4. Approval

### 4.1 Approval Authority

| Invoice total | Approver |
| :--- | :--- |
| From $0.00 to less than $1,000.00 | MANAGER |
| $1,000.00 or more | DIRECTOR |

```yaml
rule_id: GEN-2024-APPROVAL
rule_type: APPROVAL_MATRIX
params:
  tiers:
    - min_amount: "0.00"
      max_amount: "1000.00"
      required_role: MANAGER
    - min_amount: "1000.00"
      max_amount: null
      required_role: DIRECTOR
```

### 4.2 Split Invoices

Invoices of the same vendor dated within 7 days of each other are added together. If the combined total needs a higher approver than each invoice alone, a person must approve the invoice.

```yaml
rule_id: GEN-2024-SPLIT
rule_type: SPLIT
params:
  window_days: 7
```

## 5. Fraud Prevention

### 5.1 Changed Bank Details

An invoice that shows a bank account other than the verified account of the vendor is treated as possible fraud, and a payment hold is placed.

```yaml
policy_type: FRAUD
```
