"""The parser states what each component does as typed facts; no other module reads an SSIS property name."""
import re
from pathlib import Path

import pytest

import modernizer
from modernizer.dtsx import (
    Component,
    Conversion,
    Derivation,
    DimensionRoles,
    Lookup,
    Output,
    column_facts,
    parse_folder,
)

ROOT = Path(__file__).resolve().parents[1]
# Property names of the SSIS package format, and the two keys the parser adds to an input column.
PROPERTY_NAMES = [
    "SqlCommand", "OpenRowset", "TableOrViewName", "BulkInsertTableName", "AccessMode", "ConnectionType", "SourceCode",
    "Expression", "FriendlyExpression", "JoinToReferenceColumn", "CopyFromReferenceColumn", "NoMatchBehavior", "JoinType",
    "NumKeyColumns", "TreatNullsAsEqual", "cachedSortKeyPosition", "sortKeyPosition", "ColumnType", "AggregationType", "AggregationColumnId", "SourceInputColumnLineageID", "OutputColumnLineageID",
    "InputColumnID", "SortColumnId", "CustomLineageID", "CacheColumnName", "ReferenceTableName", "RefTermTable", "RefTermColumn",
    "UserComponentTypeName", "usageType", "externalColumn", "EliminateDuplicates", "NewSortKeyPosition", "EvaluationOrder", "isErrorOut",
    "Disabled",
]


def test_only_the_parser_reads_ssis_property_names():
    found = []
    for module in sorted(Path(modernizer.__file__).parent.glob("*.py")):
        if module.name == "dtsx.py":
            continue
        text = module.read_text(encoding="utf-8")
        if re.search(r"\.props\b", text):
            found.append(f"{module.name} reads raw properties")
        found += [f"{module.name} names the property {name}" for name in PROPERTY_NAMES if re.search(rf"""["']{name}["']""", text)]
    assert not found


@pytest.fixture(scope="module")
def components():
    """{(package, component name): Component} of the sample estate."""
    return {(pkg.name, c.name): c for pkg in parse_folder(ROOT / "samples" / "ssis") for t in pkg.tasks
            for c in (t.dataflow.components.values() if t.dataflow else [])}


def test_a_lookup_states_what_it_compares_what_it_returns_and_what_happens_without_a_match(components):
    assert components["Load_Dim_Customer", "Lookup country"].lookup == Lookup(
        joins=(("CountryCode", "CountryCode"),), copies=(("CountryName", "CountryName"), ("Region", "Region")), no_match="ignore", cached=False)


def test_a_lookup_on_a_cache_connection_reads_no_table():
    cached = Component("L", "L", "lookup", "", {"ConnectionType": "1"}, "Cache", [("k", {"JoinToReferenceColumn": "k"})], [Output("Lookup Match Output", {}, [])])
    assert cached.reads_cache and cached.lookup.cached and cached.lookup.joins == (("k", "k"),)
    assert not Component("S", "S", "source", "", {"ConnectionType": "1"}, None, [], []).reads_cache  # only a lookup has this setting


def test_a_derived_column_states_added_and_replaced_columns_apart(components):
    assert components["Load_Dim_Customer", "Derive names"].derivations[:2] == [
        Derivation("FullName", 'TRIM(FirstName) + " " + TRIM(LastName)', False), Derivation("IsActive", 'Status == "A" ? 1 : 0', False)]
    replacing = Component("D", "D", "derived", "", {}, None, [("Name", {"FriendlyExpression": "UPPER(Name)"}), ("Other", {})],
                          [Output("Out", {}, [("Added", "wstr", {})])])
    assert replacing.derivations == [Derivation("Added", "", False), Derivation("Name", "UPPER(Name)", True)]


def test_split_conversion_and_dimension_roles_are_stated(components):
    assert components["Load_Fact_Sales", "Valid rows"].conditions == [("Rejects", "ISNULL(CustomerKey) || ISNULL(ProductKey)")]
    assert components["Load_Fact_Sales", "Convert types"].conversions == [Conversion("Output", "PriceNum", "Price", "numeric")]
    assert components["Load_Dim_Customer", "SCD DimCustomer"].dimension_roles == DimensionRoles(
        key=("CustomerID",), type1=("FullName", "IsActive"), type2=("Segment", "CountryName", "Region"), fixed=())
    assert components["Load_Finance_GL", "Apply allocation rules"].script_lines == 37


def test_facts_of_real_packages():
    real = {(pkg.name, c.name): c for pkg in parse_folder(ROOT / "tests" / "fixtures" / "real") for t in pkg.tasks
            for c in (t.dataflow.components.values() if t.dataflow else [])}
    union = real["DataMatching", "Union All"]
    assert union.union_mapping("Union All Input 1")["CleanCustomerKey"] == "CleanCustomerKey" and union.union_mapping("Union All Input 3") == {}
    assert union.union_mapping("no such input") == {}
    assert real["DataMatching", "FuzzyMatches"].reference_table == "_x005B_dbo_x005D_._x005B_CustomersClean_x005D_"  # as written in the package
    assert real["TermExtractionLookup", "Term Lookup"].term_reference == ("[dbo].[Terms]", "Term")
    assert real["DataMining", "Merge Join"].merge_join.join_type == "inner"


def test_column_facts_keep_what_the_package_says_and_nothing_else():
    facts = column_facts({"Expression": "#{A} + 1", "FriendlyExpression": "A + 1", "InputColumnID": "#{X.Columns[A]}", "SortColumnId": "0",
                          "usageType": "readWrite", "externalColumn": "Amount"})
    assert (facts.text, facts.expression, facts.links, facts.read_write, facts.external_column) == ("A + 1", "#{A} + 1", ("X.Columns[A]", "0"), True, "Amount")
    empty = column_facts({})
    assert (empty.text, empty.links, empty.feeds, empty.reference_column, empty.read_write) == ("", (), "", "", False)
    assert Component("C", "C", "sort", "", {}, None, [], []).facts("no output", "no column") == empty
