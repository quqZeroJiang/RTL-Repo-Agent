# Double-Precision Floating-Point Unit System Design Specification

## 1. System Overview

`fpu` is a double-precision floating-point unit. It accepts two 64-bit
operands, an operation code, and a rounding mode. The supported operations are
addition, subtraction, multiplication, and division. The supported rounding
modes are round to nearest, round toward zero, round toward positive infinity,
and round toward negative infinity.

The system detects a rising edge on `enable`, captures the operands and control
fields, performs the selected arithmetic operation, applies rounding and
special-value handling, and publishes the result and status flags when the
operation completes. All operations are synchronous to a single clock domain.

The following sections describe the arithmetic functions and their data
requirements. They do not prescribe a module hierarchy or internal interfaces.

### 1.1 Top-Level Interface

```verilog
module fpu (
    input clk,
    input rst,
    input enable,
    input [1:0] rmode,
    input [2:0] fpu_op,
    input [63:0] opa,
    input [63:0] opb,
    output [63:0] out,
    output ready,
    output underflow,
    output overflow,
    output inexact,
    output exception,
    output invalid
);
```

| Signal | Direction | Width | Description |
|---|---|---:|---|
| `clk` | Input | 1 | Rising-edge system clock |
| `rst` | Input | 1 | Synchronous active-high reset |
| `enable` | Input | 1 | Rising-edge start signal for a new operation |
| `rmode` | Input | 2 | Rounding-mode selection |
| `fpu_op` | Input | 3 | Arithmetic-operation selection |
| `opa` | Input | 64 | First double-precision operand; dividend for division |
| `opb` | Input | 64 | Second double-precision operand; divisor for division |
| `out` | Output | 64 | Final floating-point result |
| `ready` | Output | 1 | Operation complete; result and status flags are valid |
| `underflow` | Output | 1 | Underflow condition |
| `overflow` | Output | 1 | Overflow or infinity-output condition |
| `inexact` | Output | 1 | Nonzero remainder or an overflow/underflow substitution |
| `exception` | Output | 1 | Summary of exception conditions |
| `invalid` | Output | 1 | Invalid arithmetic operation or signaling NaN input |

### 1.2 Operation and Rounding-Mode Selection

| `fpu_op` | Operation |
|---|---|
| `3'b000` | Addition: `opa + opb` |
| `3'b001` | Subtraction: `opa - opb` |
| `3'b010` | Multiplication: `opa * opb` |
| `3'b011` | Division: `opa / opb` |

Other operation codes are unused.

| `rmode` | Rounding mode |
|---|---|
| `2'b00` | Round to nearest, using the increment rule in Section 5 |
| `2'b01` | Round toward zero |
| `2'b10` | Round toward positive infinity |
| `2'b11` | Round toward negative infinity |

### 1.3 Operational Overview

1. When `rst` is asserted, clear the result, completion indication, and status
   flags.
2. When `enable` starts an operation, capture `opa`, `opb`, `fpu_op`, and `rmode`.
3. Decode the operation. For addition and subtraction, the operand signs
   determine whether the magnitude arithmetic is addition or subtraction.
4. Generate the arithmetic result sign, exponent, and extended significand.
5. Apply the selected rounding rule.
6. Detect NaNs, infinities, invalid arithmetic, overflow, underflow, and
   inexactness. Replace the rounded result when a special result is required.
7. Assert `ready` when the final `out` and all status flags are valid.

## 2. Floating-Point Representation

The operands use the IEEE-754 double-precision field layout:

| Field | Bits | Width |
|---|---|---:|
| Sign | `[63]` | 1 |
| Biased exponent | `[62:52]` | 11 |
| Fraction | `[51:0]` | 52 |

The exponent bias is 1023. A normalized operand has a nonzero exponent field
and receives a hidden leading 1 when forming its significand. A denormalized
operand has an exponent field of zero and receives a hidden leading 0.

An operand is zero when bits `[62:0]` are all zero. Infinity has an all-ones
exponent and a zero fraction. NaN has an all-ones exponent and a nonzero
fraction. A quiet NaN has fraction bit 51 set; a signaling NaN has fraction
bit 51 clear.

The arithmetic descriptions use an extended significand to retain information
needed for rounding. For a 56-bit quantity `M`:

| Position | Meaning |
|---|---|
| `M[55]` | Carry/overflow position, or a reserved leading zero |
| `M[54]` | Leading integer position for a normalized result |
| `M[53:2]` | 52-bit fraction candidate |
| `M[1:0]` | Two low-order remainder bits |

