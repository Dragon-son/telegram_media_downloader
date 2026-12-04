"""Byte-preserving, bounded edits to the direct Kodi/Emby movie rating."""
import re
import xml.etree.ElementTree as ET

MAX_NFO_BYTES = 1024 * 1024
MAX_XML_DEPTH = 128
MAX_XML_ELEMENTS = 10000
_RATING_VALUE = re.compile(r"[0-9]+\.[0-9]\Z")
_UTF8_BOM = b"\xef\xbb\xbf"


class _BoundedBuilder(ET.TreeBuilder):
    def __init__(self):
        super().__init__(insert_comments=True, insert_pis=True)
        self.depth = 0
        self.elements = 0

    def start(self, tag, attrs):
        self.depth += 1
        self.elements += 1
        if self.depth > MAX_XML_DEPTH or self.elements > MAX_XML_ELEMENTS:
            raise ValueError("NFO XML exceeds structural limits")
        return super().start(tag, attrs)

    def end(self, tag):
        result = super().end(tag)
        self.depth -= 1
        return result


def _markup_end(text, start, terminator):
    end = text.find(terminator, start + 2)
    if end < 0:
        raise ValueError("malformed NFO XML markup")
    return end + len(terminator)


def _tag_token(text, start):
    cursor = start + 1
    closing = cursor < len(text) and text[cursor] == "/"
    if closing:
        cursor += 1
    name_start = cursor
    while cursor < len(text) and not text[cursor].isspace() and text[cursor] not in "/>\t\r\n":
        cursor += 1
    if cursor == name_start:
        raise ValueError("malformed NFO XML tag")
    name = text[name_start:cursor]
    quote = None
    while cursor < len(text):
        char = text[cursor]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == ">":
            break
        cursor += 1
    if cursor >= len(text) or quote is not None:
        raise ValueError("malformed NFO XML tag")
    token_end = cursor + 1
    self_closing = not closing and text[start:token_end - 1].rstrip().endswith("/")
    return token_end, closing, name, self_closing


def _scan_movie(text):
    """Find direct rating byte spans without normalizing unrelated XML bytes."""
    stack = []
    root_start = None
    root_close = None
    root_empty = False
    ratings = []
    active = None
    cursor = 0

    while cursor < len(text):
        if text[cursor] != "<":
            end = text.find("<", cursor)
            if end < 0:
                end = len(text)
            if active is not None and stack == ["movie", "rating"]:
                active["content"].append(("text", cursor, end))
            cursor = end
            continue

        if text.startswith("<!--", cursor):
            end = _markup_end(text, cursor, "-->")
            if active is not None and stack == ["movie", "rating"]:
                active["content"].append(("keep", cursor, end))
            cursor = end
            continue
        if text.startswith("<![CDATA[", cursor):
            end = text.find("]]>", cursor + 9)
            if end < 0:
                raise ValueError("malformed NFO XML CDATA")
            cursor = end + 3
            continue
        if text.startswith("<?", cursor):
            end = _markup_end(text, cursor, "?>")
            if active is not None and stack == ["movie", "rating"]:
                active["content"].append(("keep", cursor, end))
            cursor = end
            continue
        if text.startswith("<!", cursor):
            # DTDs and entity declarations can expand during XML parsing. Reject
            # every declaration other than the comments/CDATA handled above.
            raise ValueError("NFO DTD/entity declarations are not allowed")

        end, closing, name, self_closing = _tag_token(text, cursor)
        if closing:
            if not stack or stack[-1] != name:
                raise ValueError("mismatched NFO XML tags")
            if active is not None and stack == ["movie", "rating"]:
                active["close_start"] = cursor
                active["close_end"] = end
                ratings.append(active)
                active = None
            elif stack == ["movie"]:
                root_close = cursor
            stack.pop()
        else:
            if not stack:
                if root_start is not None or name != "movie":
                    raise ValueError("NFO root must be movie")
                root_start = (cursor, end)
                root_empty = self_closing
            elif stack == ["movie"] and name == "rating":
                rating = {"open_start": cursor, "open_end": end, "name": name,
                          "self_closing": self_closing, "content": []}
                if self_closing:
                    ratings.append(rating)
                else:
                    active = rating
            elif active is not None and stack == ["movie", "rating"]:
                raise ValueError("direct NFO rating must contain text only")
            if not self_closing:
                stack.append(name)
        cursor = end

    if root_start is None or stack or active is not None:
        raise ValueError("incomplete NFO XML")
    if not root_empty and root_close is None:
        raise ValueError("NFO movie element is not closed")
    return root_start, root_close, root_empty, ratings


def _open_tag_from_empty(tag):
    body = tag[1:-1].rstrip()
    if not body.endswith("/"):
        raise ValueError("invalid self-closing NFO element")
    return "<" + body[:-1] + ">"


