"""AST-derived wiring facts shared by the stored KG and revision-local debug views.

This is a source index, not an elaborator. Unsupported elaboration is retained
as a diagnostic instead of inventing a hierarchy or silently dropping a wire.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def walk(node):
    yield node
    for child in node.named_children:
        yield from walk(child)


def text(source, node):
    return source[node.start_byte:node.end_byte].decode('utf-8', 'replace')


def names(source, node):
    return sorted({text(source, n) for n in walk(node)
                   if n.type in {'simple_identifier', 'escaped_identifier'}})


def enclosing(node, types):
    parent = node.parent
    while parent is not None:
        if parent.type in types:
            return parent
        parent = parent.parent
    return None


def ports_for_module(source, module):
    """Preserve header order, including non-ANSI and inherited ANSI types."""
    ports, inherited = [], {'dir': 'unknown', 'width_expr': '1', 'signed': False}
    ansi = [n for n in walk(module) if n.type == 'ansi_port_declaration']
    for node in ansi:
        raw = text(source, node)
        direction = re.match(r'\s*(input|output|inout)\b', raw)
        if direction:
            width = re.search(r'\[[^\]]+\]', raw)
            inherited = {'dir': direction[1], 'width_expr': width[0] if width else '1',
                         'signed': bool(re.search(r'\bsigned\b', raw))}
        ident = next((n for n in walk(node) if n.type == 'port_identifier'), None)
        if ident is not None:
            ports.append((text(source, ident), {**inherited, 'ordinal': len(ports),
                          'sl': node.start_point[0] + 1, 'el': node.end_point[0] + 1}))
    if ports:
        return ports
    header = next((n for n in module.named_children if n.type == 'module_nonansi_header'), None)
    if header is None:
        return []
    declarations = {}
    for node in walk(module):
        if node.type not in {'input_declaration', 'output_declaration', 'inout_declaration'}:
            continue
        raw = text(source, node)
        width = re.search(r'\[[^\]]+\]', raw)
        attrs = {'dir': node.type.split('_')[0], 'width_expr': width[0] if width else '1',
                 'signed': bool(re.search(r'\bsigned\b', raw)),
                 'sl': node.start_point[0] + 1, 'el': node.end_point[0] + 1}
        for ident in walk(node):
            if ident.type == 'port_identifier':
                declarations[text(source, ident)] = attrs
    for node in walk(header):
        if node.type == 'port_identifier':
            name = text(source, node)
            ports.append((name, {**declarations.get(name, inherited), 'ordinal': len(ports)}))
    return ports


def instances_for_module(source, module):
    instances = []
    for declaration in walk(module):
        # The Verilog grammar has an unresolved module/program/interface
        # instantiation ambiguity. Resolve the reference against definitions later.
        if declaration.type not in {'module_instantiation', 'program_instantiation', 'interface_instantiation', 'checker_instantiation'}:
            continue
        ref = next((n for n in declaration.named_children if n.type in {'simple_identifier', 'module_identifier', 'program_identifier', 'interface_identifier', 'checker_identifier'}), None)
        if ref is None:
            continue
        instance_nodes = [n for n in declaration.named_children if n.type == 'hierarchical_instance']
        if declaration.type == 'checker_instantiation':
            instance_nodes = [declaration]
        for node in instance_nodes:
            name_node = next((n for n in walk(node) if n.type == 'instance_identifier'), None)
            if name_node is None:
                continue
            reasons = []
            if any(n.type == 'unpacked_dimension' for n in walk(node)):
                reasons.append('instance_array_requires_elaboration')
            if enclosing(declaration, {'loop_generate_construct', 'if_generate_construct', 'case_generate_construct', 'generate_region'}):
                reasons.append('generate_requires_elaboration')
            if any(n.type == 'parameter_value_assignment' for n in declaration.named_children):
                reasons.append('parameter_override_requires_elaboration')
            connections = []
            connection_list = next((n for n in node.named_children if n.type == 'list_of_port_connections'), None)
            if connection_list:
                for ordinal, conn in enumerate(connection_list.named_children):
                    if conn.type not in {'named_port_connection', 'ordered_port_connection'}:
                        reasons.append('unsupported_port_connection')
                        continue
                    formal = next((n for n in conn.named_children if n.type == 'port_identifier'), None)
                    expr = next((n for n in conn.named_children if n.type == 'expression'), None)
                    raw = text(source, expr) if expr else ''
                    # .port (implicit connection) is distinct from .port().
                    if formal is not None and expr is None and '(' not in text(source, conn):
                        raw = text(source, formal)
                    connections.append({'p': text(source, formal) if formal else f'$pos{ordinal}',
                        'by': 'named' if formal else 'positional', 'ord': ordinal,
                        'x': raw, 'references': names(source, expr) if expr else ([raw] if raw else []),
                        'sl': conn.start_point[0] + 1, 'el': conn.end_point[0] + 1})
            elif declaration.type == 'checker_instantiation':
                children = list(declaration.named_children)
                # A single ordered connection is also parsed as a checker by
                # this grammar. Module definitions resolve that ambiguity later.
                ordered = not any(c.type == 'formal_port_identifier' for c in children)
                for i, formal in enumerate(children):
                    if ordered and formal.type in {'property_expr', 'sequence_expr', 'expression'}:
                        connections.append({'p': f'$pos{len(connections)}', 'by': 'positional',
                            'ord': len(connections), 'x': text(source, formal),
                            'references': names(source, formal),
                            'sl': formal.start_point[0] + 1, 'el': formal.end_point[0] + 1})
                        continue
                    if formal.type != 'formal_port_identifier':
                        continue
                    expr = children[i + 1] if i + 1 < len(children) and children[i + 1].type in {'property_expr', 'sequence_expr', 'expression'} else None
                    raw = text(source, expr) if expr else ''
                    connections.append({'p': text(source, formal), 'by': 'named', 'ord': len(connections),
                        'x': raw, 'references': names(source, expr) if expr else [],
                        'sl': formal.start_point[0] + 1, 'el': (expr or formal).end_point[0] + 1})
            instances.append({'name': text(source, name_node), 'module_ref': text(source, ref),
                'sl': node.start_point[0] + 1, 'el': node.end_point[0] + 1,
                'resolution_status': 'unresolved' if reasons else 'resolved',
                'diagnostics': reasons, 'connections': connections})
    return instances


def parse_modules(code):
    from zerorepo.rtl_impl.debug_agent.trace_slicer import _get_ts_parser
    source = code.encode()
    tree = _get_ts_parser().parse(source)
    result = []
    for node in tree.root_node.named_children:
        if node.type != 'module_declaration':
            continue
        header = next((n for n in node.named_children if n.type == 'module_header'), None)
        ident = next((n for n in walk(header) if n.type == 'simple_identifier'), None) if header else None
        if ident is None:
            continue
        diagnostics = []
        if node.has_error:
            diagnostics.append('ast_incomplete')
        if any(n.type == 'loop_statement' for n in walk(node)):
            diagnostics.append('procedural_loop_requires_elaboration')
        if any(n.type == 'variable_decl_assignment' and len(n.named_children) > 1 for n in walk(node)):
            diagnostics.append('variable_initialization_requires_semantic_review')
        if '`' in code:
            diagnostics.append('preprocessor_requires_elaboration')
        result.append({'name': text(source, ident), 'sl': node.start_point[0] + 1,
            'el': node.end_point[0] + 1, 'code': text(source, node),
            'ports': ports_for_module(source, node), 'instances': instances_for_module(source, node),
            'diagnostics': diagnostics})
    return result


@dataclass
class StructureIndex:
    root: Path
    top: str
    modules: dict[str, dict] = field(default_factory=dict)
    hierarchy: dict[str, dict] = field(default_factory=dict)
    diagnostics: list[dict] = field(default_factory=list)
    revision: str = ''
    structure_source: str = 'revision_local_ast'

    @classmethod
    def build(cls, root: Path, top: str):
        from zerorepo.rtl_impl.debug_agent.trace_slicer import parse_rtl_blocks, parse_rtl_assignments
        index = cls(root.resolve(), top)
        manifest = []
        duplicates = set()
        for path in sorted(root.rglob('*')):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in {'.v', '.sv'}:
                continue
            code = path.read_text(encoding='utf-8', errors='replace')
            manifest.append((path.relative_to(root).as_posix(), hashlib.sha256(code.encode()).hexdigest()))
            try:
                modules = parse_modules(code)
            except Exception as exc:
                index.diagnostics.append({'source_path': str(path), 'reason': f'ast_unavailable: {exc}'})
                continue
            for module in modules:
                name = module['name']
                if name in index.modules:
                    duplicates.add(name)
                    index.diagnostics.append({'source_path': str(path), 'module': name, 'reason': 'duplicate_module_definition'})
                    continue
                module['source_path'] = str(path.resolve())
                module['blocks'] = parse_rtl_blocks(module['code'])
                module['assignments'] = parse_rtl_assignments(module['code'], module['blocks'])
                module['widths'], module['signed'] = {}, set()
                # Use AST declarations so commas and inherited port types are preserved.
                for pname, attrs in module['ports']:
                    module['widths'][pname] = attrs['width_expr']
                    if attrs.get('signed'):
                        module['signed'].add(pname)
                source = module['code'].encode()
                from zerorepo.rtl_impl.debug_agent.trace_slicer import _get_ts_parser
                tree = _get_ts_parser().parse(source)
                for decl in walk(tree.root_node):
                    if decl.type not in {'net_declaration', 'data_declaration'}:
                        continue
                    raw = text(source, decl)
                    width = re.search(r'\[[^\]]+\]', raw)
                    for item in walk(decl):
                        if item.type in {'net_decl_assignment', 'variable_decl_assignment'}:
                            ident = next((n for n in item.named_children if n.type == 'simple_identifier'), None)
                            if ident:
                                signal = text(source, ident)
                                module['widths'][signal] = width[0] if width else '1'
                                if re.search(r'\bsigned\b', raw):
                                    module['signed'].add(signal)
                index.modules[name] = module
        for name in duplicates:
            index.modules.pop(name, None)
        index.revision = hashlib.sha256(repr(manifest).encode()).hexdigest()
        index._expand('', top, (), None)
        return index

    def _expand(self, path, module_name, ancestors, instance):
        self.hierarchy[path] = {'module': module_name, 'instance': instance}
        if module_name in ancestors or len(ancestors) >= 64:
            self.diagnostics.append({'hierarchy_path': path, 'reason': 'recursive_or_excessive_hierarchy'})
            return
        module = self.modules.get(module_name)
        if module is None:
            self.diagnostics.append({'hierarchy_path': path, 'module': module_name, 'reason': 'module_definition_unresolved'})
            return
        for inst in module['instances']:
            child = f'{path}.{inst["name"]}'.lstrip('.')
            if inst['resolution_status'] != 'resolved':
                self.diagnostics.append({'hierarchy_path': child, 'source_path': module['source_path'],
                                         'reason': ', '.join(inst['diagnostics'])})
                continue
            self._expand(child, inst['module_ref'], (*ancestors, module_name), inst)

    def connections(self, parent_module, instance):
        from zerorepo.rtl_impl.debug_agent.expressions import width_of
        child = self.modules.get(instance['module_ref'])
        ports = child['ports'] if child else []
        by_name = dict(ports)
        rows = []
        for connection in instance['connections']:
            row = dict(connection)
            if row['by'] == 'positional' and row['ord'] < len(ports):
                row['p'] = ports[row['ord']][0]
            attrs = by_name.get(row['p'], {})
            resolved = bool(attrs and instance['resolution_status'] == 'resolved' and width_of(attrs.get('width_expr')))
            row.update(direction=attrs.get('dir', 'unknown'), width=attrs.get('width_expr', ''),
                       resolution_status='resolved' if resolved else 'unresolved')
            if attrs and not width_of(attrs.get('width_expr')):
                row['diagnostics'] = ['port_width_requires_elaboration']
            rows.append(row)
        return rows

    def query(self, query_type, module_name, signal_name=None, instance_name=None):
        """The same fixed query surface for a candidate's private graph overlay."""
        module = self.modules.get(module_name)
        if not module:
            return {'rows': [], 'diagnostics': self.diagnostics}
        if query_type == 'module_interface':
            rows = [{'module': module_name, 'module_path': module['source_path'],
                     'ports': [{'name': name, 'attrs': attrs, 'path': module['source_path']} for name, attrs in module['ports']]}]
        elif query_type in {'module_instances', 'instance_connections'}:
            rows = []
            for inst in module['instances']:
                if instance_name and inst['name'] != instance_name:
                    continue
                rows.append({'parent_module': module_name, 'instance_name': inst['name'],
                    'child_module': inst['module_ref'], 'source_path': module['source_path'],
                    'instance_path': module['source_path'], 'instance_start_line': inst['sl'],
                    'instance_end_line': inst['el'], 'resolution_status': inst['resolution_status'],
                    'normalized_connections': self.connections(module_name, inst)})
        elif query_type == 'signal_drivers':
            drivers = []
            block_map = {block.id: block for block in module['blocks']}
            for assignment in module['assignments']:
                if assignment.lhs == signal_name:
                    block = block_map[assignment.block_id]
                    drivers.append({'kind': 'Assign' if block.kind == 'assign' else 'AlwaysBlock',
                        'path': module['source_path'], 'sl': block.start_line + module['sl'] - 1,
                        'el': block.end_line + module['sl'] - 1})
            rows = [{'module': module_name, 'signal_name': signal_name, 'drivers': drivers}]
        else:
            raise ValueError('Unsupported query type')
        return {'rows': rows}

    def bind_accepted_graph(self, rows):
        """Use stored wiring only when it matches this exact source revision.

        Local AST remains the source of statement semantics and the fallback for
        older/incomplete graph snapshots. No database write is performed here.
        """
        import json
        bound = 0
        for row in rows:
            module = self.modules.get(row.get('module'))
            if not module or row.get('code_hash') != hashlib.sha1(module['code'].encode()).hexdigest():
                continue
            restored = []
            for item in row.get('instances') or []:
                node = item.get('instance') or {}
                if not node.get('name'): continue
                attrs = node.get('attrs') or {}
                if isinstance(attrs, str):
                    try: attrs = json.loads(attrs)
                    except ValueError: attrs = {}
                restored.append({'name': node['name'], 'module_ref': attrs.get('module_ref'),
                    'sl': node.get('sl'), 'el': node.get('el'),
                    'resolution_status': attrs.get('resolution_status', 'unresolved'),
                    'diagnostics': attrs.get('diagnostics', []),
                    'connections': sorted(item.get('connections') or [], key=lambda c: c.get('ord', 0))})
            original = {inst['name']: inst for inst in module['instances']}
            if set(original) != {inst['name'] for inst in restored}:
                continue
            valid = True
            for inst in restored:
                expected = self.connections(module['name'], original[inst['name']])
                expected_key = sorted((c['p'], c['x'], tuple(c['references'])) for c in expected)
                stored_key = sorted((c.get('p'), c.get('x'), tuple(c.get('references', []))) for c in inst['connections'])
                if inst['module_ref'] != original[inst['name']]['module_ref'] or expected_key != stored_key:
                    valid = False
            if valid:
                module['instances'] = restored
                module['structure_source'] = 'accepted_kg'
                bound += 1
        self.structure_source = 'accepted_kg' if bound == len(self.modules) and bound else 'kg_and_revision_local_ast' if bound else 'revision_local_ast'
        if bound:
            self.hierarchy = {}
            self._expand('', self.top, (), None)

    def bind_service(self, kg):
        if kg is None or not hasattr(kg, 'repo_uid') or not getattr(kg, 'is_enabled', lambda: False)():
            return
        try:
            snapshot = kg.query('''
                MATCH (m:Module {repo_uid: $repo_uid})
                OPTIONAL MATCH (m)-[:INSTANTIATES]->(i:Instance)
                RETURN m.name AS module, m.h AS code_hash,
                       collect(DISTINCT {instance: properties(i),
                         connections: [(i)-[c:CONNECTS]->() | properties(c)]}) AS instances
                ''', {'repo_uid': kg.repo_uid}, limit=10000)
            self.bind_accepted_graph(snapshot.get('rows', []))
        except Exception as exc:
            self.diagnostics.append({'reason': f'accepted_kg_unavailable: {exc}'})
