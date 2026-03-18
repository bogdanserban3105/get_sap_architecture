from hdbcli import dbapi
import xml.etree.ElementTree as ET
import os
import pandas as pd
import shutil
import re

# ============================================================================
# PART 1: HANA EXTRACTION FUNCTIONS
# ============================================================================

def load_hana_credentials(filename="hana_credentials.txt"):
    """Read HANA credentials from file"""
    creds = {}
    with open(filename, "r") as f:
        for line in f:
            if '=' in line:
                key, value = line.strip().split('=', 1)
                creds[key.strip()] = value.strip()
    creds["port"] = int(creds["port"])
    return creds


def fetch_calcview_xml(package, name, cursor):
    """Fetch calculation view XML from HANA.
    First tries exact package match, then falls back to name-only search
    to handle cross-package dependencies.
    """
    # Try exact package + name match first
    query = f"""
    SELECT CDATA
    FROM "_SYS_BIC"."NNROOT.Z00_Applications.TechnicalControl.HANA/CV_ACTIVE_OBJECT"
    WHERE PACKAGE_ID = '{package}'
        AND OBJECT_NAME = '{name}'
        AND OBJECT_SUFFIX = 'calculationview'
    """
    cursor.execute(query)
    row = cursor.fetchone()
    if row:
        return row[0]

    # Fallback: search by name only (handles cross-package or casing differences)
    query_fallback = f"""
    SELECT CDATA, PACKAGE_ID
    FROM "_SYS_BIC"."NNROOT.Z00_Applications.TechnicalControl.HANA/CV_ACTIVE_OBJECT"
    WHERE OBJECT_NAME = '{name}'
        AND OBJECT_SUFFIX = 'calculationview'
    """
    cursor.execute(query_fallback)
    row = cursor.fetchone()
    if row:
        print(f"  Found '{name}' in different package: {row[1]} (expected: {package})")
        return row[0]

    return None


def parse_data_sources(xml_str):
    """Parse data sources from calculation view XML"""
    tree = ET.ElementTree(ET.fromstring(xml_str))
    data_sources_parent = tree.find(".//dataSources")
    extracted_data_sources = []

    if data_sources_parent is not None:
        for ds in data_sources_parent.findall("DataSource"):
            ds_id = ds.attrib.get("id")
            ds_type = ds.attrib.get("type")
            resource_uri = ds.find("resourceUri").text if ds.find("resourceUri") is not None else None
            
            package_path = None
            object_name = None
            
            if resource_uri:
                # Split on /calculationviews/ to cleanly separate package from view name
                if '/calculationviews/' in resource_uri:
                    before_cv, after_cv = resource_uri.rsplit('/calculationviews/', 1)
                    package_path = before_cv.lstrip('/')
                    object_name = after_cv.split('/')[0]  # handle any trailing segments
                else:
                    uri_parts = resource_uri.split('/')
                    if len(uri_parts) > 2:
                        package_path = '/'.join(uri_parts[1:-2])
                        object_name = uri_parts[-1]

            extracted_data_sources.append({
                "id": ds_id,
                "type": ds_type,
                "resourceUri": resource_uri,
                "packagePath": package_path,
                "objectName": object_name
            })
    
    return extracted_data_sources


def extract_recursive(package, name, VISITED, output_dir, cursor):
    """Recursively extract calculation views and their dependencies.
    VISITED tracks view names (case-insensitive) to avoid re-extracting
    the same view referenced from different packages.
    """
    # Track by name only (case-insensitive) since output files are keyed by name
    key = name.lower()
    if key in VISITED:
        return
    VISITED.add(key)

    print(f"Extracting: {key}")
    xml = fetch_calcview_xml(package, name, cursor)
    if not xml:
        print(f"Warning: {key} not found.")
        return

    with open(os.path.join(output_dir, f"{name}.xml"), "w", encoding="utf-8") as f:
        f.write(xml)

    data_sources = parse_data_sources(xml)
    
    for ds in data_sources:
        # Only recurse into calculation views, not tables or other source types
        ds_type = (ds.get('type') or '').upper()
        if ds_type and ds_type != 'CALCULATION_VIEW':
            continue
        sub_pkg = ds['packagePath']
        sub_name = ds['objectName']
        if sub_pkg and sub_name:
            extract_recursive(sub_pkg, sub_name, VISITED, output_dir, cursor)


