"""Single XML parsing preserves public semantics and independent archive checks."""

import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

from phone_agent import perception
from phone_agent.common import ui_tree
from phone_agent.common.errors import AgentError
from phone_agent.common.models import Observation, UIFile
from phone_agent.device.observer import AndroidObserver
from phone_agent.knowledge import update_tools
from phone_agent.perception import tree
from phone_agent.runtime import verification_witness

NODE = '<node text="Home" bounds="[0,0][20,20]"/>'
XML = f'<hierarchy package="fixture.app">{NODE}</hierarchy>'


@pytest.fixture
def parse_calls(monkeypatch):
    parser = Mock(wraps=ui_tree.ET.fromstring)
    monkeypatch.setattr(ui_tree.ET, "fromstring", parser)
    return parser


def test_legacy_exports_and_package_alias_are_preserved():
    for module in (ui_tree, tree, perception):
        assert module.parse_hierarchy is ui_tree.parse_hierarchy
        assert module.extract_package is ui_tree.extract_package
        assert module.package_from_hierarchy is ui_tree.extract_package


@pytest.mark.parametrize(
    "xml,package",
    [
        (XML, "fixture.app"),
        ('<hierarchy package=" root "><node package="child"/></hierarchy>', "root"),
        ('<hierarchy package=" "><node package=" first "/><node package="second"/></hierarchy>', "first"),
        ('<hierarchy><node><node package="deep"/></node><node package="later"/></hierarchy>', "deep"),
        ('<hierarchy><node bounds="bad" visible="false" package="hidden"/></hierarchy>', "hidden"),
        ("<hierarchy/>", None),
        (" \n ", None),
    ],
)
def test_combined_parser_preserves_package_priority(xml, package, parse_calls):
    elements, actual = ui_tree.parse_hierarchy_with_package(xml)
    assert parse_calls.call_count == bool(xml.strip())
    assert actual == package == ui_tree.extract_package(xml)
    assert elements == ui_tree.parse_hierarchy(xml)


@pytest.mark.parametrize("visibility", ["visible", "visible-to-user", "displayed"])
def test_combined_parser_keeps_dom_order_boundsless_parents_and_native_state(visibility):
    xml = f"""<hierarchy><node {visibility}="false" enabled="false">
      <node text="hidden" bounds="[0,0][20,20]" {visibility}="true" enabled="true"
        checkable=" TRUE " checked="false" selected="invalid"/>
      </node><node text="bad" bounds="[20,20][10,10]"/>
      <node text="zero" bounds="[0,0][0,1]"/>
      <node text="good" bounds="[-1,0][20,20]" clickable="true" focused="true" scrollable="true"/>
      <node bounds="garbage"><node text="child" bounds="[1,1][2,2]"/></node></hierarchy>"""
    elements, package = ui_tree.parse_hierarchy_with_package(xml)
    assert package is None
    assert elements == ui_tree.parse_hierarchy(xml)
    assert [node.text for node in elements] == ["hidden", "zero", "good", "child"]
    assert [node.visible for node in elements] == [False, False, True, True]
    assert [node.enabled for node in elements] == [False, True, True, True]
    assert elements[0].checkable is True and elements[0].checked is False
    assert elements[0].selected is None
    assert elements[2].clickable and elements[2].focused and elements[2].scrollable
    assert elements[2].bounds.left == -1


@pytest.mark.parametrize("xml", ["<hierarchy><node>", "garbage", "<a/><b/>"])
def test_combined_parser_preserves_malformed_xml_error(xml):
    errors = []
    for parser in (ui_tree.parse_hierarchy, ui_tree.extract_package, ui_tree.parse_hierarchy_with_package):
        with pytest.raises(AgentError) as error:
            parser(xml)
        errors.append(error.value.as_dict())
    assert errors[0] == errors[1] == errors[2]
    assert errors[0]["error"] == "E_INVALID_HIERARCHY"


@pytest.mark.parametrize("xml", [XML, "<hierarchy>", " \n ", ""])
def test_observer_parses_each_fresh_dump_once(tmp_path, parse_calls, xml):
    hierarchy = Mock()
    hierarchy.dump_hierarchy.return_value = xml
    observer = AndroidObserver(Mock(spec=[]), hierarchy, tmp_path)
    for count in (1, 2):
        snapshot = observer.read_tree("compressed")
        assert parse_calls.call_count == count * bool(xml.strip())
        assert hierarchy.dump_hierarchy.call_count == count
        hierarchy.dump_hierarchy.assert_called_with(mode="compressed")
        if xml:
            assert Path(snapshot.xml_ref).read_text() == xml
        else:
            assert snapshot.xml_ref is None
        assert bool(snapshot.elements) == (xml == XML)
        assert snapshot.app_package == ("fixture.app" if xml == XML else None)
        assert snapshot.diagnostics["app_package_source"] == ("xml" if xml == XML else None)
        if xml == "<hierarchy>":
            assert snapshot.diagnostics["T0_error"]["error"] == "E_INVALID_HIERARCHY"
        else:
            assert "T0_error" not in snapshot.diagnostics


