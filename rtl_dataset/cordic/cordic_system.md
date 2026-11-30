# Fixed-Point CORDIC Rotation System Design Specification

## 1. System Overview

`cordic` is a signed fixed-point coordinate-rotation system. It accepts an
initial Cartesian vector and an angle, performs a sequence of CORDIC
micro-rotations, and returns the rotated coordinates and residual angle.
The arithmetic uses comparisons, additions, subtractions and arithmetic
right shifts with precomputed arctangent constants.

The system operates in rotation mode with 17-bit coordinates and 17-bit
radian angles. It accepts one new sample at every rising edge of `clk` when
reset is inactive. The interface has fixed sample-to-output timing.

The selected configuration is pipelined rotation with radian-format angles
(`PIPELINE`, `ROTATE`, `RADIAN_16`). The coordinate and angle width settings
are both 16 plus a sign bit. The configured iteration setting is 16 and the
angle-index width setting is 4; the active rotation sequence is the fifteen
updates at indices 0 through 14 described below.

## 2. Top-Level Interface

```verilog
module cordic (
    input clk,
    input rst,
    input signed [16:0] x_i,
    input signed [16:0] y_i,
    input signed [16:0] theta_i,
    output signed [16:0] x_o,
    output signed [16:0] y_o,
    output signed [16:0] theta_o
);
```

| Signal | Direction | Width | Description |
|---|---|---:|---|
| `clk` | Input | 1 | Rising-edge system clock |
| `rst` | Input | 1 | Synchronous active-high reset |
| `x_i` | Input | 17 | Initial signed x-coordinate |
| `y_i` | Input | 17 | Initial signed y-coordinate |
| `theta_i` | Input | 17 | Initial signed angle in radians |
| `x_o` | Output | 17 | Final signed x-coordinate |
| `y_o` | Output | 17 | Final signed y-coordinate |
| `theta_o` | Output | 17 | Final signed residual angle |

## 3. Operation Flow

1. Capture the input vector and angle at a rising clock edge.
2. Apply the micro-rotation recurrence in Section 4.2 for indices 0 through 14.
3. Preserve the signed 17-bit arithmetic and truncation at each update.
4. Publish the final coordinates and residual angle at the edge specified in
   Section 5, preserving the order of consecutive input samples.

Every non-reset input edge represents a sample, including repeated or zero
inputs. There is no sample-enable, start, ready or valid handshake.

## 4. Functional Requirements

### 4.1 Fixed-Point Representation

All coordinate and angle values are signed 17-bit two's-complement integers
with 15 fractional bits. A raw signed value V represents the real quantity
`V / 32768`. Bit 16 is the sign bit, bit 15 has unit weight, and bits 14:0
are fractional. The represented range is -2 through `2 - 1/32768`.

Angles use radians. The raw value 25735 approximates pi/4, and a raw value
near 51472 approximates pi/2. Coordinates use the same binary scaling.

#### Finite-Width Arithmetic

Each micro-rotation produces 17-bit x, y and angle values. Keep the low 17
bits of each addition or subtraction and interpret them as two's complement
before the next micro-rotation. Overflow wraps modulo `2^17`; there is no
saturation or overflow output.

For an arbitrary integer T, the signed wrap function is:

`W(T) = ((T + 65536) mod 131072) - 65536`.

Intermediate calculations may be wider internally, but each recurrence
update has the finite-width behavior above. Output ports carry the raw
17-bit results without rounding or rescaling.

#### Signed Right Shift

For micro-rotation index i, shifting a coordinate D means an arithmetic
right shift by i positions. Vacated most-significant positions receive the
original sign bit. This is division by `2^i` rounded toward negative infinity.

Initialize the shifted value to D and repeat a one-bit right shift i times,
reinserting the original sign bit on every step. A shift by zero returns D. For example, -1 shifted by any supported amount
remains -1; -3 shifted right by one becomes -2. The shift is a pure
combinational arithmetic function with no independent state or reset.

### 4.2 CORDIC Micro-Rotation

For each sample, initialize the functional quantities:

`X[0] = x_i`, `Y[0] = y_i`, `Z[0] = theta_i`.

For each index i from 0 through 14, compute the signed shifted coordinates:

