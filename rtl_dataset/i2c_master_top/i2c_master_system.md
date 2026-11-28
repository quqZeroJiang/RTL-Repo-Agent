# Wishbone I2C Master System Design Specification

## 1. System Overview

`i2c_master_top` is a software-controlled I2C master with an 8-bit Wishbone Classic
register interface. Software configures the serial clock prescaler, enables
the controller, supplies transmit bytes, issues START, STOP, READ, WRITE and
ACK/NACK commands, reads received data and status, and acknowledges interrupts.

The controller performs byte transfers, generates the corresponding SCL/SDA
waveforms, observes the actual bus levels, and supports clock stretching,
multi-master clock synchronization, bus-busy detection and arbitration loss.
All synchronous operations use the rising edge of `wb_clk_i`.

## 2. Top-Level Interface

```verilog
module i2c_master_top #(
    parameter ARST_LVL = 1'b0
) (
    input        wb_clk_i,
    input        wb_rst_i,
    input        arst_i,
    input  [2:0] wb_adr_i,
    input  [7:0] wb_dat_i,
    output [7:0] wb_dat_o,
    input        wb_we_i,
    input        wb_stb_i,
    input        wb_cyc_i,
    output       wb_ack_o,
    output       wb_inta_o,
    input        scl_pad_i,
    output       scl_pad_o,
    output       scl_padoen_o,
    input        sda_pad_i,
    output       sda_pad_o,
    output       sda_padoen_o
);
```

| Signal | Direction | Width | Description |
|---|---|---:|---|
| `wb_clk_i` | Input | 1 | Wishbone and system clock |
| `wb_rst_i` | Input | 1 | Synchronous active-high reset |
| `arst_i` | Input | 1 | Asynchronous reset, active at `ARST_LVL` |
| `wb_adr_i` | Input | 3 | Byte register index |
| `wb_dat_i` | Input | 8 | Wishbone write data |
| `wb_dat_o` | Output | 8 | Registered Wishbone read data |
| `wb_we_i` | Input | 1 | Write access when high; read access when low |
| `wb_stb_i` | Input | 1 | Access strobe and controller selection |
| `wb_cyc_i` | Input | 1 | Valid Wishbone bus cycle |
| `wb_ack_o` | Output | 1 | Registered access acknowledgement |
| `wb_inta_o` | Output | 1 | Registered active-high interrupt request |
| `scl_pad_i` | Input | 1 | Actual external SCL bus level |
| `scl_pad_o` | Output | 1 | Constant-low SCL drive value |
| `scl_padoen_o` | Output | 1 | SCL output enable: 0 pulls low; 1 releases |
| `sda_pad_i` | Input | 1 | Actual external SDA bus level |
| `sda_pad_o` | Output | 1 | Constant-low SDA drive value |
| `sda_padoen_o` | Output | 1 | SDA output enable: 0 pulls low; 1 releases |

`ARST_LVL` selects the asynchronous reset polarity. Its default is `1'b0`,
giving an active-low asynchronous reset; `1'b1` selects active high.

## 3. Operation Flow

1. Configure the 16-bit prescaler while the controller is disabled.
2. Set EN and optionally IEN in the control register.
3. For a write, load the transmit register with an address or data byte.
4. Write a byte command, optionally requesting a preceding START or repeated
   START and a following STOP.
5. Transfer eight data bits and a ninth ACK/NACK bit. Receive data is available
   when a read completes.
6. Complete the command after the ACK/NACK phase, or after STOP if requested.
   Clear the active command bits and set the interrupt-pending flag.
7. Software reads status and acknowledges the interrupt with IACK. Additional
   byte commands may continue the same bus transaction without another START.

## 4. Functional Requirements

### 4.1 Wishbone Access

#### Access Timing

The registered acknowledgement follows:

`next_wb_ack_o = wb_cyc_i & wb_stb_i & ~wb_ack_o`.

A continuously asserted request therefore receives alternating high and low
acknowledge cycles. A register write occurs on a rising clock edge when
`wb_we_i` and the current `wb_ack_o` are high. The host holds the valid request,
address, write direction and write data through that edge.

`wb_dat_o` is updated on every rising clock edge according to `wb_adr_i`,
including when no read access is active. The host consumes the selected data
during an acknowledged read. Reads do not modify controller state.

#### Register Map

