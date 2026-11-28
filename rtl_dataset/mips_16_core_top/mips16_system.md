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

Instruction processing uses a classic five-stage static pipeline: fetching an
instruction, decoding it and reading operands, executing the operation,
accessing data memory, and writing back the result. Independent instructions
can enter the pipeline on successive clocks. Without dependency stalls, an
instruction fetched on a rising edge completes its register write, if any,
on the fourth subsequent rising edge. Pipeline stages overlap; a single-cycle
instruction implementation does not satisfy this timing requirement.

Read-after-write dependencies are resolved by holding fetch and decode until
the producing instruction has completed write-back. Operand forwarding and
bypassing are not supported.

## 2. Top-Level Interface

| Signal | Direction | Width | Description |
|---|---|---:|---|
| `clk` | Input | 1 | Rising-edge system clock |
| `rst` | Input | 1 | Active-high reset; PC reset is asynchronous |
| `pc` | Output | 8 | Current instruction fetch address, in 16-bit words |

The program counter is an instruction address, not a byte address or a retired
instruction counter. Arithmetic state and memory are contained within the system.

## 3. Operation Flow

1. Use the current PC to select a 16-bit instruction asynchronously.
2. On an enabled rising edge, capture that instruction for decoding and
   advance PC sequentially or to the branch target. A dependency hold retains
   both the fetch address and the decoded instruction.
3. Decode the stored instruction, read its two register operands
   asynchronously, and determine operation, immediate, store, write-back
   and branch behavior. Capture the decoded execution information on the
   following edge; insert a bubble instead when a dependency requires a hold.
4. Compute the 16-bit arithmetic, logic, shift or effective-address result
   from the captured operands, then register it with the associated store
   and write-back information on the next edge.
5. Use the captured effective address for data-memory access. Stores write
   on a rising edge; reads are asynchronous. Register both the arithmetic
   and memory-read results with their write-back information on that edge.
6. Select the arithmetic or load result combinationally. When write-back is
   enabled, write the selected value into the destination register on the
   next rising edge.

Older instructions continue through execution, memory access and write-back
while fetch and decode are held. The branch decision is made during decode,
with one instruction already fetched for its delay slot.

## 4. Functional Requirements

### 4.1 Architectural State

The architectural registers R0 through R7 contain 16-bit values. R0 always
reads as zero. Writing R0 has no software-visible effect, and an apparent
dependency on R0 must not prevent progress. R1 through R7 retain written values
until a later write or reset. Register writes occur in program order.

The PC selects one of 256 instruction words. Sequential execution increments
PC by one, wrapping from 255 to zero. A data-memory word is 16 bits, and data
memory addresses also select words without byte scaling or alignment checks.

### 4.2 Instruction Encoding

All instructions are 16-bit words. Bits 15:12 select the opcode. Register
numbers are three bits and name R0 through R7.

#### Register Instructions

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
| `0x6` | SL | Logical left shift, as defined in Section 4.3 under Shift Operations |
| `0x7` | SR | Sign-extended right shift, as defined in Section 4.3 under Shift Operations |
| `0x8` | SRU | Zero-extended right shift, as defined in Section 4.3 under Shift Operations |

The canonical NOP word is `16'h0000`. The register-format low three bits are
zero in supported instruction encodings.

#### Immediate and Memory Instructions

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

#### Branch Instruction

```text
15:12     11:9     8:6      5:0
1100      000      rs1      signed offset
```

BZ tests whether `R[rs1]` equals zero. The only supported branch-condition
field is `000`. There are no jump, link, interrupt, exception or additional
branch-condition instructions in this system.

### 4.3 Arithmetic and Operand Functions

#### Arithmetic and Logic

ADD, SUB, ADDI and effective-address addition retain the low 16 result bits.
Overflow wraps modulo `2^16`; no flags or arithmetic exceptions are produced.
The arithmetic and logic computation is combinational on the captured
16-bit operands; its result is registered for subsequent memory access.
An operation with no arithmetic result requirement may leave that unused
result unspecified, while its architectural write controls remain disabled.
AND, OR and XOR operate independently on all sixteen bit positions.

