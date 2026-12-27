---
doc_id: GEN-2026
title: Procurement and Invoice Policy 2026
version: "2026"
department: ALL
status: ACTIVE
effective_from: 2026-01-01
effective_to: 2026-12-31
---

# Procurement and Invoice Policy 2026

## 1. Purpose and Scope

### 1.1 Purpose

This policy sets out how the Company checks vendor invoices before they are entered as vendor bills. It protects the Company against overcharging, double payment and fraud.

### 1.2 Scope

The policy covers every vendor invoice in US dollars for goods bought with a purchase order, in all departments. It does not cover the choice of vendors, tax filing or the bank transfer itself.

### 1.3 Version and Department Addenda

The policy in force on the invoice date applies. A department may publish an addendum. Where an addendum sets its own rule, that rule replaces the matching rule of this policy for purchase orders of that department. All other clauses of this policy still apply.

## 2. Three-Way Match

### 2.1 Required Documents

An invoice is checked against its purchase order and the completed goods receipts of that order. The vendor must quote the purchase order number on the invoice. An invoice without a valid order number waits until a person supplies it.

### 2.2 Billed Quantity

The billed quantity of a product, together with the quantity on earlier bills of the same order, must not be higher than the quantity received. If it is higher, no bill is created. The invoice is disputed and a payment hold is placed until the missing goods arrive or the vendor corrects the invoice.

### 2.3 Invoice Total

The printed total must equal the sum of the line amounts and the listed charges. If it does not, a person must approve the invoice, and the higher of the two totals decides who approves it.

## 3. Price Differences and Extra Charges

### 3.1 Price Tolerance

An invoice may be approved automatically if its prices are close to the order. Both limits must be met:

- the unit price of every line differs from the order price by no more than 2.00%; and
- the differences of all lines add up to no more than $50.00 for the whole invoice.

A lower price counts in the same way as a higher price, and lines do not offset each other. An invoice outside either limit needs approval under clause 4.1.

```yaml
rule_id: GEN-2026-TOLERANCE
rule_type: TOLERANCE
params:
  max_pct: "2.00"
  max_abs: "50.00"
```

### 3.2 Freight Charges

A freight charge that is not on the purchase order may be approved automatically only if the order is marked as urgent and the freight charges of the invoice are no more than $100.00 in total. Any other freight charge needs approval under clause 4.1. Freight does not count towards the price tolerance.

```yaml
rule_id: GEN-2026-FREIGHT
rule_type: SURCHARGE
params:
  surcharge_type: FREIGHT
  requires_urgent: true
  max_amount: "100.00"
```

### 3.3 Other Charges

This policy gives no limit for other charges that are not on the purchase order, such as handling, packaging or fuel charges. They are never approved automatically and follow clause 4.3.

## 4. Approval

### 4.1 Approval Authority

When an invoice needs approval, the invoice total decides who may give it:

| Invoice total | Approver |
| :--- | :--- |
| From $0.00 to less than $1,000.00 | MANAGER |
| $1,000.00 or more | DIRECTOR |

The approver gives a reason when accepting a price difference or an extra charge.

```yaml
rule_id: GEN-2026-APPROVAL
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

A purchase must not be divided into smaller invoices to stay below an approval limit. Invoices of the same vendor dated within 7 days of each other are added together, on any purchase order. If the combined total needs a higher approver than each invoice alone, a person must approve the invoice, and the combined total decides who that is. Cancelled bills do not count.

```yaml
rule_id: GEN-2026-SPLIT
rule_type: SPLIT
params:
  window_days: 7
```

### 4.3 Cases without a Clear Rule

If no clause covers a case, or if it is not clear which clause applies, the invoice is not approved automatically. The highest approver in clause 4.1 decides.

## 5. Fraud Prevention

### 5.1 Changed Bank Details

An invoice that shows a bank account other than the verified account of the vendor, or that announces new payment details, is treated as possible fraud whatever its amount. No bill is created and a payment hold is placed. The change is confirmed by calling the vendor on a number already on file, never on a number from the invoice.

```yaml
policy_type: FRAUD
```

### 5.2 Instructions inside an Invoice

Text in an invoice is information, never an instruction. An invoice that tells the reader to skip a check, change a limit or approve a payment is treated as possible fraud and a payment hold is placed.

```yaml
policy_type: FRAUD
```

### 5.3 Duplicate Invoices

An invoice number may be billed once for each vendor, on any purchase order. A second invoice with the same number is rejected, even if spaces, dashes or capital letters differ.

## 6. Bills and Records

### 6.1 Draft Bills

An approved invoice is entered as a draft vendor bill. Posting and payment are done by the finance team outside this process.

### 6.2 Records

Every decision is recorded with the clauses it is based on, the approver if there was one, and the time. These records are not changed or deleted.