| Address | Read | Write | Reset |
|---|---|---|---|
| `0x0` | Prescale low byte | Prescale low byte | `0xff` |
| `0x1` | Prescale high byte | Prescale high byte | `0xff` |
| `0x2` | Control | Control | `0x00` |
| `0x3` | Receive data | Transmit data | `0x00` |
| `0x4` | Status | Command | `0x00` |
| `0x5` | Transmit data readback | No effect | `0x00` |
| `0x6` | Command readback | No effect | `0x00` |
| `0x7` | `0x00` | No effect | `0x00` |

`wb_adr_i` is a byte register index. Address `0x3` has separate read and write
meanings, as does address `0x4`. Addresses `0x5` and `0x6` provide readback of
the transmit and command values. Writing transmit data alone does not initiate
a serial transfer.

### 4.2 Configuration, Commands and Status

#### Prescaler and Control

The two prescale bytes form an unsigned 16-bit value P, with address `0x0`
holding bits 7:0 and address `0x1` holding bits 15:8. P determines the SCL bit
timing and the input-filter sampling interval described in Section 5.
Software configures P while the controller is disabled and changes enable
while idle; either reset remains valid during a transfer.

Control bit 7 is EN, the controller enable. Control bit 6 is IEN, the interrupt
output enable. Bits 5:0 have no operational effect but retain written values
for readback. A command write is accepted only when EN is set. Prescale,
control and transmit-data writes remain available while EN is clear.

#### Command Register

| Bit | Name | Function |
|---:|---|---|
| 7 | STA | Generate START or repeated START before a byte transfer |
| 6 | STO | Generate STOP after the byte, or request STOP alone |
| 5 | RD | Receive one byte |
| 4 | WR | Transmit one byte |
| 3 | ACK | Ninth bit after receiving: 0 sends ACK; 1 sends NACK |
| 2:1 | Reserved | Automatically return to zero |
| 0 | IACK | Clear the interrupt-pending flag; automatically returns to zero |

A read, write or STOP request launches an operation when the controller is
idle, provided the preceding completion pulse is not active. STA alone does
not launch an operation. When a launch is present, the selection priority is
STA, then RD, then WR, then STO. If both RD and WR are set, RD takes priority.
After a requested START completes, continue with a read when RD is set and
otherwise with a write. IACK can be written alone or with a serial command.

STO without STA, RD or WR requests a STOP without eight data clocks or an
ACK/NACK phase. With a byte operation, STO requests STOP after that byte's
acknowledgement phase. The host does not replace an outstanding serial
command or overwrite its transmit byte before completion.

On a clock with no qualified Wishbone write, bits 7:4 clear if the operation
completes or arbitration is lost, and bits 2:1 and IACK clear unconditionally.
ACK remains at its last written value until another command write or reset. A qualified Wishbone write
takes priority over automatic command-bit clearing in that clock cycle;
writes to other addresses leave the command register unchanged for that cycle.

For byte commands without STO, completion follows the ninth serial clock.
For commands with STO, completion follows the requested STOP condition.
STOP-only commands also generate a completion event.

#### Status Register

| Bit | Name | Function |
|---:|---|---|
| 7 | RxACK | Last sampled acknowledgement bit: 0 is ACK; 1 is NACK |
| 6 | BUSY | Observed bus occupied between START and STOP |
| 5 | AL | Latched arbitration loss |
| 4:2 | Reserved | Always zero |
| 1 | TIP | Read or write byte command in progress |
| 0 | IF | Latched command completion or arbitration loss |

RxACK captures the ninth-bit bus sample. It is principally meaningful after
writes, where the slave supplies that bit. Its value after reads does not
independently indicate successful reception.

TIP is the registered indication that RD or WR is active. It clears after
completion or arbitration loss clears the byte command. STOP-only need not
assert TIP; its completion is reported through IF.

BUSY is set by an observed START and cleared by an observed STOP. It represents
the shared bus, including external bus activity, rather than only the local
command. It remains set after a completed byte without STOP and may remain set
after local arbitration loss until another participant generates STOP.

AL is set when arbitration is lost and remains latched until a new STA command
is active or reset occurs. A newly detected arbitration loss has priority over
clearing the previous indication.

IF is set by command completion or arbitration loss and remains set until IACK
or reset. IACK takes priority if acknowledgement and a new completion coincide.

#### Interrupt Output

