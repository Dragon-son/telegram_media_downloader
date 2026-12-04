"""Safety and byte-preservation tests for reaction-driven NFO rating updates."""
import xml.etree.ElementTree as ET

import pytest

from plugins.emby.nfo import MAX_NFO_BYTES, set_direct_rating


def test_duplicate_and_self_closing_direct_ratings_change_consistently():
    original = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n<?before keep?>'
        b'<movie><title>Tom &amp; Jerry</title><!--keep outside-->'
        b'<rating>old value<?inside keep?> trailing text</rating>'
        b'<rating slot="self" /><customrating>TV-MA</customrating>'
        b'<plot>3 &lt; 4 &amp; safe</plot></movie><?after keep?>'
    )

    updated = set_direct_rating(original, '123.4')
    root = ET.fromstring(updated)

    assert [node.text for node in root.findall('rating')] == ['123.4', '123.4']
    assert root.findtext('customrating') == 'TV-MA'
    assert root.findtext('title') == 'Tom & Jerry'
    assert root.findtext('plot') == '3 < 4 & safe'
    for preserved in (b'<?before keep?>', b'<?inside keep?>', b'<?after keep?>',
                      b'<!--keep outside-->', b'<title>Tom &amp; Jerry</title>',
                      b'<plot>3 &lt; 4 &amp; safe</plot>', b'<customrating>TV-MA</customrating>'):
        assert preserved in updated
    assert b'<rating slot="self" >123.4</rating>' in updated
    assert set_direct_rating(updated, '123.4') == updated


def test_missing_rating_is_inserted_without_reserializing_other_xml_bytes():
    original = (
        b'<?keep before?><movie kind="fixture"><title>A &amp; B</title>'
        b'<customrating>PG-13</customrating><plot>Keep &lt; this &amp; that</plot>'
        b'</movie><?keep after?>'
    )
    expected = original.replace(b'</movie>', b'<rating>0.0</rating></movie>', 1)

    updated = set_direct_rating(original, '0.0')

    assert updated == expected
    root = ET.fromstring(updated)
    assert root.findtext('rating') == '0.0'
    assert root.findtext('customrating') == 'PG-13'


def test_self_closing_movie_root_is_expanded_only_to_add_the_rating():
    assert set_direct_rating(b'<movie id="x"/>', '7.1') == (
        b'<movie id="x"><rating>7.1</rating></movie>')


@pytest.mark.parametrize('invalid', [
    b'<!DOCTYPE movie [<!ENTITY x "expanded">]><movie>&x;</movie>',
    b'<!ENTITY x "expanded"><movie/>',
    b'<tvshow><rating>1.0</rating></tvshow>',
    b'<movie><rating><value>1.0</value></rating></movie>',
    b'<movie><rating>unclosed</movie>',
    b'\xff\xfe<\x00m\x00o\x00v\x00i\x00e\x00/\x00>\x00',
    b'<movie>' + b' ' * MAX_NFO_BYTES + b'</movie>',
])
def test_unsafe_or_unbounded_nfo_is_rejected(invalid):
    with pytest.raises(ValueError):
        set_direct_rating(invalid, '1.0')


def test_xml_depth_limit_rejects_deeply_nested_nfo():
    deeply_nested = b'<movie>' + b'<x>' * 128 + b'value' + b'</x>' * 128 + b'</movie>'
    with pytest.raises(ValueError):
        set_direct_rating(deeply_nested, '1.0')


def test_doctype_like_text_inside_a_comment_is_not_a_declaration():
    original = b'<movie><!-- literal <!DOCTYPE is inert --></movie>'
    updated = set_direct_rating(original, '2.0')
    assert b'<!-- literal <!DOCTYPE is inert -->' in updated
    assert ET.fromstring(updated).findtext('rating') == '2.0'


@pytest.mark.parametrize('value', ['1', '1.00', '-1.0', 'nan', '1.2<rating>'])
def test_rating_value_must_be_one_decimal(value):
    with pytest.raises(ValueError):
        set_direct_rating(b'<movie/>', value)
