"""Bounded, conservative SV expression interpreter. No Python eval or execution.

Only unsigned, known-width values are interpreted. Unsupported syntax, signed
operands and X/Z produce unknown, rather than optimistic hardware conclusions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Value:
    value: int
    width: int

    def bits(self):
        return format(self.value & ((1 << self.width) - 1), f'0{self.width}b')


TOKEN = re.compile(r"\s*(\d[\d_]*'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+|'[01xXzZ]|\d[\d_]*|[A-Za-z_$][\w$]*|===|!==|>>>|<<<|&&|\|\||==|!=|<=|>=|<<|>>|[{}\[\]():?,~!+*/%&|^<>-])")
PREC = {'||': 1, '&&': 2, '|': 3, '^': 4, '&': 5, '==': 6, '!=': 6,
        '===': 6, '!==': 6, '<': 7, '<=': 7, '>': 7, '>=': 7,
        '<<': 8, '>>': 8, '<<<': 8, '>>>': 8, '+': 9, '-': 9, '*': 10, '/': 10, '%': 10}


def evaluate(expression, values, widths=None, signed=(), context_width=None):
    """Return Value or None. Inputs are binary VCD strings or already typed Values."""
    try:
        # These combinations require additional SV self/context-determined
        # sizing rules. Preserve unknown until that interpretation is supported.
        if re.search(r'~[&|^]|\^~', expression):
            return None
        if re.search(r'===|!==|==|!=|<=|>=|[<>]', expression) and re.search(r'[+*/%-]', expression):
            return None
        return _Parser(expression, values, widths or {}, set(signed), context_width).run()
    except (ValueError, KeyError, IndexError, ZeroDivisionError, OverflowError, RecursionError):
        return None


def width_of(expression):
    if isinstance(expression, int):
        return expression if 0 < expression <= 65536 else None
    raw = str(expression).strip()
    match = re.fullmatch(r'\[?\s*(\d+)\s*:\s*(\d+)\s*\]?', raw)
    if match:
        return width_of(abs(int(match[1]) - int(match[2])) + 1)
    return width_of(int(raw)) if raw.isdigit() else None


class _Parser:
    def __init__(self, expr, values, widths, signed, context_width):
        self.tokens = []
        pos = 0
        while pos < len(expr.rstrip()):
            match = TOKEN.match(expr, pos)
            if not match:
                raise ValueError('unsupported token')
            self.tokens.append(match[1]); pos = match.end()
        if len(self.tokens) > 1024:
            raise ValueError('expression budget')
        self.i, self.values, self.widths, self.signed = 0, values, widths, signed
        self.context = context_width

    def take(self):
        token = self.tokens[self.i]; self.i += 1
        return token

    def peek(self):
        return self.tokens[self.i] if self.i < len(self.tokens) else ''

    def expect(self, token):
        if self.take() != token:
            raise ValueError('unexpected token')

    def val(self, value, width):
        if not width or width > 65536:
            raise ValueError('unresolved width')
        return Value(value & ((1 << width) - 1), width)

    def run(self):
        value = self.expr()
        if self.i != len(self.tokens):
            raise ValueError('unsupported expression suffix')
        return value

    def expr(self, minimum=0):
        left = self.atom()
        while self.peek() in PREC and PREC[self.peek()] >= minimum:
            op = self.take(); right = self.expr(PREC[op] + 1)
            a, b = left.value, right.value
            width = max(left.width, right.width, self.context or 0)
            if op in {'<<', '>>', '<<<', '>>>'}:
                width = max(left.width, self.context or 0)
                if b > 65536:
                    raise ValueError('shift budget')
            if op == '+': result = a + b
            elif op == '-': result = a - b
            elif op == '*': result = a * b
            elif op == '/': result = a // b
            elif op == '%': result = a % b
            elif op == '&': result = a & b
            elif op == '|': result = a | b
            elif op == '^': result = a ^ b
            elif op in {'<<', '<<<'}: result = a << b
            elif op in {'>>', '>>>'}: result = a >> b
            elif op == '&&': result, width = int(bool(a) and bool(b)), 1
            elif op == '||': result, width = int(bool(a) or bool(b)), 1
            elif op in {'==', '==='}: result, width = int(a == b), 1
            elif op in {'!=', '!=='}: result, width = int(a != b), 1
            elif op == '<': result, width = int(a < b), 1
            elif op == '>': result, width = int(a > b), 1
            elif op == '<=': result, width = int(a <= b), 1
            elif op == '>=': result, width = int(a >= b), 1
            else: raise ValueError('operator')
            left = self.val(result, width)
        if minimum == 0 and self.peek() == '?':
            self.take(); yes = self.expr(); self.expect(':'); no = self.expr()
            left = self.val((yes if left.value else no).value, max(yes.width, no.width, self.context or 0))
        return left

    def atom(self):
        token = self.take()
        if token in {'!', '~', '+', '-', '&', '|', '^'}:
            outer_context = self.context
            if token in {'!', '&', '|', '^'}:
                self.context = None
            operand = self.atom(); self.context = outer_context
            value, width = operand.value, operand.width
            if token == '!': value, width = int(not value), 1
            elif token == '~': value, width = ~value, max(width, self.context or 0)
            elif token == '-': value = -value
            elif token == '&': value, width = int(value == (1 << width) - 1), 1
            elif token == '|': value, width = int(bool(value)), 1
            elif token == '^': value, width = value.bit_count() % 2, 1
            result = self.val(value, width)
        elif token == '(':
            result = self.expr(); self.expect(')')
        elif token == '{':
            outer_context, self.context = self.context, None
            parts = [self.expr()]
            while self.peek() == ',':
                self.take(); parts.append(self.expr())
            self.expect('}')
            self.context = outer_context
            value, width = 0, 0
            for part in parts:
                value = (value << part.width) | part.value; width += part.width
            result = self.val(value, width)
        elif re.fullmatch(r'\d[\d_]*', token):
            # Unsized literals are signed in SV; accept nonnegative literals only
            # where unsigned context is unambiguous (all operands here unsigned).
            result = self.val(int(token.replace('_', '')), max(32, self.context or 0))
        elif "'" in token:
            if token in {"'0", "'1"}:
                width = self.context or 1
                result = self.val(0 if token == "'0" else (1 << width) - 1, width)
            else:
                match = re.fullmatch(r"(\d[\d_]*)'([bBoOdDhH])([0-9a-fA-F_]+)", token)
                if not match:
                    raise ValueError('unknown or signed literal')
                result = self.val(int(match[3].replace('_', ''), {'b':2, 'o':8, 'd':10, 'h':16}[match[2].lower()]), int(match[1].replace('_', '')))
        else:
            if token in self.signed:
                raise ValueError('signed operand')
            raw = self.values[token]
            if isinstance(raw, Value):
                result = raw
            else:
                if raw is None or not re.fullmatch('[01]+', raw):
                    raise ValueError('missing or four-state value')
                width = width_of(self.widths.get(token)) if token in self.widths else len(raw)
                result = self.val(int(raw, 2), width)
        while self.peek() == '[':
            self.take()
            # Only constant selects are supported.
            a = self.take()
            if not a.isdigit(): raise ValueError('dynamic select')
            high = low = int(a)
            if self.peek() == ':':
                self.take(); b = self.take()
                if not b.isdigit(): raise ValueError('dynamic select')
                low = int(b)
            self.expect(']')
            if high < low or high >= result.width: raise ValueError('select out of range')
            result = self.val(result.value >> low, high - low + 1)
        return result


def guards(expressions, values, widths=None, signed=()):
    if any('__unsupported_' in expr for expr in expressions):
        return None
    results = [evaluate(expr, values, widths, signed) for expr in expressions]
    if any(value is not None and not value.value for value in results):
        return False
    return None if any(value is None for value in results) else True
