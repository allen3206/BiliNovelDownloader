"""讀取核心明列的單本 EPUB；只建立新繁體檔，不操作書庫或更名來源。"""
import base64
import hashlib
import io
import logging
import re
import stat
import struct
import unicodedata
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from lxml import etree as xml
import opencc
from PIL import Image

S2TW_CONVERTER = opencc.OpenCC('s2tw')

# 初始離線保護值，實機放行前以代表性大書再校準。
_MAX_ENTRIES = 20_000
_MAX_TOTAL = 2 * 1024**3
_MAX_MEMBER = 256 * 1024**2
_MAX_XML = 32 * 1024**2
_MAX_PIXELS = 24_000_000
_CHUNK = 256 * 1024
_MIME = b'application/epub+zip'
_LANG = '{http://www.w3.org/XML/1998/namespace}lang'
_ID = '{http://www.w3.org/XML/1998/namespace}id'
_DC = '{http://purl.org/dc/elements/1.1/}'
_HUMAN_FIELDS = {_DC + key for key in ('title', 'creator', 'publisher', 'subject',
                                      'description', 'contributor')}
_NCX = 'application/x-dtbncx+xml'
_XHTML = 'application/xhtml+xml'
_SOURCE = re.compile(
    r'https?://(?:(?:tw|www|m)\.)?(?:linovelib\.com|bilinovel\.(?:com|net))'
    r'/novel/([0-9]{1,18})(?:\.html)?/?', re.I | re.ASCII)


@dataclass
class EpubInfo:
    source_id: str | None
    warnings: list[str] = field(default_factory=list)


def _check(event):
    if event is not None and event.is_set():
        raise InterruptedError('已取消 EPUB 處理')


@contextmanager
def _at(name):
    try:
        yield
    except (ValueError, zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError,
            xml.XMLSyntaxError, struct.error) as error:
        raise ValueError(f'{name}: {error}') from error


def _local(node):
    return xml.QName(node).localname if isinstance(node.tag, str) else ''


def _resolve(base, uri):
    """回傳成員名、錨點。外部網址只分類，永遠不開啟。"""
    uri = (uri or '').strip()
    if not uri:
        raise ValueError(f'{base}: 引用空白')
    parts = urlsplit(uri)
    if parts.scheme or parts.netloc or uri.startswith('//'):
        return None, ''
    if re.search(r'%(?![\da-fA-F]{2})', uri):
        raise ValueError(f'{base}: URI 編碼錯誤')
    path = unquote(parts.path, errors='strict')
    fragment = unquote(parts.fragment, errors='strict')
    if not path:
        return base, fragment
    if path.startswith('/') or '\\' in path or '\x00' in path:
        raise ValueError(f'{base}: 引用路徑不合法')
    segments = base.split('/')[:-1]
    for part in path.split('/'):
        if part == '..':
            if not segments:
                raise ValueError(f'{base}: 引用越出 EPUB 根目錄')
            segments.pop()
        elif part not in ('', '.'):
            segments.append(part)
    return '/'.join(segments), fragment


def _parse(raw, expected):
    # 不接受內部 DTD、實體宣告或 UTF-16；允許常見的 <!DOCTYPE html>。
    raw.decode('utf-8-sig', errors='strict')
    if b'\0' in raw or b'<!ENTITY' in raw or re.search(br'<!DOCTYPE[^>]*\[', raw):
        raise ValueError('不支援的編碼或實體宣告')
    parser = xml.XMLParser(encoding='UTF-8', resolve_entities=False, load_dtd=False,
                           no_network=True, recover=False, strip_cdata=False)
    declaration = re.match(br"""(?:\xef\xbb\xbf)?<\?xml\s[^?]*encoding\s*=\s*['"]([^'"]+)""", raw)
    if declaration and declaration[1].lower() not in (b'utf-8', b'utf8'):
        raise ValueError('僅支援 UTF-8 XML')
    root = xml.fromstring(raw, parser)
    if _local(root) != expected:
        raise ValueError(f'缺少根節點 {expected}')
    if root.xpath('//*[@xml:base]') or root.find('.//{*}base') is not None:
        raise ValueError('不支援變更文件基底路徑')
    return root


