"""
XML validation utilities.

Provides FB2 XML validation using XSD schema and tag cleaning.
"""

import os
from lxml import etree


# F2: XSD schema cache - FictionBook.xsd is static; parsing it on
# every validate_fb2 call wasted time on repeated validations.
_XSD_CACHE = {}


def _get_fb2_schema():
    """Lazily load and cache the FictionBook XSD schema.

    Returns:
        Tuple of (XMLSchema or None, schema_path).
    """
    if 'schema' not in _XSD_CACHE:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        schema_path = os.path.join(base_dir, 'schemas', 'FictionBook.xsd')
        if os.path.exists(schema_path):
            _XSD_CACHE['schema'] = etree.XMLSchema(etree.parse(schema_path))
        else:
            _XSD_CACHE['schema'] = None
        _XSD_CACHE['path'] = schema_path
    return _XSD_CACHE['schema'], _XSD_CACHE['path']


def _format_error_log(error_log) -> list:
    """Format lxml error-log entries as 'Line N, Column M: message' strings.

    Shared by the schema-validation and XMLSyntaxError paths, which previously
    carried identical formatting loops.
    """
    return [f"Line {error.line}, Column {error.column}: {error.message}"
            for error in error_log]


def validate_fb2(xml_string: str) -> list:
    """
    Validates the FB2 XML string using lxml and the local XSD schema.
    
    Args:
        xml_string: FB2 XML string to validate
        
    Returns:
        List of error strings with line numbers. Empty list if valid.
    """
    errors = []
    try:
        # Load XSD Schema (F2: cached - the XSD file is static)
        xml_schema, schema_path = _get_fb2_schema()
        if xml_schema is None:
            return [f"Schema file not found at: {schema_path}"]

        # Parse XML string
        # DEF-C6: never resolve entities/DTDs (XXE, entity-expansion DoS) on
        # untrusted input; huge_tree keeps valid books whose <binary> payloads
        # exceed lxml's default ~10 MB text-node limit from being rejected.
        parser = etree.XMLParser(
            recover=False, resolve_entities=False, no_network=True, huge_tree=True
        )
        doc = etree.fromstring(xml_string.encode('utf-8'), parser)
        
        # Validate against schema
        if not xml_schema.validate(doc):
            errors.extend(_format_error_log(xml_schema.error_log))

    except etree.XMLSyntaxError as e:
        errors.extend(_format_error_log(e.error_log))
            
    except Exception as e:
        errors.append(f"General Validation Error: {str(e)}")
        
    return errors