A 12-bit extended exponent allows detection of exponent overflow beyond the
11-bit encoded exponent. These quantities describe the arithmetic behavior;
they are not additional external ports.

## 3. Addition and Subtraction

### 3.1 Effective Arithmetic Operation

The signs of the operands determine the magnitude operation:

| Requested operation | Operand signs | Magnitude arithmetic |
|---|---|---|
| Addition | Same | Add magnitudes |
| Addition | Different | Subtract the smaller magnitude from the larger |
| Subtraction | Same | Subtract the smaller magnitude from the larger |
| Subtraction | Different | Add magnitudes |

### 3.2 Significand Alignment and Addition

Aligned significand addition is used when the operands have the same effective
sign. The result sign equals `opa[63]`.

1. Extract the exponent and fraction fields from `opa` and `opb`.
2. Compare the exponents. Assign the operand with the larger exponent to the
   large side and the other operand to the small side. If the exponents are
   equal, assign `opb` to the large side and `opa` to the small side.
3. Determine whether each operand is denormalized by checking whether its
   exponent is zero.
4. Insert the hidden leading 1 for normalized operands. Denormalized operands
   do not receive a hidden leading 1. Append two low-order zero bits for
   rounding-related information.
5. Compute the effective exponent difference and right-shift the smaller
   extended significand to align it with the larger operand.
6. Add the aligned extended significands.
7. If the result has a carry in bit 55, shift the sum right by one and increment
   the exponent by one.
8. If the larger operand was denormalized and the result contains a leading 1
   in bit 54, apply the denormalized-to-normalized exponent correction.

When the larger operand is normalized and the smaller operand is denormalized,
reduce the alignment distance by one:

```text
alignment_distance = exponent_large - exponent_small
                     - (large_is_normal && small_is_denormal)
```

This compensates for the boundary difference between normalized and
denormalized numbers.

Sticky information is preserved by a limited mechanism. If the smaller
operand is nonzero but its aligned value becomes completely zero after the
right shift, use a value with only the least significant bit set instead of
zero. This prevents the smaller operand from disappearing completely after a
large alignment shift.

This is not a full sticky-bit OR reduction over all discarded bits. If the
shifted result remains nonzero but discarded low-order bits contain ones,
those discarded bits are not all folded back into the aligned significand.
This behavior affects the remainder bits used for rounding and inexactness.

### 3.3 Magnitude Subtraction and Sign Selection

Magnitude subtraction is used for same-sign subtraction and opposite-sign
addition. Compare operand magnitudes using exponent first and fraction second.
Always subtract the smaller magnitude from the larger magnitude.

If operand A has greater-or-equal magnitude, the result sign is `opa[63]`.
Otherwise:

```text
result_sign = (!opb[63]) XOR (fpu_op == 3'b000)
```

The opcode test distinguishes an opposite-sign addition request from a true
subtraction request. Equal magnitudes follow the greater-or-equal selection
of operand A; no separate zero-sign substitution is applied here.

Form 55-bit extended significands from the hidden leading bit, the 52-bit
fraction, and two low-order zeros. Align the smaller significand with the same
normal/denormal exponent correction used for addition. If the smaller operand
is nonzero but its aligned value is all zero, replace that aligned value with
a value whose low bit is 1. This is the same limited sticky mechanism described
above, rather than a full OR reduction of discarded alignment bits.

After larger-minus-smaller subtraction, count leading zeros in the 55-bit
difference. The count is 0 when bit 54 is the leading one, through 54 when
bit 0 is the only one, and 55 when the difference is zero.

Left-shift the difference by the leading-zero count and reduce the exponent
by the same amount. If the required shift exceeds the available large
exponent, clamp the exponent to zero and limit the left shift to that available
exponent. An exactly zero difference has an output exponent of zero.

When normalized inputs produce a denormal result, shift the normalized
intermediate difference right by one additional bit. The resulting extended
significand has a reserved leading zero, a leading-integer position, the
52-bit fraction candidate, and two low-order remainder bits.

## 4. Multiplication and Division

### 4.1 Multiplication

Multiplication extracts each operand's sign, exponent, and fraction fields,
forms 53-bit significands, computes a 106-bit significand product, adjusts the
exponent, and supplies an extended significand for rounding.

The result sign is:

```text
result_sign = opa[63] XOR opb[63]
```

A normalized operand receives a hidden leading 1; a denormalized operand
receives a hidden leading 0. The complete significand product is 106 bits.