The first operand comes from the encoded first source register. Register
arithmetic and logic use the encoded second source register. ADDI, LD and ST
use the sign-extended immediate for addition. The original register value for
ST remains the data to store, independently of address calculation.

#### Shift Operations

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

#### Result Selection and Dependencies

Arithmetic, logic, shift and ADDI instructions write their arithmetic result.
LD writes the data read at the effective address. NOP, ST and BZ do not write
a general-purpose register.

Instructions must use the architecturally latest preceding values, including
when the producer is immediately before a dependent instruction. This applies
to both arithmetic source operands, an address base, store data and a branch
condition. A later instruction must not overwrite an earlier instruction's
operands or result through improperly associated control information.

Before a decoded instruction advances, compare each nonzero source-register
number with the destination-register numbers carried by the three older
instructions in execution, memory access and write-back. A match holds the
fetch address and the decoded instruction. R0 sources do not create a hazard.
The first source is instruction bits 8:6. The second source is unused for NOP,
ADDI, LD and BZ, bits 11:9 for ST, and bits 5:3 for register operations.
The downstream dependency tag is instruction bits 11:9; a bubble carries zero.
For ST this field names its data source, but ST still does not write a register.

While fetch and decode are held, insert an invalid operation into execution
and let older instructions continue toward completion. A bubble uses NOP
behavior with no register write, no store and no destination dependency.
Capture operands from the register file when decoding advances, and keep the
operands,
operation and destination associated while they traverse the pipeline.

A value written back on a rising edge becomes usable by decode on the next
rising edge. For example, an ADDI immediately followed by an instruction that
reads its result holds the fetch address for three clocks while that result
passes through execution, memory access and write-back. A dependent instruction
must neither advance early using a forwarded value nor remain held after the
last matching dependency has completed.

### 4.4 Program Counter and Branch Functions

For a BZ at address B, its branch target is:

`target = (B + 1 + sext(offset6)) & 0xff`.

The instruction at `(B+1) & 0xff` is the delay-slot instruction. It executes
exactly once whether or not the branch is taken. If the condition is true,
the next fetched instruction after that delay slot is the target. Otherwise
it is `(B+2) & 0xff`.

Both positive and negative offsets are supported. `BZ R0, offset` is an
unconditional branch because R0 always reads zero.

At each rising edge, fetch and decode advance together if no dependency
requires a hold. Normally the fetch address increases by one. A taken branch
is resolved from the decoded instruction and the register-file value; the
current fetch address already names its delay slot. On that edge the signed
branch offset is added to the current fetch address instead of incrementing it.
A dependency hold keeps both the fetch address and the decoded instruction
unchanged, including while a branch is waiting for its condition operand.

Pipeline startup, dependency holds and branch timing follow these rules on
every clock. Arbitrary extra stalls or collapsing the pipeline into a different
execution latency are not permitted.

### 4.5 Instruction and Data Storage

#### Initial Program Contents

Instruction storage contains 256 16-bit words and provides asynchronous
selection by the current fetch address. Initial program contents are supplied
in `program.hex`, exactly 256 hexadecimal words in increasing address order.
Load this image once at simulation initialization. The storage hierarchy,
array name and internal loading code are not prescribed. Reset restarts
execution without erasing or reloading the image. Do not substitute a built-in
program for the supplied contents or add an extra fetch-memory latency.

#### Data Memory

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

## 5. Timing and Reset

Asserting `rst` immediately sets PC to zero, independently of the clock.
Holding reset high keeps PC zero. Reset clears the general-purpose register
state, the stored decode instruction, decoded execution information, and the
registered execution/memory/write-back results and controls. Registered
execution and memory results clear on rising clock edges with reset high;
reset takes priority over normal advancement and register writes.

After reset is released, fetch restarts at address zero, R1 through R7 begin
at zero and R0 remains the constant-zero register. Previously pending register
results must not reappear in the restarted program. Program contents remain
available. Data-memory words retain storage contents rather than receiving an
architectural reset value; restarted software initializes any word it needs.

Reset can be asserted during program execution. Outside reset, `pc` changes
only on rising clock edges and remains stable between those edges.