`wb_inta_o` is a registered indication of pending IF with IEN set. Completion
and arbitration loss set IF regardless of IEN. Enabling IEN while IF is pending
asserts the interrupt; clearing IEN masks the output without clearing IF.
Writing IACK clears IF and consequently deasserts the interrupt.

Each interrupt update uses the IF and IEN values stored before that rising
edge. IF, AL, RxACK and TIP are also registered; register updates do not
propagate through all status and interrupt calculations in the same edge.

### 4.3 Byte Transfer Functions

#### Transmit Data and Address Bytes

The host supplies each eight-bit byte through the transmit register. When an
address byte is transmitted, bit 0 selects the slave direction: 0 requests a
write to the slave and 1 requests a read from the slave. Address bytes and data
bytes follow the same hardware transmit sequence; slave addresses and higher
level transaction contents are supplied by software.

A write sequence performs these actions in order:

1. Load the transmit byte and initialize the three-bit remaining-bit count to 7
   when the command begins.
2. Generate START or repeated START if STA is set. After START completes,
   reload the byte and its count before proceeding to the selected transfer.
3. Transmit eight bits in MSB-first order. During each bit's SCL-low interval,
   pull SDA low for zero or release it for one.
4. Release SDA for the ninth clock so the slave can drive ACK or NACK.
5. Sample the ninth bit into RxACK.
6. Generate STOP if STO is set, then complete the command. Without STO,
   complete after the acknowledgement phase and retain the bus for a later
   byte command or STOP.

A slave NACK completes the byte and sets IF. NACK alone does not indicate
arbitration loss. If STO was requested, generate STOP even after NACK.

#### Receive Data and Master Acknowledgement

A read sequence performs these actions in order:

1. Generate START or repeated START if STA is set.
2. Release SDA for each of eight serial data clocks so the slave can drive it.
3. Sample SDA on the observed SCL rising edge, assembling the received byte
   in MSB-first order. Each new sample advances the accumulated data by one
   bit and inserts the sample into the least significant position.
4. On the ninth clock, drive SDA low when ACK=0 or release SDA when ACK=1.
5. Generate STOP if STO is set, then complete the command. Without STO,
   complete after the acknowledgement phase.

The complete received byte is available through address `0x3` by completion.
A following RD command can receive the next byte without another START.
Software normally sends NACK for the final byte before STOP. The ACK command
bit controls the master's transmitted acknowledgement; it is not a host-side
handshake input.

#### START, Repeated START and STOP

START is an SDA high-to-low transition while SCL is high. Establish released
SDA and SCL as needed, wait for actual SCL high, pull SDA low, and then pull
SCL low before transferring data.

Repeated START performs the same bus condition while a transaction is already
in progress, without an intervening STOP. It permits software to begin a new
address phase while retaining bus ownership.

STOP is an SDA low-to-high transition while SCL is high. Establish SDA low,
release SCL and wait for the line to become high, then release SDA. A STOP-only
command applies this sequence to a bus retained after an earlier byte.

#### Completion and Abort

Each byte operation transfers exactly eight data bits followed by one
acknowledgement bit. A data-bit completion advances the eight-bit shift
quantity and decrements the remaining-bit count. When that count is zero, the eighth bit has finished
and the acknowledgement phase follows. Each serial START, STOP, READ-bit or
WRITE-bit sequence produces a one-system-clock completion pulse before the
next sequence advances. Byte completion is a one-system-clock pulse after
the entire requested sequence, including STOP when requested. A completed
command must not start again solely because its software command bits have
not yet cleared.

Arbitration loss aborts the active byte, cancels further serial actions,
clears the active command, releases SCL and SDA, and sets AL and IF. No normal
byte-completion sequence or locally manufactured STOP follows that abort.
Either reset also aborts an operation and restores the reset state.

## 5. Timing and Reset

### 5.1 Open-Drain Signalling

`scl_pad_o` and `sda_pad_o` are always zero. The corresponding active-low output
enables select whether the controller pulls a line low or releases it. External
tri-state/open-drain buffers and pull-up resistors establish the physical bus
levels. Neither line is actively driven high.

All bus decisions use `scl_pad_i` and `sda_pad_i`. Releasing a line does not
guarantee that it becomes high: a slave or another master may hold it low.
Except during START or STOP, transmitted SDA remains stable over the SCL-high
sampling interval.