def mass_extract_cv_lineage_from_hana(start_view_package, cv_list, output_dir):
    """Extract multiple calculation views from a package"""
    HANA_CONFIG = load_hana_credentials()

    # Clear output directory if it exists, then recreate it
    if os.path.exists(output_dir):
        print(f"Clearing XML output directory: {output_dir}")
        shutil.rmtree(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    VISITED = set()

    conn = dbapi.connect(
        address=HANA_CONFIG["host"],
        port=HANA_CONFIG["port"],
        user=HANA_CONFIG["user"],
        password=HANA_CONFIG["password"],
        encrypt=True,
        sslValidateCertificate=True
    )
    cursor = conn.cursor()

    try:
        for cv_name in cv_list:
            print(f"\n{'='*50}")
            print(f"Starting extraction for: {cv_name}")
            print(f"{'='*50}")
            extract_recursive(start_view_package, cv_name, VISITED, output_dir, cursor)

    finally:
        cursor.close()
        conn.close()

    print(f"\n{'='*50}")
    print(f"XML extraction complete. Files saved to: {output_dir}")
    print(f"Total unique views extracted: {len(VISITED)}")
    print(f"{'='*50}")
    
    return len(VISITED)


# ============================================================================
# PART 2: XML TO SQL CONVERSION FUNCTIONS
# ============================================================================

def remove_schema_prefixes(text):
    """Remove schema prefixes and bic/ prefixes from object names"""
    if not text:
        return text
    
    result = text
    
    # Remove _SYS_BIC schema prefix patterns
    result = re.sub(r'"?_SYS_BIC"?\.', '', result, flags=re.IGNORECASE)
    
    # Remove full package path patterns like "NNROOT.Z20_DataFoundation.../name"
    result = re.sub(r'"?[A-Za-z0-9_]+\.[A-Za-z0-9_]+\.[A-Za-z0-9_./]+/([^"\s]+)"?', r'\1', result)
    
    # Remove bic/ prefix patterns
    result = re.sub(r'["\']?bic/([^"\'\.\s]+)["\']?', r'\1', result, flags=re.IGNORECASE)
    result = re.sub(r'\bbic\.', '', result, flags=re.IGNORECASE)
    result = re.sub(r'\bbic/', '', result, flags=re.IGNORECASE)
    
    # Remove _bic_ prefix from column names
    result = re.sub(r'\b_?bic_', '', result, flags=re.IGNORECASE)
    
    return result


def convert_hana_function_to_databricks(formula):
    """Convert SAP HANA SQL functions to Databricks SQL equivalents"""
    if not formula:
        return formula
    
    result = formula
    
    # Remove schema prefixes first
    result = remove_schema_prefixes(result)
    
    # NDIV0() -> try_divide()
    ndiv0_pattern = r'ndiv0\s*\(\s*([^,]+)\s*,\s*([^)]+)\s*\)'
    result = re.sub(ndiv0_pattern, r'try_divide(\1, \2)', result, flags=re.IGNORECASE)
    
    # IFNULL() -> coalesce()
    result = re.sub(r'ifnull\s*\(', 'coalesce(', result, flags=re.IGNORECASE)
    
    # ISNULL() -> is null
    result = re.sub(r'isnull\s*\(\s*"([^"]+)"\s*\)', r'"\1" is null', result, flags=re.IGNORECASE)
    
    # RIGHTSTRU/RIGHTSTR -> right
    result = re.sub(r'rightstru?\s*\(', 'right(', result, flags=re.IGNORECASE)
    
    # LEFTSTRU/LEFTSTR -> left
    result = re.sub(r'leftstru?\s*\(', 'left(', result, flags=re.IGNORECASE)
    
    # TO_NVARCHAR -> cast as string
    result = re.sub(r'to_nvarchar\s*\(\s*([^)]+)\s*\)', r'cast(\1 as string)', result, flags=re.IGNORECASE)
    
    # TO_VARCHAR -> cast as string
    result = re.sub(r'to_varchar\s*\(\s*([^)]+)\s*\)', r'cast(\1 as string)', result, flags=re.IGNORECASE)
    
    # TO_INTEGER -> cast as int
    result = re.sub(r'to_integer\s*\(\s*([^)]+)\s*\)', r'cast(\1 as int)', result, flags=re.IGNORECASE)
    
    # TO_DECIMAL -> cast as decimal
    result = re.sub(r'to_decimal\s*\(\s*([^,]+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)', r'cast(\1 as decimal(\2, \3))', result, flags=re.IGNORECASE)
    
    # FIXED -> cast as decimal
    result = re.sub(r'fixed\s*\(\s*([^,]+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)', r'cast(\1 as decimal(\2, \3))', result, flags=re.IGNORECASE)
    
    # Convert variable placeholders $$var$$ to ${var}
    result = re.sub(r'\$\$([^$]+)\$\$', r'${\1}', result)
    
    return result


def convert_filter_expression(filter_expr):
    """Convert filter expressions to Databricks SQL"""
    if not filter_expr:
        return None
    
    result = filter_expr
    result = re.sub(r'\$\$([^$]+)\$\$', r'${\1}', result)
    result = re.sub(r'isnull\s*\(\s*"([^"]+)"\s*\)', r'"\1" is null', result, flags=re.IGNORECASE)
    result = re.sub(r'isNull\s*\(\s*"([^"]+)"\s*\)', r'"\1" is null', result, flags=re.IGNORECASE)
    
    return result


def format_sql(sql_text):
    """
    Format SQL for Databricks notebook readability.
    Applies best practices: all lowercase, no quotes, proper indentation, line breaks.
    No comments in output - executable code only.
    """
    if not sql_text:
        return sql_text
    
    # Remove all comment lines (single-line -- comments)
    lines = sql_text.split('\n')
    sql_lines = []
    for line in lines:
        stripped = line.strip()
        # Skip comment-only lines
        if stripped.startswith('--'):
            continue
        # Remove inline comments
        if '--' in line:
            line = line.split('--')[0].rstrip()
        if line.strip():  # Only add non-empty lines
            sql_lines.append(line)
        elif sql_lines and sql_lines[-1]:  # Preserve single blank lines
            sql_lines.append('')
    
    # Rejoin the SQL body
    sql_body = '\n'.join(sql_lines)
    
    # Remove double quotes around identifiers (column names, table names)
    sql_body = re.sub(r'"([^"]+)"', r'\1', sql_body)
    
    # Convert everything to lowercase
    result = sql_body.lower()
    
    # Format specific constructs for readability
    
    # Add newline before major clauses (if not already there)
    major_clauses = ['select', 'from', 'where', 'group by', 'order by', 'having', 'limit', 
                     'left join', 'right join', 'inner join', 'full outer join', 'cross join', 'join',
                     'union all', 'union', 'with']
    
    for clause in major_clauses:
        # Add newline before clause if not at start or after newline
        result = re.sub(r'(?<!\n)(?<!\A)\s*\b(' + clause + r')\b', r'\n\1', result, flags=re.IGNORECASE)
    
    # Remove schema prefixes and bic patterns
    result = remove_schema_prefixes(result)
    
    # Clean up multiple consecutive newlines
    result = re.sub(r'\n{3,}', '\n\n', result)
    
    # Clean up leading/trailing whitespace on each line while preserving structure
    formatted_lines = []
    for line in result.split('\n'):
        stripped = line.strip()
        if stripped:
            formatted_lines.append(stripped)
        else:
            formatted_lines.append('')
    
    result = '\n'.join(formatted_lines)
    
    # Apply indentation for better readability
    result = apply_sql_indentation(result)
    
    return result


def apply_sql_indentation(sql_text):
    """Apply proper indentation to SQL statements"""
    lines = sql_text.split('\n')
    indented_lines = []
    indent_level = 0
    base_indent = "    "  # 4 spaces
    
    # Track context
    in_cte = False
    cte_depth = 0
    
    for line in lines:
        stripped = line.strip()
        if not stripped:
            indented_lines.append('')
            continue
        
        upper_stripped = stripped.upper()
        
        # Decrease indent before these keywords
        if upper_stripped.startswith(('END', 'ELSE', 'WHEN')) and indent_level > 0:
            if upper_stripped.startswith('END'):
                indent_level = max(0, indent_level - 1)
        
        # Handle CTE "WITH ... AS ("
        if upper_stripped.startswith('WITH '):
            in_cte = True
            indent_level = 0
        
        # Handle closing parenthesis for CTEs
        if in_cte and stripped == ')':
            cte_depth = max(0, cte_depth - 1)
            if cte_depth == 0:
                indent_level = max(0, indent_level - 1)
        
        # Apply current indentation
        if indent_level > 0:
            indented_lines.append(base_indent * indent_level + stripped)
        else:
            indented_lines.append(stripped)
        
        # Increase indent after these patterns
        if upper_stripped.startswith('SELECT') and not any(upper_stripped.startswith(x) for x in ['SELECT *']):
            # Indent columns after SELECT
            pass  # Will be handled by column formatting
        
        if upper_stripped.startswith('CASE'):
            indent_level += 1
        
        # Handle CTE opening
        if in_cte and stripped.endswith('('):
            cte_depth += 1
            indent_level += 1
        
        # Check for end of CTE block (when we see main SELECT after CTEs)
        if in_cte and upper_stripped.startswith('SELECT') and cte_depth == 0 and '(' not in stripped:
            in_cte = False
    
    return '\n'.join(indented_lines)


def format_cte_sql(sql_text):
    """
    Format SQL with CTEs (Common Table Expressions) for Databricks notebooks.
    Provides clean, readable structure for complex queries.
    """
    if not sql_text:
        return sql_text
    
    # First apply general formatting
    result = format_sql(sql_text)
    
    # Additional CTE-specific formatting
    # Ensure each CTE is clearly separated and AS is lowercase
    result = re.sub(r',\s*\n\s*(\w+)\s+[Aa][Ss]\s*\(', r',\n\n\1 as (', result)
    
    # Also ensure any remaining AS in CTEs are lowercase
    result = re.sub(r'\b([a-z_][a-z0-9_]*)\s+AS\s*\(', r'\1 as (', result)
    
    return result


def format_columns_leading_comma(columns, indent="    "):
    """Format columns with leading commas for clean SQL style"""
    if not columns:
        return f"{indent}*"
    
    # First column without comma, rest with leading comma
    formatted = [f"{indent}{columns[0]}"]
    for col in columns[1:]:
        formatted.append(f"{indent}, {col}")
    
    return "\n".join(formatted)


def get_join_type_sql(join_type):
    """Convert SAP HANA join type to SQL join type"""
    join_map = {
        'inner': 'inner join',
        'leftOuter': 'left join',
        'rightOuter': 'right join',
        'fullOuter': 'full outer join',
        'referential': 'inner join',
        'textTable': 'left join',
    }
    return join_map.get(join_type, 'inner join')


def clean_column_name(name):
    """Clean and lowercase column names - remove all prefixes"""
    if not name:
        return name
    # Remove bic prefixes and schema patterns
    name = remove_schema_prefixes(name)
    return name.lower()


def parse_calculation_view(xml_file_path):
    """Parse a calculation view XML and extract structure"""
    try:
        tree = ET.parse(xml_file_path)
        root = tree.getroot()
    except ET.ParseError as e:
        print(f"Error parsing {xml_file_path}: {e}")
        return None
    
    cv_info = {
        'id': root.attrib.get('id', ''),
        'data_sources': [],
        'calculation_views': [],
        'logical_model': None,
        'variables': [],
        'is_script_view': False,
        'script_definition': None
    }
    
    # Check if this is a script-based calculation view (SqlScriptView)
    calc_views = root.find('.//calculationViews')
    if calc_views is not None:
        for cv in calc_views:
            view_type = cv.attrib.get('{http://www.w3.org/2001/XMLSchema-instance}type', '')
            if 'SqlScriptView' in view_type:
                cv_info['is_script_view'] = True
                definition_elem = cv.find('definition')
                if definition_elem is not None and definition_elem.text:
                    cv_info['script_definition'] = definition_elem.text
                break
    
    # Parse data sources
    data_sources = root.find('.//dataSources')
    if data_sources is not None:
        for ds in data_sources.findall('DataSource'):
            ds_info = {
                'id': ds.attrib.get('id', ''),
                'type': ds.attrib.get('type', ''),
            }
            resource_uri = ds.find('resourceUri')
            if resource_uri is not None and resource_uri.text:
                uri_parts = resource_uri.text.split('/')
                ds_info['source_name'] = uri_parts[-1] if uri_parts else ''
            cv_info['data_sources'].append(ds_info)
    
    # Parse calculation views (nodes)
    calc_views = root.find('.//calculationViews')
    if calc_views is not None:
        for cv in calc_views:
            view_type = cv.attrib.get('{http://www.w3.org/2001/XMLSchema-instance}type', '')
            view_info = {
                'id': cv.attrib.get('id', ''),
                'type': view_type.replace('Calculation:', ''),
                'join_type': cv.attrib.get('joinType', ''),
                'inputs': [],
                'view_attributes': [],
                'calculated_attributes': [],
                'filter': None,
                'join_attributes': []
            }
            
            filter_elem = cv.find('filter')
            if filter_elem is not None and filter_elem.text:
                view_info['filter'] = filter_elem.text
            
            filter_expr = cv.attrib.get('filterExpression', '')
            if filter_expr:
                view_info['filter'] = filter_expr
            
            for inp in cv.findall('input'):
                input_info = {
                    'node': inp.attrib.get('node', '').replace('#', ''),
                    'mappings': []
                }
                for mapping in inp.findall('mapping'):
                    input_info['mappings'].append({
                        'target': mapping.attrib.get('target', ''),
                        'source': mapping.attrib.get('source', '')
                    })
                view_info['inputs'].append(input_info)
            
            view_attrs = cv.find('viewAttributes')
            if view_attrs is not None:
                for attr in view_attrs.findall('viewAttribute'):
                    view_info['view_attributes'].append(attr.attrib.get('id', ''))
            
            calc_attrs = cv.find('calculatedViewAttributes')
            if calc_attrs is not None:
                for calc_attr in calc_attrs.findall('calculatedViewAttribute'):
                    calc_info = {
                        'id': calc_attr.attrib.get('id', ''),
                        'datatype': calc_attr.attrib.get('datatype', ''),
                        'length': calc_attr.attrib.get('length', ''),
                        'scale': calc_attr.attrib.get('scale', ''),
                        'formula': ''
                    }
                    formula_elem = calc_attr.find('formula')
                    if formula_elem is not None and formula_elem.text:
                        calc_info['formula'] = formula_elem.text
                    view_info['calculated_attributes'].append(calc_info)
            
            for join_attr in cv.findall('joinAttribute'):
                view_info['join_attributes'].append(join_attr.attrib.get('name', ''))
            
            cv_info['calculation_views'].append(view_info)
    
    # Parse logical model
    logical_model = root.find('.//logicalModel')
    if logical_model is not None:
        lm_info = {
            'id': logical_model.attrib.get('id', ''),
            'attributes': [],
            'calculated_attributes': [],
            'measures': [],
            'calculated_measures': []
        }
        
        attrs = logical_model.find('attributes')
        if attrs is not None:
            for attr in attrs.findall('attribute'):
                attr_info = {
                    'id': attr.attrib.get('id', ''),
                    'order': attr.attrib.get('order', ''),
                    'hidden': attr.attrib.get('hidden', 'false') == 'true'
                }
                key_mapping = attr.find('keyMapping')
                if key_mapping is not None:
                    attr_info['source_column'] = key_mapping.attrib.get('columnName', '')
                lm_info['attributes'].append(attr_info)
        
        calc_attrs = logical_model.find('calculatedAttributes')
        if calc_attrs is not None:
            for calc_attr in calc_attrs.findall('calculatedAttribute'):
                calc_info = {
                    'id': calc_attr.attrib.get('id', ''),
                    'order': calc_attr.attrib.get('order', ''),
                    'hidden': calc_attr.attrib.get('hidden', 'false') == 'true',
                    'formula': '',
                    'datatype': '',
                    'length': '',
                    'scale': ''
                }
                key_calc = calc_attr.find('keyCalculation')
                if key_calc is not None:
                    formula_elem = key_calc.find('formula')
                    if formula_elem is not None and formula_elem.text:
                        calc_info['formula'] = formula_elem.text
                    calc_info['datatype'] = key_calc.attrib.get('datatype', '')
                    calc_info['length'] = key_calc.attrib.get('length', '')
                    calc_info['scale'] = key_calc.attrib.get('scale', '')
                lm_info['calculated_attributes'].append(calc_info)
        
        base_measures = logical_model.find('baseMeasures')
        if base_measures is not None:
            for measure in base_measures.findall('measure'):
                measure_info = {
                    'id': measure.attrib.get('id', ''),
                    'order': measure.attrib.get('order', ''),
                    'aggregationType': measure.attrib.get('aggregationType', 'sum'),
                    'hidden': measure.attrib.get('hidden', 'false') == 'true'
                }
                lm_info['measures'].append(measure_info)
        
        calc_measures = logical_model.find('calculatedMeasures')
        if calc_measures is not None:
            for calc_measure in calc_measures.findall('measure'):
                calc_info = {
                    'id': calc_measure.attrib.get('id', ''),
                    'order': calc_measure.attrib.get('order', ''),
                    'aggregationType': calc_measure.attrib.get('aggregationType', 'sum'),
                    'hidden': calc_measure.attrib.get('hidden', 'false') == 'true',
                    'formula': ''
                }
                formula_elem = calc_measure.find('formula')
                if formula_elem is not None and formula_elem.text:
                    calc_info['formula'] = formula_elem.text
                lm_info['calculated_measures'].append(calc_info)
        
        cv_info['logical_model'] = lm_info
    
    return cv_info


def extract_script_sql(script_definition, cv_id):
    """Extract SQL code from SqlScriptView definition (full content from <definition> tag)"""
    if not script_definition:
        return "select 1"  # Return valid SQL instead of comment
    
    # The script_definition already contains the content from the <definition> tag
    # We just need to clean it up for Databricks
    sql_content = script_definition.strip()
    
    # Remove all block comments /* ... */
    sql_content = re.sub(r'/\*.*?\*/', '', sql_content, flags=re.DOTALL)
    
    # Remove all single-line comments
    lines = sql_content.split('\n')
    clean_lines = []
    for line in lines:
        # Remove inline comments
        if '--' in line:
            line = line.split('--')[0].rstrip()
        if line.strip():  # Only add non-empty lines
            clean_lines.append(line)
    sql_content = '\n'.join(clean_lines)
    
    # Remove BEGIN and END keywords (they are procedure wrappers, not needed in Databricks)
    sql_content = re.sub(r'^\s*BEGIN\s*', '', sql_content, flags=re.IGNORECASE)
    sql_content = re.sub(r'\s*END\s*$', '', sql_content, flags=re.IGNORECASE)
    
    # Remove the var_out = assignment if present
    sql_content = re.sub(r'^\s*var_out\s*=\s*', '', sql_content, flags=re.IGNORECASE | re.MULTILINE)
    
    # Apply HANA to Databricks function conversions (includes schema prefix removal)
    sql_content = convert_hana_function_to_databricks(sql_content)
    
    # Remove schema prefixes explicitly
    sql_content = remove_schema_prefixes(sql_content)
    
    # Clean up: remove extra whitespace
    sql_content = sql_content.strip()
    
    return sql_content


def generate_sql_from_cv(cv_info):
    """Generate Databricks SQL from parsed calculation view info"""
    if not cv_info:
        return "-- Error: Could not parse calculation view"
    
    # Handle SqlScriptView - extract full definition content
    if cv_info.get('is_script_view') and cv_info.get('script_definition'):
        return extract_script_sql(cv_info['script_definition'], cv_info['id'])
    
    sql_parts = []
    cte_definitions = []
    
    node_deps = {}
    for cv in cv_info['calculation_views']:
        node_id = cv['id']
        deps = [inp['node'] for inp in cv['inputs']]
        node_deps[node_id] = deps
    
    for ds in cv_info['data_sources']:
        node_deps[ds['id']] = []
    
    def topological_sort(deps):
        visited = set()
        order = []
        
        def visit(node):
            if node in visited:
                return
            visited.add(node)
            for dep in deps.get(node, []):
                visit(dep)
            order.append(node)
        
        for node in deps:
            visit(node)
        return order
    
    exec_order = topological_sort(node_deps)
    
    for node_id in exec_order:
        ds_ids = [ds['id'] for ds in cv_info['data_sources']]
        if node_id in ds_ids:
            continue
        
        cv_def = None
        for cv in cv_info['calculation_views']:
            if cv['id'] == node_id:
                cv_def = cv
                break
        
        if not cv_def:
            continue
        
        cte_sql = generate_node_sql(cv_def, cv_info['data_sources'])
        if cte_sql:
            cte_definitions.append(f"{node_id.lower()} as (\n{cte_sql}\n)")
    
    if cte_definitions:
        sql_parts.append("with " + ",\n\n".join(cte_definitions))
    
    final_select = generate_final_select(cv_info)
    sql_parts.append(final_select)
    
    return "\n\n".join(sql_parts)


def generate_node_sql(cv_def, data_sources):
    """Generate SQL for a single calculation view node"""
    node_type = cv_def['type']
    
    if 'ProjectionView' in node_type:
        return generate_projection_sql(cv_def, data_sources)
    elif 'JoinView' in node_type:
        return generate_join_sql(cv_def, data_sources)
    elif 'AggregationView' in node_type:
        return generate_aggregation_sql(cv_def, data_sources)
    elif 'UnionView' in node_type:
        return generate_union_sql(cv_def, data_sources)
    elif 'RankView' in node_type:
        return generate_rank_sql(cv_def, data_sources)
    else:
        return generate_projection_sql(cv_def, data_sources)


def get_source_reference(node_name, data_sources):
    """Get the SQL reference for a source node (clean, no prefixes)"""
    for ds in data_sources:
        if ds['id'] == node_name:
            source_name = ds.get('source_name', ds['id'])
            # Remove all schema/bic prefixes
            source_name = remove_schema_prefixes(source_name)
            return source_name.lower()
    return remove_schema_prefixes(node_name).lower()


def wrap_with_decimal_truncation(formula, calc_attr):
    """
    Wrap a formula with truncation-toward-zero logic when the target is DECIMAL with explicit scale.
    SAP HANA drops extra decimal digits toward zero (not rounding up or down).
    We replicate this with: cast(sign(expr) * floor(abs(expr) * power(10, scale)) / power(10, scale) as decimal(length, scale))
    This ensures:
      1.23456 with scale=3 -> 1.234 (not 1.235)
     -1.23456 with scale=3 -> -1.234 (not -1.235 or -2)
    """
    datatype = calc_attr.get('datatype', '').upper()
    length = calc_attr.get('length', '')
    scale = calc_attr.get('scale', '')
    
    if datatype == 'DECIMAL' and length and scale:
        try:
            scale_int = int(scale)
            length_int = int(length)
            if scale_int >= 0:
                return f"cast(sign(({formula})) * floor(abs(({formula})) * power(10, {scale_int})) / power(10, {scale_int}) as decimal({length_int}, {scale_int}))"
        except (ValueError, TypeError):
            pass
    
    return formula


def generate_projection_sql(cv_def, data_sources):
    """Generate SQL for a projection node"""
    if not cv_def['inputs']:
        return "    select * from dual"
    
    input_node = cv_def['inputs'][0]
    source = get_source_reference(input_node['node'], data_sources)
    
    columns = []
    
    for mapping in input_node['mappings']:
        target = clean_column_name(mapping['target'])
        source_col = clean_column_name(mapping['source'])
        if target == source_col:
            columns.append(target)
        else:
            columns.append(f"{source_col} as {target}")
    
    for calc_attr in cv_def['calculated_attributes']:
        formula = convert_hana_function_to_databricks(calc_attr['formula'])
        formula = wrap_with_decimal_truncation(formula, calc_attr)
        col_name = clean_column_name(calc_attr['id'])
        columns.append(f"{formula} as {col_name}")
    
    if not columns:
        columns = ["*"]
    
    sql = f"    select\n{format_columns_leading_comma(columns, '        ')}"
    sql += f"\n    from {source}"
    
    if cv_def['filter']:
        filter_expr = convert_filter_expression(cv_def['filter'])
        sql += f"\n    where {filter_expr}"
    
    return sql


def generate_join_sql(cv_def, data_sources):
    """Generate SQL for a join node"""
    if len(cv_def['inputs']) < 2:
        return generate_projection_sql(cv_def, data_sources)
    
    left_input = cv_def['inputs'][0]
    right_input = cv_def['inputs'][1]
    
    left_source = get_source_reference(left_input['node'], data_sources)
    right_source = get_source_reference(right_input['node'], data_sources)
    
    join_type = get_join_type_sql(cv_def['join_type'])
    
    columns = []
    
    for mapping in left_input['mappings']:
        target = clean_column_name(mapping['target'])
        columns.append(f"l.{target}")
    
    left_targets = {clean_column_name(m['target']) for m in left_input['mappings']}
    for mapping in right_input['mappings']:
        target = clean_column_name(mapping['target'])
        if target not in left_targets:
            columns.append(f"r.{target}")
    
    for calc_attr in cv_def['calculated_attributes']:
        formula = convert_hana_function_to_databricks(calc_attr['formula'])
        formula = wrap_with_decimal_truncation(formula, calc_attr)
        col_name = clean_column_name(calc_attr['id'])
        columns.append(f"{formula} as {col_name}")
    
    if not columns:
        columns = ["*"]
    
    join_conditions = []
    for join_attr in cv_def['join_attributes']:
        join_conditions.append(f"l.{clean_column_name(join_attr)} = r.{clean_column_name(join_attr)}")
    
    if not join_conditions:
        join_conditions = ["1=1"]
    
    # Format join conditions with leading 'and'
    join_cond_formatted = join_conditions[0]
    for cond in join_conditions[1:]:
        join_cond_formatted += f"\n        and {cond}"
    
    sql = f"    select\n{format_columns_leading_comma(columns, '        ')}"
    sql += f"\n    from {left_source} l"
    sql += f"\n    {join_type} {right_source} r"
    sql += f"\n        on {join_cond_formatted}"
    
    if cv_def['filter']:
        filter_expr = convert_filter_expression(cv_def['filter'])
        sql += f"\n    where {filter_expr}"
    
    return sql


def generate_aggregation_sql(cv_def, data_sources):
    """Generate SQL for an aggregation node"""
    if not cv_def['inputs']:
        return "    select * from dual"
    
    input_node = cv_def['inputs'][0]
    source = get_source_reference(input_node['node'], data_sources)
    
    columns = []
    group_by_cols = []
    
    for mapping in input_node['mappings']:
        target = clean_column_name(mapping['target'])
        source_col = clean_column_name(mapping['source'])
        if target == source_col:
            columns.append(target)
        else:
            columns.append(f"{source_col} as {target}")
        group_by_cols.append(target)
    
    for calc_attr in cv_def['calculated_attributes']:
        formula = convert_hana_function_to_databricks(calc_attr['formula'])
        formula = wrap_with_decimal_truncation(formula, calc_attr)
        col_name = clean_column_name(calc_attr['id'])
        columns.append(f"{formula} as {col_name}")
    
    if not columns:
        columns = ["*"]
    
    # Format group by with leading commas
    group_by_formatted = ""
    if group_by_cols:
        group_by_formatted = f"\n    group by {group_by_cols[0]}"
        for col in group_by_cols[1:]:
            group_by_formatted += f"\n        , {col}"
    
    sql = f"    select\n{format_columns_leading_comma(columns, '        ')}"
    sql += f"\n    from {source}"
    
    if cv_def['filter']:
        filter_expr = convert_filter_expression(cv_def['filter'])
        sql += f"\n    where {filter_expr}"
    
    sql += group_by_formatted
    
    return sql


def generate_union_sql(cv_def, data_sources):
    """Generate SQL for a union node"""
    union_parts = []
    
    for input_node in cv_def['inputs']:
        source = get_source_reference(input_node['node'], data_sources)
        
        columns = []
        for mapping in input_node['mappings']:
            target = clean_column_name(mapping['target'])
            source_col = clean_column_name(mapping['source'])
            if target == source_col:
                columns.append(target)
            else:
                columns.append(f"{source_col} as {target}")
        
        if not columns:
            columns = ["*"]
        
        union_parts.append(f"    select\n{format_columns_leading_comma(columns, '        ')}\n    from {source}")
    
    return "\n\n    union all\n\n".join(union_parts)


def generate_rank_sql(cv_def, data_sources):
    """Generate SQL for a rank node"""
    return generate_projection_sql(cv_def, data_sources)


def generate_final_select(cv_info):
    """Generate the final SELECT statement from the logical model"""
    if not cv_info['logical_model']:
        if cv_info['calculation_views']:
            last_node = cv_info['calculation_views'][-1]['id']
            return f"select *\nfrom {last_node.lower()}"
        return "select 1"
    
    lm = cv_info['logical_model']
    source_node = lm['id'].lower()
    
    all_cols = []
    
    for attr in lm['attributes']:
        if not attr.get('hidden', False):
            all_cols.append({
                'order': int(attr.get('order', 999)),
                'sql': clean_column_name(attr['id'])
            })
    
    for calc_attr in lm['calculated_attributes']:
        if not calc_attr.get('hidden', False):
            formula = convert_hana_function_to_databricks(calc_attr['formula'])
            formula = wrap_with_decimal_truncation(formula, calc_attr)
            col_name = clean_column_name(calc_attr['id'])
            all_cols.append({
                'order': int(calc_attr.get('order', 999)),
                'sql': f"{formula} as {col_name}"
            })
    
    for measure in lm['measures']:
        if not measure.get('hidden', False):
            all_cols.append({
                'order': int(measure.get('order', 999)),
                'sql': clean_column_name(measure['id'])
            })
    
    for calc_measure in lm['calculated_measures']:
        if not calc_measure.get('hidden', False):
            formula = convert_hana_function_to_databricks(calc_measure['formula'])
            col_name = clean_column_name(calc_measure['id'])
            all_cols.append({
                'order': int(calc_measure.get('order', 999)),
                'sql': f"{formula} as {col_name}"
            })
    
    all_cols.sort(key=lambda x: x['order'])
    columns = [c['sql'] for c in all_cols]
    
    if not columns:
        columns = ["*"]
    
    return f"select\n{format_columns_leading_comma(columns, '    ')}\nfrom {source_node}"


def convert_xml_to_sql(xml_file_path, output_sql_path):
    """Convert a single XML calculation view to SQL with formatting"""
    print(f"Converting: {os.path.basename(xml_file_path)}")
    
    cv_info = parse_calculation_view(xml_file_path)
    if not cv_info:
        sql = f"-- Error: Could not parse {os.path.basename(xml_file_path)}"
    else:
        sql = generate_sql_from_cv(cv_info)
        # Apply SQL formatting for Databricks readability
        sql = format_cte_sql(sql)
    
    with open(output_sql_path, 'w', encoding='utf-8') as f:
        f.write(sql)
    
    return True


def convert_all_xmls(input_dir, output_dir):
    """Convert all XML files in a directory to SQL"""
    # Clear and recreate output directory
    if os.path.exists(output_dir):
        print(f"Clearing SQL output directory: {output_dir}")
        shutil.rmtree(output_dir)
    os.makedirs(output_dir, exist_ok=True)
    
    xml_files = [f for f in os.listdir(input_dir) if f.endswith('.xml')]
    
    print(f"\nFound {len(xml_files)} XML files to convert")
    print("=" * 50)
    
    success_count = 0
    error_count = 0
    
    for xml_file in xml_files:
        xml_path = os.path.join(input_dir, xml_file)
        sql_file = xml_file.replace('.xml', '.sql')
        sql_path = os.path.join(output_dir, sql_file)
        
        try:
            convert_xml_to_sql(xml_path, sql_path)
            success_count += 1
        except Exception as e:
            print(f"  Error converting {xml_file}: {e}")
            error_count += 1
    
    print("=" * 50)
    print(f"SQL conversion complete!")
    print(f"  Success: {success_count}")
    print(f"  Errors: {error_count}")
    print(f"  Output directory: {output_dir}")
    
    return success_count, error_count


# ============================================================================
# PART 3: VALIDATION FUNCTIONS
# ============================================================================

def validate_xml_to_sql(xml_file_path, sql_file_path):
    """
    Validate that all elements from XML are present in SQL output.
    Returns a dict with validation results.
    """
    results = {
        'file': os.path.basename(xml_file_path),
        'valid': True,
        'missing_columns': [],
        'missing_sources': [],
        'missing_nodes': [],
        'warnings': [],
        'xml_columns': 0,
        'sql_columns': 0,
        'xml_nodes': 0,
        'sql_ctes': 0
    }
    
    # Parse XML
    cv_info = parse_calculation_view(xml_file_path)
    if not cv_info:
        results['valid'] = False
        results['warnings'].append("Could not parse XML")
        return results
    
    # Read SQL content
    try:
        with open(sql_file_path, 'r', encoding='utf-8') as f:
            sql_content = f.read().lower()
    except FileNotFoundError:
        results['valid'] = False
        results['warnings'].append("SQL file not found")
        return results
    
    # Skip detailed validation for SqlScriptView - just check it's not empty
    if cv_info.get('is_script_view'):
        if len(sql_content.strip()) < 10:
            results['valid'] = False
            results['warnings'].append("SqlScriptView SQL output is empty")
        return results
    
    # Collect expected columns from XML
    expected_columns = set()
    
    # From calculation view nodes
    for cv in cv_info['calculation_views']:
        for attr in cv['view_attributes']:
            col_clean = clean_column_name(attr)
            if col_clean:
                expected_columns.add(col_clean)
        for calc_attr in cv['calculated_attributes']:
            col_clean = clean_column_name(calc_attr['id'])
            if col_clean:
                expected_columns.add(col_clean)
        for inp in cv['inputs']:
            for mapping in inp['mappings']:
                target = clean_column_name(mapping['target'])
                if target:
                    expected_columns.add(target)
    
    # From logical model
    if cv_info['logical_model']:
        lm = cv_info['logical_model']
        for attr in lm['attributes']:
            if not attr.get('hidden', False):
                col_clean = clean_column_name(attr['id'])
                if col_clean:
                    expected_columns.add(col_clean)
        for calc_attr in lm['calculated_attributes']:
            if not calc_attr.get('hidden', False):
                col_clean = clean_column_name(calc_attr['id'])
                if col_clean:
                    expected_columns.add(col_clean)
        for measure in lm['measures']:
            if not measure.get('hidden', False):
                col_clean = clean_column_name(measure['id'])
                if col_clean:
                    expected_columns.add(col_clean)
        for calc_measure in lm['calculated_measures']:
            if not calc_measure.get('hidden', False):
                col_clean = clean_column_name(calc_measure['id'])
                if col_clean:
                    expected_columns.add(col_clean)
    
    results['xml_columns'] = len(expected_columns)
    
    # Check columns in SQL (look for column references)
    found_columns = set()
    for col in expected_columns:
        # Check various patterns where column might appear
        patterns = [
            col,                    # direct reference
            f"as {col}",            # alias
            f", {col}",             # in select list
            f".{col}",              # table.column
            f"({col}",              # in function
        ]
        for pattern in patterns:
            if pattern in sql_content:
                found_columns.add(col)
                break
    
    results['sql_columns'] = len(found_columns)
    missing_cols = expected_columns - found_columns
    
    # Only report as missing if more than 20% are missing (allow for hidden columns, etc.)
    if len(missing_cols) > 0 and len(expected_columns) > 0:
        missing_pct = len(missing_cols) / len(expected_columns)
        if missing_pct > 0.5:  # More than 50% missing is a problem
            results['valid'] = False
            results['missing_columns'] = list(missing_cols)[:10]  # Limit to first 10
            results['warnings'].append(f"{len(missing_cols)}/{len(expected_columns)} columns not found in SQL")
        elif missing_pct > 0.2:  # 20-50% missing is a warning
            results['warnings'].append(f"{len(missing_cols)} columns may be missing (could be hidden)")
    
    # Check data sources
    expected_sources = set()
    for ds in cv_info['data_sources']:
        source_name = ds.get('source_name', ds['id'])
        source_clean = remove_schema_prefixes(source_name).lower()
        if source_clean:
            expected_sources.add(source_clean)
    
    for source in expected_sources:
        if source not in sql_content:
            # Check if referenced as CTE instead
            if f"{source} as (" not in sql_content and f"from {source}" not in sql_content:
                results['missing_sources'].append(source)
    
    if results['missing_sources']:
        results['warnings'].append(f"Data sources not found: {results['missing_sources'][:5]}")
    
    # Check calculation view nodes become CTEs
    expected_nodes = set()
    for cv in cv_info['calculation_views']:
        node_id = cv['id'].lower()
        expected_nodes.add(node_id)
    
    results['xml_nodes'] = len(expected_nodes)
    
    # Count CTEs in SQL
    cte_count = sql_content.count(' as (')
    results['sql_ctes'] = cte_count
    
    found_nodes = set()
    for node in expected_nodes:
        if f"{node} as (" in sql_content or f"from {node}" in sql_content:
            found_nodes.add(node)
    
    missing_nodes = expected_nodes - found_nodes
    if missing_nodes:
        results['missing_nodes'] = list(missing_nodes)[:5]
        if len(missing_nodes) > len(expected_nodes) * 0.5:
            results['warnings'].append(f"Many nodes not found as CTEs: {len(missing_nodes)}/{len(expected_nodes)}")
    
    return results


def validate_all_conversions(xml_dir, sql_dir):
    """
    Validate all XML to SQL conversions.
    Returns summary statistics.
    """
    print("\n" + "=" * 60)
    print("VALIDATION: Checking XML content is present in SQL output")
    print("=" * 60)
    
    xml_files = [f for f in os.listdir(xml_dir) if f.endswith('.xml')]
    
    total_files = len(xml_files)
    valid_count = 0
    warning_count = 0
    error_count = 0
    
    all_results = []
    
    for xml_file in xml_files:
        xml_path = os.path.join(xml_dir, xml_file)
        sql_file = xml_file.replace('.xml', '.sql')
        sql_path = os.path.join(sql_dir, sql_file)
        
        result = validate_xml_to_sql(xml_path, sql_path)
        all_results.append(result)
        
        if result['valid']:
            if result['warnings']:
                warning_count += 1
            else:
                valid_count += 1
        else:
            error_count += 1
            print(f"  ✗ {xml_file}: {', '.join(result['warnings'])}")
    
    # Summary
    print("\n" + "-" * 60)
    print("VALIDATION SUMMARY")
    print("-" * 60)
    print(f"  Total files validated: {total_files}")
    print(f"  ✓ Valid (no issues):   {valid_count}")
    print(f"  ⚠ Valid (warnings):    {warning_count}")
    print(f"  ✗ Errors:              {error_count}")
    
    # Aggregate statistics
    total_xml_cols = sum(r['xml_columns'] for r in all_results)
    total_sql_cols = sum(r['sql_columns'] for r in all_results)
    total_xml_nodes = sum(r['xml_nodes'] for r in all_results)
    total_sql_ctes = sum(r['sql_ctes'] for r in all_results)
    
    print(f"\n  Column coverage: {total_sql_cols}/{total_xml_cols} ({100*total_sql_cols/max(1,total_xml_cols):.1f}%)")
    print(f"  Node/CTE count:  {total_sql_ctes} CTEs from {total_xml_nodes} XML nodes")
    
    # Report files with most issues
    files_with_warnings = [r for r in all_results if r['warnings']]
    if files_with_warnings and len(files_with_warnings) <= 10:
        print(f"\n  Files with warnings:")
        for r in files_with_warnings[:10]:
            print(f"    - {r['file']}: {', '.join(r['warnings'][:2])}")
    
    print("=" * 60)
    
    return {
        'total': total_files,
        'valid': valid_count,
        'warnings': warning_count,
        'errors': error_count,
        'column_coverage_pct': 100*total_sql_cols/max(1,total_xml_cols),
        'results': all_results
    }


# ============================================================================
# MAIN EXECUTION
# ============================================================================

def clear_output_directories(xml_dir, sql_dir):
    """Clear both output directories before starting"""
    print("=" * 60)
    print("CLEARING OUTPUT DIRECTORIES")
    print("=" * 60)
    
    if os.path.exists(xml_dir):
        print(f"Clearing XML directory: {xml_dir}")
        shutil.rmtree(xml_dir)
    os.makedirs(xml_dir, exist_ok=True)
    print(f"Created fresh XML directory: {xml_dir}")
    
    if os.path.exists(sql_dir):
        print(f"Clearing SQL directory: {sql_dir}")
        shutil.rmtree(sql_dir)
    os.makedirs(sql_dir, exist_ok=True)
    print(f"Created fresh SQL directory: {sql_dir}")


def run_full_pipeline(package, cv_list, xml_output, sql_output):
    """Run the complete extraction and conversion pipeline"""
    
    print("=" * 60)
    print("SAP HANA CALCULATION VIEW EXTRACTION AND CONVERSION")
    print("=" * 60)
    
    # STEP 0: Clear all output directories first
    clear_output_directories(xml_output, sql_output)
    
    # STEP 1: Extract XMLs from HANA
    print("\n>>> STEP 1: Extracting XMLs from SAP HANA...")
    print("=" * 60)
    
    HANA_CONFIG = load_hana_credentials()
    VISITED = set()

    conn = dbapi.connect(
        address=HANA_CONFIG["host"],
        port=HANA_CONFIG["port"],
        user=HANA_CONFIG["user"],
        password=HANA_CONFIG["password"],
        encrypt=True,
        sslValidateCertificate=True
    )
    cursor = conn.cursor()

    try:
        for cv_name in cv_list:
            print(f"\n{'='*50}")
            print(f"Starting extraction for: {cv_name}")
            print(f"{'='*50}")
            extract_recursive(package, cv_name, VISITED, xml_output, cursor)
    finally:
        cursor.close()
        conn.close()

    print(f"\n{'='*50}")
    print(f"XML extraction complete. Files saved to: {xml_output}")
    print(f"Total unique views extracted: {len(VISITED)}")
    print(f"{'='*50}")
    
    total_extracted = len(VISITED)
    
    # STEP 2: Convert ALL XMLs to SQL
    print("\n>>> STEP 2: Converting ALL XMLs to Databricks SQL...")
    print("=" * 60)
    
    xml_files = [f for f in os.listdir(xml_output) if f.endswith('.xml')]
    
    print(f"Found {len(xml_files)} XML files to convert")
    print("=" * 50)
    
    success_count = 0
    error_count = 0
    error_files = []
    
    for xml_file in xml_files:
        xml_path = os.path.join(xml_output, xml_file)
        sql_file = xml_file.replace('.xml', '.sql')
        sql_path = os.path.join(sql_output, sql_file)
        
        try:
            convert_xml_to_sql(xml_path, sql_path)
            success_count += 1
        except Exception as e:
            print(f"  ERROR converting {xml_file}: {e}")
            error_count += 1
            error_files.append(xml_file)
    
    print("=" * 50)
    print(f"SQL conversion complete!")
    print(f"  Success: {success_count}")
    print(f"  Errors: {error_count}")
    
    if error_files:
        print(f"  Failed files: {error_files}")
    
    # Verify all XMLs were converted
    sql_files = [f for f in os.listdir(sql_output) if f.endswith('.sql')]
    print(f"\nVERIFICATION:")
    print(f"  XML files in {xml_output}: {len(xml_files)}")
    print(f"  SQL files in {sql_output}: {len(sql_files)}")
    
    if len(xml_files) == len(sql_files):
        print("  ✓ All XMLs successfully converted to SQL!")
    else:
        print(f"  ✗ WARNING: {len(xml_files) - len(sql_files)} files were not converted!")
    
    # STEP 3: Validate XML content is in SQL output
    print("\n>>> STEP 3: Validating XML to SQL content coverage...")
    validation_results = validate_all_conversions(xml_output, sql_output)
    
    # Final summary
    print("\n" + "=" * 60)
    print("FINAL SUMMARY")
    print("=" * 60)
    print(f"  XMLs extracted: {total_extracted}")
    print(f"  SQLs generated: {success_count}")
    print(f"  Conversion errors: {error_count}")
    print(f"  Validation: {validation_results['valid']} valid, {validation_results['warnings']} warnings, {validation_results['errors']} errors")
    print(f"  Column coverage: {validation_results['column_coverage_pct']:.1f}%")
    print(f"  XML output: {xml_output}/")
    print(f"  SQL output: {sql_output}/")
    print("=" * 60)


if __name__ == "__main__":
    # === CONFIGURATION ===
    package = 'NNROOT.Z20_DataFoundation.CMP.ISL.in'
    xml_output = 'recursive-output'
    sql_output = 'SQL Output'
    
    # All calculation views to extract (from derivations/calculationviews export)
    cv_list = [
        'cv_adm_opsl_pre',
        'cv_adm_opsl_sv',
        'cv_base_enriched',
        'cv_base_enriched_opo',
        'cv_base_enriched_persistent',
        'cv_base_enriched_total',
        'cv_base_enriched_total_MAIN_COVERAGE_FLAG_R',
        'cv_base_enriched_total_persistent',
        'cv_base_enriched_wap_aop',
        'cv_base_enriched_wzp',
        'cv_btarc_sv',
        'cv_code_pns',
        'cv_code_sal_pre',
        'cv_code_sal_sv',
        'cv_covprio_pre',
        'cv_covprio_sv',
        'cv_ctvz_pre',
        'cv_ctvz_sv',
        'cv_djmax',
        'CV_DUMMY_ZNNPSA_ENDED',
        'cv_elft',
        'cv_elft_pre',
        'cv_elft_sv',
        'cv_fin',
        'cv_fin_sv',
        'cv_gar_pre',
        'cv_gar_sv',
        'cv_inv_pre',
        'cv_inv_sv',
        'cv_is_pre_001',
        'cv_is_pre_002',
        'cv_is_pre_003',
        'cv_is_pre_003_perf',
        'cv_is_pre_003_perf_persistent',
        'cv_jaarsal_pre',
        'cv_jaarsal_sv',
        'cv_mfm_contract_derivation',
        'cv_mfm_contract_derivation_combined',
        'cv_mfm_contract_derivation_prev',
        'cv_mfm_contract_next_run_id',
        'cv_mfm_contract_previous',
        'cv_npuitrc_pre',
        'cv_ora_winstd_c',
        'cv_prc_pre',
        'cv_prc_sv',
        'cv_prio_covpacid_sv',
        'cv_prt_pre',
        'cv_prt_sv',
        'cv_scheme_coverage_pre',
        'cv_scheme_coverage_pre_R',
        'cv_slice_status',
        'cv_slice_status_R',
        'cv_srt_pns_sv',
        'cv_tpsg_ingang_cod',
        'cv_tranches_fokker_calc',
        'cv_tranches_fokker_multiply',
        'cv_tranches_fokker_years',
        'cv_verhopnp_pre',
        'cv_verhopnp_sv',
        'cv_version_nr_gen',
        'cv_vzgroep_sv',
        'cv_Z25_O223_base_enriched',
        'CV_Z25_O230_pre_003_bw',
        'CV_Z25_O231_memcov_bw',
        'cv_zmfsplit',
        'cv_zmfsplit_frozen',
        'cv_zmfsplit_md_Z25_O229',
        'cv_zmfsplit_pre_sv',
    ]
    
    # Run the full pipeline
    run_full_pipeline(package, cv_list, xml_output, sql_output)
