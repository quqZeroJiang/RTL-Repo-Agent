# MIPS16 Processor System Design Specification

## 1. System Overview

`mips_16_core_top` is a 16-bit processor with eight general-purpose registers,
a 256-word instruction memory, a separate 256-word data memory and an 8-bit
program counter. It executes the thirteen instructions specified below.

The processor fetches an instruction, decodes its operands and controls,
performs arithmetic or address calculation, accesses data memory when needed,
and writes the selected result back to the register state. Dependencies between
successive instructions must be resolved before an instruction uses its operands.
Conditional branches have one architectural delay-slot instruction.

These are functions of the complete system. They do not prescribe a particular
module hierarchy, number of pipeline stages, internal buses, signal names or
placement of register boundaries. Internal stalls or operand bypassing are
permitted provided instruction behavior and the externally visible fetch path
remain correct.

### 1.1 Top-Level Interface

```verilog
module mips_16_core_top (
    input clk,
    input rst,
    output [7:0] pc
);
```

| Signal | Direction | Width | Description |
|---|---|---:|---|
| `clk` | Input | 1 | Rising-edge system clock |
| `rst` | Input | 1 | Active-high reset; PC reset is asynchronous |
| `pc` | Output | 8 | Current instruction fetch address, in 16-bit words |

The program counter is an instruction address, not a byte address or a retired
instruction counter. Arithmetic state and memory are contained within the system.

### 1.2 Architectural State

The architectural registers R0 through R7 contain 16-bit values. R0 always
reads as zero. Writing R0 has no software-visible effect, and an apparent
dependency on R0 must not prevent progress. R1 through R7 retain written values
until a later write or reset. Register writes occur in program order.

The PC selects one of 256 instruction words. Sequential execution increments
PC by one, wrapping from 255 to zero. A data-memory word is 16 bits, and data
memory addresses also select words without byte scaling or alignment checks.

## 2. Instruction Encoding

All instructions are 16-bit words. Bits 15:12 select the opcode. Register
numbers are three bits and name R0 through R7.

### 2.1 Register Instructions

```text
15:12     11:9     8:6      5:3      2:0
opcode    rd       rs1      rs2      000
```

| Opcode | Mnemonic | Function |
|---|---|---|
| `0x0` | NOP | No architectural register or data-memory update |
| `0x1` | ADD | `R[rd] = R[rs1] + R[rs2]` |
| `0x2` | SUB | `R[rd] = R[rs1] - R[rs2]` |
| `0x3` | AND | `R[rd] = R[rs1] & R[rs2]` |
| `0x4` | OR | `R[rd] = R[rs1] | R[rs2]` |
| `0x5` | XOR | `R[rd] = R[rs1] ^ R[rs2]` |
| `0x6` | SL | Logical left shift, as defined in Section 3.2 |
| `0x7` | SR | Sign-extended right shift, as defined in Section 3.2 |
| `0x8` | SRU | Zero-extended right shift, as defined in Section 3.2 |

The canonical NOP word is `16'h0000`. The register-format low three bits are
zero in supported instruction encodings.

### 2.2 Immediate and Memory Instructions

```text
15:12     11:9          8:6        5:0
opcode    rd or rs      rs1/base   signed immediate
```

| Opcode | Mnemonic | Function |
|---|---|---|
| `0x9` | ADDI | `R[rd] = R[rs1] + sext(imm6)` |
| `0xa` | LD | `R[rd] = memory[(R[base] + sext(offset6)) & 0xff]` |
| `0xb` | ST | `memory[(R[base] + sext(offset6)) & 0xff] = R[rs]` |

The immediate field is a signed six-bit two's-complement value in the range
-32 through 31. Sign-extend it to 16 bits before arithmetic. The register in
bits 11:9 of ST supplies the stored value; bits 8:6 supply the address base.
ST does not write a register.

### 2.3 Branch Instruction

```text
15:12     11:9     8:6      5:0
1100      000      rs1      signed offset
```

BZ tests whether `R[rs1]` equals zero. The only supported branch-condition
field is `000`. There are no jump, link, interrupt, exception or additional
branch-condition instructions in this system.

## 3. Arithmetic and Operand Functions

### 3.1 Arithmetic and Logic

ADD, SUB, ADDI and effective-address addition retain the low 16 result bits.
Overflow wraps modulo `2^16`; no flags or arithmetic exceptions are produced.
AND, OR and XOR operate independently on all sixteen bit positions.