`SX = X[i] >>> i`, `SY = Y[i] >>> i`.

All three updates use the old X, Y and Z values from the same index.

When `Z[i] < 0`:

```text
X[i+1] = W(X[i] + SY)
Y[i+1] = W(Y[i] - SX)
Z[i+1] = W(Z[i] + A[i])
```

When `Z[i] >= 0`, including exactly zero:

```text
X[i+1] = W(X[i] - SY)
Y[i+1] = W(Y[i] + SX)
Z[i+1] = W(Z[i] - A[i])
```

The micro-rotation direction therefore depends on the sign of the residual
angle. It does not depend on the sign of the y-coordinate. The final values
are `x_o = X[15]`, `y_o = Y[15]` and `theta_o = Z[15]`.

Each micro-rotation registers its updated coordinates and residual angle on
a rising edge. The next micro-rotation uses those registered values on the
following edge. X, Y, Z, SX and SY denote arithmetic quantities.

#### Arctangent Constants

Use the following raw 17-bit radian constants without recomputing or rounding
them to different values:

| Index i | A[i] decimal | Approximate rotation |
|---:|---:|---|
| 0 | 25735 | atan(1) |
| 1 | 15192 | atan(1/2) |
| 2 | 8027 | atan(1/4) |
| 3 | 4075 | atan(1/8) |
| 4 | 2045 | atan(1/16) |
| 5 | 1024 | atan(1/32) |
| 6 | 512 | atan(1/64) |
| 7 | 256 | atan(1/128) |
| 8 | 128 | atan(1/256) |
| 9 | 64 | atan(1/512) |
| 10 | 32 | atan(1/1024) |
| 11 | 16 | atan(1/2048) |
| 12 | 8 | atan(1/4096) |
| 13 | 4 | atan(1/8192) |
| 14 | 2 | atan(1/16384) |

The defined rotation sequence contains exactly these fifteen updates.

### 4.3 Gain and Trigonometric Use

Successive CORDIC updates introduce a gain approaching 1.647. The coordinate
outputs retain that gain; there is no automatic gain-compensation operation.
The associated raw gain constant is 53955, and the inverse-gain input constant
is 19896 in this fixed-point format.

For approximate sine/cosine generation, use:

```text
x_i     = 19896
y_i     = 0
theta_i = desired angle in signed fixed-point radians
```

The resulting x-coordinate approximates cosine and the y-coordinate
approximates sine. The residual angle approaches zero through the recurrence.
Finite-width shifts, the specified constants and the finite sequence determine
the raw outputs; ideal real-valued trigonometric results do not replace those
integer operations.

The trigonometric use is a first-quadrant core. Full-circle quadrant reduction
and output sign correction belong to the surrounding application. Signed
coordinates and angles, including values outside the first-quadrant use,
still follow the recurrence and wrap rules in Sections 4.1 and 4.2; they do not
request an additional quadrant-correction operation.

## 5. Timing and Reset

### 5.1 Sample Alignment and Throughput

Let n identify a rising edge at which reset is low and an input sample is
captured. Its final output appears just after rising edge `n+14`, provided
reset remains low throughout that interval. This is fifteen register-updating
edges including the capture edge. The next captured sample appears one edge
later, so the sustained throughput is one result per clock.

Inputs can change for every capture edge. Each output must depend on the
corresponding captured x, y and angle values rather than later input changes.
All three output fields belong to the same sample and remain stable between
rising clock edges.

Each registered micro-rotation advances on every rising edge outside reset.
The signed shifts are combinational and do not add an independent clock step.

### 5.2 Reset and Restart

When `rst` is high at a rising clock edge, set all three outputs to zero and
discard all samples captured before that reset edge. Holding reset high keeps
the outputs zero at subsequent rising edges, regardless of input values.
Reset takes priority over input capture and arithmetic progression.

Reset is synchronous: changing `rst` between rising edges does not immediately
change the outputs. After reset is released, accept a fresh sample on the
first non-reset rising edge. That sample appears fourteen edges later.
Outputs during the first fourteen non-reset edges need not represent complete
samples; they remain registered and become sample-aligned after that fill
interval. Aborted pre-reset samples must not reappear as valid post-reset
results.
