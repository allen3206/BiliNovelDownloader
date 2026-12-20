"""V04、V11：只使用隔離工作目錄與合成資料。"""
import base64
import io
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from lxml import etree as xml
from PIL import Image

import epub_tools as epub
from epub_sample import members, write_members, write_epub


OPF = 'OPS/book.opf'
CHAPTER = 'OPS/章/这里.xhtml'
NAV = 'OPS/nav.xhtml'
LANG = '{http://www.w3.org/XML/1998/namespace}lang'


def png():
    stream = io.BytesIO()
    Image.new('RGB', (2, 2), 'red').save(stream, format='PNG')
    return stream.getvalue()


def substitute(files, name, before, after):
    assert before.encode() in files[name]
    files[name] = files[name].replace(before.encode(), after.encode())


class EpubTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name, '簡體.epub')
        self.target = Path(temporary.name, '繁體.epub')

    def reject(self, files, check=epub.validate_epub):
        write_members(self.source, files)
        with self.assertRaisesRegex(ValueError, '簡體.epub'):
            check(self.source)

    def test_s2tw_language_names_urls_and_bytes(self):
        files = members(text='这里 他躺在床上 她在人群里 你为什么看着我 头发 软件、网络')
        substitute(files, OPF, '</metadata>', '''
            <dc:creator>作者头发</dc:creator><dc:language>en</dc:language>
            <dc:publisher>这里</dc:publisher><dc:subject>这里</dc:subject>
            <dc:description>这里</dc:description>
            <meta name="original-title" content="这里"/></metadata>''')
        substitute(files, CHAPTER, '</body>', '''
            <p class="这里">头<em>发</em>这里</p>
            <span lang="ja">这里</span><script>这里</script><style>.这里{}</style>
            <a href="https://fixture.invalid/这里" title="这里">这里</a></body>''')
        files['OPS/这里.css'] = '.这里{}'.encode()
        files['OPS/这里.bin'] = b'\x00\xe5\xff'
        write_members(self.source, files)
        before = self.source.read_bytes()
        info = epub.convert_epub(self.source, self.target)
        self.assertEqual(info.source_id, '2')
        self.assertEqual(info.warnings, [])
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(epub.validate_epub(self.target, traditional=True), info)
        with zipfile.ZipFile(self.target) as out:
            self.assertEqual(list(files), out.namelist())
            for name in ('META-INF/container.xml', 'OPS/这里.css', 'OPS/这里.bin'):
                self.assertEqual(out.read(name), files[name])
            opf = xml.fromstring(out.read(OPF))
            self.assertEqual([x.text for x in opf.findall('.//{*}language')], ['zh-TW', 'en'])
            self.assertEqual(opf.find('.//{*}identifier').text, '书号')
            self.assertEqual(opf.find('.//{*}creator').text, '作者頭髮')
            for name in ('title', 'publisher', 'subject', 'description'):
                self.assertEqual(opf.find('.//{*}' + name).text, '這裡')
            self.assertEqual(opf.find('.//{*}meta[@name="calibre:series"]').get('content'), '這裡')
            self.assertEqual(opf.find('.//{*}meta[@name="original-title"]').get('content'), '这里')
            self.assertEqual(opf.find('.//{*}item').get('href'), '章/这里.xhtml')
            doc = xml.fromstring(out.read(CHAPTER))
            nav = xml.fromstring(out.read(NAV))
            for root in (doc, nav):
                self.assertEqual((root.get('lang'), root.get(LANG)), ('zh-TW', 'zh-TW'))
            self.assertEqual(nav.find('.//{*}a').get('href'), '章/%E8%BF%99%E9%87%8C.xhtml#这里')
            self.assertEqual(nav.find('.//{*}a').text, '這裡')
            self.assertEqual(doc.find('.//{*}p').get('id'), '这里')
            self.assertEqual(doc.find('.//{*}p').text, '這裡 他躺在床上 她在人群裡 你為什麼看著我 頭髮 軟件、網絡')
            phrase = doc.find('.//{*}p[@class="这里"]')
            self.assertEqual(''.join(phrase.itertext()), '頭髮這裡')
            self.assertEqual(doc.find('.//{*}span').text, '这里')
            self.assertEqual(doc.find('.//{*}script').text, '这里')
            self.assertEqual(doc.find('.//{*}style').text, '.这里{}')
            self.assertEqual(doc.find('.//{*}a').get('title'), '這裡')
            self.assertEqual(doc.find('.//{*}a').get('href'), 'https://fixture.invalid/这里')

    def test_ncx_as_navigation_and_broken_content(self):
        files = members()
        substitute(files, OPF, 'href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"',
                   'href="toc.ncx" media-type="application/x-dtbncx+xml"')
        substitute(files, OPF, '<spine>', '<spine toc="nav">')
        del files[NAV]
        files['OPS/toc.ncx'] = '''<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">
          <navMap><navPoint id="这里"><navLabel><text>这里</text></navLabel>
          <content src="章/这里.xhtml#这里"/></navPoint></navMap></ncx>'''.encode()
        write_members(self.source, files)
        epub.convert_epub(self.source, self.target)
        with zipfile.ZipFile(self.target) as out:
            root = xml.fromstring(out.read('OPS/toc.ncx'))
            self.assertEqual(root.get(LANG), 'zh-TW')
            self.assertEqual(root.find('.//{*}text').text, '這裡')
            self.assertEqual(root.find('.//{*}content').get('src'), '章/这里.xhtml#这里')
        substitute(files, 'OPS/toc.ncx', '#这里', '#wrong')
        self.reject(files)

    def test_new_mimetype_stored_exactly_and_deflated_source_untouched(self):
        write_members(self.source, members(), zipfile.ZIP_DEFLATED)
        original = self.source.read_bytes()
        with self.assertLogs(level='INFO') as logs:
            self.assertEqual(epub.validate_epub(self.source).warnings, [])
            self.assertEqual(epub.convert_epub(self.source, self.target).warnings, [])
        self.assertEqual([r.levelname for r in logs.records if 'Deflate' in r.getMessage()], ['INFO'])
        self.assertEqual(original, self.source.read_bytes())
        header = self.target.read_bytes()[:38]
        self.assertEqual(header[:4], b'PK\x03\x04')
        self.assertEqual(struct.unpack_from('<H', header, 8)[0], zipfile.ZIP_STORED)
        self.assertEqual(struct.unpack_from('<HH', header, 26), (8, 0))
        self.assertEqual(header[30:], b'mimetype')
        with self.assertRaises(ValueError):
            epub.validate_epub(self.source, traditional=True)

    def test_052_central_mtime_only_on_source(self):
        # 寫完 local header 才附加 extra，還原 0.2.52 的 ZIP 佈局。
        stamp = struct.pack('<HHBI', 0x5455, 5, 1, 0x6b276db0)
        with zipfile.ZipFile(self.source, 'w') as z:
            for name, data in members().items():
                z.writestr(name, data)
            z.getinfo('mimetype').extra = stamp
        original = self.source.read_bytes()
        self.assertEqual(epub.validate_epub(self.source).warnings, [])
        epub.convert_epub(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), original)
        with zipfile.ZipFile(self.target) as z:
            self.assertEqual(z.getinfo('mimetype').extra, b'')
        with self.assertRaisesRegex(ValueError, 'mimetype'):
            epub.validate_epub(self.source, traditional=True)
        for bad in (b'XX' + stamp[2:], stamp[:4] + b'\x03' + stamp[5:]):
            self.source.write_bytes(original.replace(stamp, bad))
            with self.assertRaisesRegex(ValueError, 'mimetype'):
                epub.validate_epub(self.source)

    def test_wrong_mimetype_and_untrusted_local_extra(self):
        for bad in (b'application/epub+zip ', b'\xef\xbb\xbfapplication/epub+zip', b'application/zip'):
            self.reject({**members(), 'mimetype': bad})
        write_epub(self.source)
        data = bytearray(self.source.read_bytes())
        data[28] = 1
        self.source.write_bytes(data)
        with self.assertRaisesRegex(ValueError, 'mimetype'):
            epub.validate_epub(self.source)

    def test_basic_rejects_missing_spine_member_and_wrong_case(self):
        files = members()
        del files[CHAPTER]
        self.reject(files, epub.validate_basic_epub)
        files[CHAPTER.upper()] = members()[CHAPTER]
        self.reject(files, epub.validate_basic_epub)

    def test_navigation_must_reach_real_content(self):
        files = members()
        substitute(files, OPF, '<spine>', '<spine><itemref idref="nav"/>')
        substitute(files, NAV, '章/%E8%BF%99%E9%87%8C.xhtml#这里', 'nav.xhtml')
        self.reject(files)
        files = members()
        substitute(files, OPF, 'media-type="application/xhtml+xml"', '')
        self.reject(files, epub.validate_basic_epub)

    def test_hidden_only_or_zero_width_chapter_is_not_body(self):
        self.reject(members(text='\u200b\ufeff\u2060'))
        files = members()
        substitute(files, CHAPTER, '<p id=', '<p hidden="hidden" id=')
        self.reject(files)
        substitute(files, CHAPTER, '</p>', '</p>正文')
        epub.validate_epub(write_members(self.source, files))

    def test_required_references_unresolved_or_ambiguous(self):
        for name, before, after in (
            (OPF, 'id="chapter"', 'id=""'), (OPF, 'id="nav"', 'id="chapter"'),
            (OPF, '章/这里.xhtml', '%2E%2E/../secret'),
            (OPF, 'properties="nav"', ''), (OPF, 'idref="chapter"', 'idref="bad"'),
            (OPF, 'idref="chapter"', 'idref="nav"'),
            (OPF, '<spine>', '<spine/><spine>'),
            (NAV, '#这里', '#wrong'), (NAV, '章/', '章2/'), (NAV, '<a href=', '<a data-x='),
            (CHAPTER, '>这里</p>', '> \n </p>'),
            (CHAPTER, '</body>', '<p id="这里">duplicate</p></body>'),
        ):
            with self.subTest(before=before, after=after):
                files = members()
                substitute(files, name, before, after)
                self.reject(files)

    def test_unsupported_xml_and_encoding_preserve_source(self):
        for body in (
            members()[CHAPTER].decode().encode('utf-16'),
            b'<?xml version="1.0" encoding="latin1"?><html><body>bad</body></html>',
            b'<html><body>&nbsp;</body></html>', b'<html><body><p>bad</body></html>',
            b'<!DOCTYPE html [<!ENTITY x SYSTEM "file:///denied">]><html><body>&x;</body></html>',
            b'<html xml:base="http://fixture.invalid"><body>bad</body></html>',
        ):
            with self.subTest(body=body[:20]):
                write_members(self.source, {**members(), CHAPTER: body})
                before = self.source.read_bytes()
                with self.assertRaisesRegex(ValueError, CHAPTER):
                    epub.convert_epub(self.source, self.target)
                self.assertEqual(self.source.read_bytes(), before)
                self.target.unlink(missing_ok=True)

    def test_title_only_does_not_hide_missing_body_or_broken_image(self):
        for body in ('<h1>章標</h1>', '<h2>插圖</h2><img src="missing.jpg"/>'):
            files = members()
            substitute(files, CHAPTER, '<p id="这里">这里</p>', '<div id="这里">' + body + '</div>')
            self.reject(files)

    def test_binary_crc_duplicate_names_and_unsafe_zip_names(self):
        for bad in ('OPS/../outside', 'OPS/BOOK.OPF', '/absolute', 'OPS/./foo', 'C:/bad'):
            self.reject({**members(), bad: b'x'})
        write_epub(self.source)
        with zipfile.ZipFile(self.source, 'a') as z, self.assertWarns(UserWarning):
            z.writestr(OPF, b'duplicate')
        with self.assertRaisesRegex(ValueError, '重名'):
            epub.validate_epub(self.source)
        write_members(self.source, {**members(), 'extra.bin': b'original'})
        self.source.write_bytes(self.source.read_bytes().replace(b'original', b'changed!'))
        with self.assertRaisesRegex(ValueError, 'CRC'):
            epub.validate_epub(self.source)

    def test_limits_checked_before_large_reads(self):
        write_epub(self.source)
        for limit in ('_MAX_ENTRIES', '_MAX_MEMBER', '_MAX_TOTAL', '_MAX_XML'):
            with self.subTest(limit=limit), patch.object(epub, limit, 1):
                with self.assertRaises(ValueError):
                    epub.validate_epub(self.source)

    def test_source_id_requires_unambiguous_known_book_url(self):
        for value in ('www.bilinovel.net', 'tw.linovelib.com', 'www.bilinovel.com'):
            files = members()
            substitute(files, OPF, 'www.bilinovel.com', value)
            write_members(self.source, files)
            self.assertEqual(epub.read_source_id(self.source), '2')
        for value in ('invalid.site', 'tw.linovelib.com.evil.invalid'):
            files = members()
            substitute(files, OPF, 'www.bilinovel.com', value)
            write_members(self.source, files)
            self.assertIsNone(epub.read_source_id(self.source))
        files = members()
        substitute(files, OPF, '</metadata>',
                   '<dc:source>https://tw.linovelib.com/novel/3</dc:source></metadata>')
        self.reject(files)
        self.assertIsNone(epub.read_source_id(self.source))

    def test_warning_types_duplicate_references_and_no_network(self):
        files = members()
        substitute(files, CHAPTER, '</body>', '''
            <img src="https://fixture.invalid/remote"/><img src="//fixture.invalid/x"/>
            <img src=""/><img src="../missing.png"/><img src="../missing.png"/>
            <img src="../bad.png"/><img src="../ok.png" alt="这里"/></body>''')
        substitute(files, OPF, '</metadata>', '<meta name="cover" content="unknown"/></metadata>')
        files['OPS/bad.png'], files['OPS/ok.png'] = b'broken', png()
        write_members(self.source, files)
        with patch('socket.socket', side_effect=AssertionError('不應連網')):
            info = epub.convert_epub(self.source, self.target)
        for needle in ('遠端', '空白', '缺檔 OPS/missing', '損壞', '未宣告 OPS/ok', '封面'):
            self.assertEqual(sum(needle in w for w in info.warnings), 1, info.warnings)
        with zipfile.ZipFile(self.target) as out:
            self.assertEqual(out.read('OPS/ok.png'), files['OPS/ok.png'])
            self.assertIn('alt="這裡"', out.read(CHAPTER).decode())

    def test_image_only_requires_readable_image(self):
        files = members(text='')
        substitute(files, CHAPTER, '</body>', '<img src="../cover.png"/></body>')
        substitute(files, OPF, '</manifest>',
                   '<item id="cover" href="cover.png" media-type="image/png" properties="cover-image"/></manifest>')
        self.reject(files)
        files['OPS/cover.png'] = b'broken'
        self.reject(files)
        files['OPS/cover.png'] = png()
        write_members(self.source, files)
        with patch.object(epub, '_MAX_PIXELS', 1):
            with self.assertRaises(ValueError):
                epub.validate_epub(self.source)
        self.assertFalse(epub.convert_epub(self.source, self.target).warnings)

    def test_inline_png_and_external_hyperlink(self):
        files = members(text='')
        data = base64.b64encode(png()).decode()
        substitute(files, CHAPTER, '</body>',
                   f'<a href="https://fixture.invalid"><img src="data:image/png;base64,{data}"/></a></body>')
        write_members(self.source, files)
        self.assertFalse(epub.convert_epub(self.source, self.target).warnings)
        substitute(files, CHAPTER, data, '???')
        self.reject(files)

    def test_existing_destination_and_precancel(self):
        write_epub(self.source)
        self.target.write_bytes(b'old')
        with self.assertRaises(FileExistsError):
            epub.convert_epub(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b'old')
        event = threading.Event()
        event.set()
        with self.assertRaises(InterruptedError):
            epub.convert_epub(self.source, self.target, event)
        self.assertEqual(self.target.read_bytes(), b'old')

    def test_reopen_rejects_replaced_resource_even_with_valid_crc(self):
        files = {**members(), 'OPS/font.bin': b'original'}
        write_members(self.source, files)
        original_open = epub._open_book

        def after_close(path, *args, **kwargs):
            if path == self.target:
                with zipfile.ZipFile(path) as archive:
                    altered = {name: archive.read(name) for name in archive.namelist()}
                altered['OPS/font.bin'] = b'replaced'
                write_members(path, altered)
            return original_open(path, *args, **kwargs)

        with patch.object(epub, '_open_book', after_close):
            with self.assertRaisesRegex(ValueError, 'OPS/font.bin'):
                epub.convert_epub(self.source, self.target)
        with zipfile.ZipFile(self.source) as source:
            self.assertEqual(source.read('OPS/font.bin'), b'original')

    def test_cancel_in_large_member(self):
        write_members(self.source, {**members(), 'binary': b'x' * (4 * epub._CHUNK)})
        event = threading.Event()
        read = zipfile.ZipExtFile.read

        def cancelling(fp, size=-1):
            data = read(fp, size)
            if fp.name == 'binary':
                event.set()
            return data

        with patch.object(zipfile.ZipExtFile, 'read', cancelling), self.assertRaises(InterruptedError):
            epub.convert_epub(self.source, self.target, event)


if __name__ == '__main__':
    unittest.main()
