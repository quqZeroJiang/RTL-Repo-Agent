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

Arithmetic execution is multi-cycle: addition, subtraction and multiplication
advance registered intermediate values, division generates quotient bits
iteratively, and rounding and special-value handling also use registered
results. Completion has a fixed latency for each selected operation; a
single-cycle arithmetic function with unconstrained completion timing does
not describe this system.

## 2. Top-Level Interface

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

## 3. Operation Flow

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

## 4. Functional Requirements

### 4.1 Operation and Rounding-Mode Selection

| `fpu_op` | Operation |
|---|---|
| `3'b000` | Addition: `opa + opb` |
| `3'b001` | Subtraction: `opa - opb` |
| `3'b010` | Multiplication: `opa * opb` |
| `3'b011` | Division: `opa / opb` |

Other operation codes are unused.

| `rmode` | Rounding mode |
|---|---|
| `2'b00` | Round to nearest, using the increment rule in Section 4.5 |
| `2'b01` | Round toward zero |
| `2'b10` | Round toward positive infinity |
| `2'b11` | Round toward negative infinity |

### 4.2 Floating-Point Representation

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

### 4.3 Addition and Subtraction

Addition and subtraction advance only while their arithmetic progression is
enabled for the active operation. On an enabled rising edge, each registered
calculation reads the values stored before that edge. With progression
disabled, retain all intermediate and result registers. Reset clears them.
The captured operands remain stable while these registered calculations
settle; this is not an independently valid stream of new operands each clock.

#### Effective Arithmetic Operation

The signs of the operands determine the magnitude operation:

| Requested operation | Operand signs | Magnitude arithmetic |
|---|---|---|
| Addition | Same | Add magnitudes |
| Addition | Different | Subtract the smaller magnitude from the larger |
| Subtraction | Same | Subtract the smaller magnitude from the larger |
| Subtraction | Different | Add magnitudes |

#### Significand Alignment and Addition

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

For addition, field extraction is registered first. Exponent comparison uses
the stored fields, and selection of large and small operands uses the
previously registered comparison, rather than a comparison of live inputs.
Denormal detection, exponent difference, hidden-bit insertion, alignment,
limited-sticky selection, the sum, carry adjustment and denormal-to-normal
correction advance through their registered dependencies on successive
active edges. The corrected exponent uses the preceding denormal-transition
indication, not a new indication computed on that same edge.

#### Magnitude Subtraction and Sign Selection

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

For subtraction, exponent/fraction comparisons are registered from the
stored operand fields. The greater-or-equal magnitude decision is registered
from those previous comparisons. Both sign selection and large/small operand
selection use that previous decision; do not recompute it from live operands.
The selected fields, normal/denormal indications, alignment distance,
extended significands, aligned smaller value and limited-sticky selection
are registered before the raw difference is registered.

Leading-zero detection is combinational on the registered difference, and
its count is then registered before normalization. Register whether that
count exceeds the available exponent and whether it equals 55. Normalization
uses the preceding exponent-limit comparison. The final exponent uses the
preceding zero-difference indication and normalized exponent. The final
significand uses the preceding normalized difference; its additional
normal-to-denormal shift is determined from the selected large exponent
and normalized exponent present before that edge. Preserve these
register-to-register dependencies and their multi-cycle latency.

The post-normalization exponent for aligned addition and magnitude
subtraction is 11 bits; zero-extend it when forming the common 12-bit
extended exponent used by rounding and exception handling.

### 4.4 Multiplication and Division

#### Multiplication

Multiplication extracts each operand's sign, exponent, and fraction fields,
forms 53-bit significands, computes a 106-bit significand product, adjusts the
exponent, and supplies an extended significand for rounding.

The result sign is:

```text
result_sign = opa[63] XOR opb[63]
```

A normalized operand receives a hidden leading 1; a denormalized operand
receives a hidden leading 0. The complete significand product is 106 bits.
The 53-by-53 multiplication is decomposed into smaller partial products,
including 24-by-17, 24-by-2, 17-by-17, 17-by-19, 12-by-17 and 12-by-19
bit products. Combine these through registered intermediate sums to
reconstruct the full 106-bit product. This partial-product accumulation
advances over successive active clock edges.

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
follow Sections 4.5 and 4.6.

The multiplication fields, significands, partial products, intermediate sums,
normalization decisions, adjusted product and exponent are registered. They
advance on active arithmetic clocks and hold otherwise; synchronous reset
clears them. Each calculation uses the previous registered values. The
56-bit rounding quantity is assembled combinationally from the final
registered product and the registered low-bit reduction; it is not another
independently clocked result. Keep the captured operands stable throughout
execution so the sign, exponent and product describe the same operation.

#### Division

Division treats `opa` as the dividend and `opb` as the divisor. The result sign
is `opa[63] XOR opb[63]`.