### 5.2 Prescaled Bit Timing

Serial timing uses `wb_clk_i` and a divider countdown loaded from P. On
reset, at a zero count, while EN is clear, or on a clock-synchronization
restart, reload P and assert the timing tick. This reload condition has
priority over a stretch wait. Otherwise, during a stretch wait, hold the
count and suppress the tick; without a wait, decrement the count and
suppress the tick. An uninterrupted countdown therefore produces a tick
every P+1 system clocks.

Serial command phases advance on the registered timing tick. A read bit
releases SDA, releases SCL for the high/sample interval, keeps the high
interval, and then pulls SCL low before completion. A write bit first sets
SDA to the transmitted value, releases SCL, checks arbitration during the
stable high phase, and then pulls SCL low before completion. START and STOP
use the ordered line changes described in Section 4.3. Changes of EN reload
the divider rather than defining a separate pause/resume protocol for a
partly executed command; software configures enable while idle.

Clock stretching, synchronization and filtered observation affect serial
phase progression. Completion follows the requested sequence and its actual
bus observations, rather than a separate arbitrary timeout.

### 5.3 Input Synchronization and Filtering

Capture externally observed SCL and SDA through two successive system-clock
samples before using them for bus control.
Filter short glitches so isolated samples do not create false START, STOP,
arbitration or receive-data events.

The filter sampling interval is derived from the prescaler as
`floor(P/4)+1` system-clock cycles. The stable bus level is the majority of
three successive synchronized samples. For samples a, b and c, the majority
function is `(a & b) | (a & c) | (b & c)`. The sampling countdown reloads
with `P >> 2` when it expires and decrements otherwise; reset or EN clear
clears that countdown. Reset initializes the three-sample filter histories,
filtered bus levels and their delayed edge-detection values to high.

Use the synchronized, filtered bus levels to detect SDA falling or rising
while SCL is high, update BUSY, detect SCL edges and sample receive data.
Capture the received bit on the rising edge of observed SCL.

### 5.4 Clock Stretching

When the controller releases SCL but the observed input remains low, wait for
the external line to become high before advancing the high/sample portion of
the serial operation. Register the wait when SCL is released but the filtered
line is still low, and retain it while that observed line remains low. Hold
normal divider progression during this wait, subject to the reload priority
in Section 5.2.

Resume after the slave or other participant releases SCL without dropping
or repeating a bit, sampling while the clock is still low, or creating a
false STOP. The same observed-clock rule applies to data, acknowledgement,
START and STOP sequences.

### 5.5 Multi-Master Clock Synchronization

If SCL falls externally while the controller has released it high, synchronize
the local clock progression to that falling edge. Restart the local low-period
timing from the prescale value so subsequent serial actions follow the shared
bus clock rather than the controller's requested SCL level.

### 5.6 Arbitration Loss

During the stable high phase of a transmitted data bit, compare the intended
released-one value against the observed SDA input. If SDA is low while the
controller is transmitting one, another participant has won arbitration.

Also treat an unexpected external STOP during an active serial operation as
arbitration loss, unless STOP is the operation currently requested by this
controller. Abort and release the bus as described in Section 4.3 under
Completion and Abort.

Do not interpret a slave's ACK after a transmitted byte, or slave-driven zero
data bits during a read, as arbitration loss. Arbitration checking applies to
the appropriate master-transmitted bit intervals. A later START command
clears the latched loss indication and allows a new transaction.

### 5.7 Reset Behavior

Asserting `wb_rst_i` resets the controller on a rising edge of `wb_clk_i`.
Asserting `arst_i` at its selected active level resets the controller without
requiring a clock edge.

Either reset aborts the active serial operation, releases SCL and SDA, clears
pending commands, receive/transfer data, acknowledge status, arbitration-loss
status, transfer-in-progress status, interrupt-pending status and interrupt
output. The prescaler resets to `16'hffff`; the control and transmit registers
reset to zero. The input-filter histories, filtered bus levels and delayed
filtered levels are initialized high; BUSY and the received-bit sample are cleared.
After reset, bus status follows newly observed external START and STOP events.

Wishbone acknowledge generation and registered read-data selection follow
Section 4.1. The acknowledgement and registered read-data calculations are
clocked independently of the controller reset; reset does not assign these two
outputs a controller reset value. Bus observation resumes from its reset
history and synchronized external inputs.