The first operand comes from the encoded first source register. Register
arithmetic and logic use the encoded second source register. ADDI, LD and ST
use the sign-extended immediate for addition. The original register value for
ST remains the data to store, independently of address calculation.

### 3.2 Shift Operations

The full unsigned 16-bit value in `R[rs2]` is the shift amount b. It is not
masked to its low four or five bits. Let a be the 16-bit value in `R[rs1]`.

- SL retains the low sixteen bits of `a << b`. A count of 16 or greater
  produces zero.
- SR first forms a 32-bit value by concatenating sixteen copies of a's sign
  bit with a. It logically shifts that 32-bit value right by b and retains
  the low sixteen bits: `low16({{16{a[15]}}, a} >> b)`.
- SRU zero-extends a to 32 bits before logically shifting right by b and
  retaining the low sixteen bits: `low16({16'b0, a} >> b)`.

Both right shifts produce zero for b of 32 or greater. SR's explicit 32-bit
extension also determines its results for counts 16 through 31; for a negative
input it must not be replaced by an infinitely sign-extending shift for these
counts. For example, shifting `16'hfffd` by 17 with SR produces `16'h7fff`.
All three shifts return a when b is zero.

### 3.3 Result Selection and Dependencies

Arithmetic, logic, shift and ADDI instructions write their arithmetic result.
LD writes the data read at the effective address. NOP, ST and BZ do not write
a general-purpose register.

Instructions must use the architecturally latest preceding values, including
when the producer is immediately before a dependent instruction. This applies
to both arithmetic source operands, an address base, store data and a branch
condition. A later instruction must not overwrite an earlier instruction's
operands or result through improperly associated control information.

If execution is delayed, preserve the current fetch address until it can
advance and avoid losing or duplicating instruction effects. Invalid or empty
internal work must not write a register. A dependency on a discarded R0 write
must not change instruction results.

## 4. Program Counter and Branch Functions

For a BZ at address B, its branch target is:

`target = (B + 1 + sext(offset6)) & 0xff`.

The instruction at `(B+1) & 0xff` is the delay-slot instruction. It executes
exactly once whether or not the branch is taken. If the condition is true,
the next fetched instruction after that delay slot is the target. Otherwise
it is `(B+2) & 0xff`.

Both positive and negative offsets are supported. `BZ R0, offset` is an
unconditional branch because R0 always reads zero. Software does not place a
branch in a branch delay slot.

The externally visible PC follows this instruction-fetch path. A processor
may hold a fetch address for multiple clocks while resolving a dependency or
performing an operation. When the address changes, it advances to the next
address in the specified fetch order, without displaying a skipped instruction
as a speculative fetch. Timing differences from internal stalls are permitted.
While waiting for the next distinct fetch address, at most 32 non-reset
rising edges may leave PC unchanged; the advancing edge may follow those
wait edges on this self-contained memory system.

## 5. Instruction and Data Storage

### 5.1 Initial Program Contents

Instruction storage contains 256 16-bit words. Its initial contents are
provided by `program.hex`: exactly 256 hexadecimal words in increasing address
order, beginning at address zero. These initial program contents are part of
the system's memory-initialization input. Load them once at initialization;
reset restarts execution without erasing or replacing the program.

The memory's allocation, array name, hierarchy and loading implementation are
unconstrained. Instruction words are selected by the current PC and are
available without an additional externally visible memory transaction.

### 5.2 Data Memory

Data storage contains 256 independent 16-bit words. Effective-address
calculation is 16-bit addition, while only the low eight address bits select
the stored word. Addresses separated by 256 words therefore alias. Negative
six-bit offsets work through sign extension and the same low-bit selection.

A store updates the selected word on a rising clock edge. Reads provide the
current selected word, and LD must return that word when its register result
is committed. A later load after a completed store sees the stored value.
No store may change unrelated addresses as an architectural instruction effect.

Initial data-memory contents are unspecified. Software initializes a word
before depending on its value. Reset does not initialize the data array.

## 6. Reset and Restart

Asserting `rst` immediately sets PC to zero, independently of the clock.
Holding reset high keeps PC zero and clears the general-purpose register
state and in-flight register results. Allow at least two rising clock edges
with reset asserted to initialize all execution state.

After reset is released, fetch restarts at address zero, R1 through R7 begin
at zero and R0 remains the constant-zero register. Previously pending register
results must not reappear in the restarted program. Program contents remain
available. Data-memory words retain storage contents rather than receiving an
architectural reset value; restarted software initializes any word it needs.

Reset can be asserted during program execution. Outside reset, `pc` changes
only on rising clock edges and remains stable between those edges.