@pytest.fixture
def archived(tmp_path):
    path = tmp_path / "Evidence" / "tree.xml"
    path.parent.mkdir()
    path.write_text(XML)
    return Observation(
        observation_id="source",
        captured_at=1,
        screen_width=20,
        screen_height=40,
        app_package="fixture.app",
        xml_ref=str(path),
        elements=ui_tree.parse_hierarchy(XML),
        layout_signature="source",
        diagnostics={"tree_complete": True},
    )


def test_candidate_parses_once_and_rechecks_source_bytes(archived, tmp_path, parse_calls, monkeypatch):
    reader = Mock(wraps=update_tools.read_bytes)
    monkeypatch.setattr(update_tools, "read_bytes", reader)
    evidence = update_tools._Evidence(tmp_path)
    for count in (1, 2):
        result = update_tools._check_t0_xml(evidence, archived)
        assert result == {"path": archived.xml_ref, "sha256": hashlib.sha256(XML.encode()).hexdigest()}
        assert parse_calls.call_count == reader.call_count == count
    evidence.recheck()
    assert reader.call_count == 3 and parse_calls.call_count == 2
    Path(archived.xml_ref).write_text(XML + " ")
    with pytest.raises(AgentError) as error:
        evidence.recheck()
    assert error.value.details["reason"] == "source_file_changed"
    assert reader.call_count == 4 and parse_calls.call_count == 2


@pytest.mark.parametrize("with_frame", [False, True])
async def test_witness_parses_once_per_recognition_and_keeps_source_rechecks(
    archived, tmp_path, parse_calls, monkeypatch, with_frame
):
    if with_frame:
        path = tmp_path / "frame.png"
        frame = Image.new("RGB", (20, 40), "white")
        frame.save(path)
        archived = archived.model_copy(
            update={
                "screenshot_ref": str(path),
                "diagnostics": {"frame_sha256": hashlib.sha256(frame.tobytes()).hexdigest()},
            }
        )
    xml_reads = []
    read_bytes = Path.read_bytes

    def read(path):
        xml_reads.append(path)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    frame_digest = Mock(wraps=verification_witness._frame_digest)
    monkeypatch.setattr(verification_witness, "_frame_digest", frame_digest)
    for count in (1, 2):
        witness = await verification_witness.archived_witness_observation(
            archived, "T0", UIFile(app_id="fixture")
        )
        assert witness.elements == archived.elements
        assert witness.diagnostics["tree_complete"] is True
        assert witness.diagnostics["archive_reads"] == {"xml": 1, "frame": 2 * with_frame}
        assert witness.diagnostics["device_reads"] == {"dump": 0, "frame": 0, "state": 0}
        assert parse_calls.call_count == count
        assert xml_reads == [Path(archived.xml_ref)] * (2 * count)
        assert frame_digest.call_count == 2 * count * with_frame


@pytest.mark.parametrize(
    "xml,empty_nodes,candidate_reason,witness_reason",
    [
        ("", False, "xml_package_mismatch", "archived_tree_incomplete"),
        ("<hierarchy/>", False, "xml_package_mismatch", "archived_tree_incomplete"),
        ('<hierarchy package="fixture.app"/>', False, "tree_incomplete", "archived_tree_incomplete"),
        (XML.replace("fixture.app", "foreign"), True, "xml_package_mismatch", "archived_tree_incomplete"),
        (
            XML.replace("fixture.app", "foreign").replace("Home", "Other"),
            False,
            "xml_package_mismatch",
            "archived_xml_package_mismatch",
        ),
        (XML.replace("Home", "Other"), False, "xml_nodes_mismatch", "archived_xml_nodes_mismatch"),
        ("<hierarchy>", True, "xml_invalid", None),
    ],
)
def test_xml_consumers_keep_distinct_error_order(
    archived, tmp_path, xml, empty_nodes, candidate_reason, witness_reason
):
    Path(archived.xml_ref).write_text(xml)
    if empty_nodes:
        archived = archived.model_copy(update={"elements": []})
    with pytest.raises(AgentError) as error:
        update_tools._check_t0_xml(update_tools._Evidence(tmp_path), archived)
    assert error.value.code == "E_EVIDENCE_BINDING"
    assert error.value.details["reason"] == candidate_reason
    with pytest.raises(AgentError) as error:
        verification_witness._tree(archived)
    if witness_reason is None:
        assert error.value.code == "E_INVALID_HIERARCHY"
    else:
        assert error.value.code == "E_UNVERIFIED_LEARNING"
        assert error.value.details["reason"] == witness_reason


def test_witness_rejects_xml_changed_between_independent_reads(archived, monkeypatch, parse_calls):
    read_bytes = Path.read_bytes
    reads = []

    def read(path):
        reads.append(path)
        if len(reads) == 2:
            path.write_text(XML + " ")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    with pytest.raises(AgentError) as error:
        verification_witness._tree(archived)
    assert error.value.details["reason"] == "archived_xml_changed_during_read"
    assert reads == [Path(archived.xml_ref)] * 2
    parse_calls.assert_called_once_with(XML)