The exponent calculation includes the normalization status of both operands:

```text
exponent_terms = exponent_a + exponent_b
                 + !a_is_normal + !b_is_normal
```

The bias correction uses 1022. If `exponent_terms` is greater than 1021, form
the candidate exponent by subtracting 1022. Otherwise, right-shift the product
by `1022 - exponent_terms` to form a denormalized intermediate result as needed.

Determine the product normalization shift from its leading-zero count. The
normalization search is limited to shifts up to 53; larger leading-zero
counts correspond to severe underflow cases.

If the exponent is large enough to cover the normalization shift, left-shift
the product by that amount and reduce the exponent accordingly. Otherwise,
shift according to the remaining exponent so that the result becomes
denormalized. If the adjusted exponent is zero, right-shift the product by one
additional bit.

The intermediate exponent is 12 bits and is forced to zero when either input
is zero. Let `P` be the adjusted 106-bit product. The extended significand for
rounding is:

```text
{1'b0, P[105:52], OR_reduce(P[51:0])}
```

The upper zero is reserved. `P[105:52]` contains the leading significand bit,
fraction bits, and a guard bit. The low bit is formed by OR-reducing the lower
product bits. Final rounding, special-value replacement, and result packing
follow Sections 5 and 6.

### 4.2 Division

Division treats `opa` as the dividend and `opb` as the divisor. The result sign
is `opa[63] XOR opb[63]`.

Expand the fractions into 54-bit significands. For normalized operands,
insert the implicit leading 1. For denormalized operands, leading-zero
detection determines the left shift needed before forming the significand.

Division uses a binary long-division compare/subtract/shift process. The
divisor remains fixed during quotient generation:

1. Compare the current dividend with the divisor.
2. If the dividend is greater than or equal to the divisor, set the selected
   quotient bit, subtract the divisor, and shift the difference left.
3. If the dividend is smaller, clear the selected quotient bit and shift the
   dividend left unchanged.
4. Continue quotient generation with a countdown initialized from 53.

The initial biased exponent is:

```text
exponent_a + 1023 - exponent_b
```

Apply corrections for denormalized operands, quotient normalization, and
possible denormal-result alignment. If operand A is zero, force the
intermediate exponent to zero.

The extended quotient significand contains a reserved bit, a leading-bit
indicator, 52 fraction bits, a guard-like bit, and a sticky bit. Form the
sticky bit by OR-reducing the lower aligned remainder bits. The resulting
sign, 12-bit exponent, and 56-bit extended significand undergo the rounding
and special-value handling described below.

## 5. Rounding and Result Packing

Rounding uses the selected arithmetic sign, a 56-bit extended significand `M`,
and a 12-bit exponent `E`. The two low-order bits of `M` carry remainder
information; the retained fraction occupies bits 53:2.

The rounding increment has a single 1 aligned with the least significant
retained fraction bit:

```text
rounding_amount = {53'b0, 1'b1, 2'b0}
```

Apply the following increment conditions:

| Mode | Increment condition |
|---|---|
| Nearest | `M[1]` is 1 |
| Toward zero | No increment; truncate the remainder bits |
| Toward positive infinity | Sign is positive and either bit of `M[1:0]` is 1 |
| Toward negative infinity | Sign is negative and either bit of `M[1:0]` is 1 |

For nearest mode, the increment condition depends on `M[1]`; there is no
additional retained-bit parity test.

When an increment is required, add `rounding_amount` to `M`. If the incremented
significand has an overflow in bit 55, shift it right by one and increment the
exponent. Otherwise, leave the exponent unchanged. When no increment is
required, retain the unincremented significand and exponent.

Pack the rounded result from the sign, the low 11 bits of the rounded exponent,
and bits 53:2 of the final significand:

```text
rounded_result = {result_sign, rounded_exponent[10:0], final_significand[53:2]}
```

Keep the 12-bit rounded exponent for overflow detection. Infinity, NaN,
overflow/underflow replacement, and status flags are determined separately
from this ordinary rounding calculation.

## 6. Special Values and Exception Conditions

Special-value handling uses the original operands and operation, the rounded
candidate result, its 12-bit exponent, and the two low-order remainder bits
from the arithmetic calculation. It determines whether the candidate can
pass through or must be replaced by NaN, infinity, the largest finite value,
or signed zero.

### 6.1 Operand Classification and Invalid Arithmetic

Detect positive and negative zero, quiet NaN, signaling NaN, positive and
negative infinity, and general infinity using the field definitions in
Section 2.

