"""可重現的離線小書。固定日期，讓重抓與同雜湊測試不依賴執行秒數。"""
from pathlib import Path
from xml.sax.saxutils import escape
import zipfile


def members(book_id='2', text='这里'):
    source = (f'<dc:source>https://www.bilinovel.com/novel/{book_id}.html</dc:source>'
              if book_id is not None else '')
    return {
        'mimetype': b'application/epub+zip',
        'META-INF/container.xml': b'<container><rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>',
        'OPS/book.opf': f"""<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
        <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
          <dc:title>这里</dc:title><dc:language>zh-CN</dc:language>
          <dc:identifier>书号</dc:identifier>{source}
          <meta name="calibre:series" content="这里"/>
        </metadata>
        <manifest>
          <item id="chapter" href="章/这里.xhtml" media-type="application/xhtml+xml"/>
          <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
        </manifest><spine><itemref idref="chapter"/></spine></package>""".encode(),
        'OPS/章/这里.xhtml': f"""<!DOCTYPE html>
        <html xmlns="http://www.w3.org/1999/xhtml" lang="zh-CN">
        <head><title>这里</title></head><body><p id="这里">{escape(text)}</p></body></html>""".encode(),
        'OPS/nav.xhtml': """<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh">
        <body><nav epub:type="toc"><ol><li><a href="章/%E8%BF%99%E9%87%8C.xhtml#这里">这里</a>
        </li></ol></nav></body></html>""".encode(),
    }


def write_members(path, files, compression=zipfile.ZIP_STORED):
    with zipfile.ZipFile(path, 'w') as z:
        for name, data in files.items():
            z.writestr(zipfile.ZipInfo(name), data, compress_type=compression)
    return Path(path)


def write_epub(path, book_id='2', text='这里'):
    Path(path).parent.mkdir(exist_ok=True, parents=True)
    return write_members(path, members(book_id, text))