def _check_archive(archive, traditional):
    entries = archive.infolist()
    if not entries or len(entries) > _MAX_ENTRIES:
        raise ValueError('ZIP 項目數異常')
    seen, total = set(), 0
    for entry in entries:
        name = entry.filename
        key = unicodedata.normalize('NFC', name.removesuffix('/')).casefold()
        if (entry.orig_filename != name or '\\' in name or ':' in name
                or any(p in ('', '.', '..') for p in key.split('/'))
                or stat.S_ISLNK(entry.external_attr >> 16)):
            raise ValueError(f'非法 ZIP 成員路徑: {name}')
        if key in seen:
            raise ValueError(f'ZIP 成員重名: {name}')
        seen.add(key)
        total += entry.file_size
        if entry.file_size > _MAX_MEMBER or total > _MAX_TOTAL:
            raise ValueError(f'ZIP 展開量超限: {name}')
        if (entry.flag_bits & 1 or entry.compress_type not in
                (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ValueError(f'加密或未知壓縮法: {name}')
    mime = entries[0]
    if mime.filename != 'mimetype' or mime.header_offset != 0 or mime.file_size != len(_MIME):
        raise ValueError('首項 mimetype 不正確')
    # 核對實際 local header，中央目錄不一定反映 local extra。
    archive.fp.seek(0)
    magic, _, flags, method, _, name_len, extra_len = struct.unpack(
        '<4sHHH16sHH', archive.fp.read(30))
    # 0.2.52 只在中央目錄附帶 UT 修改時間（0x5455、長度 5、旗標 1）。
    # 不接受其他欄位、local extra 或繁體成品的額外欄位。
    central_mtime = (not traditional and len(mime.extra) == 9
                     and mime.extra.startswith(b'UT\x05\x00\x01'))
    if (magic != b'PK\x03\x04' or name_len != 8 or archive.fp.read(8) != b'mimetype'
            or extra_len or (mime.extra and not central_mtime)
            or flags & 1 or method != mime.compress_type
            or archive.read(mime) != _MIME):
        raise ValueError('mimetype 內容或標頭不正確')
    if traditional and method != zipfile.ZIP_STORED:
        raise ValueError('繁體 mimetype 須未壓縮')
    return method


class _Book:
    def __init__(self, archive, event, traditional=False):
        self.archive, self.event, self.traditional = archive, event, traditional
        self.mimetype_method = _check_archive(archive, traditional)
        self.warnings = set()
        self.names = {entry.filename for entry in archive.infolist() if not entry.is_dir()}
        self.expanded = 0
        self.container_raw = self.raw_document('META-INF/container.xml')
        with _at('META-INF/container.xml'):
            container = _parse(self.container_raw, 'container')
        roots = container.findall('{*}rootfiles/{*}rootfile')
        if len(roots) != 1 or not roots[0].get('full-path'):
            raise ValueError('container 需有唯一 OPF')
        self.opf = roots[0].get('full-path')
        self.opf_raw = self.raw_document(self.opf)
        with _at(self.opf):
            self.package = _parse(self.opf_raw, 'package')
            self.items, self.types, self.tocs = {}, {}, set()
            self.images = {}
            self.anchors, self.links = {}, set()
            self._manifest()
            sources = self.package.findall(f'{{*}}metadata/{_DC}source')
            ids = [_SOURCE.fullmatch((element.text or '').strip()) for element in sources]
            recognized = {str(int(match[1])) for match in ids if match}
            if len(recognized) > 1:
                raise ValueError('書籍來源 ID 互相矛盾')
            self.source_id = next(iter(recognized), None)
            self.confirmed = self.source_id if all(ids) else None

    def chunks(self, name):
        _check(self.event)
        size = 0
        with self.archive.open(name) as fp:
            while True:
                _check(self.event)
                part = fp.read(_CHUNK)
                if not part:
                    break
                size += len(part)
                self.expanded += len(part)
                if size > _MAX_MEMBER or self.expanded > _MAX_TOTAL:
                    raise ValueError('實際展開量超限')
                yield part
        if size != self.archive.getinfo(name).file_size:
            raise ValueError('ZIP 成員長度不符')

    def raw_document(self, name):
        with _at(name):
            if name not in self.names:
                raise ValueError('缺少必要文件')
            if self.archive.getinfo(name).file_size > _MAX_XML:
                raise ValueError('XML 檔案超限')
            return b''.join(self.chunks(name))

    def _manifest(self):
        if any(len(self.package.findall('{*}' + kind)) != 1 for kind in ('manifest', 'spine')):
            raise ValueError('需有唯一 manifest 與 spine')
        for item in self.package.findall('{*}manifest/{*}item'):
            key, kind = item.get('id'), item.get('media-type', '')
            if not key or any(c.isspace() for c in key) or key in self.items:
                raise ValueError('manifest ID 空白或重複')
            if not kind.strip():
                raise ValueError(f'manifest 缺少資源類型: {key}')
            if kind.startswith('image/') and not item.get('href', '').strip():
                self.warnings.add(f'{self.opf}: 圖片 {key} 引用空白')
                self.items[key] = None
                continue
            name, fragment = _resolve(self.opf, item.get('href'))
            self.items[key] = name
            if name is None and kind.startswith('image/'):
                self.warnings.add(f'{self.opf}: 遠端圖片 {key}')
                continue
            if not name or fragment or name in self.types or name == self.opf:
                raise ValueError(f'manifest 引用異常: {key}')
            if name not in self.names and not kind.startswith('image/'):
                raise ValueError(f'manifest 缺少 {name}')
            self.types[name] = kind
            if 'nav' in item.get('properties', '').split():
                self.tocs.add(name)
        spine = self.package.find('{*}spine')
        refs = self.package.findall('{*}spine/{*}itemref')
        if not self.items or not refs:
            raise ValueError('缺少 manifest 或 spine')
        self.spine = [self.items.get(ref.get('idref')) for ref in refs]
        if any(name not in self.names for name in self.spine):
            raise ValueError('spine 指向不存在的章節')
        self.chapters = set(self.spine)
        if 'toc' in spine.attrib:
            name = self.items.get(spine.get('toc'))
            if not name or self.types[name] != _NCX:
                raise ValueError('spine 指向不存在的 NCX 導覽')
            self.tocs.add(name)

    def check_metadata(self):
        if len(self.package.findall('{*}metadata')) != 1:
            raise ValueError('需有唯一 metadata')
        metadata = self.package.find('{*}metadata')
        titles = self.package.findall(f'{{*}}metadata/{_DC}title')
        language = self.package.find(f'{{*}}metadata/{_DC}language')
        if not any((title.text or '').strip() for title in titles):
            raise ValueError('缺少書名')
        if language is None or not (language.text or '').strip():
            raise ValueError('缺少書籍語言')
        if self.traditional and language.text != 'zh-TW':
            raise ValueError('主要語言不是 zh-TW')
        if not self.tocs or any(self.types[n] not in (_XHTML, _NCX) for n in self.tocs):
            raise ValueError('缺少必要導覽')
        if not self.chapters.difference(self.tocs):
            raise ValueError('只有導覽，沒有正文章節')
        if any(self.types[n] != _XHTML for n in self.spine):
            raise ValueError('spine 有不支援的章節格式')
        for name, kind in self.types.items():
            if kind.startswith('image/'):
                self._image(name, self.opf)
        for meta in metadata.findall('{*}meta'):
            if meta.get('name') == 'cover':
                name = self.items.get(meta.get('content'))
                if not name or not self.types[name].startswith('image/'):
                    self.warnings.add(f'{self.opf}: 封面未宣告或缺檔')

    def _image(self, name, document):
        if name not in self.names:
            self.warnings.add(f'{document}: 圖片缺檔 {name}')
            return False
        if not self.types.get(name, '').startswith('image/'):
            self.warnings.add(f'{document}: 圖片未宣告 {name}')
        if name not in self.images:
            _check(self.event)
            with self.archive.open(name) as fp:
                self.images[name] = (self.archive.getinfo(name).file_size <= _MAX_XML
                                     and _readable_image(fp))
        if not self.images[name]:
            self.warnings.add(f'{document}: 圖片損壞、超限或格式不支援 {name}')
        return self.images[name]

    def image_reference(self, name, uri):
        if not uri or not uri.strip():
            self.warnings.add(f'{name}: 圖片引用空白')
            return False
        if uri.lower().startswith('data:'):
            try:
                header, data = uri.split(',', 1)
                if header.lower().startswith('data:image/') and header.lower().endswith(';base64'):
                    if _readable_image(io.BytesIO(base64.b64decode(data, validate=True))):
                        return True
            except ValueError:
                pass
            self.warnings.add(f'{name}: 內嵌圖片格式錯誤')
            return False
        target, _ = _resolve(name, uri)
        if target is None:
            self.warnings.add(f'{name}: 遠端圖片')
            return False
        return self._image(target, name)

    def inspect(self, name, root):
        is_ncx = self.types[name] == _NCX
        if self.traditional and (root.get(_LANG) != 'zh-TW' or
                                 (not is_ncx or 'lang' in root.attrib) and root.get('lang') != 'zh-TW'):
            raise ValueError('文件根語言不是 zh-TW')
        if is_ncx:
            toc = root.find('{*}navMap')
            links = [] if toc is None else toc.findall('.//{*}content')
        else:
            body = root.find('{*}body')
            if body is None:
                raise ValueError('缺少 body')
            anchors = self.anchors[name] = set()
            for node in root.iter():
                for value in {node.get('id'), node.get(_ID)} - {None}:
                    if not value or value in anchors:
                        raise ValueError('章節錨點空白或重複')
                    anchors.add(value)
            pictures = False
            for node in body.iter():
                kind = _local(node)
                if kind in ('img', 'image'):
                    uri = (node.get('src') if kind == 'img' else
                           node.get('href') or node.get('{http://www.w3.org/1999/xlink}href'))
                    readable = self.image_reference(name, uri)
                    pictures |= readable and not any(_hidden(parent) for parent in (node, *node.iterancestors()))
            if name in self.chapters and not pictures and not _has_text(body):
                raise ValueError('空白章節或唯一正文圖失效')
            navs = body.findall('.//{*}nav')
            links = [a for nav in navs
                     if 'toc' in nav.get('{http://www.idpf.org/2007/ops}type', 'toc').split()
                     for a in nav.findall('.//{*}a')]
            for a in body.findall('.//{*}a[@href]'):
                target, fragment = _resolve(name, a.get('href'))
                if target is not None:
                    self.links.add((name, target, fragment))
        if name in self.tocs:
            if not links:
                raise ValueError('導覽沒有章節')
            has_content = False
            for link in links:
                target, fragment = _resolve(name, link.get('src' if is_ncx else 'href'))
                if target not in self.chapters:
                    raise ValueError('導覽未指向 spine 章節')
                has_content |= target not in self.tocs
                self.links.add((name, target, fragment))
            if not has_content:
                raise ValueError('導覽未指向任何正文章節')

    def verify_links(self):
        for origin, target, fragment in self.links:
            if target not in self.names or (fragment and target in self.anchors
                                            and fragment not in self.anchors[target]):
                raise ValueError(f'{origin}: 未解析的引用 {target}#{fragment}')


def _readable_image(fp):
    try:
        with Image.open(fp, formats=('JPEG', 'PNG', 'GIF', 'WEBP', 'BMP')) as image:
            if image.width * image.height > _MAX_PIXELS:
                return False
            image.load()
            return True
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def _hidden(node):
    return 'hidden' in node.attrib or _local(node) in ('', 'script', 'style', 'template', 'head')


def _has_text(node):
    # 開啟「在每章開頭添加章節標題」時，標題本身不代表正文已交付。
    if _hidden(node) or _local(node) in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
        return False
    if _visible(node.text):
        return True
    return any(_has_text(child) or _visible(child.tail) for child in node)


def _visible(text):
    return bool(text and re.search(r'[^\s\u200b\u200c\u200d\u2060\ufeff]', text))


def _translate_tree(root, event):
    """按可見連續文字繁化；詞組跨行內標籤仍可辨識，保留節點與屬性邊界。"""
    run = []

    def flush():
        if not run:
            return
        _check(event)
        pieces = [getattr(node, key) for node, key in run]
        text = ''.join(pieces)
        if text.strip():
            converted = S2TW_CONVERTER.convert(text)
            if len(converted) != len(text):
                # s2tw 通常等長；不等長時不可將字誤移至相鄰標籤。
                for (node, key), piece in zip(run, pieces):
                    setattr(node, key, S2TW_CONVERTER.convert(piece))
            else:
                offset = 0
                for (node, key), piece in zip(run, pieces):
                    setattr(node, key, converted[offset:offset + len(piece)])
                    offset += len(piece)
        run.clear()

    def visit(node):
        tag = _local(node)
        lang = node.get(_LANG) or node.get('lang') or ''
        if (tag in ('', 'script', 'style', 'template')
                or (node is not root and lang and not lang.lower().startswith('zh'))):
            flush()
            return
        inline = tag in ('a', 'span', 'em', 'b', 'i', 'strong', 'u', 's', 'small', 'mark')
        if not inline:
            flush()
        for attribute in ('alt', 'title', 'aria-label'):
            if node.get(attribute):
                node.set(attribute, S2TW_CONVERTER.convert(node.get(attribute)))
        if node.text:
            run.append((node, 'text'))
        for child in node:
            visit(child)
            if child.tail:
                run.append((child, 'tail'))
        if not inline:
            flush()

    kind = _local(root)
    if kind == 'package':
        root.find(f'{{*}}metadata/{_DC}language').text = 'zh-TW'
        for node in root.find('{*}metadata'):
            if node.tag in _HUMAN_FIELDS:
                visit(node)
            elif node.get('name') == 'calibre:series' and node.get('content'):
                node.set('content', S2TW_CONVERTER.convert(node.get('content')))
    else:
        root.set(_LANG, 'zh-TW')
        if kind == 'html' or 'lang' in root.attrib:
            root.set('lang', 'zh-TW')
        if kind == 'html':
            visit(root)
        else:
            for node in root.iter('{*}text'):
                visit(node)
    flush()
    return xml.tostring(root.getroottree(), encoding='UTF-8', xml_declaration=True)


@contextmanager
def _open_book(path, event=None, traditional=False):
    path = Path(path)
    _check(event)
    with _at(path.name):
        if not path.is_file() or not path.stat().st_size:
            raise ValueError('EPUB 不存在或為空')
        with zipfile.ZipFile(path) as archive:
            yield _Book(archive, event, traditional)


def read_source_id(path, *, incoming=False):
    """新書只要有可辨認的其他 ID 就擋下；舊夾須所有來源皆可確認。"""
    if incoming:
        with _open_book(path) as book:
            return book.source_id
    try:
        with _open_book(path) as book:
            return book.confirmed
    except (ValueError, OSError):
        return None


def validate_basic_epub(path, cancel_event=None):
    """核心整批關卡：展開量、CRC、container、OPF、spine；另在逐對階段驗正文。"""
    with _open_book(path, cancel_event) as book:
        for name in book.archive.namelist():
            if name not in ('mimetype', 'META-INF/container.xml', book.opf):
                with _at(name):
                    for _ in book.chunks(name):
                        pass


def _process(book, output=None, expected=None):
    """逐項檢查。寫出時記錄預期位元，重開時連同未轉資源逐項核對。"""
    with _at(book.opf):
        book.check_metadata()
    digests = {}
    for name in book.archive.namelist():
        _check(book.event)
        with _at(name):
            kind = book.types.get(name)
            if name == 'mimetype':
                contents = (_MIME,)
            elif name == 'META-INF/container.xml':
                contents = (book.container_raw,)
            elif name == book.opf:
                contents = (_translate_tree(book.package, book.event) if output else book.opf_raw,)
            elif kind in (_XHTML, _NCX):
                raw = book.raw_document(name)
                root = _parse(raw, 'html' if kind == _XHTML else 'ncx')
                book.inspect(name, root)
                contents = (_translate_tree(root, book.event) if output else raw,)
                del raw, root
            else:
                contents = book.chunks(name)

            digest = hashlib.sha256()
            if output:
                info = zipfile.ZipInfo(name, book.archive.getinfo(name).date_time)
                if name != 'mimetype' and not info.is_dir():
                    info.compress_type = zipfile.ZIP_DEFLATED
                with output.open(info, 'w') as dest:
                    for part in contents:
                        _check(book.event)
                        digest.update(part)
                        dest.write(part)
            else:
                for part in contents:
                    if expected is not None:
                        digest.update(part)
            if expected is not None and digest.digest() != expected.get(name):
                raise ValueError('繁體輸出與預期資料不符')
            digests[name] = digest.digest()
    if expected is not None and expected.keys() != digests.keys():
        raise ValueError('繁體輸出缺少 ZIP 成員')
    book.verify_links()
    return digests


def validate_epub(path, cancel_event=None, *, traditional=False):
    with _open_book(path, cancel_event, traditional) as book:
        _process(book)
        return EpubInfo(book.source_id, sorted(book.warnings))


def convert_epub(input_path, output_path, cancel_event=None):
    """來源唯讀，目標必須不存在；失敗時保留工作區，絕不取代簡體或既有繁體。"""
    with _open_book(input_path, cancel_event) as source:
        # 驗收與書籍 ID 核對都會重開來源，只在實際繁化時記錄一次。
        if source.mimetype_method == zipfile.ZIP_DEFLATED:
            logging.info('%s：來源 mimetype 採 Deflate，簡體仍保留原始封裝', Path(input_path).name)
        with zipfile.ZipFile(output_path, 'x') as out:
            expected = _process(source, output=out)
    with _open_book(output_path, cancel_event, traditional=True) as result:
        _process(result, expected=expected)
        if result.source_id != source.source_id or result.spine != source.spine:
            raise ValueError('繁化後書籍來源或章序改變')
        return EpubInfo(result.source_id, sorted(source.warnings | result.warnings))