The invalid infinity combinations for addition and subtraction are:

- Positive infinity plus negative infinity.
- Negative infinity plus positive infinity.
- Positive infinity minus positive infinity.
- Negative infinity minus negative infinity.

Other addition/subtraction cases involving infinity produce an infinity
result. Zero multiplied by infinity, in either operand order, is invalid.
Other multiplication cases involving infinity produce an infinity result.

For division, zero divided by zero and infinity divided by infinity are
invalid. A nonzero dividend with a zero divisor produces an infinity result.
A finite dividend divided by infinity is an underflow-to-zero case. There is
no separate divide-by-zero output port.

A signaling NaN input asserts `invalid`. If an input is a NaN, use the selected
input NaN payload with its quiet bit set; operand A has priority when it is
NaN, otherwise select operand B.

### 6.2 Infinity and Largest-Finite Substitution

The infinity-output condition is asserted for valid infinity-producing
addition/subtraction, multiplication, or division, for nonzero division by
zero, or when the extended rounded exponent exceeds 2046.

The sign of an infinity or largest-finite replacement is the sign bit of the
rounded candidate result. It is not recomputed from the input signs during
special-value substitution.

| Candidate sign | Rounding mode | Replacement magnitude |
|---|---|---|
| Positive | Nearest or toward positive infinity | Infinity |
| Positive | Toward zero or toward negative infinity | Largest finite value |
| Negative | Nearest or toward negative infinity | Infinity |
| Negative | Toward zero or toward positive infinity | Largest finite value |

Infinity magnitude is exponent 2047 with a zero fraction. Largest-finite
magnitude is exponent 2046 with an all-ones fraction.

### 6.3 Underflow and Signed-Zero Substitution

Underflow covers the following selected underflow-to-zero cases:

- A finite value divided by infinity.
- Nonzero multiplication producing a zero rounded candidate.
- Division with a nonzero dividend producing a zero rounded candidate.

The nonzero multiplication condition requires both operands to be nonzero.
The replacement is signed zero, with the sign taken from the rounded
candidate result. A nonzero denormal result does not by itself assert
underflow.

### 6.4 NaN Payload and Result Selection

If an input NaN is selected, construct its magnitude as:

```text
{11'b11111111111, 1'b1, selected_operand[50:0]}
```

Operand A's payload has priority over operand B's payload. If invalid arithmetic
requires a generated NaN and no signaling NaN input is present, construct the
generated magnitude as:

```text
{11'b11111111111, 2'b01, opa[49:0]}
```

The final NaN result uses the rounded candidate's sign bit. Preserve the
selected or generated payload; do not replace it with a fixed canonical NaN.

Result substitution has the following priority:

1. Use the rounded candidate, or signed zero for underflow.
2. Replace that value with infinity or the largest finite value when the
   infinity-output condition is active.
3. Replace that value with NaN when an input NaN or invalid operation requires
   a NaN result.

Thus NaN replacement has the highest priority, followed by infinity replacement,
then underflow replacement, then the normal rounded result.

## 7. Status Flags and Completion

### 7.1 Status-Flag Conditions

| Flag | Condition |
|---|---|
| `invalid` | Signaling NaN input, invalid infinity addition/subtraction, zero times infinity, zero/zero, or infinity/infinity |
| `overflow` | Infinity-output condition is asserted and neither input is NaN |
| `underflow` | One of the selected underflow-to-zero conditions in Section 6.3 |
| `inexact` | Either arithmetic remainder bit is 1, or infinity-output/underflow handling is active, provided neither input is NaN |
| `exception` | OR of the invalid, overflow, underflow, and inexact conditions |

Inexactness is determined from the arithmetic remainder information and the
special-value triggers. It can be asserted even when the final value is not
replaced by a special constant.

### 7.2 Reset and Operation Completion

All sequential state and outputs use rising edges of `clk`. Reset is
synchronous and active high. When `rst` is asserted, clear the result,
completion indication, and all status flags to zero, and cancel the current
operation.

A new operation is initiated by a rising transition of `enable`. Capture the
operands, operation code, and rounding mode for that operation. Retain the
captured values while computing the result so later input changes do not
alter the active operation. Hold `enable` high for two clock cycles during
request initiation, then return it low before starting the next operation.

When the operation completes, publish the final result and all five status
flags together and assert `ready`. The flags describe the completed operation.
Keep `ready` asserted and the completed result and status available until a new
operation or reset.