def set_direct_rating(data, value):
    """Set every direct ``movie/rating`` to one numeric string, preserving bytes.

    Duplicate direct rating elements are deliberately kept and assigned the same
    value. Nested ratings and categorical ``customrating`` are not touched.
    Comments and processing instructions inside and outside a rating are retained.
    """
    if type(data) is not bytes or not data or len(data) > MAX_NFO_BYTES:
        raise ValueError("NFO must be a non-empty bounded byte string")
    if not isinstance(value, str) or not _RATING_VALUE.fullmatch(value):
        raise ValueError("rating must be a one-decimal numeric string")

    has_bom = data.startswith(_UTF8_BOM)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("NFO must be UTF-8 XML") from exc

    # Lexically reject DTD/entity declarations before the XML parser sees input.
    root_start, root_close, root_empty, ratings = _scan_movie(text)
    parser = ET.XMLParser(target=_BoundedBuilder())
    try:
        root = ET.fromstring(text, parser=parser)
    except (ET.ParseError, ValueError) as exc:
        raise ValueError("invalid NFO XML") from exc
    if root.tag != "movie":
        raise ValueError("NFO root must be movie")
    parsed_ratings = [child for child in list(root) if child.tag == "rating"]
    if len(parsed_ratings) != len(ratings):
        raise ValueError("NFO direct rating elements are ambiguous")

    patches = []
    for rating in ratings:
        if rating["self_closing"]:
            opening = _open_tag_from_empty(text[rating["open_start"]:rating["open_end"]])
            replacement = opening + value + "</rating>"
            patches.append((rating["open_start"], rating["open_end"], replacement))
            continue
        retained = [text[start:end] for kind, start, end in rating["content"] if kind == "keep"]
        patches.append((rating["open_end"], rating["close_start"], value + "".join(retained)))

    if not ratings:
        element = "<rating>" + value + "</rating>"
        if root_empty:
            start, end = root_start
            opening = _open_tag_from_empty(text[start:end])
            patches.append((start, end, opening + element + "</movie>"))
        else:
            patches.append((root_close, root_close, element))

    for start, end, replacement in sorted(patches, reverse=True):
        text = text[:start] + replacement + text[end:]
    updated = text.encode("utf-8")
    if has_bom:
        updated = _UTF8_BOM + updated
    if len(updated) > MAX_NFO_BYTES:
        raise ValueError("updated NFO exceeds the size limit")
    return updated


def _movie_children(data):
    """Validate bounded XML and retain exact direct-child text spans."""
    if type(data) is not bytes or not data or len(data) > MAX_NFO_BYTES:
        raise ValueError('NFO must be a non-empty bounded byte string')
    text = data.decode('utf-8-sig')
    root_start, root_close, root_empty, _ratings = _scan_movie(text)
    try:
        root = ET.fromstring(text, parser=ET.XMLParser(target=_BoundedBuilder()))
    except (ET.ParseError, ValueError) as exc:
        raise ValueError('invalid NFO XML') from exc
    children, stack, start, cursor = [], [], None, 0
    while cursor < len(text):
        cursor = text.find('<', cursor)
        if cursor < 0:
            break
        if text.startswith('<!--', cursor):
            cursor = _markup_end(text, cursor, '-->')
            continue
        if text.startswith('<?', cursor):
            cursor = _markup_end(text, cursor, '?>')
            continue
        if text.startswith('<![CDATA[', cursor):
            cursor = _markup_end(text, cursor, ']]>')
            continue
        end, closing, name, empty = _tag_token(text, cursor)
        if closing:
            if len(stack) == 2:
                children.append(text[start:end])
            stack.pop()
        else:
            if len(stack) == 1:
                if empty:
                    children.append(text[cursor:end])
                else:
                    start = cursor
            if not empty:
                stack.append(name)
        cursor = end
    tags = [child.tag for child in root if isinstance(child.tag, str)]
    if root.tag != 'movie' or len(tags) != len(children):
        raise ValueError('ambiguous NFO children')
    return text, root_start, root_close, root_empty, list(zip(tags, children))


def merge_rule_nfo(generated, existing):
    """New rule fields win; retain non-rule scanner fields, target path first.

    Only engine-authorized exact targets and indexed old NFOs are provided.
    Child XML is copied verbatim, not serialized through ElementTree.
    """
    text, start, close, empty, children = _movie_children(generated)
    covered = {tag for tag, _content in children}
    additions = []
    for data in existing:
        _text, _start, _close, _empty, old_children = _movie_children(data)
        additions.extend(content for tag, content in old_children if tag not in covered)
        covered.update(tag for tag, _content in old_children)
    if not additions:
        return generated
    extension = ''.join(additions)
    if empty:
        begin, end = start
        text = text[:begin] + _open_tag_from_empty(text[begin:end]) + extension + '</movie>' + text[end:]
    else:
        text = text[:close] + extension + text[close:]
    result = (_UTF8_BOM if generated.startswith(_UTF8_BOM) else b'') + text.encode('utf-8')
    _movie_children(result)  # Reject unbound scanner namespaces or size growth.
    return result