Expand the fractions into 54-bit significands. For normalized operands,
insert the implicit leading 1. For denormalized operands, leading-zero
detection determines the left shift needed before forming the significand.

Load the normalized dividend and divisor after the registered launch
progression has reached the division calculation. Division uses a binary
long-division compare/subtract/shift process. The divisor remains fixed
during quotient generation:

1. Compare the current dividend with the divisor.
2. If the dividend is greater than or equal to the divisor, set the selected
   quotient bit, subtract the divisor, and shift the difference left.
3. If the dividend is smaller, clear the selected quotient bit and shift the
   dividend left unchanged.
4. Continue quotient generation with a countdown initialized from 53.

Each active iteration generates one quotient bit and updates the stored
partial dividend for the next iteration. Do not replace this clocked loop
with all quotient iterations in one cycle. The operation controller tracks
the division latency through iteration, normalization, rounding and final
special-value selection before reporting completion.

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

### 4.5 Rounding and Result Packing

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

Rounding is registered: first register the incremented significand, then
perform carry-based shift/exponent adjustment, select the incremented or
unmodified quantity, and register the packed result and final exponent.
Calculations at an edge use intermediate values from before that edge.
Rounding progression updates every clock, independently of whether arithmetic
progression is enabled. Synchronous reset clears all rounding state and
outputs. Final publication still waits for operation completion.

### 4.6 Special Values and Exception Conditions

Special-value handling uses the original operands and operation, the rounded
candidate result, its 12-bit exponent, and the two low-order remainder bits
from the arithmetic calculation. It determines whether the candidate can
pass through or must be replaced by NaN, infinity, the largest finite value,
or signed zero.

#### Operand Classification and Invalid Arithmetic

Detect positive and negative zero, quiet NaN, signaling NaN, positive and
negative infinity, and general infinity using the field definitions in
Section 4.2.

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

#### Infinity and Largest-Finite Substitution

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

#### Underflow and Signed-Zero Substitution

Underflow covers the following selected underflow-to-zero cases:

- A finite value divided by infinity.
- Nonzero multiplication producing a zero rounded candidate.
- Division with a nonzero dividend producing a zero rounded candidate.

The nonzero multiplication condition requires both operands to be nonzero.
The replacement is signed zero, with the sign taken from the rounded
candidate result. A nonzero denormal result does not by itself assert
underflow.

#### NaN Payload and Result Selection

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

Special-value classification, operation decoding, combined triggers, payload
selection, the underflow substitution, the infinity/maximum-finite
substitution and the final NaN substitution are registered calculations.
Each depends on the preceding registered conditions and results, not newly
computed values from the same edge. Final flags and the selected result are
also registered. Advance this processing while enabled for the active
operation, hold its state otherwise, and clear it on synchronous reset.
An ordinary inexact result can select this final processing result even when
no special constant replaces the rounded value.

### 4.7 Status-Flag Conditions

| Flag | Condition |
|---|---|
| `invalid` | Signaling NaN input, invalid infinity addition/subtraction, zero times infinity, zero/zero, or infinity/infinity |
| `overflow` | Infinity-output condition is asserted and neither input is NaN |
| `underflow` | One of the selected underflow-to-zero conditions in Section 4.6 under Underflow and Signed-Zero Substitution |
| `inexact` | Either arithmetic remainder bit is 1, or infinity-output/underflow handling is active, provided neither input is NaN |
| `exception` | OR of the invalid, overflow, underflow, and inexact conditions |

Inexactness is determined from the arithmetic remainder information and the
special-value triggers. It can be asserted even when the final value is not
replaced by a special constant.

## 5. Timing and Reset

All sequential state and outputs use rising edges of `clk`. Reset is
synchronous and active high. When `rst` is asserted, clear the result,
completion indication, and all status flags to zero, and cancel the current
operation.

A new operation is initiated by a sampled low-to-high transition of `enable`.
The request is registered before the operands and control fields are
captured. Keep `opa`, `opb`, `fpu_op` and `rmode` stable through request
initiation and capture; hold `enable` high for two clock cycles during this
initiation, then return it low before the next request. A continuously high
`enable` does not repeatedly start operations.

Retain the captured values while computing the result so later input changes
do not alter the active operation. The external `enable` is a start request,
not a requirement to hold it high throughout the arithmetic. Internal
arithmetic enables govern registered advancement and hold behavior.
Clear the completion indication when accepting a new operation. The selected
opcode determines a fixed multi-cycle completion schedule that includes
arithmetic, rounding and exception propagation. Do not report completion
merely because an early arithmetic candidate is available.

When the operation completes, publish the final result and all five status
flags together and assert `ready`. The flags describe the completed operation.
Keep `ready` asserted and the completed result and status available until a new
operation or reset.
